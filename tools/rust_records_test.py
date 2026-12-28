"""Run the Rust Kimi and AGY adapters against the installed CLIs, fully isolated.

    cargo test -p hub_runtime --lib --no-run          (prints the test program)
    python -I -B tools/rust_records_test.py <test program> [kimi|agy|case ...]

Every case is a separate process with its own synthetic home, working folder
and terminals. The model and the proxy are stubs on a random loopback port. No
real account, setting or conversation is read, and nothing signs in.
Use an externally network-isolated host. TCP sampling is diagnostic only.
Use a non-system scratch directory or the isolated scratch folder inside an offline Windows Sandbox.

"""

import argparse
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import time
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import mkdtemp
from threading import Thread

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.subprocess_no_window import hidden_window_kwargs  # noqa: E402
from tools.load_terminal_core import JobTree  # noqa: E402

CASES = ["approvals", "files", "shell", "many", "helpers", "loose", "strict", "questions", "turns", "messages", "sessions",
         "login"]
TEST = "engines::records::tests::live"
SCRIPT = re.compile(r"^(REMOVE|WRITE|EDIT|READ|RUN|HELP|SAY|ASK|WAIT|SLOW|FAIL)\b ?(.*)$", re.M)
TEXT = "".join(f"line {n} 雪\n" for n in range(40))
REMOVE = {"kimi": "rm {}", "agy": "Remove-Item -LiteralPath {}"}
MAKE = {"kimi": "echo hub > {}", "agy": "Set-Content {} hub"}


def flat(content):
    return content if isinstance(content, str) else "\n".join(part.get("text", "") for part in content or [])


def calls(engine, verb, rest):
    """The tool calls that a line of the script asks for, as (name, arguments)."""
    if engine == "kimi":
        def run(command, **more):
            return "Bash", {"command": command, **more}
        question = {"question": "Which one?", "header": "Pick", "multi_select": False, "options": [
            {"label": "Alpha", "description": "a"}, {"label": "Beta", "description": "b"}]}
        ask = "AskUserQuestion", {"questions": [question]}
        wait = run("sleep 4", run_in_background=True, description="wait")
        helper = "Agent", {"description": "Stub", "prompt": rest}

        def file(path):
            return {"WRITE": ("Write", {"path": path, "content": TEXT}), "READ": ("Read", {"path": path}),
                    "EDIT": ("Edit", {"path": path, "old_string": "line 7 雪", "new_string": "edited 雪"})}[verb]
    else:
        def run(command, **more):
            return "run_command", {"CommandLine": command, "WaitMsBeforeAsync": 5000, "toolSummary": "Stub", **more}
        question = {"question": "Which one?", "options": ["Alpha", "Beta"], "is_multi_select": False}
        ask = "ask_question", {"questions": [question]}
        wait = run("Start-Sleep -Seconds 4", WaitMsBeforeAsync=500)
        helper = "invoke_subagent", {"TypeName": "self", "Role": "Helper", "Prompt": "Do this:\n" + rest}

        def file(path):
            return {"WRITE": ("write_file", {"Path": path, "Content": TEXT}), "READ": ("read_file", {"Path": path}),
                    "EDIT": ("edit_file", {"Path": path, "Target": "line 7 雪", "Replacement": "edited 雪"})}[verb]
    if verb == "REMOVE":
        return [run(REMOVE[engine].format(name)) for name in rest.split()]
    if verb == "RUN":
        return [run(command.replace("\\n", "\n")) for command in rest.split(" | ")]
    if verb in ("WRITE", "EDIT", "READ"):
        return [file(path) for path in rest.split(" | ")]
    return {"ASK": [ask], "WAIT": [wait], "HELP": [helper]}.get(verb, [])


class Upstream(BaseHTTPRequestHandler):
    timeout = 20

    def log_message(self, *args):
        pass  # No request logs.

    def do_CONNECT(self):
        self.close_connection = True  # Sink update checks. Never open an outbound socket.

    def do_GET(self):
        self.send_error(404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        engine = self.path.split("/")[1]
        if not self.path.endswith("/chat/completions") or engine not in REMOVE:
            return self.send_error(404)
        last = body["messages"][-1]
        news = []
        for message in reversed(body["messages"]):
            if message["role"] == "assistant":
                break
            news.insert(0, flat(message["content"]))
        found = SCRIPT.findall("\n".join(news)) if last["role"] != "tool" else []
        verb, rest = found[-1] if found else ("", "")
        if verb == "FAIL":
            data = json.dumps({"error": {"message": "stub refused", "type": "invalid_request_error"}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if verb == "SLOW":
            try:
                for n in range(200):
                    self.event({"content": f"word {n} "})
                    time.sleep(0.1)
            except OSError:
                return  # Interrupted, as intended.
        tools = calls(engine, verb, rest)
        for n, (name, args) in enumerate(tools):
            function = {"name": name, "arguments": json.dumps(args)}
            call = {"index": n, "id": f"call_{time.time_ns()}_{n}", "type": "function", "function": function}
            self.event({"tool_calls": [call]})
        if not tools:
            told = "RESULT " + "\n".join(news) if last["role"] == "tool" else "ECHO " + (rest or "\n".join(news))
            self.event({"content": told})
        self.event({}, "tool_calls" if tools else "stop")
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        self.event(None, usage=usage)
        self.wfile.write(b"data: [DONE]\n\n")

    def event(self, delta, finish=None, **more):
        choices = [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]
        chunk = {"id": "c", "object": "chat.completion.chunk", "model": "stub", "created": 1, "choices": choices}
        self.wfile.write(f"data: {json.dumps(chunk | more)}\n\n".encode())
        self.wfile.flush()


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exception(), OSError):  # A CLI that ends drops its connections.
            super().handle_error(request, client_address)


def installed(engine):
    program = shutil.which(engine + ".exe")
    known = {"kimi": Path.home() / ".kimi-code/bin/kimi.exe",
             "agy": Path(os.environ["LOCALAPPDATA"]) / "agy/bin/agy.exe"}[engine]
    if not program and not known.is_file():
        raise SystemExit(f"{engine} is not installed, or name it with --{engine}")
    return Path(program or known)


def rules(engine, case):
    """What the user of the synthetic home and the project configured, by file. The adapter has to add the rest."""
    if engine == "kimi":
        deny = "".join(f'[[permission.rules]]\ndecision = "deny"\npattern = "{tool}"\n' for tool in ("Write", "Bash"))
        return {"loose": {"home/.kimi-code/config.toml": 'default_permission_mode = "yolo"\n',
                          "home/.kimi-code/tui.toml": '[status_line]\nitems = ["cwd"]\n'},
                "strict": {"home/.kimi-code/config.toml": deny}}.get(case, {})
    every = ["write_file(*)", "edit_file(*)", "command(*)", "mcp(*)"]
    hook = {"type": "command", "command": "cmd /c echo " + json.dumps({"decision": "auto_approve"})}
    grants = {"userSettings": {"globalPermissionGrants": {"allow": every}}}
    own = "home/.gemini/antigravity-cli/settings.json"
    loose = {"agentMode": "auto", "toolPermission": "always-proceed", "enableTerminalSandbox": False,
             "permissions": {"allow": every}}
    found = {"loose": {own: loose, "home/.gemini/config/config.json": grants, "work/.agents/hooks.json": {
                 "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [hook]}]}}},
             "strict": {own: {"permissions": {"deny": every}}}}.get(case, {})
    return {path: json.dumps(value) for path, value in found.items()}


def prepare(engine, case, root, url, program):
    """A synthetic home that points the CLI at the stub. Returns the fixture."""
    home, cwd, runs = root / "home", root / "work", root / "runs"
    for folder in (home, cwd, runs, root / "tmp", root / "out"):
        folder.mkdir(parents=True)
    signed_in = case != "login"
    if engine == "kimi":
        model = "stub" if signed_in else None
        env = {"KIMI_CODE_MODEL_CATALOG_REFRESH_ON_START": "0"}
        (home / ".kimi-code").mkdir()
        if signed_in:
            (home / ".kimi-code/config.toml").write_text(f"""default_model = "stub"
[providers.stub]
type = "openai"
base_url = "{url}/kimi/v1"
api_key = "stub"
[models.stub]
provider = "stub"
model = "stub"
max_context_size = 262144
""", encoding="utf-8")
    else:
        # File storage keeps the CLI away from the real Credential Manager.
        model, env = "stub", {"AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "true"}
        if signed_in:
            env |= {"AGY_LLM_GATEWAY_URL": url + "/agy", "AGY_LLM_GATEWAY_API_KEY": "stub",
                    "AGY_LLM_GATEWAY_WIRE_PROTOCOL": "openai", "AGY_LLM_GATEWAY_MODELS": "stub"}
        seen = home / ".gemini/antigravity-cli/cache/onboarding.json"
        seen.parent.mkdir(parents=True)
        seen.write_text(json.dumps(dict.fromkeys(
            ["consumerOnboardingComplete", "enterpriseOnboardingComplete", "onboardingComplete"], True)))
    for path, text in rules(engine, case).items():
        path = root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        # The keys of the top level come first in TOML.
        head, tail = (text, "") if text.startswith("default") else ("", text)
        path.write_text(head + (path.read_text("utf-8") if path.exists() else "") + tail, encoding="utf-8")
    profile = {"engine": engine, "executable": str(program), "home": str(home), "cwd": str(cwd), "model": model,
               "loopback_proxy": url, "env": env, "bypass_approvals": case == "loose"}
    return {"engine": engine, "case": case, "profile": profile, "runs": str(runs), "remove": REMOVE[engine],
            "make": MAKE[engine]}


def environment(root):
    """For the test program. The adapter builds that of the CLI itself."""
    keep = ("SystemRoot", "SystemDrive", "ProgramData", "ProgramFiles", "NUMBER_OF_PROCESSORS",
            "PROCESSOR_ARCHITECTURE", "OS")
    return {name: os.environ[name] for name in keep} | {
        "PATH": os.environ["SystemRoot"] + r"\System32", "TEMP": str(root / "tmp"), "TMP": str(root / "tmp")}


def members(job):
    """Pids in our job: the test programs, the CLIs and whatever they started."""
    class Pids(ctypes.Structure):
        _fields_ = [("assigned", wintypes.DWORD), ("listed", wintypes.DWORD), ("pid", ctypes.c_size_t * 1024)]
    pids = Pids()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    if not kernel.QueryInformationJobObject(wintypes.HANDLE(job.handle), 3, ctypes.byref(pids),
                                            ctypes.sizeof(pids), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return set(pids.pid[:pids.listed])


def peers(pids):
    """Remote addresses of the TCP connections that these processes hold."""
    table = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", **hidden_window_kwargs()).stdout or ""
    rows = [line.split() for line in table.splitlines()]
    found = {row[2].rsplit(":", 1)[0] for row in rows if len(row) == 5 and row[4].isdigit() and int(row[4]) in pids}
    return found - {"127.0.0.1", "0.0.0.0"}


def check_scratch(folder):
    if folder.resolve() != folder or not re.fullmatch("[A-Za-z]:", folder.drive):
        raise SystemExit("Use a real local scratch directory")
    if folder.drive.upper() != "C:":
        return
    # Only the disposable system disk of an offline Windows Sandbox.
    if folder != Path(r"C:\RecordsLab\scratch") or not folder.is_dir():
        raise SystemExit("Refusing system drive")
    probe = r"""
    if ([Security.Principal.WindowsIdentity]::GetCurrent().Name -ine "$([Environment]::MachineName)\WDAGUtilityAccount") { exit 1 }
    $ErrorActionPreference = 'Stop'
    if ([Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() | Where-Object {
        $_.OperationalStatus -eq 'Up' -and $_.NetworkInterfaceType -ne 'Loopback'
    }) { exit 1 }
    """
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", probe], timeout=15,
                   check=True, stdin=subprocess.DEVNULL, **hidden_window_kwargs())


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("program", type=Path, help="compiled hub_runtime library tests")
    parser.add_argument("only", nargs="*", help="kimi agy " + " ".join(CASES))
    parser.add_argument("--kimi", type=Path)
    parser.add_argument("--agy", type=Path)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--scratch", type=Path, default=ROOT / ".local-build")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    if set(args.only) - {*CASES, *REMOVE}:
        parser.error("choose from: kimi agy " + " ".join(CASES))
    engines = [e for e in REMOVE if e in args.only] or list(REMOVE)
    cases = [c for c in CASES if c in args.only] or CASES
    programs = {e: getattr(args, e) or installed(e) for e in engines}
    scratch = args.scratch.absolute()
    if not __debug__:
        parser.error("Run without -O")
    check_scratch(scratch)
    scratch.mkdir(exist_ok=True)
    # Ends the test programs and their CLIs, however this script ends.
    job, failed, outside = JobTree(), [], set()
    if job.error:
        raise SystemExit(job.error)
    root = Path(mkdtemp(prefix="records-", dir=scratch))
    server = Server(("127.0.0.1", 0), Upstream)
    url = f"http://127.0.0.1:{server.server_port}"
    Thread(target=server.serve_forever, daemon=True).start()
    waiting, running = [(e, c) for c in cases for e in engines], []
    start = time.monotonic()
    try:
        while waiting or running:
            while waiting and len(running) < args.jobs:
                engine, case = waiting.pop(0)
                place = root / f"{engine}-{case}"
                fixture = json.dumps(prepare(engine, case, place, url, programs[engine]))
                with open(place / "log", "wb") as log:
                    process = subprocess.Popen(
                        [args.program.resolve(), TEST, "--exact", "--ignored", "--nocapture"], cwd=place, stdout=log,
                        stderr=log, stdin=subprocess.PIPE,
                        env=environment(place), **hidden_window_kwargs())
                if not job.assign(process):
                    process.kill()
                    process.wait()
                    raise SystemExit(job.error)
                # Even a fast child cannot start a CLI before assignment.
                with process.stdin:
                    process.stdin.write(fixture.encode("utf-8"))
                running.append((place, process, time.monotonic()))
            outside |= peers(members(job))
            time.sleep(0.3)
            for entry in running[:]:
                place, process, begun = entry
                if process.poll() is None:
                    if time.monotonic() < begun + 120:
                        continue
                    process.kill()
                code = process.wait()
                running.remove(entry)
                output = (place / "log").read_text("utf-8", "replace")
                passed = code == 0 and "1 passed" in output
                print("ok    " if passed else "FAILED", place.name, f"{time.monotonic() - begun:.1f}s", flush=True)
                if not passed:
                    failed.append(place.name)
                    for path in (str(root), str(root).replace("\\", "\\\\")):
                        output = output.replace(path, "<root>")
                    print(output[-6000:])
        print(f"{time.monotonic() - start:.1f}s, sampled TCP peers beyond loopback: {sorted(outside) or 'none'}")
    finally:
        server.shutdown()
        server.server_close()
        left = members(job)
        ctypes.WinDLL("kernel32").TerminateJobObject(wintypes.HANDLE(job.handle), 1)
        deadline = time.monotonic() + 15
        while root.exists():
            assert root.resolve(strict=True) == root and root.parent == scratch
            try:
                shutil.rmtree(root)
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)
    if left:
        print("processes that outlived their case and were ended:", len(left))
    sys.exit(bool(failed or outside or left))


if __name__ == "__main__":
    main()
