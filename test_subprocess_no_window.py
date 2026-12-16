"""Hidden-window subprocess helper tests, call-site regressions, and the AST popup guard.

The guard scans the shipped Python runtime (root modules, ``tools/`` and ``engine_policies/``) and
fails if a ``subprocess.*`` / ``asyncio.create_subprocess_*`` call is added without going through
``subprocess_no_window``. Tests (``test_*.py``, ``desktop/scripts/`` harnesses) and CI snippets are
not scanned: they run from a console test/CI session, not from the console-less Hub.
"""

from __future__ import annotations

import ast
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import subprocess_no_window as no_window
from claude_trust import resolve_git_common_root
from codex_daemon_client import _run_daemon_cli
from doubao_session_record import export_doubao_session
import cwd_git_status
from mcp_session_pool import _windows_command_lines, kill_pid_tree, query_command_lines
from model_discovery import AgentModelDiscovery

ROOT = Path(__file__).resolve().parent

_SUBPROCESS_CALLS = frozenset(
    {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
)
_ASYNCIO_CALLS = frozenset({"create_subprocess_exec", "create_subprocess_shell"})
_OS_SPAWN_CALLS = frozenset({"system", "popen"})
_HELPER_CALLS = frozenset({"hidden_window_kwargs", "hidden_window_flags"})
_SCAN_PATTERNS = ("*.py", "tools/*.py", "engine_policies/*.py")

# Intentionally visible/detached call sites belong here as `"relative/path.py:<call_name>": reason`.
# It is empty on purpose: every runtime subprocess is a hidden background probe. The only
# intentional visible/detached launches (tools/hub_graceful_restart.py relaunch_via_explorer and
# shell_execute_helper) use ctypes ShellExecuteW, not the subprocess module.
ALLOWED_UNGUARDED: dict[str, str] = {}


def unguarded_process_calls(source: str, filename: str = "<string>") -> list[tuple[int, str]]:
    """Return ``(line, canonical_call_name)`` for process calls not using the hidden-window helper."""
    tree = ast.parse(source, filename=filename)
    modules: dict[str, str] = {}
    imported_calls: dict[str, str] = {}
    imported_helpers: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("subprocess", "asyncio", "os", "subprocess_no_window"):
                    modules[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.module == "subprocess":
                for alias in node.names:
                    if alias.name in _SUBPROCESS_CALLS:
                        imported_calls[alias.asname or alias.name] = f"subprocess.{alias.name}"
            elif node.module == "asyncio":
                for alias in node.names:
                    if alias.name in _ASYNCIO_CALLS:
                        imported_calls[alias.asname or alias.name] = f"asyncio.{alias.name}"
            elif node.module == "subprocess_no_window":
                for alias in node.names:
                    if alias.name in _HELPER_CALLS:
                        imported_helpers[alias.asname or alias.name] = alias.name

    def helper_call(func: ast.AST) -> str | None:
        if isinstance(func, ast.Name):
            return imported_helpers.get(func.id)
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            if modules.get(func.value.id) == "subprocess_no_window" and func.attr in _HELPER_CALLS:
                return func.attr
        return None

    def process_call(func: ast.AST) -> str | None:
        if isinstance(func, ast.Name):
            return imported_calls.get(func.id)
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            module = modules.get(func.value.id)
            if module == "subprocess" and func.attr in _SUBPROCESS_CALLS:
                return f"subprocess.{func.attr}"
            if module == "asyncio" and func.attr in _ASYNCIO_CALLS:
                return f"asyncio.{func.attr}"
            if module == "os" and (func.attr in _OS_SPAWN_CALLS or func.attr.startswith("spawn")):
                return f"os.{func.attr}"
        if (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Attribute)
                and isinstance(func.value.value, ast.Name)
                and modules.get(func.value.value.id) == "asyncio"
                and func.value.attr == "subprocess" and func.attr in _ASYNCIO_CALLS):
            return f"asyncio.subprocess.{func.attr}"
        return None

    def uses_helper(value: ast.AST) -> bool:
        if isinstance(value, ast.Call):
            return helper_call(value.func) is not None
        if isinstance(value, ast.BinOp):
            return uses_helper(value.left) or uses_helper(value.right)
        return False

    def guarded(call: ast.Call) -> bool:
        for keyword in call.keywords:
            if keyword.arg is None:
                if isinstance(keyword.value, ast.Call) and helper_call(keyword.value.func) == "hidden_window_kwargs":
                    return True
            elif keyword.arg == "creationflags" and uses_helper(keyword.value):
                return True
        return False

    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = process_call(node.func)
        if name is None:
            continue
        if name.startswith("os.") or not guarded(node):
            hits.append((node.lineno, name))
    return sorted(hits)


def runtime_python_files() -> list[Path]:
    files: set[Path] = set()
    for pattern in _SCAN_PATTERNS:
        files.update(ROOT.glob(pattern))
    return sorted(path for path in files if not path.name.startswith("test_"))


class HiddenWindowHelperTests(unittest.TestCase):
    def test_posix_leaves_flags_unchanged_and_omits_zero_kwargs(self):
        with patch.object(no_window.os, "name", "posix"):
            self.assertEqual(no_window.hidden_window_flags(), 0)
            self.assertEqual(no_window.hidden_window_flags(no_window.CREATE_NEW_PROCESS_GROUP),
                             no_window.CREATE_NEW_PROCESS_GROUP)
            self.assertEqual(no_window.hidden_window_flags(no_window.CREATE_NEW_CONSOLE),
                             no_window.CREATE_NEW_CONSOLE)
            self.assertEqual(no_window.hidden_window_kwargs(), {})
            self.assertEqual(no_window.hidden_window_kwargs(no_window.CREATE_NEW_PROCESS_GROUP),
                             {"creationflags": no_window.CREATE_NEW_PROCESS_GROUP})

    def test_windows_adds_create_no_window(self):
        with patch.object(no_window.os, "name", "nt"):
            self.assertEqual(no_window.hidden_window_flags(), 0x08000000)
            self.assertEqual(no_window.hidden_window_kwargs(), {"creationflags": 0x08000000})

    def test_windows_combines_with_create_new_process_group(self):
        with patch.object(no_window.os, "name", "nt"):
            expected = 0x08000000 | 0x00000200
            self.assertEqual(no_window.hidden_window_flags(no_window.CREATE_NEW_PROCESS_GROUP), expected)
            self.assertEqual(no_window.hidden_window_kwargs(no_window.CREATE_NEW_PROCESS_GROUP),
                             {"creationflags": expected})

    def test_windows_rejects_conflicting_console_flags(self):
        with patch.object(no_window.os, "name", "nt"):
            for flags in (
                no_window.CREATE_NEW_CONSOLE,
                no_window.DETACHED_PROCESS,
                no_window.CREATE_NEW_CONSOLE | no_window.CREATE_NEW_PROCESS_GROUP | no_window.DETACHED_PROCESS,
            ):
                with self.subTest(flags=flags):
                    with self.assertRaises(ValueError):
                        no_window.hidden_window_flags(flags)
                    with self.assertRaises(ValueError):
                        no_window.hidden_window_kwargs(flags)

    def test_constants_match_platform_subprocess_values(self):
        import subprocess

        self.assertEqual(no_window.CREATE_NO_WINDOW, 0x08000000)
        self.assertEqual(no_window.CREATE_NEW_CONSOLE, 0x00000010)
        self.assertEqual(no_window.DETACHED_PROCESS, 0x00000008)
        self.assertEqual(no_window.CREATE_NEW_PROCESS_GROUP, 0x00000200)
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            self.assertEqual(no_window.CREATE_NO_WINDOW, subprocess.CREATE_NO_WINDOW)


class DoubaoExportWindowTests(unittest.TestCase):
    def test_export_hides_console_window_on_windows(self):
        completed = SimpleNamespace(returncode=0, stdout='[{"query":"q","response":"r"}]', stderr="")
        with patch.object(no_window.os, "name", "nt"), \
                patch("doubao_session_record.subprocess.run", return_value=completed) as run:
            rows = export_doubao_session("doubao.exe", "384", timeout=3.0)
        self.assertEqual(rows, [{"query": "q", "response": "r"}])
        self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)

    def test_export_omits_creationflags_off_windows(self):
        completed = SimpleNamespace(returncode=0, stdout="[]", stderr="")
        with patch.object(no_window.os, "name", "posix"), \
                patch("doubao_session_record.subprocess.run", return_value=completed) as run:
            self.assertEqual(export_doubao_session("doubao.exe", "384"), [])
        self.assertNotIn("creationflags", run.call_args.kwargs)


class ModelDiscoveryWindowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="no-window-discovery-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.omp_exe = self.home / "AppData" / "Local" / "omp" / "omp.exe"
        self.agy_exe = self.home / "AppData" / "Local" / "agy" / "bin" / "agy.EXE"
        self.doubao_exe = self.root / "doubao.exe"
        for executable in (self.omp_exe, self.agy_exe, self.doubao_exe):
            executable.parent.mkdir(parents=True, exist_ok=True)
            executable.write_bytes(b"fake")

    def test_every_discovery_cli_hides_its_console_window(self):
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        disc = AgentModelDiscovery()
        disc.home = self.home
        with patch.object(no_window.os, "name", "nt"), \
                patch("model_discovery.shutil.which", return_value=None), \
                patch("model_discovery.resolve_doubao_binary", return_value=str(self.doubao_exe)), \
                patch("model_discovery.subprocess.run", return_value=completed) as run:
            disc._discover_omp()
            disc._discover_agy()
            disc._discover_doubao()
        self.assertEqual(run.call_count, 3)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["creationflags"], 0x08000000)


class ClaudeTrustWindowTests(unittest.TestCase):
    def test_git_common_root_probe_hides_console_window(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(no_window.os, "name", "nt"), \
                    patch("claude_trust.subprocess.run",
                          return_value=SimpleNamespace(returncode=1, stdout="", stderr="")) as run:
                self.assertIsNone(resolve_git_common_root(directory))
        self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)


class CodexDaemonWindowTests(unittest.TestCase):
    def test_daemon_cli_omits_creationflags_off_windows(self):
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch.object(no_window.os, "name", "posix"), \
                patch("codex_daemon_client.subprocess.run", return_value=completed) as run:
            _run_daemon_cli("codex.exe", ["app-server", "daemon", "version"])
        self.assertNotIn("creationflags", run.call_args.kwargs)


class McpSessionPoolWindowTests(unittest.TestCase):
    def test_kill_pid_tree_hides_taskkill_console_window(self):
        with patch.object(no_window.os, "name", "nt"), \
                patch("mcp_session_pool.subprocess.run",
                      return_value=SimpleNamespace(returncode=0)) as run:
            self.assertTrue(kill_pid_tree(4321, timeout_sec=1.0))
        self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)

    def test_windows_command_lines_query_hides_console_window(self):
        payload = json.dumps([{"pid": 123, "cmd": "python mcp"}])
        with patch.object(no_window.os, "name", "nt"), \
                patch("mcp_session_pool.subprocess.run",
                      return_value=SimpleNamespace(returncode=0, stdout=payload, stderr="")) as run:
            self.assertEqual(_windows_command_lines([123]), {123: "python mcp"})
        self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)

    def test_posix_ps_query_omits_creationflags(self):
        with patch.object(no_window.os, "name", "posix"), \
                patch("mcp_session_pool.subprocess.run",
                      return_value=SimpleNamespace(returncode=0, stdout="123 /usr/bin/foo\n", stderr="")) as run:
            self.assertEqual(query_command_lines([123]), {123: "/usr/bin/foo"})
        self.assertNotIn("creationflags", run.call_args.kwargs)


class CwdGitStatusWindowTests(unittest.IsolatedAsyncioTestCase):
    async def test_posix_git_probe_omits_creationflags(self):
        class Proc:
            returncode = 0

            async def communicate(self):
                return b"", b""

        with patch.object(no_window.os, "name", "posix"), \
                patch.object(cwd_git_status.asyncio, "create_subprocess_exec",
                             new=AsyncMock(return_value=Proc())) as launch:
            await cwd_git_status._run_git("C:/repo", "status")
        self.assertNotIn("creationflags", launch.call_args.kwargs)


class ProcessSpawnGuardTests(unittest.TestCase):
    def test_guard_flags_unguarded_calls(self):
        source = (
            "import subprocess\n"
            "import asyncio\n"
            "subprocess.run(['x'])\n"
            "subprocess.Popen(['x'])\n"
            "subprocess.run(['x'], creationflags=0)\n"
            "asyncio.create_subprocess_exec('x')\n"
            "asyncio.create_subprocess_shell('x')\n"
            "asyncio.subprocess.create_subprocess_exec('x')\n"
        )
        hits = unguarded_process_calls(source, "sample.py")
        self.assertEqual([name for _, name in hits], [
            "subprocess.run",
            "subprocess.Popen",
            "subprocess.run",
            "asyncio.create_subprocess_exec",
            "asyncio.create_subprocess_shell",
            "asyncio.subprocess.create_subprocess_exec",
        ])

    def test_guard_accepts_shared_helper_kwargs_and_flags(self):
        source = (
            "import subprocess\n"
            "from subprocess_no_window import hidden_window_kwargs, hidden_window_flags\n"
            "subprocess.run(['x'], **hidden_window_kwargs())\n"
            "subprocess.Popen(['x'], creationflags=hidden_window_flags())\n"
            "subprocess.run(['x'], creationflags=hidden_window_flags(0x200) | 0x200)\n"
        )
        self.assertEqual(unguarded_process_calls(source, "sample.py"), [])

    def test_guard_handles_aliases_and_bans_os_spawns(self):
        source = (
            "import subprocess as sp, subprocess_no_window as nw, os\n"
            "sp.run(['x'], **nw.hidden_window_kwargs())\n"
            "from subprocess_no_window import hidden_window_kwargs as hw\n"
            "sp.check_call(['x'], **hw())\n"
            "os.system('x')\n"
            "from subprocess import run\n"
            "run(['x'])\n"
        )
        self.assertEqual(
            unguarded_process_calls(source, "sample.py"),
            [(5, "os.system"), (7, "subprocess.run")],
        )

    def test_runtime_python_never_spawns_a_console_window(self):
        violations: list[str] = []
        for path in runtime_python_files():
            relative = path.relative_to(ROOT).as_posix()
            source = path.read_text(encoding="utf-8")
            for line, call_name in unguarded_process_calls(source, relative):
                if f"{relative}:{call_name}" in ALLOWED_UNGUARDED:
                    continue
                violations.append(f"{relative}:{line}: {call_name}")
        self.assertEqual(
            violations,
            [],
            "runtime process spawns must use **hidden_window_kwargs() / hidden_window_flags() "
            "from subprocess_no_window so pythonw.exe never opens a console window",
        )

    def test_runtime_scan_covers_the_known_call_site_modules(self):
        scanned = {path.relative_to(ROOT).as_posix() for path in runtime_python_files()}
        for name in (
            "doubao_session_record.py",
            "model_discovery.py",
            "claude_trust.py",
            "codex_daemon_client.py",
            "cwd_git_status.py",
            "mcp_session_pool.py",
            "tools/hub_graceful_restart.py",
            "tools/load_terminal_core.py",
            "tools/portable_release.py",
            "tools/record_terminal_corpus.py",
        ):
            self.assertIn(name, scanned)

    def test_payload_manifest_lists_the_shared_helper(self):
        payload = (ROOT / "desktop/portable/payload.txt").read_text(encoding="utf-8").splitlines()
        self.assertIn("subprocess_no_window.py", payload)


if __name__ == "__main__":
    unittest.main()
