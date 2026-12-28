"""Run the Rust Codex adapter against the installed Codex, fully isolated.

    cargo test -p hub_runtime --lib --no-run          (prints the test program)
    python -B tools/rust_codex_test.py <test program> [case ...]

Every case is a separate process with its own folder and TUIs. All share one
synthetic CODEX_HOME and therefore one daemon, which they race to start. The
model, the MCP servers and the proxy are stubs on a random loopback port.
"""

import argparse
import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import token_hex
from threading import Thread

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.subprocess_no_window import hidden_window_kwargs  # noqa: E402
from tools import load_terminal_core as win  # noqa: E402

CASES = ["approvals", "questions", "sessions", "subagents", "options", "restart", "remote", "crash"]
TEST = "engines::codex::tests::live"
MODEL = "hub-echo"
# sockaddr_un holds 108 bytes, so CODEX_HOME must stay short.
SOCKET = r"h\app-server-control\app-server-control.sock"
PATCH = "apply_patch <<'EOF'\n*** Begin Patch\n*** Add File: patched.txt\n+HUB_OK\n*** End Patch\nEOF"
QUESTION = {"id": "color", "header": "Color", "question": "Which color?", "options": [
    {"label": "Red", "description": "warm"}, {"label": "Blue", "description": "cold"}]}


def reply(body):
    """The next item of the scripted model. The user's last line is the script."""
    items = body["input"]
    at, task = [(i, part["text"]) for i, item in enumerate(items)
                if item.get("type") == "message" and item["role"] == "user"
                for part in item["content"] if part["type"] == "input_text"][-1]
    results = [i["output"] for i in items[at:] if i.get("type") == "function_call_output"]
    verb, _, rest = task.splitlines()[-1].partition(" ")
    if results:
        text = "RESULT " + json.dumps(results[-1])
    elif verb == "TOOLS":
        text = ",".join(t["name"] for t in body["tools"] if t.get("name", "").startswith("mcp__"))
    elif verb == "FAIL":
        return None
    else:
        name, args, space = {
            "RUN": ("exec_command", {"cmd": f"echo HUB_OK > {rest}"}, None),
            "SLOW": ("exec_command", {"cmd": f"echo HUB_OK > {rest}; ping -n 7 127.0.0.1"}, None),
            "KID": ("spawn_agent", {"message": f"RUN {rest}"}, "multi_agent_v1"),
            "PATCH": ("exec_command", {"cmd": PATCH}, None),
            "ASK": ("request_user_input", {"questions": [QUESTION]}, "message_user"),
            "LATER": ("request_user_input_async", {"questions": [
                {"title": "Which port?", "options": ["80", "81"]}]}, None),
            "TELL": ("send_message_to_user_async", {"message": "On port 80."}, None),
            "MCP": ("ping", {"x": "1"}, "mcp__extra"),
        }.get(verb, (None, None, None))
        if name:
            call = {"type": "function_call", "id": "fc_" + token_hex(8), "call_id": "call_" + token_hex(8),
                    "name": name, "arguments": json.dumps(args)}
            return call | ({"namespace": space} if space else {})
        text = "ECHO " + task.splitlines()[-1]
    return {"type": "message", "role": "assistant", "id": "msg_" + token_hex(8),
            "content": [{"type": "output_text", "text": text}]}


class Upstream(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, *args):
        pass  # No request logs.

    def do_CONNECT(self):
        self.close_connection = True  # Sink update checks. Never open an outbound socket.

    def do_GET(self):
        self.send_error(404)

    def send(self, kind, data):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.startswith("/mcp/"):
            return self.mcp(body)
        if self.path != "/v1/responses" or body["model"] != MODEL:
            return self.send_error(404)
        item = reply(body)
        if not item:
            return self.send_error(400)
        response = {"id": "resp_" + token_hex(8)}
        usage = {"input_tokens": 1, "input_tokens_details": None, "output_tokens": 1,
                 "output_tokens_details": None, "total_tokens": 2}
        events = [{"type": "response.created", "response": response},
                  {"type": "response.output_item.done", "output_index": 0, "item": item},
                  {"type": "response.completed", "response": response | {"usage": usage}}]
        stream = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        self.send("text/event-stream", stream.encode())

    def mcp(self, call):
        if "id" not in call:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        params = call.get("params", {})
        result = {
            "initialize": lambda: {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                                   "serverInfo": {"name": "stub", "version": "1"}},
            "tools/list": lambda: {"tools": [{"name": "ping", "description": "ping", "inputSchema": {
                "type": "object", "properties": {"x": {"type": "string"}}}}]},
            "tools/call": lambda: {"content": [{"type": "text", "text": "PONG"}]},
        }.get(call["method"], dict)()
        self.send("application/json", json.dumps({"jsonrpc": "2.0", "id": call["id"], "result": result}).encode())


def native_codex():
    """The platform program. The npm shim beside it would add a command interpreter."""
    shim = shutil.which("codex.exe") or shutil.which("codex.cmd")
    if not shim:
        raise SystemExit("Codex is not installed, or name it with --codex")
    if shim.lower().endswith(".exe"):
        return Path(shim)
    package = Path(shim).parent / "node_modules/@openai/codex"
    for base in (package / "node_modules/@openai", package.parent):
        for found in base.glob("codex-win32-*/vendor/*/bin/codex.exe"):
            return found
    raise SystemExit("The installed Codex package has no native program")


def make_root(scratch):
    scratch.mkdir(exist_ok=True)
    if scratch.resolve() != scratch or scratch.drive.upper() == "C:":
        raise SystemExit("The scratch folder must be a real local folder outside C:")
    for _ in range(50):
        root = scratch / ("c" + token_hex(2)[:3])
        if len(os.fsencode(root / SOCKET)) > 107:
            raise SystemExit("This path is too long for the Codex socket, use --scratch with a shorter one")
        try:
            root.mkdir()
            return root
        except FileExistsError:
            pass
    raise SystemExit("No free scratch folder")


def environment(root, url):
    system = os.environ["SystemRoot"]
    env = {name: os.environ[name] for name in ("SystemRoot", "SystemDrive", "ProgramData", "ProgramFiles",
                                               "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS")}
    return env | {
        "WINDIR": system, "ComSpec": system + r"\System32\cmd.exe", "PATH": system + r"\System32",
        "PATHEXT": ".COM;.EXE;.BAT;.CMD", "USERPROFILE": str(root / "u"), "HOME": str(root / "u"),
        "APPDATA": str(root / "u"), "LOCALAPPDATA": str(root / "u"), "TEMP": str(root / "t"), "TMP": str(root / "t"),
        "CODEX_HOME": str(root / "h"), "HTTP_PROXY": url, "HTTPS_PROXY": url, "ALL_PROXY": url, "NO_PROXY": "127.0.0.1",
    }


def catalog(codex, env, root):
    """A model like the installed ones, which offers the question it does not wait for."""
    listed = subprocess.run([codex, "debug", "models", "--bundled"], env=env, cwd=root, timeout=40, check=True,
                            capture_output=True, stdin=subprocess.DEVNULL, **hidden_window_kwargs())
    # The others run their tools from a script, which this stub does not write.
    model = next(m for m in json.loads(listed.stdout)["models"] if not m.get("tool_mode"))
    model |= {"slug": MODEL, "experimental_supported_tools": ["request_user_input_async"],
              "base_instructions": "x", "model_messages": None, "supports_search_tool": False}
    (root / "models.json").write_text(json.dumps({"models": [model]}), encoding="utf-8")


def serve(codex, env, root):
    """The owner's own server with a home of its own, for the profile that names it."""
    token = token_hex(16)
    (root / "token").write_text(token, encoding="utf-8")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        url = f"ws://127.0.0.1:{probe.getsockname()[1]}"
    with open(root / "server.log", "wb") as log:
        server = subprocess.Popen(
            [codex, "app-server", "--listen", url, "--ws-auth", "capability-token", "--ws-token-file", root / "token"],
            env=env | {"CODEX_HOME": str(root / "r")}, cwd=root, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
            **hidden_window_kwargs())
    return server, {"args": ["--remote", url, "--remote-auth-token-env", "STUB_TOKEN"], "env": {"STUB_TOKEN": token}}


def tls_probe(root, env, openssl):
    """One in-memory trust anchor in the Rust test, never in the system store."""
    import base64
    import hashlib
    from tools.rust_tls_fixture import localhost_tls

    context, cert = localhost_tls(root, openssl, env)
    token = token_hex(16)

    class Probe(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 6

        def handle(self):
            try:
                super().handle()
            except ConnectionResetError:
                pass  # Untrusted chain or wrong name. No HTTP request is sent.

        def log_message(self, *args):
            pass

        def do_GET(self):
            self.close_connection = True
            self.server.upgrades += 1
            if self.headers.get("Authorization") != "Bearer " + token:
                return self.send_error(403)
            nonce = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            self.send_response_only(101)
            self.send_header("Connection", "Upgrade")
            self.send_header("Upgrade", "websocket")
            self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(nonce.encode()).digest()).decode())
            self.end_headers()
            if self.rfile.read(2) == b"\x81\x83":
                mask = self.rfile.read(4)
                if bytes(b ^ m for b, m in zip(self.rfile.read(3), mask)) == b"out":
                    self.wfile.write(b"\x81\x02ok")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Probe)
    server.upgrades = 0
    server.socket = context.wrap_socket(server.socket, server_side=True)
    Thread(target=server.serve_forever, daemon=True).start()
    return server, {"url": f"wss://localhost:{server.server_port}", "cert": str(cert), "token": token}


def nested_jobs():
    """Windows ends everything we started, however this script ends.

    Codex insists on starting its daemon outside the caller's job. The inner job
    lets it go, the outer one catches it.
    """
    outer, inner = win.JobTree(), win.JobTree()
    limits = win.JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    limits.BasicLimitInformation.LimitFlags = 0x800  # JOB_OBJECT_LIMIT_BREAKAWAY_OK
    if not win.kernel32.SetInformationJobObject(inner.handle, win.JobObjectExtendedLimitInformation,
                                                ctypes.byref(limits), ctypes.sizeof(limits)):
        raise ctypes.WinError(ctypes.get_last_error())
    return outer, inner


def processes_below(root):
    """Pids whose program lies in our folder: the private copy that the daemon runs."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    pids = (wintypes.DWORD * 65536)()
    size = wintypes.DWORD()
    kernel.K32EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(size))
    for pid in pids[:size.value // 4]:
        handle = wintypes.HANDLE(kernel.OpenProcess(0x1001, False, pid))  # terminate, query limited
        if not handle:
            continue
        path, length = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        named = kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(length))
        inside = named and path.value.lower().removeprefix("\\\\?\\").startswith(str(root).lower() + "\\")
        if inside:
            yield pid, lambda: kernel.TerminateProcess(handle, 1)
        kernel.CloseHandle(handle)


def clean(root, codex, env):
    if root.resolve() != root or root.drive.upper() == "C:" or not root.is_absolute():
        raise SystemExit("Refusing to clean a redirected test folder")
    subprocess.run([codex, "app-server", "daemon", "stop"], env=env, cwd=root, timeout=30,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **hidden_window_kwargs())
    # `stop` leaves the daemon's updater running.
    deadline = time.monotonic() + 15
    while True:
        for _, stop in processes_below(root):
            stop()
        try:
            shutil.rmtree(root)
            return
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.2)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("program", type=Path, help="compiled hub_runtime library tests")
    parser.add_argument("case", nargs="*", help=" ".join(CASES))
    parser.add_argument("--codex", type=Path)
    parser.add_argument("--jobs", type=int, choices=range(1, len(CASES) + 1), default=2)
    parser.add_argument("--scratch", type=Path, default=ROOT / ".local-build")
    parser.add_argument("--openssl", type=Path, help="also exercise TLS in the remote case using this OpenSSL")
    args = parser.parse_args()
    if set(args.case) - set(CASES):
        parser.error("cases: " + " ".join(CASES))
    codex = args.codex or native_codex()
    root = make_root(args.scratch.absolute())
    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    server.daemon_threads = True
    url = f"http://127.0.0.1:{server.server_port}"
    Thread(target=server.serve_forever, daemon=True).start()
    env = environment(root, url)
    failed, remote, jobs = [], None, nested_jobs()
    tls, probe = None, None
    try:
        for name in ("h", "r", "u", "t", "runs"):
            (root / name).mkdir()
        version = subprocess.check_output([codex, "--version"], env=env, cwd=root, timeout=20,
                                          **hidden_window_kwargs()).decode().strip()
        print(version, flush=True)
        catalog(codex, env, root)
        config = f"""model = "{MODEL}"
model_catalog_json = '{root / "models.json"}'
model_provider = "stub"
check_for_update_on_startup = false
[analytics]
enabled = false
[features]
default_mode_request_user_input = true
send_message_to_user_async = true
[model_providers.stub]
name = "stub"
base_url = "{url}/v1"
wire_api = "responses"
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
[mcp_servers.base]
url = "{url}/mcp/base"
# The other folders stay unknown: the TUI's question about them must not matter.
[projects.'{root / "sessions"}']
trust_level = "trusted"
[projects.'{root / "remote"}']
trust_level = "trusted"
"""
        for home in "hr":
            (root / home / "config.toml").write_text(config, encoding="utf-8")

        if args.openssl and "remote" in (args.case or CASES):
            tls, probe = tls_probe(root, env, args.openssl)

        def start(case):
            cwd = root / case
            cwd.mkdir()
            profile = {"engine": "codex", "executable": str(codex), "cwd": str(cwd), "home": str(root / "u"),
                       "model": MODEL, "loopback_proxy": url, "env": {"CODEX_HOME": str(root / "h")}}
            if case == "remote":
                nonlocal remote
                remote, named = serve(codex, env, root)
                if not all(job.assign(remote) for job in jobs):
                    raise SystemExit("The server is not in our job")
                profile |= {"args": named["args"], "env": profile["env"] | named["env"]}
            fixture = {"case": case, "profile": profile, "runs": str(root / "runs"), "mcp": url + "/mcp/extra",
                       "expected_env": env, "tls": probe if case == "remote" else None}
            with open(root / f"{case}.log", "wb") as log:
                process = subprocess.Popen(
                    [args.program.resolve(), TEST, "--exact", "--ignored", "--nocapture"], cwd=root, stdout=log,
                    stderr=log, stdin=subprocess.DEVNULL, env=env | {"HUB_CODEX_FIXTURE": json.dumps(fixture)},
                    **hidden_window_kwargs())
            for job in jobs:
                if not job.assign(process):
                    raise SystemExit(job.error)
            return case, process

        cases = args.case or CASES
        # The crash ends the daemon of all others, so it goes last and alone.
        regular = [c for c in cases if c != "crash"]
        batches = [regular[i:i + args.jobs] for i in range(0, len(regular), args.jobs)]
        if "crash" in cases:
            batches.append(["crash"])
        for batch in batches:
            running, began = [start(case) for case in batch], time.monotonic()
            while time.monotonic() < began + 60 and any(p.poll() is None for _, p in running):
                time.sleep(0.1)
            for case, process in running:
                process.kill()
                code = process.wait()
                output = (root / f"{case}.log").read_text("utf-8", "replace")
                passed = code == 0 and "1 passed" in output
                print("ok    " if passed else "FAILED", case, flush=True)
                if not passed:
                    failed.append(case)
                    if case == "remote":
                        output = output.replace((root / "token").read_text("utf-8"), "<token>")
                    for path in (str(root), str(root).replace("\\", "\\\\")):
                        output = output.replace(path, "<root>")
                    print(output[-6000:])
            print(f"{time.monotonic() - began:.1f}s")
    finally:
        if remote:
            remote.kill()
            remote.wait()
        if tls:
            tls.shutdown()
            tls.server_close()
            if tls.upgrades != 1:
                failed.append("tls")
                print("Unexpected TLS upgrades", tls.upgrades)
        clean(root, codex, env)
        server.shutdown()
        server.server_close()
    left = [pid for pid, _ in processes_below(root)]
    if left or root.exists():
        failed.append("cleanup")
        print("left behind:", left, root.exists())
    sys.exit(bool(failed))


if __name__ == "__main__":
    main()
