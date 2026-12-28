"""Run the legacy runtime samples from the checkout, with a clean child environment.

python -I -B tools/runtime_contract.py [path/to/hub_terminal_core.pyd] [venv-site-packages]
"""
from contextlib import ExitStack
import ctypes
import importlib.util
import os
from pathlib import Path
import site
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
CASES = [
    "test_runtime_contract.py",
    "test_completion_state.py::CompletionStateTests::test_the_tail_sweep_completes_a_turn_the_watcher_never_read",
    "test_wait_inbox.py::WaitInboxTests::test_result_is_stable_and_group_wait_is_all_settled",
    "test_wait_inbox.py::WaitInboxTests::test_timeout_reuses_same_url_without_cursor",
    "test_hub_v2_events.py::test_scoped_history",
    "test_hub_v2_commands.py::test_receipts[message]",
    "test_hub_v2_commands.py::test_receipts[winner]",
    "test_hub_v2_commands.py::test_same_interaction",
    "test_hub_v2_commands.py::test_native_winner_and_replacement",
    "test_hub_v2_commands.py::test_command_guards",
    "test_hub_v2_commands.py::test_reject_wider_scope_and_stale_options",
    "test_hub_v2_commands.py::test_hub_v2_standalone_deny_reason_without_custom_allowed_and_filler_refusal",
]


def environment(home):
    root = os.environ["SYSTEMROOT"]
    return dict(
        SYSTEMROOT=root, WINDIR=root, PATH=str(Path(root) / "System32"),
        USERPROFILE=str(home), HOME=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
        TMP=str(home), TEMP=str(home), FASTMCP_HOME=str(home / "fastmcp"),
        FASTMCP_ENV_FILE=str(home / "unused"), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        HUB_DATA_DIR=str(home), HUB_PROFILES_PATH=str(home / "profiles.json"), HUB_PORT="0",
    )


def _job_pids(kernel32, job):
    # JobObjectBasicProcessIdList: two DWORD counts followed by ULONG_PTRs.
    capacity = 16
    while True:
        class Members(ctypes.Structure):
            _fields_ = [("assigned", ctypes.c_uint32), ("listed", ctypes.c_uint32),
                        ("pids", ctypes.c_size_t * capacity)]

        members = Members()
        if kernel32.QueryInformationJobObject(job, 3, ctypes.byref(members), ctypes.sizeof(members), None):
            return members.pids[:members.listed]
        if ctypes.get_last_error() != 234:  # ERROR_MORE_DATA
            raise ctypes.WinError(ctypes.get_last_error())
        capacity *= 2


def _stop_job(kernel32, handle):
    from tools.load_terminal_core import PROCESS_QUERY_LIMITED_INFORMATION, SYNCHRONIZE

    job = ctypes.c_void_p(handle)
    with ExitStack() as handles:
        processes = []
        try:
            # Pin identities before termination. A PID may already have been reused.
            for pid in _job_pids(kernel32, job):
                process = kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                if not process:
                    if ctypes.get_last_error() == 87:  # process already gone
                        continue
                    raise ctypes.WinError(ctypes.get_last_error())
                handles.callback(kernel32.CloseHandle, process)
                member = ctypes.c_int()
                if not kernel32.IsProcessInJob(ctypes.c_void_p(process), job, ctypes.byref(member)):
                    raise ctypes.WinError(ctypes.get_last_error())
                if member.value:
                    processes.append(process)
        finally:
            # Even a failed snapshot must stop the job before Popen.__exit__ waits.
            if not kernel32.TerminateJobObject(job, 1):
                raise ctypes.WinError(ctypes.get_last_error())
            _wait_job(kernel32, job, processes)


def _wait_job(kernel32, job, processes):
    from tools.load_terminal_core import WAIT_TIMEOUT

    deadline = time.monotonic() + 10
    # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION: four 64-bit times, four DWORDs.
    accounting = (ctypes.c_uint32 * 12)()
    while True:
        if not kernel32.QueryInformationJobObject(job, 1, accounting, ctypes.sizeof(accounting), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if not accounting[10]:  # ActiveProcesses
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("legacy job still has live processes")
        time.sleep(.02)

    # Accounting covers late arrivals, but zero can precede process signaling.
    for process in processes:
        remaining = max(0, int((deadline - time.monotonic()) * 1000))
        status = kernel32.WaitForSingleObject(process, remaining)
        if status == WAIT_TIMEOUT:
            raise RuntimeError("legacy job timed out waiting for process exit")
        if status != 0:
            raise ctypes.WinError(ctypes.get_last_error())


def run_child(script, args, *, cwd, env, timeout=None):
    """Start only after Job assignment, including when launched from a venv."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from subprocess_no_window import hidden_window_kwargs
    from tools.load_terminal_core import JobTree, kernel32

    # No venv redirector, site startup or application code before the parent signals.
    gate = """import sys, runpy
if sys.stdin.buffer.read(1) != b'1':
    sys.exit(1)
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
"""
    cmd = [sys._base_executable, "-I", "-B", "-S", "-X", "utf8", "-c", gate, str(script), *args]
    job = JobTree()
    try:
        if job.error:
            raise RuntimeError(job.error)
        with subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, **hidden_window_kwargs()) as proc:
            if not job.assign(proc):
                proc.kill()
                raise RuntimeError(job.error)
            try:
                proc.communicate(b"1", timeout=timeout)
                if proc.returncode:
                    raise subprocess.CalledProcessError(proc.returncode, cmd)
            finally:
                _stop_job(kernel32, job.handle)
    finally:
        if job.handle:
            kernel32.CloseHandle(job.handle)


def replay(core, packages=None):
    home = Path.cwd()
    assert home.parent == ROOT / ".local-build" / "runtime-contract" and Path.home() == home
    assert all(os.environ.get(k) == v for k, v in environment(home).items())
    assert Path(tempfile.gettempdir()) == home
    if packages:
        site.addsitedir(packages)  # pywin32 also needs its .pth bootstrap
    sys.path.insert(0, str(ROOT))
    # Import just this extension, never the other checkout's Python modules.
    spec = importlib.util.spec_from_file_location("hub_terminal_core", core)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules[spec.name] = module
    import pytest

    print(f"Legacy core {module.__version__}, ABI {module.ABI}", flush=True)
    return pytest.main(["-v", "-s", "-p", "no:cacheprovider", "--tb=short",
                        *(str(ROOT / case) for case in CASES)])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--isolated"]:
        raise SystemExit(replay(*sys.argv[2:]))
    core = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "hub_terminal_core.pyd").resolve(strict=True)
    scratch = ROOT / ".local-build" / "runtime-contract"
    if scratch.resolve() != scratch:
        raise RuntimeError("unexpected scratch path")
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="runtime-contract-", dir=scratch) as directory:
        home = Path(directory)
        (home / "profiles.json").write_text('{"profiles":{}}', encoding="utf-8")
        packages = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(sys.prefix) / "Lib/site-packages"
        try:
            run_child(__file__, ["--isolated", str(core), str(packages.resolve(strict=True))],
                      env=environment(home), cwd=home)
        except subprocess.CalledProcessError as exc:
            raise SystemExit(exc.returncode)
