"""Drive the real Hub service with real OMP and PowerShell 7 terminals.

    python -I -B -X utf8 tools/rust_dispatch.py [--hub path/to/hub.exe] [engines|choices|turns|shell|queue|crash|recover|policy|load ...]

Needs a built hub.exe, omp.exe and pwsh.exe, but no account and no network. `policy` also
needs Claude, `choices` Codex, and `engines` Claude, Codex, Kimi and AGY, or only one as in `engines:kimi`. The
model is a script on a random loopback port, and every case has its own home,
data directory and service. `load` opens 84 shells and 60 long waits.
"""
import base64
import ctypes
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from queue import Queue
from tempfile import mkdtemp
from threading import Event, Thread
from types import SimpleNamespace
from urllib.parse import urlsplit

sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[:2]]
from omp_fixture import MODEL, ROOT, _prepare, _Upstream
from tools.subprocess_no_window import hidden_window_kwargs

HUB = ROOT / "terminal-core/target/debug/hub.exe"
PWSH = shutil.which("pwsh.exe")
BASE = ROOT / ".local-build/service"
STEP = re.compile(r"\b(RUN|SAY|SLOW)\b ?([^\n]*)")
DENIED = "Tool request denied. Reason: "


def review(asked):
    """The model as a reviewer: the number in the command says how it behaves."""
    facts = json.JSONDecoder().raw_decode(asked, asked.index('{"hub_facts"'))[0]
    kind = int(re.search(r"HUB_(\d)", facts["untrusted"]).group(1))
    if kind > 5:
        return "RUN echo HUB_0" if kind == 6 else "SLOW"
    allow = kind == 4
    return "SAY " + json.dumps({
        "nonce": facts["nonce"], "subject_hash": facts["hub_facts"]["subject_hash"], "confidence": 0.95,
        "decision": "approve_once" if allow else "escalate", "summary": f"case {kind}",
        "reason_code": "approved" if allow else "high_risk", **({} if allow else {"suggestion": "deny"})})


def flat(content):
    return content if isinstance(content, str) else "\n".join(part.get("text", "") for part in content)


class Script(_Upstream):
    """The last user message says what the model does: run a command, answer, or never finish."""

    def do_POST(self):
        if self.path != "/v1/chat/completions" or self.headers.get("Host") != self.server.authority:
            return self.send_error(404)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        said = [flat(m["content"]) for m in body["messages"] if m["role"] == "user"]
        last = body["messages"][-1]
        judges = '{"hub_facts"' in said[-1]
        if judges:
            said[-1] = review(said[-1])
        # OMP also asks what the user may type next, and shows the answer in the empty composer.
        verb, rest = (STEP.findall(said[-1]) or [("SAY", "a suggestion")])[-1]
        if said[-1].startswith(DENIED):  # The Hub passes on why a call was denied, as a turn of its own.
            verb, rest = "SAY", "heard " + said[-1].removeprefix(DENIED)
        finish = "stop"
        if last["role"] == "tool":
            delta = {"content": "RESULT " + flat(last["content"]).strip().splitlines()[0]}
        elif verb == "RUN":
            call = {"name": "bash", "arguments": json.dumps({"command": rest.strip()})}
            delta = {"tool_calls": [{"index": 0, "id": f"call_{len(body['messages'])}", "type": "function",
                                     "function": call}]}
            finish = "tool_calls"
        else:
            delta = {"content": rest if judges else f"{rest.strip()} #{len(said)}"}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def send(part, reason=None):
            chunk = {"id": "chatcmpl-hub", "object": "chat.completion.chunk", "model": MODEL, "created": 1,
                     "choices": [{"index": 0, "delta": part, "finish_reason": reason}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()
        try:
            send({"role": "assistant"})
            if verb == "SLOW" and last["role"] == "user":
                for _ in range(100):
                    send({"content": "."})
                    time.sleep(0.2)
            send(delta)
            send({}, finish)
            self.wfile.write(b"data: [DONE]\n\n")
        except OSError:
            pass


class Socket:
    """Just enough of RFC 6455 for one terminal."""

    def __init__(self, url, origin, buffer=None):
        at = urlsplit(url)
        assert at.scheme == "ws" and at.hostname == "127.0.0.1" and at.port
        self.sock = socket.create_connection((at.hostname, at.port), timeout=5)
        if buffer:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, buffer)
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        lines = [f"GET {at.path}?{at.query} HTTP/1.1", f"Host: {at.netloc}", "Upgrade: websocket",
                 "Connection: Upgrade", f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        lines += [f"Origin: {origin}"] if origin else []
        self.sock.sendall("\r\n".join([*lines, "", ""]).encode())
        self.data = b""
        while b"\r\n\r\n" not in self.data:
            more = self.sock.recv(4096)
            if not more:
                break
            self.data += more
        head, _, self.data = self.data.partition(b"\r\n\r\n")
        self.status = int(head.split()[1])

    def send(self, text):
        data, mask = text.encode(), secrets.token_bytes(4)
        assert len(data) < 126
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes([0x81, 0x80 | len(data)]) + mask + body)

    def until(self, needle, seconds=15):
        """Everything received until `needle` was, frame headers included."""
        end = time.monotonic() + seconds
        while needle.encode() not in self.data:
            assert time.monotonic() < end, (needle, self.data[-400:])
            try:
                self.data += self.sock.recv(65536)
            except TimeoutError:
                pass
        return self.data

    def close(self):
        self.sock.close()


@contextmanager
def judge(hub):
    """Claude without any tool, as the profile of the reviewer. Its home and folder are full of hooks, servers and
    rules that it has to ignore. Yields what its model was sent."""
    import rust_claude_test as claude
    ordinary = claude.reply

    def reply(body):
        if "Judge the one request" not in json.dumps(body.get("system")):
            return ordinary(body)
        card, = (text for text in (flat(m["content"]) for m in body["messages"]) if '{"hub_facts"' in text)
        verb, rest = STEP.match(review(card)).groups()
        if verb == "RUN":
            call = {"command": rest, "description": "stub"}
            return [{"type": "tool_use", "id": "toolu_" + secrets.token_hex(8), "name": "Bash", "input": call}]
        time.sleep(40 if verb == "SLOW" else 0)
        return [{"type": "text", "text": rest or "late"}]
    seen = hub.root / "judge.jsonl"
    server = claude.serve(seen)
    server.handle_error = lambda *_: None
    claude.reply = reply
    try:
        base = hub.root / "judge"
        ready = claude.prepare(base, "review", f"http://127.0.0.1:{server.server_port}", claude.native_claude())
        hub.config["profiles"]["judge"] = ready["profile"]
        hub.profile.write_text(json.dumps(hub.config), encoding="utf-8")
        yield lambda: [json.loads(line) for line in seen.read_text(encoding="utf-8").splitlines()]
        assert not (base / "planted.txt").exists() and not (base / "server.txt").exists()
    finally:
        claude.reply = ordinary
        server.shutdown()
        server.server_close()


class Service:
    def __init__(self, root, fx, **config):
        self.root, self.fx = root, fx
        self.data, self.profile = root / "data", root / "profile.json"
        self.tokens = {name: secrets.token_hex(24) for name in ("desktop", "parent", "other")}
        home = fx.env["HOME"]
        omp = {"engine": "omp", "executable": fx.base_argv[0], "cwd": str(fx.cwd), "home": home,
               "model": "fixture/" + MODEL, "loopback_proxy": fx.env["HTTP_PROXY"], "args": [
                   arg for arg in fx.base_argv[1:] if not arg.startswith("--model")]}
        shell = {"engine": "pwsh", "executable": PWSH, "cwd": str(fx.cwd), "home": home, "args": ["-NoProfile"],
                 "loopback_proxy": fx.env["HTTP_PROXY"]}
        clients = [{"actor": name, "token": self.tokens[name]} for name in ("parent", "other")]
        profiles = {"omp": omp, "pwsh": shell, **({"critic": omp} if "approval" in config else {})}
        self.config = {"v": 1, "actor": "desktop", "token": self.tokens["desktop"], "clients": clients,
                       "profiles": profiles, **config}
        self.profile.write_text(json.dumps(self.config), encoding="utf-8")
        assert json.loads(self.profile.read_text(encoding="utf-8")) == self.config
        # The Hub's own environment is hostile on purpose: none of it may reach a terminal.
        self.env = {**fx.env, "ProgramFiles": os.environ["ProgramFiles"], "HUB_TOKEN": "leak-hub",
                    "ANTHROPIC_API_KEY": "leak-key"}
        self.count = 0

    @contextmanager
    def running(self, *flags, code=0):
        command = [HUB, "serve", "--shutdown-on-stdin-close", "--listen", "127.0.0.1:0", "--profile", self.profile,
                   "--data-dir", self.data, *flags]
        with open(self.root / "hub.log", "ab") as log, subprocess.Popen(
                command, env=self.env, cwd=self.fx.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                **hidden_window_kwargs()) as proc:
            try:
                ready = Queue()
                Thread(target=lambda: ready.put(proc.stdout.readline()), daemon=True).start()
                self.base = json.loads(ready.get(timeout=20))["base_url"]
                self.port = urlsplit(self.base).port
                assert self.port and self.base == f"http://127.0.0.1:{self.port}"
                yield proc
            finally:
                proc.stdin.close()
                try:
                    left = proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raise
            assert left == code, (left, code)

    def http(self, path, body=None, actor="parent", expected=200, headers=None, timeout=30):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        bearer = {"Authorization": "Bearer " + self.tokens[actor]} if actor else {}
        try:
            conn.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body),
                         {"Content-Type": "application/json", **bearer, **(headers or {})})
            reply = conn.getresponse()
            raw = reply.read()
            assert reply.status == expected, (path, reply.status, raw[:300])
            return json.loads(raw) if reply.getheader("Content-Type", "").startswith("application/json") else raw
        finally:
            conn.close()

    def act(self, action, sid=None, actor="parent", expected=200, cid=None, target=None, **payload):
        self.count += 1
        target = target or ({"session_id": sid} if sid else None)
        body = {"v": 1, "command_id": cid or f"c{self.count}", "action": action, "payload": payload}
        return self.http("/api/commands", {**body, "target": target} if target else body, actor, expected)

    def spawn(self, task, agent="omp", actor="parent", **more):
        more = {"leaf_worker": agent == "omp", **more}
        return self.act("spawn_subagent", actor=actor, agent_type=agent, task=task, **more)

    def wait(self, handle, *states, actor="parent", seconds=60):
        end = time.monotonic() + seconds
        while True:
            seen = self.http(f"/api/wait/{handle}?timeout=5", actor=actor)
            if seen["state"] in states:
                return seen
            assert time.monotonic() < end, (states, seen)
            time.sleep(0.05 if seen["state"] != "waiting" else 0)

    def answer(self, ask, decision, expected=200, actor="parent", **more):
        request, = ask["requests"]
        target = {k: request[k] for k in ("session_id", "request_id")}
        if decision == "deny":
            more.setdefault("deny_reason", "Not in this workspace")
        return self.act("respond_to_subagent", actor=actor, expected=expected, target=target, decision=decision, **more)

    def tool(self, name, actor="parent", **arguments):
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        return self.http("/mcp", call, actor)["result"]["structuredContent"]

    def screen(self, sid, needle, actor="parent", seconds=20):
        end = time.monotonic() + seconds
        while True:
            text = self.http(f"/api/sessions/{sid}/screen", actor=actor)["screen"]
            if needle in text:
                return text
            assert time.monotonic() < end, (needle, text)
            time.sleep(0.1)

    def ticket(self, sid, actor):
        return self.http(f"/api/sessions/{sid}/terminal-ticket", {}, actor)


@contextmanager
def stage(name, **config):
    assert BASE.parent.resolve() == ROOT / ".local-build" and BASE.drive.upper() != "C:"
    BASE.mkdir(parents=True, exist_ok=True)
    root = Path(mkdtemp(prefix=f"dispatch-{name}-", dir=BASE))
    with ThreadingHTTPServer(("127.0.0.1", 0), Script) as server:
        server.daemon_threads = True
        server.handle_error = lambda *_: None  # An interrupted turn resets its connection.
        server.authority = f"127.0.0.1:{server.server_port}"
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            fx = _prepare(root, "http://" + server.authority)
            path = Path(fx.env["PI_CODING_AGENT_DIR"]) / "config.yml"
            settings = json.loads(path.read_text(encoding="utf-8"))
            settings["bash"]["patterns"] = [{"match": f"echo HUB_{n}", "approval": "prompt"} for n in range(9)]
            path.write_text(json.dumps(settings), encoding="utf-8")
            yield Service(root, fx, **config)
        finally:
            server.shutdown()
            assert root.resolve() == root and root.parent == BASE
            # The private OMP daemon may keep its library mapped for a moment.
            for left in range(60, -1, -1):
                try:
                    shutil.rmtree(root)
                    break
                except OSError:
                    if not left:
                        raise
                    time.sleep(0.25)


def turns():
    """Several turns of one OMP conversation, across an approval, a denial, an interrupt and a new process."""
    with stage("turns") as hub, hub.running():
        first = hub.spawn("RUN echo HUB_1")
        sid, handle = first["session_id"], first["wait_handle"]
        ask = hub.wait(handle, "ask", "failed")
        assert ask["state"] == "ask" and ask["requests"][0]["command"] == "echo HUB_1", ask
        assert ask["requests"][0]["session_id"] == sid and not ask["requests"][0]["incomplete_command"]
        queued = hub.act("send_to_subagent", sid, text="Next step.\nRUN echo HUB_2")
        assert queued["state"] == "queued"
        assert hub.act("interrupt_subagent", sid, expected=409)["code"] == "answer_required"
        # The console of an agent only watches, for its client and for the desktop.
        for actor in ("parent", "desktop"):
            ticket = hub.ticket(sid, actor)
            assert ticket["input"] is False
            pane = Socket(ticket["url"], hub.base)
            assert pane.status == 101
            pane.until("replay_end")
            pane.send('{"type":"input","data":"\\u0011"}')
            pane.send("\x11")
            pane.close()
        time.sleep(1.5)
        assert hub.wait(handle, "ask") == {**ask, "revision": hub.wait(handle, "ask")["revision"],
                                           "queue": hub.wait(handle, "ask")["queue"]}
        # A long poll of the list returns at the next event, and by its own time limit without one.
        seq = hub.http("/api/sessions")["seq"]
        assert hub.http(f"/api/sessions?after={seq}&timeout=1")["seq"] == seq
        with ThreadPoolExecutor(1) as pool:
            news = pool.submit(hub.http, f"/api/sessions?after={seq}&timeout=25")
            time.sleep(0.3)
            begun = time.monotonic()
            assert hub.answer(ask, "approve")["state"] == "confirmed"
            assert news.result()["seq"] > seq and time.monotonic() - begun < 10
        # The first answer leads straight to the approval of the next turn.
        ask = hub.wait(handle, "ask", "failed")
        assert ask["state"] == "ask" and ask["requests"][0]["command"] == "echo HUB_2", ask
        assert ask["turn_id"] != first["turn_id"] and ask["session_instance"] == first["session_instance"]
        denied = hub.answer(ask, "deny", cid="deny")
        assert denied["state"] == "confirmed" and denied["feedback"] != "delivered", denied
        # OMP takes no reason with the refusal, so that one has a turn of its own before anybody sees a result.
        done = hub.wait(handle, "done", "failed")
        assert done["state"] == "done" and done["final_response"] == "heard Not in this workspace #3", done
        assert hub.http("/api/commands/deny")["feedback"] == "delivered"
        hub.act("send_to_subagent", sid, text="SLOW")
        hub.screen(sid, "Working")
        assert hub.act("interrupt_subagent", sid)["state"] == "accepted"
        stopped = hub.wait(handle, "done", "failed")
        assert (stopped["state"], stopped["error"]) == ("failed", "interrupted"), stopped
        # An interrupt may overtake the Enter key of the message. The turn must not run after all.
        hub.act("send_to_subagent", sid, text="SLOW")
        assert hub.act("interrupt_subagent", sid)["state"] == "accepted"
        stopped = hub.wait(handle, "done", "failed", seconds=15)
        assert (stopped["state"], stopped["error"]) == ("failed", "interrupted"), stopped
        hub.act("send_to_subagent", sid, text="SAY alive")
        done = hub.wait(handle, "done", "failed")
        assert done["final_response"] == "alive #6", done
        assert hub.act("collect_and_terminate", sid)["state"] == "closed"
        assert hub.act("send_to_subagent", sid, expected=409, text="x")["code"] == "already_archived"
        again = hub.act("resume_subagent", sid, text="SAY resumed")
        assert again["state"] == "accepted" and again["session_instance"] != first["session_instance"], again
        done = hub.wait(handle, "done", "failed")
        assert done["final_response"] == "resumed #7", done
        hub.act("terminate_subagent", sid)
        kinds = [e["kind"] for e in hub.http("/api/archive/" + sid)["events"]]
        assert kinds.count("answer_claimed") == kinds.count("approval_resolved") == 2 and kinds.count("started") == 7
        assert kinds.count("feedback_started") == 1, kinds
        # Nothing of the Hub's own environment or bearer reached the engine's files.
        for path in (hub.data / "runs").rglob("*"):
            if path.is_file():
                raw = path.read_bytes()
                assert not any(s.encode() in raw for s in ("leak-hub", "leak-key", *hub.tokens.values())), path
    return "OMP: 7 turns, approve, deny with its reason, interrupt, resume in a new process"


def shell():
    """PowerShell belongs to the owner. Its console types, but only from the right page and process."""
    assets = {"index.html": b"<!doctype html>console", "js/app.js": b"export {}", "secret.txt": b"no"}
    with stage("shell") as hub:
        for name, body in assets.items():
            path = hub.root / "assets" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        with hub.running("--assets", hub.root / "assets", "--supervised", code=75) as service:
            assert hub.http("/", actor=None) == assets["index.html"]
            assert hub.http("/static/js/app.js", actor=None) == assets["js/app.js"]
            for bad in ("/static/../profile.json", "/static/%2e%2e/profile.json", "/static/secret.txt", "/static/js",
                        "/static/C:/Windows/win.ini", "/static/js%5Capp.js"):
                hub.http(bad, actor=None, expected=404)
            hub.http("/", actor=None, expected=403, headers={"Origin": "http://evil.example"})
            hub.http("/api/sessions", actor=None, expected=401)
            hub.act("spawn_subagent", agent_type="pwsh", task="", leaf_worker=False, expected=403)
            ids = [p["id"] for p in hub.http("/api/profiles")["profiles"]]
            assert ids == ["omp"], ids
            opened = hub.spawn("", agent="pwsh", actor="desktop")
            sid, handle = opened["session_id"], opened["wait_handle"]
            assert opened["state"] == "accepted" and opened["status"] == "running"
            hub.http(f"/api/sessions/{sid}/screen", expected=404)
            hub.http(f"/api/sessions/{sid}/terminal-ticket", {}, expected=404)
            hub.screen(sid, "PS ", actor="desktop")
            sent = hub.act("send_to_subagent", sid, actor="desktop", text="'HUB_' + (6 * 7)")
            assert sent["state"] == "accepted" and sent["input_count"] == 1, sent
            hub.screen(sid, "HUB_42", actor="desktop")
            hub.act("send_to_subagent", sid, actor="desktop",
                    text="'env=' + (@(gci env: | ? Value -match 'leak') + @(gci env:HUB_* -ea 0)).Count")
            hub.screen(sid, "env=0", actor="desktop")
            for origin in ("http://evil.example", None):
                spent = hub.ticket(sid, "desktop")["url"]
                assert Socket(spent, origin).status == 403 and Socket(spent, hub.base).status == 401
            ticket = hub.ticket(sid, "desktop")
            assert ticket["input"] is True and hub.tokens["desktop"] not in ticket["url"]
            pane = Socket(ticket["url"], hub.base)
            pane.until("replay_end")
            pane.send("'typed' + 'by' + 'page'\r")
            pane.until("typedbypage")
            pane.close()

            def lost():
                return hub.http("/health", actor="desktop")["socket_dropped_bytes"]
            assert lost() == 0 and "socket_dropped_bytes" not in hub.http("/health")
            slow = Socket(hub.ticket(sid, "desktop")["url"], hub.base, buffer=4096)
            hub.act("send_to_subagent", sid, actor="desktop",
                    text="[Console]::Out.Write((('x' * 100) + \"`n\") * 80000); 'all ' + 'out'")
            hub.screen(sid, "all out", actor="desktop", seconds=60)
            time.sleep(0.5)
            count = lost()
            assert count > 0, "a client that reads nothing has lost nothing"
            slow.close()
            time.sleep(1)
            assert lost() == count, "the end of a client changed what it had lost"
            started = time.monotonic()
            hub.act("send_to_subagent", sid, actor="desktop", text="sleep 60")
            time.sleep(0.5)
            assert hub.act("interrupt_subagent", sid, actor="desktop")["state"] == "accepted"
            # PowerShell drops what is typed before its prompt is back.
            time.sleep(1.5)
            hub.act("send_to_subagent", sid, actor="desktop", text="exit 7")
            ended = hub.wait(handle, "failed", "done", actor="desktop")
            assert (ended["state"], ended["exit_code"]) == ("failed", 7) and time.monotonic() - started < 20, ended
            hub.act("collect_and_terminate", sid, actor="desktop")
            restart = hub.act("restart", actor="desktop", cid="restart")
            assert restart["state"] == "restarting"
            service.wait(timeout=20)
        with hub.running("--supervised"):
            assert hub.http("/api/commands/restart", actor="desktop")["state"] == "restarted"
            hub.http("/", actor="desktop", expected=404)
            assert hub.http("/api/archive/" + sid, actor="desktop")["exit_code"] == 7
    return ("pwsh: owner only, page input, origin, one-time ticket, Ctrl+C, exit code, assets, exit 75, "
            f"{count} bytes lost by a client that did not read")


def queue():
    """Both engines at once, one OMP slot: queueing, cancelling and a group with an open approval."""
    with stage("queue", concurrency={"default": 1, "max_queue": 2}) as hub, hub.running():
        shell = hub.spawn("", agent="pwsh", actor="desktop")
        assert shell["state"] == "accepted"
        tasks = [{"agent_type": "omp", "leaf_worker": True, "task": t} for t in ("SAY one", "RUN echo HUB_1", "SAY no")]
        batch = hub.act("spawn_subagents", cid="batch", tasks=tasks, mode="any")
        one, two, three = batch["members"]
        assert [m["state"] for m in batch["members"]] == ["starting", "queued", "queued"], batch
        assert hub.act("spawn_subagent", agent_type="omp", task="SAY x", leaf_worker=True, expected=503)["retryable"]
        assert hub.act("cancel_queue", three["session_id"])["state"] == "cancelled"
        # The second member starts once the first has ended, and its card outranks that result.
        ask = hub.wait(batch["wait_handle"], "ask")
        first = next(m for m in ask["members"] if m["session_id"] == one["session_id"])
        assert first["final_response"] == "one #1" and len(ask["requests"]) == 1, ask
        request, = ask["requests"]
        assert request["session_id"] == two["session_id"] and request["command"] == "echo HUB_1"
        assert not request["incomplete_command"]
        assert hub.wait(batch["wait_handle"], "ask")["requests"] == ask["requests"]
        hub.answer(ask, "approve", actor="other", expected=404)
        # The batch is known by its content. Another one under its name starts nothing.
        assert hub.act("spawn_subagents", cid="batch", tasks=tasks, mode="any") == batch
        assert hub.act("spawn_subagents", cid="batch", tasks=tasks[:2], expected=409)["code"] == "key_reuse"
        answers = [{k: ask["requests"][0][k] for k in ("session_id", "request_id")} | {"decision": "approve"},
                   {"session_id": one["session_id"], "request_id": "request-gone", "decision": "approve"}]
        good, bad = hub.act("respond_to_subagents", cid="many", answers=answers)["results"]
        assert good["state"] == "confirmed" and bad["code"] == "stale" and bad["command_id"] == "many.1", (good, bad)
        again = [{**answers[0], "decision": "deny", "deny_reason": "changed my mind"}]
        assert hub.tool("respond_to_subagents", command_id="many", answers=again)["code"] == "key_reuse"
        kept = hub.http("/api/commands/many")["results"]
        assert ([r["state"] for r in kept] == ["confirmed", "rejected"]
                and kept[1]["code"] == "stale" and kept[1]["accepted"] is False), kept
        every = hub.act("create_wait_group", handles=[batch["wait_handle"]], mode="all")
        done = hub.wait(every["wait_handle"], "done")
        texts = [m["final_response"] for m in done["members"]]
        assert texts == ["one #1", "RESULT HUB_1", None] and done["members"][2]["outcome"] == "cancelled", done
        listed = hub.http("/api/sessions")
        rows = listed["sessions"]
        assert len(rows) == listed["total"] == 3 and hub.http("/api/sessions", actor="desktop")["total"] == 4
        assert not any("owner" in row or "account" in row for row in rows)
        found = hub.http("/api/sessions?q=hub_1&agent_type=omp&limit=1", actor="desktop")
        row, = found["sessions"]
        assert (row["title"], row["owner"], found["total"]) == ("RUN echo HUB_1", "parent", 1), row
        assert row["cwd"] == str(hub.fx.cwd) and row["created_at_ms"] < row["ended_at_ms"] <= row["updated_at_ms"]
        assert not hub.http(f"/api/sessions?until={row['created_at_ms'] - 60000}")["total"]
        assert hub.tool("list_subagents", archived=True)["total"] == 1
        kinds = [e["kind"] for e in hub.http(f"/api/sessions/{row['session_id']}/events?after=0")["events"]]
        assert kinds[0] == "spawn_queued" and kinds[-1] == "turn_ended", kinds
        hub.http(f"/api/sessions/{row['session_id']}/events", actor="other", expected=404)
        hub.http("/api/sessions?archived=maybe", expected=400)
        assert not hub.http("/api/sessions", actor="other")["sessions"]
        assert sum(e["kind"] == "started" for m in (three,) for e in
                   hub.http("/api/archive/" + m["session_id"])["events"]) == 0
    return "queue: 1 slot, batch, cancel, group ask first, batch answers, isolation"


def crash():
    """The Hub dies while a card is open. Nothing is answered or started twice, and the conversation goes on."""
    with stage("crash", concurrency={"default": 1}) as hub:
        with hub.running(code=1) as service:
            first = hub.spawn("RUN echo HUB_3")
            sid, handle = first["session_id"], first["wait_handle"]
            waiting = hub.spawn("SAY kept")
            assert waiting["state"] == "queued"
            ask = hub.wait(handle, "ask")
            request, = ask["requests"]
            assert request["session_id"] == sid and request["command"] == "echo HUB_3"
            assert not request["incomplete_command"]
            service.kill()
            service.wait(timeout=10)
        with hub.running():
            lost = hub.wait(handle, "failed")
            assert lost["error"] == "interrupted" and lost["archived"] and lost["resumable"], lost
            assert hub.answer(ask, "approve", expected=409)["code"] == "stale"
            kept = hub.wait(waiting["wait_handle"], "done", "failed")
            assert kept["final_response"] == "kept #1", kept
            events = hub.http("/api/archive/" + sid)["events"]
            assert [e["kind"] for e in events] == ["spawn_accepted", "started", "approval_requested", "recovered"]
            hub.act("resume_subagent", sid, text="SAY back")
            back = hub.wait(handle, "done", "failed")
            assert back["state"] == "done" and back["final_response"].startswith("back #"), back
    return "crash: open card not answered, queued start kept, conversation resumed"


def policy():
    """The approval policy answers OMP by itself, and what it will not answer reaches the parent."""
    limits = {"enabled": True, "review_timeout_sec": 25, "require_parent_principle": False}
    with stage("policy", approval={"review": limits}) as hub, judge(hub) as asked, hub.running():
        first = hub.spawn("SAY ready", approval_reviewer=True)
        sid, handle = first["session_id"], first["wait_handle"]
        hub.wait(handle, "done")

        def run(n, *states):
            hub.act("send_to_subagent", sid, text=f"RUN echo HUB_{n}")
            seen = hub.wait(handle, "ask", "done", "failed", seconds=90)
            assert seen["state"] in states, seen
            return seen
        hub.act("configure_approvals", sid, rules=[
            {"rule_id": "yes", "argv": ["echo", "HUB_1"]},
            {"rule_id": "no", "effect": "deny", "argv": ["echo", "HUB_2"], "deny_reason": "not this one"}])
        assert run(1, "done")["final_response"].startswith("RESULT HUB_1")
        assert run(2, "done")["final_response"].startswith("heard not this one #")
        ask = run(3, "ask")
        card = ask["requests"][0]
        assert card["advice"]["reason"] == "reviewer_unavailable" and not card["principle_required"], ask
        # A person owes nobody a reason. The caller cannot claim to be one.
        assert hub.answer(ask, "deny", expected=403, deny_reason="")["code"] == "deny_reason_required"
        assert hub.answer(ask, "deny", actor="desktop", deny_reason="")["state"] == "confirmed"
        assert hub.wait(handle, "done")["final_response"].startswith("RESULT Tool call denied")
        # An OMP can use its tools whatever its prompt says, so it is never started to judge.
        change = {"approval": {"agent": "critic", "review": {"require_parent_principle": True}}}
        hub.act("configure", actor="desktop", **change)
        ask = run(0, "ask")
        assert ask["requests"][0]["advice"]["reason"] == "reviewer_not_isolated", ask
        hub.answer(ask, "deny", principle_one_off=True, approval_principle="not without a reviewer")
        hub.wait(handle, "done")

        def rows(agent="judge"):
            return [s for s in hub.http("/api/sessions", actor="desktop")["sessions"] if s["agent_type"] == agent]
        assert not rows("critic") and not (hub.root / "judge.jsonl").exists()
        # A Claude without tools reads the card. It approves, advises against, wants a tool after all, or never ends.
        hub.act("configure", actor="desktop", approval={"agent": "judge"})
        assert run(4, "done")["final_response"].startswith("RESULT HUB_4")
        for n, reason in ((5, "high_risk"), (6, "backend_error"), (7, "review_timeout")):
            ask = run(n, "ask")
            card = ask["requests"][0]
            assert (card["advice"]["reason"], card["principle_required"]) == (reason, True), ask
            why = "printing is not part of this task"
            assert hub.answer(ask, "deny", expected=403, deny_reason=why)["code"] == "principle_required"
            hub.answer(ask, "deny", deny_reason=why, approval_principle="never print", principle_one_off=n < 7)
            assert hub.wait(handle, "done")["final_response"].startswith(f"heard {why} #")
        said = [row for row in asked() if row["path"].startswith("/v1/messages")]
        assert len(said) >= 4 and not any(row["tools"] or row["planted"] for row in said), said
        assert not any(row["path"].startswith("/mcp") for row in asked()), asked()
        view = hub.http(f"/api/sessions/{sid}/approvals")
        found = [(a["source"], a["decision"], a["state"]) for a in view["audit"] if a["state"] != "advised"]
        assert Counter(found) == {
            ("answer", "deny", "confirmed"): 5, ("reviewer", None, "escalated"): 3,
            ("reviewer", "approve", "confirmed"): 1, ("rule", "deny", "confirmed"): 1,
            ("rule", "approve", "confirmed"): 1}, found
        assert [p["text"] for p in view["principles"]] == ["never print"]
        # The same decisions over all sessions, for the desktop and for their own client only.
        for actor in ("desktop", "parent"):
            every = hub.http("/api/approvals", actor=actor)
            assert every["total"] == len(every["decisions"]) == len(view["audit"]), every
            totals = {(t["source"], t["decision"], t["state"]): t["count"] for t in every["totals"]}
            assert all(totals[k] == n for k, n in Counter(found).items()), totals
        assert not hub.http("/api/approvals", actor="other")["total"]
        assert "never print" not in json.dumps(every)
        hub.http(f"/api/sessions/{sid}/approvals", actor="other", expected=404)
        # The reviewers have ended, and their client never sees them.
        assert [s["session_id"] for s in hub.http("/api/sessions")["sessions"]] == [sid]
        assert len(rows()) == 4 and all(s["archived"] for s in rows()), rows()
        hub.act("terminate_subagent", sid)
        # A reviewer does not outlive the session it reads for.
        sid = hub.spawn("RUN echo HUB_7", approval_reviewer=True)["session_id"]

        def judges(live):
            end = time.monotonic() + 20
            while sum(not s["archived"] for s in rows()) != live:
                assert time.monotonic() < end, rows()
                time.sleep(0.1)
        judges(1)
        hub.act("terminate_subagent", sid)
        judges(0)
    return "policy: OMP answered by rules and by a Claude without tools, which otherwise only advises"


def usage(handle):
    """CPU seconds, threads and handles of the Hub process."""
    times = [ctypes.c_ulonglong() for _ in range(4)]
    kernel = ctypes.WinDLL("kernel32")
    assert kernel.GetProcessTimes(ctypes.c_void_p(int(handle)), *map(ctypes.byref, times))
    count = ctypes.c_ulong()
    assert kernel.GetProcessHandleCount(ctypes.c_void_p(int(handle)), ctypes.byref(count))
    return (times[2].value + times[3].value) / 1e7, count.value


def load():
    """84 terminals and 60 long waits: idle cost, one busy terminal, and the time to see an edge."""
    size, waits = 84, 60
    limits = {"terminals": 96, "requests": 256, "waiters": 128}
    with stage("load", limits=limits) as hub, hub.running() as service, ThreadPoolExecutor(waits + 8) as pool:
        begun = time.monotonic()
        with ThreadPoolExecutor(4) as slow:
            opened = list(slow.map(lambda _: hub.spawn("", agent="pwsh", actor="desktop"), range(size)))
        assert all(s["state"] == "accepted" for s in opened)
        for s in opened:
            hub.screen(s["session_id"], "PS ", actor="desktop", seconds=60)
        ready = time.monotonic() - begun
        time.sleep(3)
        for s in opened[:waits]:
            pool.submit(hub.http, f"/api/wait/{s['wait_handle']}?timeout=30", None, "desktop", 200, None, 40)
        time.sleep(1)

        def cost(seconds):
            before, start = usage(service._handle)[0], time.monotonic()
            time.sleep(seconds)
            return 100 * (usage(service._handle)[0] - before) / (time.monotonic() - start)
        idle = cost(10)
        busy = opened[-1]["session_id"]
        loop = "1..400 | % { \"row $_\"; sleep -m 20 }"
        hub.act("send_to_subagent", busy, actor="desktop", text=loop)
        noisy = cost(6)
        # The end of one terminal must reach its waiter at once among all the others.
        last = opened[0]
        seen = pool.submit(hub.wait, last["wait_handle"], "done", actor="desktop")
        time.sleep(0.2)
        start = time.monotonic()
        hub.act("send_to_subagent", last["session_id"], actor="desktop", text="exit 0")
        assert seen.result()["outcome"] == "exited"
        edge = time.monotonic() - start
        handles = usage(service._handle)[1]
        assert idle < 15 and edge < 5, (idle, edge)
    return (f"load: {size} pwsh terminals in {ready:.0f}s, {waits} waits, Hub CPU {idle:.1f}% of a core idle, "
            f"{noisy:.1f}% with one busy terminal, exit seen in {edge:.2f}s, {handles} handles")


def serve(servers, handler):
    servers.append(ThreadingHTTPServer(("127.0.0.1", 0), handler))
    servers[-1].daemon_threads = True
    servers[-1].handle_error = lambda *_: None
    Thread(target=servers[-1].serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{servers[-1].server_port}"


@contextmanager
def codex_homes(*homes):
    """A Codex profile and its logins. With several, the model refuses the first as used up."""
    import rust_codex_test as codex
    config = """model = "%s"
model_provider = "stub"
check_for_update_on_startup = false
[analytics]
enabled = false
[model_providers.stub]
name = "stub"
base_url = "%s/v1"
wire_api = "responses"
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
"""

    class Upstream(codex.Upstream):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/empty/v1/responses":
                refusal = {"error": {"type": "usage_limit_reached", "message": "The usage limit has been reached"}}
                data = json.dumps(refusal).encode()
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                return self.wfile.write(data)
            said = [part["text"] for item in json.loads(raw).get("input", []) if item.get("role") == "user"
                    for part in item["content"] if part["type"] == "input_text"]
            if said and "SAY late" in said[-1]:  # A task may stand behind what a leaf is told.
                busy.set()
                late.wait(30)
            if said and "SLOW" in said[-1]:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                busy.set()
                begun = {"type": "response.created", "response": {"id": "resp_slow"}}
                self.wfile.write(f"event: response.created\ndata: {json.dumps(begun)}\n\n".encode())
                try:
                    for _ in range(100):  # Until the interrupt drops the connection.
                        self.wfile.write(b": wait\n\n")
                        self.wfile.flush()
                        time.sleep(0.2)
                except OSError:
                    dropped.set()
                return None
            self.rfile = BytesIO(raw)
            return super().do_POST()
    program, root, servers = codex.native_codex(), codex.make_root(ROOT / ".local-build"), []
    busy, late, dropped = Event(), Event(), Event()
    try:
        url = serve(servers, Upstream)
        env = codex.environment(root, url)
        for folder in (*homes, "u", "t", "work"):
            (root / folder).mkdir()
        for home in homes:
            base = url + "/empty" if home != homes[-1] else url
            (root / home / "config.toml").write_text(config % (codex.MODEL, base), encoding="utf-8")
        yield SimpleNamespace(root=root, busy=busy, late=late, dropped=dropped, profile={
            "engine": "codex", "executable": str(program), "cwd": str(root / "work"), "home": str(root / "u"),
            "model": codex.MODEL, "loopback_proxy": url, "env": {"CODEX_HOME": str(root / homes[0])}})
    finally:
        for server in servers:
            server.shutdown()
        codex.clean(root, program, env)


def recover():
    """The Hub dies while Codex works, and its daemon goes on. The next Hub asks the daemon what became of the
    turn, but only with the profile as its owner has it now."""
    with stage("recover") as hub, codex_homes("h") as codex:
        def use(**change):
            profile = {**codex.profile, **change}
            hub.profile.write_text(json.dumps({**hub.config, "profiles": {"codex": profile}}), encoding="utf-8")

        def cut(task):
            codex.busy.clear()
            codex.dropped.clear()
            with hub.running(code=1) as service:
                sent = hub.spawn(task, agent="codex", leaf_worker=True)
                assert codex.busy.wait(60)
                time.sleep(1)
                assert hub.wait(sent["wait_handle"], "waiting")["resumable"]
                service.kill()
                service.wait(timeout=10)
            return sent["wait_handle"]
        use()
        handle = cut("SAY late")
        codex.late.set()
        time.sleep(3)
        with hub.running():
            done = hub.wait(handle, "done", "failed")
            assert done["state"] == "done" and "late" in done["final_response"] and done["archived"], done
        # Nobody could answer it any more, so it is stopped and not left to run alone.
        handle = cut("SLOW")
        assert not codex.dropped.is_set()
        with hub.running():
            lost = hub.wait(handle, "done", "failed")
            assert (lost["state"], lost["error"]) == ("failed", "interrupted") and lost["resumable"], lost
            assert codex.dropped.wait(5), "the turn went on without a Hub"
        # A profile that was switched off opens no connection, not even to stop something.
        handle = cut("SLOW")
        use(enabled=False)
        with hub.running():
            lost = hub.wait(handle, "done", "failed")
            assert (lost["state"], lost["error"]) == ("failed", "interrupted"), lost
            assert not codex.dropped.wait(3), "a profile that is switched off was used"
    return "recover: Codex result read from its daemon, open turn stopped, nothing with a profile that is off"


def engines(*only):
    """Every other agent as this Hub starts it: approve, deny, interrupt and resume, by what happened to a file.
    The home of each is new, and its model is the stub from the tests of its adapter."""
    import rust_claude_test as claude
    import rust_records_test as records

    def run(hub, name, cwd):
        def act(action, sid=None, **more):
            nonlocal count
            count += 1
            return hub.act(action, sid, cid=f"{name}-{count}", **more)

        def command(file):
            if name == "codex":
                return f"echo HUB_OK > {file}"
            return f"Remove-Item -LiteralPath {file}" if name == "agy" else f"rm {file}"

        def script(file):
            if name == "claude":
                call = {"name": "Bash", "input": {"command": command(file), "description": "stub"}}
                return "CALLS " + json.dumps([call])
            return "RUN " + (file if name == "codex" else command(file))

        count, there = 0, name != "codex"  # Codex writes the file, the others remove it.
        assert cwd.resolve(strict=True) == cwd
        for file in ("yes", "no") if there else ():
            with (cwd / file).open("x") as marker:
                marker.write("x")
        first = act("spawn_subagent", agent_type=name, task=script("yes"), leaf_worker=True,
                    strict_mcp_config=name == "claude")
        sid, handle = first["session_id"], first["wait_handle"]
        for file, decision in (("yes", "approve"), ("no", "deny")):
            if file == "no":
                act("send_to_subagent", sid, text=script(file))
            ask = hub.wait(handle, "ask", "done", "failed")
            assert ask["state"] == "ask", (name, ask)
            request, = ask["requests"]
            assert request["session_id"] == sid and not request["incomplete_command"]
            assert request["command"] == command(file), (name, request["command"])
            target = cwd / file
            assert target.resolve() == target and target.exists() == there, (name, "acted before the answer")
            if there:
                assert target.is_file() and target.read_bytes() == b"x"
            hub.answer(ask, decision, cid=f"{name}-{decision}")
            done = hub.wait(handle, "done", "failed", "ask")
            assert done["state"] == "done" or decision == "deny" and done["state"] == "failed", (name, done)
            assert (cwd / file).exists() == (there if file == "no" else not there), (name, decision, done)
            assert hub.http(f"/api/commands/{name}-{decision}")["state"] == "confirmed", (name, decision)
        act("send_to_subagent", sid, text="SLOW 30")
        if codex and name == "codex":  # Its console may show something else, such as its question about the folder.
            assert codex.busy.wait(30)
        else:
            hub.screen(sid, "SLOW")
        time.sleep(1)
        act("interrupt_subagent", sid)
        stopped = hub.wait(handle, "done", "failed", seconds=20)
        assert (stopped["state"], stopped["error"]) == ("failed", "interrupted"), (name, stopped)
        act("collect_and_terminate", sid)
        again = act("resume_subagent", sid, text="SAY resumed")
        assert again["session_instance"] != first["session_instance"], (name, again)
        done = hub.wait(handle, "done", "failed")
        assert done["state"] == "done" and done["final_response"], (name, done)
        act("terminate_subagent", sid)
        return name

    names = only or ("claude", "codex", "kimi", "agy")
    with stage("engines") as hub, codex_homes("h") if "codex" in names else nullcontext() as codex:
        servers, profiles = [], {}
        try:
            for name in names:
                if name == "codex":
                    profiles[name] = codex.profile
                    continue
                if name == "claude":
                    servers.append(claude.serve(hub.root / "claude.jsonl"))
                    url = f"http://127.0.0.1:{servers[-1].server_port}"
                    base = hub.root / name
                    profiles[name] = claude.prepare(base, name, url, claude.native_claude())["profile"]
                    # Bound repository discovery and trust to this synthetic project.
                    (base / "work/.git").mkdir()
                    (base / "work/.git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
                    profiles[name]["env"].update(GIT_ALLOW_PROTOCOL="none", GIT_CONFIG_NOSYSTEM="1",
                                                 GIT_CEILING_DIRECTORIES=str(base))
                else:
                    url = serve(servers, records.Upstream)
                    program = records.installed(name)
                    profiles[name] = records.prepare(name, "hub", hub.root / name, url, program)["profile"]
            hub.profile.write_text(json.dumps({**hub.config, "profiles": profiles}), encoding="utf-8")
            with hub.running(), ThreadPoolExecutor(len(names)) as pool:
                done = [pool.submit(run, hub, name, Path(profiles[name]["cwd"])) for name in names]
                failed = [str(e)[:1500] for e in (job.exception() for job in done) if e]
                assert not failed, "\n".join(failed)
        finally:
            for server in servers:
                server.shutdown()
                server.server_close()
    return "engines through the Hub: " + ", ".join(names)


def choices():
    """Two Codex logins, two guides and the owner's switches, by what really started and what the callers see."""
    with codex_homes("h", "g") as codex:
        login = {name: {"engine": "codex", "name": name.title(), "home": str(codex.root / home)}
                 for name, home in (("empty", "h"), ("full", "g"))}
        guides = [{"id": n, "name": n.title(), "instructions": f"Use the {n} one."} for n in ("main", "spare")]
        settings = {
            "accounts": {"accounts": login, "pools": {"codex": ["empty", "full"]},
                         "policies": {"codex": {codex.profile["model"]: "round_robin"}}},
            "routing": {"revision": 1, "active": "main", "items": guides,
                        "policy": {"projects": {str(codex.root / "u"): "spare"}, "fallbacks": {"main": "spare"}}},
            "engines": {"codex": {"model_notes": {codex.profile["model"]: "for echoes"}}}}
        with stage("choices", concurrency={"default": 4}, **settings) as hub:
            hub.config["profiles"]["codex"] = {**codex.profile, "roots": [str(codex.root)], "models": ["off"],
                                               "when_to_use": "for tests"}
            hub.profile.write_text(json.dumps(hub.config), encoding="utf-8")

            def guide(cwd=None):
                seen = hub.tool("list_agent_profiles", **({"cwd": str(cwd)} if cwd else {}))["routing"]
                return seen["id"], seen["source"], seen["instructions"]

            def ended(started):
                return hub.wait(started["wait_handle"], "done", "failed", "ask")
            with hub.running():
                hello = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
                hello = hub.http("/mcp", hello)["result"]
                assert hello["protocolVersion"] == "2025-06-18" and "respond" in hello["instructions"]
                assert guide() == ("main", "global", "Use the main one.")
                assert guide(codex.root / "u") == ("spare", "project", "Use the spare one.")
                profile, = (p for p in hub.http("/api/profiles")["profiles"] if p["id"] == "codex")
                assert profile["when_to_use"] == "for tests" and list(profile["model_notes"].values()) == ["for echoes"]
                first = hub.spawn("SAY one", agent="codex", leaf_worker=True)
                assert first["route"] == {"id": "main", "name": "Main", "source": "global", "revision": 1}, first
                out = ended(first)
                assert out["state"] == "failed" and "usage" in out["error"].lower(), out
                # The provider refused the first login. The guide and the next start both move on.
                assert guide() == ("spare", "fallback", "Use the spare one.")
                second = hub.spawn("SAY two", agent="codex", leaf_worker=True)
                assert second["route"]["source"] == "fallback" and ended(second)["final_response"] == "ECHO SAY two"
                rows = {r["session_id"]: r["account"] for r in hub.http("/api/sessions", actor="desktop")["sessions"]}
                assert rows == {first["session_id"]: "empty", second["session_id"]: "full"}, rows
                change = {"accounts": {"accounts": {"full": {"enabled": False}}},
                          "engines": {"codex": {"disabled_models": ["off"]}}}
                hub.act("configure", expected=403, **change)
                hub.act("configure", actor="desktop", **change)
                hub.act("terminate_subagent", second["session_id"])
                refused = [({"model": "off"}, 409, "model_disabled"), ({"model": "unknown"}, 400, "model_not_allowed"),
                           ({"cwd": str(codex.root / "g")}, 400, "cwd_not_allowed"), ({"bad": 1}, 400, "invalid"),
                           ({"cwd": str(hub.root)}, 400, "cwd_not_allowed"), ({}, 503, "accounts_exhausted")]
                for more, status, code in refused:
                    more = {"task": "SAY x", "agent_type": "codex", "leaf_worker": True, **more}
                    assert hub.act("spawn_subagent", expected=status, **more)["code"] == code, more
                lost = hub.act("resume_subagent", second["session_id"], text="SAY x", expected=409)
                assert lost["code"] == "account_unavailable"
            # What the owner set and what the engine said are both still there after a restart.
            with hub.running():
                assert guide()[:2] == ("spare", "fallback")
                seen = hub.http("/api/settings", actor="desktop")
                hub.http("/api/settings", expected=403)
                accounts = seen["settings"]["accounts"]
                states = {k: v["state"] for k, v in accounts["accounts"].items()}
                assert states == {"empty": "ready", "full": "disabled"} and len(accounts["resting"]) == 1, accounts
                again = hub.spawn("x", agent="codex", leaf_worker=True, expected=503)
                assert again["code"] == "accounts_exhausted" and again["retryable"], again
                hub.act("configure", actor="desktop", accounts={"accounts": {"full": {"enabled": True}}},
                        routing={"revision": 1, "active": "spare"})
                assert guide() == ("spare", "global", "Use the spare one.")
                stale = hub.act("configure", actor="desktop", expected=409, routing={"revision": 1, "active": "main"})
                assert stale["code"] == "revision_conflict"
                again = hub.act("resume_subagent", second["session_id"], text="SAY three")
                assert ended(again)["final_response"] == "ECHO SAY three"
                told = json.dumps([seen, hub.http("/api/profiles", actor="desktop"), hub.http("/api/sessions")])
                private = [str(codex.root / "h"), str(codex.root / "g"), str(hub.data), *hub.tokens.values()]
                assert not any(json.dumps(s)[1:-1] in told for s in private)
    return "choices: exhausted login rests, spare guide, switches, private folders, restart"


CASES = {"engines": engines, "choices": choices, "turns": turns, "shell": shell, "queue": queue, "crash": crash,
         "recover": recover, "policy": policy, "load": load}

if __name__ == "__main__":
    if not __debug__ or not PWSH:
        raise SystemExit("Run without -O, with pwsh.exe on PATH")
    if sys.argv[1:2] == ["--hub"]:
        if len(sys.argv) < 3:
            raise SystemExit("--hub requires a path to hub.exe")
        HUB = Path(sys.argv[2]).resolve(strict=True)
        del sys.argv[1:3]
    names = sys.argv[1:] or [name for name in CASES if name != "load"]
    for name in names:
        name, *only = name.split(":")
        print("PASS", CASES[name](*only), flush=True)
