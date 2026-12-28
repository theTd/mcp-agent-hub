"""Drive a built hub.exe with a simulated Doubao CLI. No account, model or real Doubao data.

python -I -B -S -X utf8 tools/rust_doubao_test.py [--hub PATH] [--openssl PATH] [case ...]
OpenSSL (Git for Windows by default) creates a fresh, untrusted localhost certificate.
Cases share one Hub and run together. Files go to .local-build/rust-doubao-<pid>.
The simulated CLI is this file behind a doubao.exe launcher. It imitates screens and records
of Doubao 2.37/2.38 and reads its keys as Node does, so a pass says nothing about the real CLI
or its cloud service.
`official` runs only by name: it starts the installed npm launcher with an empty data folder,
where that finds no program to run. Nothing of the real installation is started or changed.
Exit: 0 passed, 1 failed, 2 this hub.exe lacks something that a case needs.
"""
import argparse
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import sysconfig
import time
import traceback
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.subprocess_no_window import hidden_window_kwargs  # noqa: E402

SIMULATED = "__doubao__"
PLACEHOLDER = "❯  Ask Doubao to do anything\nAuto · high · simulated"
LOST = "❯ auth_unavailable: 运行时与共享服务断开连接，任务已停止。请重试"
BUSY = "✦ Responding… (1s • esc to interrupt)\n\n" + PLACEHOLDER


# The simulated CLI. ---------------------------------------------------------

def append(path, text):
    """In one piece. Python's own append mode loses rows when several processes write."""
    import _winapi
    file = _winapi.CreateFile(str(path), 4, 3, 0, 4, 0, 0)  # FILE_APPEND_DATA, shared, OPEN_ALWAYS
    try:
        _winapi.WriteFile(file, text.encode("utf-8"))
    finally:
        _winapi.CloseHandle(file)


def wrap(text, width=150):
    rows, used = [""], 0
    for ch in text:
        size = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if used + size > width:
            rows.append("")
            used = 0
        rows[-1] += ch
        used += size
    return "\n  ".join(rows)


class Doubao:
    def __init__(self, args):
        self.args, self.home = args, Path(os.environ["LOCALAPPDATA"]) / "doubao_cli"
        self.sim = json.loads((Path(os.environ["USERPROFILE"]) / "sim.json").read_text("utf-8"))
        self.conversation = args.resume or "conv" + secrets.token_hex(6)
        sessions = self.home / "agent_mode/u1/workspace/.sessions"
        self.system = sessions / self.conversation / "agents/main/system"
        self.keys, self.shown = Queue(), []

    def draw(self, tail):
        rows = ("DOUBAO CLI\n\n" + "\n\n".join([*self.shown, tail])).split("\n")
        sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(rows[-46:]))
        sys.stdout.flush()

    def read_keys(self):
        """By virtual key, as Node does it. Nobody looks at the scan code."""
        import ctypes
        import struct
        kernel = ctypes.WinDLL("kernel32")
        kernel.GetStdHandle.restype = ctypes.c_void_p
        stdin = ctypes.c_void_p(kernel.GetStdHandle(-10))
        kernel.SetConsoleMode(stdin, 8)  # neither whole lines nor an echo
        record, count = ctypes.create_string_buffer(20), ctypes.c_ulong()
        while kernel.ReadConsoleInputW(stdin, record, 1, ctypes.byref(count)):
            kind, down, _, key, _, char, _ = struct.unpack("<HxxiHHHHI", record)
            if kind == 1 and (down or key == 18) and (key in (38, 40) or char):
                self.keys.put({38: "up", 40: "down"}.get(key) or chr(char))

    def log(self, event):
        # Rows carry the PID of doubao.exe, here the launcher.
        path = self.home / "logs/native/doubao-20260101.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        head = f"[{os.getppid()}:7:0101/101010.123:INFO:x.cc:1] [JS worker=1] [info] [cli-chat]"
        append(path, f"{head} {json.dumps(event)}\n")

    def record(self, *rows):
        self.system.mkdir(parents=True, exist_ok=True)
        with (self.system / "trajectory.jsonl").open("a", encoding="utf-8") as f:
            f.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)

    def recorded(self):
        return [json.loads(r) for r in (self.system / "trajectory.jsonl").read_text("utf-8").splitlines()]

    def export(self):
        rows = self.recorded()
        pairs = zip(rows[::2], rows[1::2])
        print(json.dumps([{"query": q["content"], "response": a["content"]} for q, a in pairs]))

    def lose_link(self, text):
        """`SINK-n` and `QUIT-n` in a prompt lose the service in its first n processes, before
        Enter. The CLI stays with SINK and leaves with QUIT."""
        if not (word := re.search(r"(SINK|QUIT)-(\d)", text)):
            return
        # Each process gets a new turn ID, but the same session ID.
        sunk = Path(os.environ["USERPROFILE"]) / "sunk"
        what = text.partition("]")[0] if "session_id=" in text else word[0]
        append(sunk, what + "\n")
        if sunk.read_text("utf-8").splitlines().count(what) <= int(word[2]):
            self.draw(LOST + "\n\n" + PLACEHOLDER)
            time.sleep(0.5 if word[1] == "QUIT" else 60)
            os._exit(3)

    def compose(self):
        text = ""
        self.draw("Loading… sending is paused\n❯")
        time.sleep(0.6)
        self.draw(PLACEHOLDER)
        while True:
            key = self.keys.get()
            pending = [key]
            try:
                while True:
                    pending.append(self.keys.get(timeout=0.03))
            except Empty:
                pass
            for key in pending:
                if key == "\r" and text and "LOSE-ENTER" not in text:
                    return text
                if len(key) == 1 and key >= " " and "LOSE-REST" not in text:
                    text += key
            self.lose_link(text)
            self.draw(f"❯ {wrap(text)}\nAuto · high · simulated" if text else PLACEHOLDER)

    def pick(self, draw, last):
        """Move the cursor. Returns the key that does something on its row."""
        while True:
            draw(self.at)
            key = self.keys.get()
            if time.monotonic() - self.painted < 0.4:
                continue
            if key not in ("up", "down"):
                return key
            self.at = max(0, min(last, self.at + (1 if key == "down" else -1)))

    def ask(self, command, rows):
        """The card, laid out like the captured ones. Returns the chosen row, None for Esc."""
        def draw(at):
            labels = "\n".join(("❯ " if i == at else "  ") + row for i, row in enumerate(rows))
            self.draw(f"◇ 正在执行代码 {command} · Running\n\n{'─' * 120}\n\n  是否允许执行这条命令？\n{labels}\n\n"
                      "  ↑↓ navigate | Enter / shortcut confirm | Esc stop")
        self.at, self.painted = 0, time.monotonic()
        while (key := self.pick(draw, len(rows) - 1)) not in "\r\x1b":
            pass
        return rows[self.at] if key == "\r" else None

    def form(self, question, choices):
        """Enter marks a choice, Ctrl+S sends the form."""
        marked = None

        def draw(at):
            rows = [f"({'●' if i == marked else ' '}) {row}" for i, row in enumerate(choices)] + ["Submit", "Skip"]
            rows = "\n".join(("❯ " if i == at else "  ") + row for i, row in enumerate(rows))
            self.draw(f"{'─' * 120}\n  (required) {question}\n{rows}\n\n"
                      "  Ctrl+S submit | Space/Enter select | ↑↓ move | Esc skip")
        self.at, self.painted = 0, time.monotonic()
        while (key := self.pick(draw, len(choices) + 1)) != "\x1b":
            if key == "\r" and self.at < len(choices):
                marked = self.at
            elif key == "\x13" and marked is not None:
                return choices[marked]

    def mcp(self, prompt):
        """What the model would do after reading the note, in its own shell."""
        bridge = re.search(r'--bridge "([^"]+)"', prompt)[1]

        def call(*args):
            env = {k: os.environ[k] for k in ("SystemRoot", "PATH", "TEMP", "TMP")}
            out = subprocess.run([self.sim["hub"], "mcp", "--bridge", bridge, *args], env=env,
                                 capture_output=True, timeout=60, **hidden_window_kwargs())
            return {"exit": out.returncode, **json.loads(out.stdout)}

        slow = call("call", "web", "slow", "--wait", "1")
        return json.dumps({
            "list": call("list"), "tools": call("tools", "web"),
            "web": call("call", "web", "echo", "--arg", "text=数 1"),
            "pipe": call("call", "pipe", "echo", "--arg", "text=数 2"),
            "slow": slow, "cancel": call("job", slow["job"], "--cancel"),
            "long": call("call", "web", "long"), "missing": call("call", "web", "nope"),
            "untrusted": call("call", "tls", "echo", "--arg", "text=x"),
            # The server forgets the session behind this call.
            "expire": call("call", "web", "expire", "--arg", "text=x"),
            "again": call("call", "web", "echo", "--arg", "text=again")})

    def turn(self, prompt):
        verb, _, arg = prompt.rpartition("DO ")[2].partition(" ")
        self.shown = [f"▍ {wrap(prompt)}"]
        self.log({"eventName": "SSE_FULL_MSG_NOTIFY",
                  "meta": {"scope": "session", "conversation_id": self.conversation}})
        self.draw(BUSY)
        time.sleep(0.5)
        answer, user = f"echo:{arg}", [{"role": "user", "content": prompt}]

        def tool(name, **arguments):
            call = {"id": "t1", "function": {"name": name, "arguments": json.dumps(arguments)}}
            self.record(user.pop(), {"role": "assistant", "content": "", "tool_calls": [call]})

        if "从断开处继续" in prompt:
            answer = f"went on:{sum(r['role'] == 'user' for r in self.recorded())}"
        elif prompt.startswith("[Hub Feedback"):
            answer = f"told:{prompt.count('Keep the workspace unchanged')}"
        elif verb in ("run", "clip", "halt", "tool"):
            command = f"New-Item {arg}" + (" -Value …" if verb == "clip" else "")
            if verb == "tool":
                tool("bash", command=command)
            choice = self.ask(command, ["Allow once", *["Reject"][:verb != "halt"], "Reject and stop"])
            if allowed := choice == "Allow once":
                (Path(self.args.C) / arg).write_text("ran", "utf-8")
            answer = f"ran:{arg}" if allowed else "left it" if choice == "Reject" else None
            # What became of the tool stands in one place or the other, or nowhere.
            if verb == "tool":
                said = "created" if allowed else "The user rejected this command"
                self.record({"role": "tool", "tool_call_id": "t1", "content": said})
            elif verb != "halt":
                self.shown.append(f"◇ 正在执行代码 {command} · {'Done' if allowed else 'Cancelled'}")
        elif verb == "choose":
            tool("ask_user", question="Where to?")
            choice = self.form("Where to?", ["staging", "production"])
            self.record({"role": "tool", "tool_call_id": "t1", "content": json.dumps({"answer": choice})})
            answer = f"chose:{choice}"
        elif verb == "slow":
            while self.keys.get() != "\x1b":
                pass
            answer = None
        elif verb in ("drop", "stay", "midway", "crash"):
            if verb == "midway":
                tool("bash", command="New-Item x")
            else:
                self.record(user.pop(), {"role": "assistant", "content": "half of the ans"})
            time.sleep(2)
            if verb != "crash":
                self.draw(LOST + "\n\n" + PLACEHOLDER)
                time.sleep(60 if verb == "stay" else 0.5)
            os._exit(3)
        elif verb == "mode":
            answer = self.args.permission_mode or "bypass"
        elif verb == "mcp":
            answer = self.mcp(prompt)
        self.draw(BUSY)
        time.sleep(0.3)
        if answer is None:
            return
        # Whole rows appear at the end of a turn.
        self.record(*user, {"role": "assistant", "content": answer})
        self.shown.append("◆ " + wrap(answer[:200]))

    def main(self):
        row = {"pid": os.getpid(), "at": time.time(), "argv": sys.argv[1:], "resume": self.args.resume,
               "env": sorted(os.environ), "leak": self.sim["token"] in str(os.environ)}
        append(Path(os.environ["USERPROFILE"]) / "launches.jsonl", json.dumps(row) + "\n")
        sys.stdout.reconfigure(encoding="utf-8", newline="")
        Thread(target=self.read_keys, daemon=True).start()
        while True:
            self.turn(self.compose())


def simulated_cli():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("-C", default=".")
    for name in ("--resume", "--permission-mode", "--model", "--effort", "--export"):
        parser.add_argument(name)
    parser.add_argument("--dangerously-bypass-approvals-and-sandbox", action="store_true", dest="bypass")
    args = parser.parse_args()
    if args.export:
        args.resume = args.export
        return Doubao(args).export()
    assert sys.argv[1] == "-C" and args.permission_mode == (None if args.bypass else "ask_risky"), sys.argv
    Doubao(args).main()


# The simulated MCP servers. -------------------------------------------------

def mcp_reply(message):
    params = message.get("params") or {}
    if message["method"] == "initialize":
        result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "sim", "version": "0"}}
    elif message["method"] == "tools/list":
        result = {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in ("echo", "expire", "slow", "long")]}
    elif message["method"] == "tools/call" and params["name"] != "slow":
        text = "x" * 40000 if params["name"] == "long" else "echo:" + params["arguments"]["text"]
        result = {"content": [{"type": "text", "text": text}]}
    else:
        return None
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def mcp_pipe(pids):
    append(pids, f"{os.getpid()}\n")
    for line in sys.stdin:
        if reply := mcp_reply(json.loads(line)):
            print(json.dumps(reply), flush=True)


class Web(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    opened, closed, forgotten = [], [], []

    def send(self, status, body=b"", **headers):
        self.send_response(status)
        for name, value in {"Content-Length": len(body), **headers}.items():
            self.send_header(name.replace("_", "-"), str(value))
        self.end_headers()
        self.wfile.write(body)

    def do_DELETE(self):
        time.sleep(0.4)
        try:
            self.send(200)
            self.closed.append(self.headers["Mcp-Session-Id"])
        except ConnectionError:
            pass  # the Hub did not wait for the end

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers["x-key"] != "simulated-key":
            return self.send(401)
        session = self.headers["Mcp-Session-Id"]
        if session in self.forgotten:
            return self.send(404)
        if (message.get("params") or {}).get("name") == "expire":
            self.forgotten.append(session)
        extra = {}
        if message["method"] == "initialize":
            extra["Mcp_Session_Id"] = secrets.token_hex(4)
            self.opened.append(extra["Mcp_Session_Id"])
        reply = mcp_reply(message)
        if reply:
            return self.send(200, json.dumps(reply).encode(), Content_Type="application/json", **extra)
        if "id" not in message:
            return self.send(202)
        time.sleep(20)  # `slow` never answers in time

    def log_message(self, *args):
        pass


class Tls(ThreadingHTTPServer):
    """An HTTPS server whose certificate no client should accept."""
    daemon_threads = True

    def __init__(self, root, openssl):
        from tools.rust_tls_fixture import localhost_tls

        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "ProgramFiles")}
        env.update(PATH=str(Path(env["SystemRoot"]) / "System32"), USERPROFILE=str(root / "home"),
                   HOME=str(root / "home"), TEMP=str(root / "tmp"), TMP=str(root / "tmp"))
        context, _ = localhost_tls(root, openssl, env)
        super().__init__(("127.0.0.1", 0), Web)
        self.socket = context.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)
        self.connected, self.requests = 0, 0

    def process_request(self, request, address):
        self.connected += 1
        super().process_request(request, address)

    def finish_request(self, request, address):
        try:
            request.do_handshake()
            self.requests += bool(request.recv(1))
        except OSError:
            pass  # refused, as it should be


# The driver. ----------------------------------------------------------------

class Missing(Exception):
    """This build cannot run the case yet."""


# CLI 2.41.1 leaves with code 4 without a login. In a console, only the first row was ever seen.
EARLY = """import sys
print("init modules take times : 0 milliseconds")
print({says!r})
sys.exit(4)
"""
# The launcher looks for the program below LOCALAPPDATA only. Never let it see the real one.
OFFICIAL = """import os, subprocess, sys
from pathlib import Path
data = Path(os.environ["LOCALAPPDATA"]).resolve()
assert data.is_relative_to({work!r}) and not (data / "doubao_cli/app").exists()
sys.exit(subprocess.call([{node!r}, {script!r}, *sys.argv[1:]]))
"""


def launcher(path, code=f"import runpy\nrunpy.run_path({str(Path(__file__).resolve())!r}, run_name={SIMULATED!r})\n"):
    """doubao.exe that runs this code, from the launcher stub that pip ships for console scripts."""
    stub = (Path(sysconfig.get_path("purelib")) / "pip/_vendor/distlib/t64.exe").read_bytes()
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as z:
        z.writestr("__main__.py", code)
    path.write_bytes(stub + f'#!"{sys.executable}" -I -B -S -X utf8\n'.encode() + packed.getvalue())


class Hub:
    def __init__(self, exe, work, openssl):
        self.exe, self.work, self.token = exe, work, secrets.token_hex(24)
        self.home, self.cwd = work / "home", work / "work"
        for path in (self.home, self.cwd, work / "tmp"):
            path.mkdir(parents=True)
        launcher(work / "doubao.exe")
        self.early = {
            "signed-out": EARLY.format(says="login_required: 需要登录，请在终端运行 doubao login 后重新启动 CLI。"),
            "silent": EARLY.format(says="")}
        script = Path(os.environ.get("APPDATA", "")) / "npm/node_modules/@bytedance/doubao-cli/scripts/run.cjs"
        if (node := shutil.which("node")) and script.is_file():
            self.early["official"] = OFFICIAL.format(work=str(work), node=node, script=str(script))
        for name, code in self.early.items():
            (work / name).mkdir()
            count = f"open({str(work / name / 'starts')!r}, 'a').write('x')\n"
            launcher(work / name / "doubao.exe", count + code)
        self.web = ThreadingHTTPServer(("127.0.0.1", 0), Web)
        self.web.daemon_threads = True
        Thread(target=self.web.serve_forever, daemon=True).start()
        self.tls = Tls(work, openssl)
        Thread(target=self.tls.serve_forever, daemon=True).start()
        (self.home / "sim.json").write_text(json.dumps({"hub": str(exe), "token": self.token}), "utf-8")
        self.shell = {k: os.environ[k] for k in ("SystemRoot", "PATH")}
        self.servers = False

    def start(self, servers):
        profile = {"engine": "doubao", "executable": str(self.work / "doubao.exe"), "cwd": str(self.cwd),
                   "home": str(self.home), "max_concurrency": 16}
        if servers:
            script = str(Path(__file__).resolve())
            profile["mcp_servers"] = {
                "web": {"url": f"http://127.0.0.1:{self.web.server_port}/mcp", "headers": {"x-key": "simulated-key"}},
                "tls": {"url": f"https://localhost:{self.tls.server_port}/hidden",
                        "headers": {"x-key": "simulated-key"}},
                "pipe": {"command": sys.executable, "args": ["-I", "-B", "-S", "-X", "utf8", script, "--mcp-pipe",
                                                             str(self.work / "pids")]}}
        profiles = {"doubao": profile, "bypass": {**profile, "bypass_approvals": True}}
        for name in self.early:
            profiles[name] = {**profile, "executable": str(self.work / name / "doubao.exe")}
        config = {"v": 1, "actor": "parent", "token": self.token, "profiles": profiles,
                  "concurrency": {"default": 16}}
        path = self.work / "profile.json"
        path.write_text(json.dumps(config), "utf-8")
        env = {k: os.environ[k] for k in ("SystemRoot", "ProgramFiles")}
        env |= {"PATH": env["SystemRoot"] + r"\System32", "TEMP": str(self.work / "tmp"), "TMP": str(self.work / "tmp")}
        self.process = subprocess.Popen(
            [self.exe, "serve", "--listen", "127.0.0.1:0", "--profile", path, "--data-dir", self.work / "data",
             "--shutdown-on-stdin-close"], env=env, cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, **hidden_window_kwargs())
        ready = Queue()
        Thread(target=lambda: ready.put(self.process.stdout.readline()), daemon=True).start()
        line = ready.get(timeout=15)
        if not line:
            raise Missing("hub serve refused the profile: " + self.process.stderr.read().decode("utf-8", "replace").strip())
        self.port = urlsplit(json.loads(line)["base_url"]).port

    def stop(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            self.process.wait(timeout=15)

    def http(self, path, body=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=40)
        try:
            headers = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"}
            conn.request("POST" if body else "GET", path, body and json.dumps(body), headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read() or b"null")
        finally:
            conn.close()

    def command(self, action, payload, **target):
        body = {"v": 1, "command_id": "c" + secrets.token_hex(6), "action": action, "payload": payload}
        if target:
            body["target"] = target
        return self.http("/api/commands", body)

    def spawn(self, task, **payload):
        payload = {"agent_type": "doubao", "leaf_worker": True, "task": "DO " + task} | payload
        status, out = self.command("spawn_subagent", payload)
        if status in (400, 403):
            raise Missing(f"spawn refused: {out}")
        assert status == 200, (status, out)
        return out

    def say(self, action, session, text):
        """The session, once the turn for this text has begun."""
        status, out = self.command(action, {"text": text}, session_id=session["session_id"])
        assert status == 200, out
        end = time.monotonic() + 30
        while time.monotonic() < end:
            receipt = self.http("/api/commands/" + out["command_id"])[1]
            if receipt.get("turn_id", session["turn_id"]) != session["turn_id"]:
                return {**session, "turn_id": receipt["turn_id"]}
            time.sleep(0.1)
        raise AssertionError(f"no new turn: {receipt}")

    def wait(self, session, want, seconds=60):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            asked = time.monotonic()
            status, out = self.http(f"/api/wait/{session['wait_handle']}?timeout=5")
            assert status == 200, (status, out)
            if out["state"] == want and out.get("turn_id", session["turn_id"]) == session["turn_id"]:
                return out
            old = out.get("turn_id", session["turn_id"]) != session["turn_id"]
            assert old or out["state"] == "waiting", f"wanted {want}: {json.dumps(out)}\n{self.screen(session)}"
            # Some states return at once. Every poll is a new connection, so never spin.
            time.sleep(max(0, asked + 0.25 - time.monotonic()))
        raise AssertionError(f"no {want} within {seconds} s\n{self.screen(session)}")

    def screen(self, session):
        return json.dumps(self.http(f"/api/sessions/{session['session_id']}/screen")[1], ensure_ascii=False)

    def respond(self, session, request, decision):
        payload = {"decision": decision}
        if decision == "deny":
            payload["deny_reason"] = "Keep the workspace unchanged"
        target = {"session_id": session["session_id"], "request_id": request["request_id"]}
        return self.command("respond_to_subagent", payload, **target)


def done(hub, session):
    return hub.wait(session, "done")["final_response"]


def follow_up(hub):
    # Longer than the CLI's composer takes at once.
    text = " ".join(f"第{n}行 line" for n in range(150))
    session = hub.spawn(f"echo {text}\ntwo")
    assert done(hub, session) == f"echo:{text} two"
    for text, want in (("DO echo again", "echo:again"), ("DO echo again", "echo:again")):
        session = hub.say("send_to_subagent", session, text)
        assert done(hub, session) == want


def approve(hub):
    session = hub.spawn("run approved.txt")
    request, = hub.wait(session, "ask")["requests"]
    assert request["command"] == "New-Item approved.txt" and not request["incomplete_command"], request
    assert not (hub.cwd / "approved.txt").exists()
    status, out = hub.respond(session, {"request_id": "other"}, "approve")
    assert status >= 400, out
    status, out = hub.respond(session, request, "approve")
    assert status == 200, out
    assert done(hub, session) == "ran:approved.txt" and (hub.cwd / "approved.txt").exists()
    status, out = hub.respond(session, request, "approve")
    assert status >= 400, "an answer must not count twice"


def deny(hub):
    """The agent learns the reason once, if the CLI recorded or showed the refusal."""
    turns = [(hub.spawn(task), end) for task, end in (("run denied.txt", "told:1"), ("tool denied.txt", "told:1"),
                                                      ("halt denied.txt", None))]
    for session, _ in turns:
        request, = hub.wait(session, "ask")["requests"]
        status, out = hub.respond(session, request, "deny")
        assert status == 200, out
    for session, end in turns:
        if end:
            assert done(hub, session) == end
        else:  # Over, but nothing proves the refusal.
            looks = (hub.wait(session, "unconfirmed") for _ in range(6))
            assert next(out for out in looks if out["status"] != "running")["error"] == "stopped_after_denial"
    assert not (hub.cwd / "denied.txt").exists()


def question(hub):
    session = hub.spawn("choose")
    request, = hub.wait(session, "ask")["requests"]
    assert request["options"] == ["staging", "production", "deny"], request
    status, out = hub.respond(session, request, "production")
    assert status == 200, out
    assert done(hub, session) == "chose:production"


def explicit_ask(hub):
    """A caller may ask for approvals on a profile without them, but not the other way round."""
    asks = hub.spawn("mode", agent_type="bypass", approval_mode="ask")
    default = hub.spawn("mode", agent_type="bypass")
    assert (done(hub, asks), done(hub, default)) == ("ask_risky", "bypass")
    try:
        hub.spawn("mode", approval_mode="bypass")
        raise AssertionError("this profile does not allow bypass")
    except Missing as e:
        assert "bypass_not_allowed" in str(e), e


def lost_keys(hub):
    """Half a prompt never gets an Enter, and a lost Enter is not repeated."""
    turns = [(hub.spawn(f"{word} of it"), error)
             for word, error in (("LOSE-REST", "input_lost"), ("LOSE-ENTER", "submit_unconfirmed"))]
    for session, error in turns:
        out = hub.wait(session, "failed")
        assert out["error"] == error and out["final_response"] is None, out


def incomplete(hub):
    session = hub.spawn("clip clipped.txt")
    request, = hub.wait(session, "ask")["requests"]
    assert request["incomplete_command"], request
    status, out = hub.respond(session, request, "approve")
    assert status == 403, out
    hub.respond(session, request, "deny")
    assert done(hub, session) == "told:1"
    assert not (hub.cwd / "clipped.txt").exists()


def interrupt(hub):
    session = hub.spawn("slow")
    time.sleep(5)
    status, out = hub.command("interrupt_subagent", {}, session_id=session["session_id"])
    assert status == 200, out
    assert hub.wait(session, "failed")["error"] == "interrupted"


def outcome(hub, session, seconds=60):
    """How it ends, in whichever turn. While the Hub is about to go on by itself, it waits."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        out = hub.http(f"/api/wait/{session['wait_handle']}?timeout=0")[1]
        if out["state"] != "waiting":
            return out
        time.sleep(0.25)
    raise AssertionError(f"still {out}")


def goes_on(hub, session):
    out = outcome(hub, session)
    assert (out["state"], out["final_response"]) == ("done", "went on:1"), out
    assert prompts(hub, session["session_id"]) == 1, "the task was sent twice"


def link_loss(hub):
    """The text of a broken turn is on record, but it is no answer. The Hub tells the agent to go
    on, except where the result of a tool is not known."""
    lost, open_tool, crashed = (hub.spawn(verb) for verb in ("drop", "midway", "crash"))
    goes_on(hub, lost)
    for session, error in ((open_tool, "service_link_lost"), (crashed, "engine_exited")):
        out = outcome(hub, session)
        assert (out["state"], out["error"], out["final_response"]) == ("failed", error, None), out
        assert error == "engine_exited" or "未自动继续" in out["error_detail"], out


def prompts(hub, name):
    """How often the CLI recorded a prompt that has this in it."""
    files = (hub.home / "AppData/Local/doubao_cli/agent_mode").glob("**/trajectory.jsonl")
    rows = [json.loads(row) for f in files for row in f.read_text("utf-8").splitlines()]
    return sum(r["role"] == "user" and name in r["content"] for r in rows)


def gone(hub):
    """A CLI that stays without its service is replaced, too."""
    goes_on(hub, hub.spawn("stay"))


def unsent(hub):
    """A prompt that was never sent is sent by another process, once."""
    session = hub.spawn("echo SINK-1 first")
    assert outcome(hub, session)["final_response"] == "echo:SINK-1 first"
    out = outcome(hub, hub.say("send_to_subagent", session, "DO echo QUIT-2 second"))
    assert out["final_response"] == "echo:QUIT-2 second", out
    assert [prompts(hub, name) for name in (session["session_id"], "QUIT-2 second")] == [1, 1]


def lost_unsent(hub, text):
    """Until the Hub has seen the loss, and before it starts the next process."""
    session = hub.spawn(text)
    end = time.monotonic() + 30
    while time.monotonic() < end:
        out = hub.http(f"/api/wait/{session['wait_handle']}?timeout=0")[1]
        if out["status"] == "failed":
            assert out["state"] == "waiting", out
            return session, out
        time.sleep(0.1)
    raise AssertionError(f"still {out}")


def unsent_late(hub):
    """The prompt turns up on record after the link was lost. Then it is not sent again."""
    session, before = lost_unsent(hub, "echo SINK-1 late")
    system = hub.home / "AppData/Local/doubao_cli/agent_mode/u1/workspace/.sessions/convlate/agents/main/system"
    system.mkdir(parents=True)
    row = {"role": "user", "content": f"[Hub Session: session_id={session['session_id']}] DO echo SINK-1 late"}
    append(system / "trajectory.jsonl", json.dumps(row) + "\n")
    out = outcome(hub, session)
    assert (out["state"], out["error"]) == ("failed", "service_link_lost"), out
    assert "未自动继续" in out["error_detail"] and out["input_count"] in (0, before["input_count"]), out


def unsent_closed(hub):
    """While it waits for the next process, it can be stopped or closed."""
    for action in ("terminate_subagent", "interrupt_subagent"):
        session, _ = lost_unsent(hub, "echo SINK-9 closed")
        status, out = hub.command(action, {}, session_id=session["session_id"])
        assert status == 200, out
        time.sleep(3)  # longer than the pause would have been
        assert outcome(hub, session, 1)["state"] == "failed"


def unsent_ends(hub):
    """It is tried a few times, not for ever."""
    out = outcome(hub, hub.spawn("echo QUIT-9 again"), 100)
    assert (out["state"], out["error"]) == ("failed", "service_link_lost"), out
    assert "尚未送出" in out["error_detail"], out
    assert (hub.home / "sunk").read_text("utf-8").count(out["session_id"]) == 4, "processes"


def early_exit(hub, name, error, says):
    """The CLI says why and leaves. That ends the turn once, without another start."""
    out = hub.wait(hub.spawn("echo never", agent_type=name), "failed")
    assert out["final_response"] is None and out["input_count"] == 0, out
    time.sleep(2)
    assert (hub.work / name / "starts").read_text() == "x", "started again"
    assert out["error"] == error and says in (out["error_detail"] or ""), out


def signed_out(hub):
    early_exit(hub, "signed-out", "login_required", "需要登录")


def silent(hub):
    """The same exit code without a word is not called a missing login."""
    early_exit(hub, "silent", "engine_exited", "init modules take times")


def official(hub):
    if "official" not in hub.early:
        raise Missing("the npm package @bytedance/doubao-cli is not installed")
    early_exit(hub, "official", "cli_unavailable", "运行时缺失或无效")


def resume(hub):
    session = hub.spawn("echo first")
    done(hub, session)
    status, out = hub.command("terminate_subagent", {}, session_id=session["session_id"])
    assert status == 200, out
    assert done(hub, hub.say("resume_subagent", session, "DO echo second")) == "echo:second"


def mcp(hub):
    if not hub.servers:
        raise Missing("the profile does not accept mcp_servers yet")
    first, second = hub.spawn("mcp"), hub.spawn("echo second session")
    out = json.loads(done(hub, first))
    assert [s["name"] for s in out["list"]["servers"]] == ["pipe", "tls", "web"] and len(out["tools"]["tools"]) == 4
    for name, text in (("web", "echo:数 1"), ("pipe", "echo:数 2"), ("expire", "echo:x"), ("again", "echo:again")):
        assert out[name]["exit"] == 0 and out[name]["content"][0]["text"] == text, out[name]
    assert (out["slow"]["exit"], out["slow"]["status"], out["cancel"]["status"]) == (2, "running", "cancelled")
    assert out["long"]["truncated"] and len(Path(out["long"]["savedTo"]).read_text("utf-8")) > 40000
    assert out["missing"]["exit"] == 1 and out["missing"]["error"]["kind"] == "unknown_tool"
    refused = out["untrusted"]
    assert refused["exit"] == 1 and refused["error"]["kind"] == "connect", refused
    assert hub.tls.connected and not hub.tls.requests, "a request went to a server that nobody vouches for"
    assert not any(secret in json.dumps(out) for secret in ("simulated-key", "hidden"))
    # The token of one session does not open the bridge of another.
    done(hub, second)
    a, b = (json.loads((hub.work / "data/runs" / s["session_instance"] / "bridge.json").read_text("utf-8"))
            for s in (first, second))
    for url, token, code in ((a, a, 0), (a, b, 1), (b, b, 0), (b, a, 1)):
        env = {**hub.shell, "HUB_BRIDGE_URL": url["hub_url"], "HUB_BRIDGE_TOKEN": token["token"]}
        out = subprocess.run([hub.exe, "mcp", "list"], env=env, capture_output=True, timeout=30,
                             **hidden_window_kwargs())
        assert out.returncode == code, out.stdout


CASES = {f.__name__: f for f in (follow_up, approve, deny, question, explicit_ask, incomplete, lost_keys, interrupt,
                                 link_loss, signed_out, silent, resume, mcp, official,
                                 gone, unsent, unsent_late, unsent_closed, unsent_ends)}
BY_NAME = ("official",)
# How many processes a case starts for new conversations and for known ones, if not (1, 0).
STARTS = {"deny": (3, 0), "explicit_ask": (2, 0), "lost_keys": (2, 0), "link_loss": (3, 1), "mcp": (2, 0),
          "resume": (1, 1), "signed_out": (0, 0), "silent": (0, 0), "official": (0, 0),
          "gone": (1, 1), "unsent": (2, 2), "unsent_late": (2, 0), "unsent_closed": (2, 0), "unsent_ends": (4, 0)}


def alive(pid, seen):
    """Whether this process still runs. One that began after it was `seen` only has its ID."""
    import ctypes
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel.OpenProcess(0x101000, False, pid))
    if not handle:
        return False
    try:
        times = (ctypes.c_uint64 * 4)()
        assert kernel.GetProcessTimes(handle, *(ctypes.byref(times, 8 * n) for n in range(4)))
        began = times[0] / 1e7 - 11644473600
        return began <= seen and kernel.WaitForSingleObject(handle, 3000) == 0x102
    finally:
        kernel.CloseHandle(handle)


def after(hub, names):
    """Facts that hold for all sessions together, once the Hub is gone."""
    path = hub.home / "launches.jsonl"
    rows = [json.loads(r) for r in path.read_text("utf-8").splitlines()] if path.exists() else []
    wanted = [sum(n) for n in zip(*(STARTS.get(n, (1, 0)) for n in names))]
    known = sum(bool(r["resume"]) for r in rows)
    assert [len(rows) - known, known] == wanted, "a task ran twice or not at all"
    assert not any(r["leak"] or [k for k in r["env"] if k.startswith("HUB_")] for r in rows), "Hub credentials leaked"
    pids = [(r["pid"], r["at"]) for r in rows]
    if (hub.work / "pids").exists():
        written = (hub.work / "pids").stat().st_mtime
        pids += [(int(pid), written) for pid in (hub.work / "pids").read_text("utf-8").split()]
        # What the Hub sent before it exited may still be on its way through the server.
        end = time.monotonic() + 3
        while (left := set(Web.opened) - {*Web.closed, *Web.forgotten}) and time.monotonic() < end:
            time.sleep(0.1)
        assert Web.opened and not left, f"{len(left)} of {len(Web.opened)} MCP sessions were not closed"
    assert not [p for p in pids if alive(*p)], "processes were left behind"
    assert not list((hub.work / "data/runs").glob("*/bridge.json")), "a bridge token was left behind"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hub", type=Path, default=ROOT / "terminal-core/target/debug/hub.exe")
    parser.add_argument("--openssl", type=Path, default=Path(os.environ["ProgramFiles"]) / "Git/usr/bin/openssl.exe")
    parser.add_argument("--keep", action="store_true", help="keep the files of this run")
    parser.add_argument("cases", nargs="*", choices=[[], *CASES])
    args = parser.parse_args()
    names = args.cases or [n for n in CASES if n not in BY_NAME]
    if not __debug__:
        parser.error("Run without -O")
    exe, openssl = args.hub.resolve(strict=True), args.openssl.resolve(strict=True)
    work = ROOT / ".local-build" / f"rust-doubao-{os.getpid()}"
    if work.parent.resolve(strict=True) != work.parent:
        parser.error("unsafe scratch path")
    work.mkdir()  # A reused PID must never adopt an earlier run's files.
    hub, results = Hub(exe, work, openssl), {}

    def run(name):
        try:
            CASES[name](hub)
            return "ok"
        except Missing as e:
            return f"MISSING {e}"
        except Exception as e:
            lines = [f.lineno for f in traceback.extract_tb(e.__traceback__) if f.filename == __file__]
            return f"FAILED {type(e).__name__} at lines {lines}: {e}"

    try:
        hub.servers = "mcp" in names
        try:
            hub.start(hub.servers)
        except Missing:
            hub.servers = False
            hub.start(False)
        with ThreadPoolExecutor(len(names)) as pool:
            results = dict(zip(names, pool.map(run, names)))
        hub.stop()
        ran = [n for n, r in results.items() if r == "ok"]
        if ran and not any(r.startswith("FAILED") for r in results.values()):
            after(hub, ran)
            results["after"] = "ok"
    except Missing as e:
        results["start"] = f"MISSING {e}"
    except AssertionError as e:
        results["after"] = f"FAILED {e}"
    finally:
        hub.stop()
        hub.web.shutdown()
        hub.tls.shutdown()
        hub.web.server_close()
        hub.tls.server_close()
        if not args.keep:
            assert work.resolve(strict=True) == work and work.parent == ROOT / ".local-build"
            shutil.rmtree(work)
    for name, result in results.items():
        print(f"{name}: {result}")
    failed = any(r.startswith("FAILED") for r in results.values())
    return 1 if failed else 2 if any(r.startswith("MISSING") for r in results.values()) else 0


if __name__ == SIMULATED:
    simulated_cli()
elif __name__ == "__main__":
    if sys.argv[1:2] == ["--mcp-pipe"]:
        mcp_pipe(sys.argv[2])
    else:
        sys.exit(main())
