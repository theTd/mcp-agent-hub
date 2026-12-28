"""Drive a built hub.exe against simulated loopback endpoints. No Hub, engine or account.

python -I -B -X utf8 tools/rust_cli_smoke.py [--hub PATH] [case ...]
Cases are independent and run together. Files go to .local-build/rust-cli-smoke-<pid>,
or to CLI_SMOKE_WORK when that variable names a directory.
"""
import argparse
import csv
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.subprocess_no_window import hidden_window_kwargs  # noqa: E402

WORK = Path(os.environ.get("CLI_SMOKE_WORK") or ROOT / ".local-build" / f"rust-cli-smoke-{os.getpid()}")
HUB = ROOT / "terminal-core/target/debug/hub.exe"
PARENT, BRIDGE = "synthetic-parent-token", "synthetic-bridge-token"
CUT = object()


class Fake:
    """answer(method, path, body) returns (status, JSON), a raw string, or CUT."""

    def __init__(self, answer, token=PARENT, port=0):
        self.answer, self.token, self.seen, self.lock = answer, token, [], Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def handle_one(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size)) if size else None
                with fake.lock:
                    fake.seen.append((self.command, self.path, body))
                if self.headers.get_all("Authorization") != ["Bearer " + fake.token]:
                    reply = 401, {"code": "unauthorized", "message": "unauthorized"}
                else:
                    reply = fake.answer(self.command, self.path, body)
                if reply is CUT:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                status, data = (200, reply) if isinstance(reply, str) else (reply[0], json.dumps(reply[1]))
                self.send_response(status)
                self.send_header("Content-Length", str(len(data.encode())))
                self.end_headers()
                self.wfile.write(data.encode())

            do_GET = do_POST = handle_one

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *args: None  # the CLI drops polls it no longer needs
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()

    def count(self, method, prefix):
        with self.lock:
            return sum(m == method and p.startswith(prefix) for m, p, _ in self.seen)

    def url(self, handle):
        return f"{self.base}/api/wait/{handle}"

    def cli(self, *args, **kwargs):
        return cli(*args, env={"HUB_API_URL": self.base, "HUB_TOKEN": PARENT}, **kwargs)


def cli(*args, env, code=0, stdin=None, within=20):
    base = {k: v for k, v in os.environ.items() if not k.upper().startswith("HUB_")}
    start = time.monotonic()
    done = subprocess.run([HUB, *map(str, args)], env={**base, **env}, cwd=WORK, capture_output=True,
                          input=(stdin or "").encode(), timeout=40, **hidden_window_kwargs())
    spent = time.monotonic() - start
    out, err = done.stdout.decode("utf-8"), done.stderr.decode("utf-8")
    assert done.returncode == code, (args, done.returncode, out, err)
    assert spent < within, (args, spent)
    assert PARENT not in out + err and BRIDGE not in out + err
    assert out.count("\n") <= 1
    return json.loads(out) if out else json.loads(err)


def waiting(handle, **extra):
    return 200, {"v": 1, "state": "waiting", "status": "running", "session_id": "s-" + handle,
                 "session_instance": "i", "revision": 2, "wait_handle": handle, **extra}


def held(answer):
    """The server's long poll, shortened."""
    time.sleep(0.2)
    return answer


def many_handles():
    def answer(method, path, body):
        if "/wh_a" in path:
            return held(waiting("wh_a"))
        return 200, {"state": "ask", "requests": [{"request_id": "R"}], "wait_handle": "wh_b"}
    with Fake(answer) as hub:
        body = hub.cli("wait", "wh_a", hub.url("wh_b"), "wh_a")
        assert body["state"] == "ask" and body["other_wait_urls"] == [hub.url("wh_a")]
        assert "other_wait_urls" not in hub.cli("wait", "wh_b")
        cli("wait", "http://127.0.0.1:1/api/wait/wh_b", env={"HUB_API_URL": hub.base, "HUB_TOKEN": PARENT}, code=3)


def recovery():
    script = [CUT, (503, {"code": "unavailable"}), "not json", (200, {"state": "superseded"}),
              waiting("wh_a"), (200, {"state": "failed", "outcome": "error"})]
    with Fake(lambda *_: script.pop(0)) as hub:
        # Stall sampling is a second reader of the wait endpoint.
        assert hub.cli("wait", "wh_a", "--stall-seconds", 0)["state"] == "failed" and not script
    with Fake(lambda *_: (404, {"code": "unknown"})) as hub:
        assert hub.cli("wait", "wh_a", "--stall-seconds", 0, code=3)["code"] == "unknown" and hub.count("GET", "/") == 1
    with Fake(lambda *_: (503, {"code": "unavailable"})) as hub:
        assert hub.cli("wait", "wh_a", "--retry-seconds", 1, "--stall-seconds", 0, code=3)["http_status"] == 503
        assert hub.count("GET", "/") > 1


def replies():
    refused = {"code": "principle_required"}
    wait = 200, {"state": "done", "final_response": "ok"}

    def answer(method, path, body):
        if method == "GET":
            return wait
        cid = body["command_id"]
        member = {"state": "confirmed", "delivery": "confirmed", "wait_handle": "wh_a"}
        if body["action"] == "respond_to_subagent":
            return (403, refused) if cid == "bad" else (200, {**member, "command_id": cid})
        good = [{**member, "command_id": f"{cid}.0"}, {**member, "command_id": f"{cid}.1", "wait_handle": "wh_b"}]
        return 200, {"command_id": cid, "state": "accepted", "results": [good[0], refused] if cid == "part" else good}
    single = ["wait", "--respond-session", "s", "--request-id", "r", "--decision", "approve", "--command-id"]
    with Fake(answer) as hub:
        assert hub.cli(*single, "C2")["state"] == "done"
        assert hub.seen[0][2] == {"v": 1, "command_id": "C2", "action": "respond_to_subagent",
                                  "target": {"session_id": "s", "request_id": "r"}, "payload": {"decision": "approve"}}
        assert hub.count("POST", "/") == 1
        polls = hub.count("GET", "/")
        assert hub.cli(*single, "bad", code=3)["code"] == "principle_required"
        answers = [{"session_id": "s", "request_id": "r", "decision": "deny", "deny_reason": "范围过大"},
                   {"session_id": "t", "request_id": "q", "option_index": 2}]
        batch = ["wait", "--respond-file", "-", "--command-id"]
        body = hub.cli(*batch, "part", code=3, stdin=json.dumps(answers))
        assert body["state"] == "respond_error" and body["receipt"]["results"][1] == refused
        assert hub.count("GET", "/") == polls, "a failed reply must not start a wait"
        body = hub.cli(*batch, "all", stdin="\ufeff" + json.dumps({"responses": answers}))
        assert body["state"] == "done" and len(body["other_wait_urls"]) == 1
        assert hub.seen[-1][0] == "GET" and hub.count("POST", "/") == 4
        assert [b for *_, b in hub.seen if b][-1]["payload"] == {"answers": answers}

    # The server alone knows whether a request offers it. A refusal ends there.
    session = [*single[:-2], "approve_session", "--command-id"]
    codes = {"none": (400, "invalid"), "old": (409, "stale"), "done": (409, "already_resolved")}
    taken = {"state": "confirmed", "delivery": "confirmed", "wait_handle": "wh_a"}

    def offers(method, path, body):
        if method == "GET":
            return wait if "/wait/" in path else (200, {"command_id": "cut", "state": "unconfirmed"})
        cid, answers = body["command_id"], body["payload"].get("answers")
        if cid == "cut":
            return CUT
        if answers:
            assert [a["decision"] for a in answers] == ["approve_session", "approve"]
            return 200, {"command_id": cid, "state": "accepted",
                         "results": [{"code": "invalid"}, {**taken, "command_id": cid + ".1"}]}
        assert body["payload"] == {"decision": "approve_session"}
        status, code = codes.get(cid, (200, ""))
        return status, {"code": code, "message": code} if code else {**taken, "command_id": cid}
    with Fake(offers) as hub:
        assert hub.cli(*session, "yes")["state"] == "done"
        polls = hub.count("GET", "/")
        for cid, (_, code) in codes.items():
            body = hub.cli(*session, cid, code=3)
            assert body["code"] == code and body["message"].startswith("nothing was "), body
        both = json.dumps([{"session_id": "s", "request_id": r, "decision": d}
                           for r, d in (("r", "approve_session"), ("q", "approve"))])
        failed = hub.cli("wait", "--command-id", "B", "--respond-json", both, code=3)["receipt"]["results"]
        assert "does not offer approve_session" in failed[0]["message"] and failed[1]["state"] == "confirmed"
        assert hub.count("GET", "/") == polls
        assert hub.cli(*session, "cut", code=3)["receipt"]["state"] == "unconfirmed"
        assert hub.count("POST", "/") == 6, "no answer is sent twice or replaced"


def refusals():
    """A refusal reason alone means deny; free text beside it must agree."""
    wait = 200, {"state": "done", "final_response": "ok"}

    def answer(method, path, body):
        if method == "GET":
            return wait
        member = {"state": "confirmed", "delivery": "confirmed", "command_id": body["command_id"]}
        if body["action"] == "respond_to_subagents":
            results = [{**member, "command_id": f"{body['command_id']}.0", "wait_handle": "wh_a"},
                       {**member, "command_id": f"{body['command_id']}.1", "wait_handle": "wh_b"}]
            return 200, {"command_id": body["command_id"], "state": "accepted", "results": results}
        return 200, {**member, "wait_handle": "wh_a"}

    line = ["wait", "--respond-session", "s", "--request-id", "r", "--command-id"]
    with Fake(answer) as hub:
        assert hub.cli(*line, "D1", "--deny-reason", "范围过大")["state"] == "done"
        assert hub.cli(*line, "D2", "--decision", "deny", "--deny-reason", "范围过大",
                       "--custom-input", "范围过大")["state"] == "done"
        assert hub.cli(*line, "D3", "--deny-reason", "范围过大",
                       "--custom-input", "范围过大")["state"] == "done"
        # An index may name the deny option; whether it does is the server's call.
        assert hub.cli(*line, "D4", "--option-index", "2", "--custom-input", "范围过大")["state"] == "done"
        posted = {b["command_id"]: b["payload"] for *_, b in hub.seen if b and "action" in b}
        assert posted == {
            "D1": {"deny_reason": "范围过大"},
            "D2": {"decision": "deny", "deny_reason": "范围过大", "custom_input": "范围过大"},
            "D3": {"deny_reason": "范围过大", "custom_input": "范围过大"},
            "D4": {"option_index": 2, "custom_input": "范围过大"},
        }, posted
        before = len(hub.seen)
        for cid, rest in (("D5", ["--deny-reason", "范围过大", "--custom-input", "别的理由"]),
                          ("D6", ["--decision", "approve", "--deny-reason", "范围过大"]),
                          ("D7", ["--decision", "approve", "--custom-input", "范围过大"])):
            hub.cli(*line, cid, *rest, code=3)
        assert len(hub.seen) == before, "a conflicting refusal must not be sent"
        answers = [{"session_id": "s", "request_id": "r", "deny_reason": "only a reason"},
                   {"session_id": "s", "request_id": "q", "decision": "deny",
                    "deny_reason": "no need", "custom_input": "no need"}]
        body = hub.cli("wait", "--respond-json", json.dumps(answers), "--command-id", "D8")
        assert body["state"] == "done"
        assert [b for *_, b in hub.seen if b][-1]["payload"] == {"answers": answers}


def limits():
    revs = iter(range(10**6))

    def answer(method, path, body):
        if "/screen" in path:
            return 200, {"screen_rev": next(revs) if "busy" in path else 7}
        handle = path.split("/")[3].split("?")[0]
        reply = waiting(handle, status="queued" if handle == "wh_queue" else "running")
        if handle == "wg_quiet":
            reply = 200, {"state": "waiting", "members": [reply[1]]}
        return reply if "timeout=0" in path else held(reply)
    with Fake(answer) as hub, ThreadPoolExecutor() as pool:
        def run(handle, code, *args):
            return pool.submit(hub.cli, "wait", handle, *args, code=code)
        window = run("wh_quiet", 2, "--max-seconds", 1)
        cap = run("wh_quiet", 5, "--hard-cap-seconds", 1)
        stall = [run(h, 4, "--stall-seconds", 1) for h in ("wh_quiet", "wg_quiet")]
        alive = [run(h, 2, "--stall-seconds", 0.5, "--max-seconds", 3) for h in ("wh_busy", "wh_queue")]
        assert window.result()["wait_urls"] == [hub.url("wh_quiet")]
        assert cap.result()["state"] == "hard_cap_reached"
        assert all(s.result()["state"] == "stall_detected" for s in stall)
        assert all(a.result()["state"] == "waiting" for a in alive)


def blockers():
    lock, flag, child = WORK / "占用.lock", WORK / "flag", WORK / "child.pid"
    lock.write_text("x")
    fast = ["--watch-poll-seconds", 0.1]
    with ThreadPoolExecutor() as pool:
        gone = pool.submit(cli, "wait", "--watch-absent", lock, *fast, env={})
        there = pool.submit(cli, "wait", "--watch-exists", flag, *fast, env={})
        time.sleep(0.5)
        assert not gone.done() and not there.done()
        lock.unlink()
        flag.touch()
        assert gone.result()["kind"] == "path_absent" and gone.result()["path"] == str(lock)
        assert there.result()["kind"] == "path_exists"
    body = cli("wait", "--watch-cmd", 'echo "a b" [%HUB_TOKEN%]', env={"HUB_TOKEN": PARENT})
    assert body["kind"] == "cmd_zero" and body["stdout"] == '"a b" [%HUB_TOKEN%]', body
    cli("wait", "--watch-cmd", "exit 1", "--max-seconds", 1, *fast, env={}, code=2)
    # A settled wait must not leave the probe's process tree behind.
    script = WORK / "child.py"
    script.write_text("import os,sys,time;open(sys.argv[1],'w').write(str(os.getpid()));time.sleep(60)")

    def answer(*_):
        return (200, {"state": "done"}) if child.exists() and child.read_text() else held(waiting("wh_a"))
    with Fake(answer) as hub:
        probe = f'"{sys.executable}" -I -B "{script}" "{child}"'
        body = hub.cli("wait", "wh_a", "--watch-cmd", probe)
        assert body["state"] == "done"
    pid = child.read_text()
    listed = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True,
                            **hidden_window_kwargs()).stdout
    assert f'"{pid}"'.encode() not in listed, "probe child survived"


def restart():
    state = {"now": "restarting"}

    def answer(method, path, body):
        if path == "/health":
            return 200, {"ok": True, "v": 1}
        if body and body["command_id"] == "busy":
            return 409, {"code": "busy"}
        assert body is None or (body["action"], body["payload"]) == ("restart", {})
        return 200, {"command_id": "R", "state": state["now"]}
    with Fake(answer) as old:
        assert old.cli("restart", "--command-id", "busy", code=3)["code"] == "busy"
        assert old.cli("restart", "--command-id", "R", "--no-wait")["state"] == "restarting"
        late = old.cli("restart", "--command-id", "R", "--timeout-seconds", 1, code=2)
        assert late["state"] == "restart_unverified"
        pool = ThreadPoolExecutor(1)
        run = pool.submit(old.cli, "restart", "--command-id", "R")
        time.sleep(1)
        assert not run.done()
    time.sleep(0.5)  # nothing listens
    state["now"] = "restarted"
    with Fake(answer, port=old.port) as new:
        assert run.result()["state"] == "restarted" and new.count("POST", "/") == 0
    pool.shutdown()


class Desktop:
    """The receipts of a Hub that a desktop runs. Each lookup is one step on."""

    def __init__(self, *steps, first="accepted", lose=False):
        self.steps, self.first, self.lose = list(steps), first, lose

    def __call__(self, method, path, body):
        if path == "/health":
            return 200, {"ok": True, "v": 1, "desktop": True}
        if method == "POST":
            self.command = body
            return CUT if self.lose else (200, self.receipt({"state": self.first}))
        assert path == "/api/commands/" + self.command["command_id"]
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        return self.receipt(step) if step is CUT else step if isinstance(step, tuple) else (200, self.receipt(step))

    def receipt(self, step):
        return step if step is CUT else {"v": 1, "command_id": self.command["command_id"],
                                         "op": self.command["payload"]["op"], **step}


def desktop():
    exe = WORK / "新 版.exe"
    exe.write_bytes(b"synthetic")
    digest = hashlib.sha256(b"synthetic").hexdigest()
    done = {"state": "replaced", "result": {"attempt_id": "a" * 32, "sessions": {"kept": 2, "lost": []}}}

    def run(script, *args, code=0):
        with Fake(script) as hub:
            body = hub.cli("restart", "--command-id", "R", *args, code=code)
            assert hub.count("POST", "/") == 1, "a restart is sent once"
            return body, script.command

    # A replacement cuts the connection, and the new Hub first knows no outcome.
    steps = {"state": "confirming"}, {"state": "working"}, CUT, (503, {}), {"state": "unconfirmed"}, done
    body, sent = run(Desktop(*steps), "--replace", exe, "--sha256", digest.upper())
    assert body["result"]["attempt_id"] == "a" * 32
    assert sent == {"v": 1, "command_id": "R", "action": "desktop",
                    "payload": {"op": "replace", "exe": str(exe), "sha256": digest}}
    assert run(Desktop(done, lose=True), "--staged")[1]["payload"] == {"op": "replace", "staged": True}
    assert run(Desktop(done))[1]["payload"] == {"op": "restart"}
    body, sent = run(Desktop({"state": "previewed", "result": {"would": "replace"}}), "--dry-run", "--replace", exe)
    assert sent["payload"] == {"op": "preview", "exe": str(exe)} and exe.read_bytes() == b"synthetic"
    body, sent = run(Desktop({"state": "restarted"}), "--no-auto-upgrade")
    assert sent["payload"] == {"op": "restart", "auto_upgrade": False}
    assert run(Desktop(done), "--no-auto-upgrade", code=3)[0]["code"] == "unexpected_result"
    lost = {**done, "result": {"sessions": {"kept": 1, "lost": ["s9"]}}}
    assert run(Desktop(lost), code=3)[0]["lost"] == ["s9"]
    for state in ("cancelled", "rolled_back", "failed"):
        assert run(Desktop({"state": state}), "--staged", code=3)[0]["code"] == state
    body, _ = run(Desktop({}, first="refused"), "--staged", code=3)
    assert body["receipt"]["state"] == "refused"
    assert run(Desktop({"state": "working"}), "--staged", "--no-wait")[0]["state"] == "accepted"
    assert run(Desktop({"state": "working"}), "--timeout-seconds", 1, code=2)[0]["receipt"]["state"] == "working"
    for unknown in ({"state": "unconfirmed"}, (404, {"code": "unknown"})):
        flags = ["--timeout-seconds", 1] if isinstance(unknown, dict) else []
        body, _ = run(Desktop(unknown), *flags, code=2 if flags else 3)
        assert body["state"] == ("restart_unverified" if flags else "unconfirmed")

    # Failures stay on record, and nothing falls back to a plain restart.
    script = Desktop(lost)
    script.command = {"command_id": "R", "payload": {"op": "replace"}}
    with Fake(script) as hub:
        assert hub.cli("receipt", "R", code=3)["state"] == "replaced"
    for status, code in ((409, "desktop_unavailable"), (403, "owner_only")):
        with Fake(lambda *_: (status, {"code": code})) as hub:
            assert hub.cli("restart", "--command-id", "R", "--staged", code=3)["code"] == code
            assert [(m, p) for m, p, _ in hub.seen] == [("POST", "/api/commands")]


def session_mcp():
    jobs = iter(["running", "done"])

    def answer(method, path, body):
        assert (method, path) == ("POST", "/api/bridge") and body["v"] == 1
        if body["action"] == "job":
            return 200, {"ok": True, "status": next(jobs), "job": body["job"]}
        if body["action"] == "call" and body["tool"] == "slow":
            return 200, {"ok": True, "status": "running", "job": "j1"}
        if body["action"] == "ping":
            return 200, {"ok": False, "error": {"kind": "server_down", "message": "down"}}
        return 200, {"ok": True, "status": "done", "isError": body["action"] == "call", "echo": body}
    with Fake(answer, token=BRIDGE) as hub:
        # The parent's credentials are present and must lose to the session's.
        env = {"HUB_BRIDGE_URL": hub.base, "HUB_BRIDGE_TOKEN": BRIDGE,
               "HUB_API_URL": "http://127.0.0.1:1", "HUB_TOKEN": PARENT}
        assert cli("mcp", "list", env=env)["ok"]
        body = cli("mcp", "call", "fs", "read", "--file", "-", "--arg", "id=00123", "--arg-json", "n=[1]",
                   env=env, stdin='{"id":1,"文":"件"}')
        assert body["isError"] and body["echo"]["arguments"] == {"id": "00123", "文": "件", "n": [1]}
        assert cli("mcp", "call", "fs", "slow", env=env, code=2)["job"] == "j1"
        assert cli("mcp", "job", "j1", "--wait", 5, env=env)["status"] == "done"
        assert cli("mcp", "job", "j1", "--cancel", env=env)["echo"] == {"v": 1, "action": "cancel", "job": "j1"}
        assert cli("mcp", "ping", "fs", env=env, code=1)["error"]["kind"] == "server_down"
        (WORK / "calls.json").write_text('[{"server":"fs","tool":"a"},{"server":"fs","tool":"b","timeoutMs":5}]')
        body = cli("mcp", "batch", "--file", "calls.json", "--timeout-ms", 9, "--out", "out.json", env=env)
        saved = (WORK / "out.json").read_bytes()
        assert body["bytes"] == len(saved)
        assert [c["timeoutMs"] for c in json.loads(saved)["echo"]["calls"]] == [9, 5]
        (WORK / "bridge.json").write_text(json.dumps({"hub_url": hub.base + "/api/bridge", "token": BRIDGE}))
        assert cli("mcp", "list", "--bridge", "bridge.json", env={})["ok"]
        wrong = cli("mcp", "list", env={**env, "HUB_BRIDGE_TOKEN": "wrong"}, code=1)
        assert wrong["error"]["http_status"] == 401
        before = len(hub.seen)
        for name in ("HUB_BRIDGE_URL", "HUB_BRIDGE_TOKEN"):
            partial = {k: v for k, v in env.items() if k != name}
            assert not cli("mcp", "list", env={**partial, "HUB_API_URL": hub.base}, code=2)["ok"]
        cli("mcp", "list", env={**env, "HUB_BRIDGE_URL": "http://localhost:1"}, code=2)
        assert len(hub.seen) == before, "a partial bridge must not send anything"


def parent_mcp():
    def answer(method, path, body):
        assert path == "/mcp" and body["jsonrpc"] == "2.0"
        result = {"initialize": {"serverInfo": {"name": "agent-hub"}}, "tools/list": {"tools": [{"name": "t"}]},
                  "tools/call": {"isError": False, "structuredContent": body["params"]}}
        if body["method"] not in result:
            return 200, {"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32601, "message": "Method not found"}}
        return 200, {"jsonrpc": "2.0", "id": body["id"], "result": result[body["method"]]}
    with Fake(answer) as hub:
        assert hub.cli("mcp", "list")["servers"][0]["info"]["name"] == "agent-hub"
        assert hub.cli("mcp", "tools", "agent-hub")["tools"] == [{"name": "t"}]
        body = hub.cli("mcp", "call", "agent-hub", "t", "--arg", "a=1")
        assert body["structuredContent"] == {"name": "t", "arguments": {"a": "1"}}
        assert hub.cli("mcp", "ping", "agent-hub", code=1)["error"]["kind"] == "mcp_error"
        assert not hub.cli("mcp", "tools", "other", code=1)["ok"]


def parent_mcp_hub_flag():
    def answer(method, path, body):
        assert path == "/mcp" and body["jsonrpc"] == "2.0" and body["method"] == "tools/list"
        return 200, {"jsonrpc": "2.0", "id": body["id"],
                     "result": {"tools": [{"name": "list_subagents"}]}}
    with Fake(answer) as hub:
        parent = {"HUB_TOKEN": PARENT}
        body = cli("mcp", "--hub", hub.base, "tools", "agent-hub", env=parent)
        assert body["tools"] == [{"name": "list_subagents"}] and hub.seen[-1][1] == "/mcp"
        assert cli("mcp", "--hub", hub.base, "tools", "agent-hub",
                   env={**parent, "HUB_API_URL": hub.base})["tools"]
        before = len(hub.seen)
        cli("mcp", "--hub", "http://127.0.0.1:1", "tools", "agent-hub",
            env={**parent, "HUB_API_URL": hub.base}, code=2)
        for bad in ("http://localhost:1", hub.base + "/api",
                    "https://" + hub.base.split("//", 1)[1]):
            cli("mcp", "--hub", bad, "tools", "agent-hub", env=parent, code=2)
        # A parent --hub beside bridge credentials is refused, never combined.
        cli("mcp", "--hub", hub.base, "tools", "agent-hub",
            env={**parent, "HUB_BRIDGE_URL": hub.base, "HUB_BRIDGE_TOKEN": BRIDGE}, code=2)
        assert len(hub.seen) == before, "refused origins or mixed credentials must not send"

    def bridge(method, path, body):
        assert (method, path) == ("POST", "/api/bridge")
        return 200, {"ok": True, "status": "done", "isError": False, "echo": body}
    with Fake(bridge, token=BRIDGE) as hub:
        # Complete bridge credentials win, and an unusable parent URL is not read.
        env = {"HUB_TOKEN": PARENT, "HUB_API_URL": "http://localhost:not-a-hub",
               "HUB_BRIDGE_URL": hub.base, "HUB_BRIDGE_TOKEN": BRIDGE}
        assert cli("mcp", "list", env=env)["ok"] and hub.seen[-1][1] == "/api/bridge"


def audit():
    def event(kind, at, **payload):
        return {"kind": kind, "at_ms": at, "payload": payload, "binding": {"task_id": "T", "turn_id": "U"}}

    def answer(method, path, body):
        assert method == "GET", "the audit is read-only"
        if path.startswith("/api/sessions"):
            size = 200 if "offset=0" in path else 1
            return 200, {"sessions": [{"session_id": f"live{i}"} for i in range(size - 1)]
                         + [{"session_id": f"old{size}", "archived": True}]}
        if path.endswith("gone"):
            return 404, {"code": "unknown"}
        sid = path.rsplit("/", 1)[1]
        if sid == "handoff":
            return 200, {"session_id": sid, "agent_type": "omp", "events": [
                event("approval_requested", 1, request_id="A", tool="bash", command="echo closed"),
                event("approval_resolved", 2, request_id="A", approved=True, input_count=1),
                event("approval_requested", 3, request_id="OLD", tool="bash", command="echo open"),
                event("approval_published", 3, request_id="OLD", advice={"action": "ask", "reason": "high_risk"}),
                event("answer_claimed", 3, request_id="OLD",
                      claim={"command_id": "refused", "decision": "deny", "actor": "a", "deny_reason": "too small"}),
                event("input_refused", 4, request_id="OLD", reason="helper_hidden"),
                event("handoff", 4, request_id="NEW", previous_request_id="OLD", owner="other",
                      request={"request_id": "NEW", "tool": "bash", "command": "echo open", "at_ms": 3,
                               "claim": None, "advice": None}),
                event("handoff", 5, request_id="NEW2", previous_request_id="OLD", owner="other"),
                event("answer_claimed", 6, request_id="NEW",
                      claim={"command_id": "C", "decision": "approve", "actor": "b", "approval_principle": "只读操作"}),
                event("approval_resolved", 7, request_id="NEW", approved=True, input_count=1),
                event("handoff", 8, request_id="A2", previous_request_id="A", owner="other")]}
        return 200, {"session_id": sid, "agent_type": "omp", "events": [
            event("approval_requested", 1, request_id="R", tool="bash", command='echo "一",\n2'),
            event("approval_published", 1, request_id="R", advice={"action": "ask", "reason": "high_risk"}),
            event("answer_claimed", 2, request_id="R", claim={"command_id": "C", "decision": "approve", "actor": "a"}),
            event("approval_resolved", 3, request_id="R", approved=True, input_count=1)]}
    with Fake(answer) as hub:
        body = hub.cli("audit")
        assert [r["session_id"] for r in body["records"]] == ["old200", "old1"] and body["outcomes"] == {"approved": 2}
        body = hub.cli("audit", "one", "gone", "--csv", "audit.csv")
        assert body["skipped"][0]["session_id"] == "gone" and body["approvals"] == 1
        with open(WORK / "audit.csv", encoding="utf-8", newline="") as f:
            row, = csv.DictReader(f)
        assert row["command"] == 'echo "一",\n2' and row["outcome"] == "approved" and row["missing"] == ""
        assert (row["actor"], row["policy_reason"], row["replay_lane"]) == ("a", "high_risk", "")
        assert hub.cli("audit", "one", "--csv", "audit.csv", code=3)["code"] == "output_error"
        # A handoff carries only its own open card to the new request_id.
        body = hub.cli("audit", "handoff", "--csv", "handoff.csv")
        assert body["approvals"] == 2 and body["outcomes"] == {"approved": 2}, body
        with open(WORK / "handoff.csv", encoding="utf-8", newline="") as f:
            moved = list(csv.DictReader(f))
        assert [r["request_id"] for r in moved] == ["A", "NEW"], moved
        assert moved[1]["command_id"] == "C" and not moved[1]["deny_reason"]
        assert (moved[1]["requested_at_ms"], moved[1]["tool"], moved[1]["command"], moved[1]["actor"],
                moved[1]["outcome"], moved[1]["missing"]) == ("3", "bash", "echo open", "b", "approved", ""), moved[1]


CASES = [many_handles, recovery, replies, refusals, limits, blockers, restart, desktop, session_mcp,
         parent_mcp, parent_mcp_hub_flag, audit]


def main():
    global HUB
    parser = argparse.ArgumentParser()
    parser.add_argument("--hub", type=Path, default=HUB)
    parser.add_argument("cases", nargs="*", choices=[[], *(c.__name__ for c in CASES)])
    args = parser.parse_args()
    HUB = args.hub.resolve(strict=True)
    WORK.mkdir(parents=True)
    failed = 0
    try:
        with ThreadPoolExecutor(4) as pool:
            chosen = [c for c in CASES if not args.cases or c.__name__ in args.cases]
            runs = [(case.__name__, pool.submit(case)) for case in chosen]
            for name, run in runs:
                error = run.exception()
                failed += error is not None
                print("FAIL" if error else "PASS", name, repr(error) if error else "", flush=True)
    finally:
        shutil.rmtree(WORK)
    return bool(failed)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O")
    sys.exit(main())
