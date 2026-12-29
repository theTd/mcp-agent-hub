"""Isolated Windows integration. Requires built hub.exe, omp.exe and no account.

python -I -B -X utf8 tools/runtime_e2e.py [--hub path/to/hub.exe]
Optionally use a matching Python interpreter and --sdk [trusted-site-packages].
"""
import asyncio
import ctypes
import json
import os
import secrets
import select
import sqlite3
import time
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from queue import Queue
from threading import Barrier, Thread, current_thread
from urllib.parse import urlsplit

sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[:2]]
from omp_fixture import COMMAND, FEEDBACK, MODEL, ROOT, TASK, omp_fixture
from tools.subprocess_no_window import hidden_window_kwargs

HUB = ROOT / "terminal-core/target/debug/hub.exe"
PROTOCOL = "2025-06-18"


async def sdk_spawn():
    """Run only in a fresh process with the fixture's allowlisted environment."""
    if len(sys.argv) == 3:
        # Load the selected SDK without processing site-packages startup hooks.
        packages = Path(sys.argv[2]).resolve(strict=True)
        sys.path.append(str(packages))
        if sys.platform == "win32":
            sys.path.extend(str(packages / p) for p in ("win32", "win32/lib"))
    from httpx2 import AsyncClient
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    request = json.load(sys.stdin)
    endpoint = request["base"]
    assert endpoint == f"http://127.0.0.1:{urlsplit(endpoint).port}"
    headers = {"Authorization": "Bearer " + request["token"]}
    async with AsyncClient(headers=headers, trust_env=False, follow_redirects=False) as http:
        async with streamable_http_client(endpoint + "/mcp", http_client=http) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                assert "spawn_subagent" in {tool.name for tool in (await client.list_tools()).tools}
                reply = await client.call_tool("spawn_subagent", request["args"])
                assert not reply.is_error and reply.structured_content
                print(json.dumps(reply.structured_content))


class Service:
    owner = None  # The cutover client supplies only its default desktop token.

    def __init__(self, fx, *, as_agent=False):
        self.fx = fx
        parent = fx.cwd.parent
        self.data = parent / "runtime"
        self.profile = parent / "profile.json"
        self.owner, agent, self.other = (secrets.token_hex(24) for _ in range(3))
        self.token = agent if as_agent else self.owner
        self.env = {**fx.env, "ProgramFiles": os.environ["ProgramFiles"]}
        config = {"v": 1, "actor": "desktop", "token": self.owner,
                  "clients": [{"actor": "parent", "token": agent}, {"actor": "other", "token": self.other}],
                  "limits": {"waiters": 64},
                  "omp": {"executable": fx.base_argv[0], "cwd": str(fx.cwd), "home": fx.env["HOME"],
                          "model": "fixture/" + MODEL, "loopback_proxy": fx.env["HTTP_PROXY"]}}
        self.profile.write_text(json.dumps(config), encoding="utf-8")
        assert json.loads(self.profile.read_text(encoding="utf-8")) == config
        assert self.env["HOME"] == str(parent / "home") and self.env["TMP"] == str(parent / "tmp")
        assert all(self.env[name] == fx.env["HTTP_PROXY"] for name in ("HTTPS_PROXY", "ALL_PROXY", "PI_PROXY"))
        assert urlsplit(fx.env["HTTP_PROXY"]).hostname == "127.0.0.1"
        self.serial = 0

    @contextmanager
    def running(self):
        command = [HUB, "serve", "--listen", "127.0.0.1:0", "--profile", self.profile, "--data-dir", self.data]
        command.append("--shutdown-on-stdin-close")
        with subprocess.Popen(command, env=self.env, cwd=self.fx.cwd, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, **hidden_window_kwargs()) as proc:
            try:
                ready = Queue()
                Thread(target=lambda: ready.put(proc.stdout.readline()), daemon=True).start()
                status = json.loads(ready.get(timeout=15))
                self.base = status["base_url"]
                self.port = urlsplit(self.base).port
                assert self.port and self.base == f"http://127.0.0.1:{self.port}" and status["v"] == 1
                self.thread = current_thread()
                self.conn = HTTPConnection("127.0.0.1", self.port, timeout=15)
                try:
                    health = self.http("/health", actor=self.owner)
                    assert health == {"ok": True, "v": 1, "socket_dropped_bytes": 0}, health
                    yield proc
                finally:
                    self.conn.close()
            finally:
                proc.stdin.close()
                try:
                    assert proc.wait(timeout=10) == 0
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    proc.wait(timeout=5)
                    raise

    def http(self, path, body=None, *, actor=None, expected=200, extra=None):
        headers = {"Authorization": "Bearer " + (actor or self.token), "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": PROTOCOL}
        headers.update(extra or {})
        # Concurrent contenders and malformed body probes need independent sockets.
        reuse = current_thread() is self.thread and not isinstance(body, bytes)
        conn = self.conn if reuse else HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            if body is None:
                conn.request("GET", path, headers=headers)
            else:
                conn.request("POST", path, body if isinstance(body, bytes) else json.dumps(body), headers)
            response = conn.getresponse()
            data = response.read()
            if isinstance(expected, int):
                expected = (expected,)
            assert response.status in expected, (path, response.status, expected)
            return json.loads(data) if data else None
        finally:
            if not reuse:
                conn.close()

    def rpc(self, method, params):
        self.serial += 1
        packet = {"jsonrpc": "2.0", "method": method, "params": params}
        if method.startswith("notifications/"):
            return self.http("/mcp", packet, expected=202)
        packet["id"] = self.serial
        data = self.http("/mcp", packet)
        assert data["id"] == self.serial and data["jsonrpc"] == "2.0"
        return data["result"]

    def tool(self, name, **kwargs):
        reply = self.rpc("tools/call", {"name": name, "arguments": kwargs})
        body = reply["structuredContent"]
        assert not reply["isError"] and json.loads(reply["content"][0]["text"]) == body, body
        return body

    def dispatch(self, **args):
        if "--sdk" not in sys.argv:
            return self.tool("spawn_subagent", **args)
        body = json.dumps({"base": self.base, "token": self.token, "args": args}).encode()
        res = subprocess.run([sys.executable, "-I", "-B", *(["-S"] if sys.argv[2:] else []), "-X", "utf8",
                              Path(__file__).resolve(), "--client", *sys.argv[2:]],
                             cwd=self.fx.cwd, env=self.env, timeout=20, input=body, stdout=subprocess.PIPE,
                             check=True, **hidden_window_kwargs())
        return json.loads(res.stdout)

    def cli(self, *args, stdin=None, actor=None):
        token = actor or self.token
        env = {**self.env, "HUB_TOKEN": token, "HUB_API_URL": self.base}
        assert env["HUB_API_URL"] == self.base and env["HUB_TOKEN"] == token
        res = subprocess.run([HUB, *args], cwd=self.fx.cwd, env=env, timeout=25, capture_output=True,
                             input=json.dumps(stdin).encode(), **hidden_window_kwargs())
        if res.returncode:
            raise RuntimeError(res.stderr.decode("utf-8").replace(token, "<redacted>"))
        return json.loads(res.stdout)


def parent_pid(pid):
    # Query only the process in the fixture's own native record, while it
    # is stopped on its approval prompt. PROCESS_BASIC_INFORMATION ends
    # with the process ID and its creating process ID on Windows.
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel.OpenProcess(0x1000, False, pid))
    assert handle
    try:
        info = (ctypes.c_size_t * 6)()
        query = ctypes.WinDLL("ntdll").NtQueryInformationProcess
        assert query(handle, 0, ctypes.byref(info), ctypes.sizeof(info), None) == 0
        assert info[4] == pid
        return info[5]
    finally:
        kernel.CloseHandle(handle)


def contract_checks(hub, create, handle):
    conn = HTTPConnection("127.0.0.1", hub.port, timeout=5)
    try:
        conn.putrequest("GET", "/health")
        conn.putheader("Authorization", "Bearer " + hub.token)
        conn.putheader("Origin", hub.base)
        conn.putheader("Origin", hub.base)
        conn.endheaders()
        assert conn.getresponse().status == 403
    finally:
        conn.close()
    for identifier in ("..", ".", "x~", "x" * 129):
        assert hub.http("/api/commands", {**create, "command_id": identifier}, expected=400)["code"] == "invalid"
    assert hub.http("/api/wait/" + handle + "?timeout=bad", expected=400)["code"] == "invalid"
    args = {"wait_handle": handle, "timeout_seconds": "bad"}
    bad = hub.rpc("tools/call", {"name": "wait_for_hub", "arguments": args})
    assert bad["isError"] and bad["structuredContent"]["code"] == "invalid"
    assert hub.http("/api/commands", b" " * (1024 * 1024 + 1), expected=413)["v"] == 1
    raw = json.dumps(create).replace('"task":', '"\\u0074ask":"discarded","task":').encode()
    assert hub.http("/api/commands", raw, expected=400)["code"] == "invalid"
    duplicate = b'{"jsonrpc":"2.0","id":1,"method":"ping","method":"ping"}'
    assert hub.http("/mcp", duplicate)["error"]["code"] == -32700


def race(hub, answer):
    start = Barrier(2)
    def submit(decision):
        payload = {"decision": decision}
        if decision == "deny":
            payload["deny_reason"] = "Keep the workspace unchanged"
        cmd = {**answer, "command_id": "race:" + decision, "payload": payload}
        start.wait(timeout=5)
        return cmd, hub.http("/api/commands", cmd, expected=(200, 409))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ("approve", "deny")))
    winner, = [cmd for cmd, body in results if body.get("delivery") == "confirmed"]
    loser, = [cmd for cmd, body in results if body.get("code") in ("already_resolved", "stale")]
    assert winner != loser
    hub.http("/api/commands/" + loser["command_id"], expected=404)
    return winner


def lose_response(hub, answer):
    # Wait until the real server has replied, then discard *all* response
    # bytes without parsing headers or content. Reconnect via a fresh CLI.
    conn = HTTPConnection("127.0.0.1", hub.port, timeout=10)
    try:
        conn.request("POST", "/api/commands", json.dumps(answer),
                     {"Authorization": "Bearer " + hub.token, "Content-Type": "application/json"})
        assert select.select([conn.sock], [], [], 10)[0]
    finally:
        conn.close()
    assert hub.cli("receipt", answer["command_id"])["delivery"] == "confirmed"


def exercise(hub, decision):
    case = decision
    responder = hub.owner if case == "human" else hub.token
    fx = hub.fx
    with hub.running():
        assert hub.http("/health") == {"ok": True, "v": 1}
        hub.http("/health", actor="wrong", expected=401)
        hub.http("/health", extra={"Origin": "http://invalid.localhost"}, expected=403)
        hello = hub.rpc("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                       "clientInfo": {"name": "fixture", "version": "1"}})
        assert hello["protocolVersion"] == PROTOCOL and "tools" in hello["capabilities"]
        assert hub.rpc("notifications/initialized", {}) is None
        assert "spawn_subagent" in {t["name"] for t in hub.rpc("tools/list", {})["tools"]}
        spec = {"agent_type": "omp", "task": TASK, "leaf_worker": True, "approval_mode": "ask"}
        spawn = hub.dispatch(command_id="C1", **spec)
        sid, handle = spawn["session_id"], spawn["wait_handle"]
        root = hub.data / "runs" / spawn["session_instance"]
        fx.session_dir, fx.approval_log = root / "sessions", root / "approval.jsonl"
        try:
            assert hub.tool("spawn_subagent", command_id="C1", **spec) == spawn
            create = {"v": 1, "command_id": "C1", "action": "spawn_subagent", "payload": spec}
            assert hub.http("/api/commands", create) == spawn
            assert hub.http(
                "/api/commands",
                {**create, "payload": {**spec, "strict_mcp_config": False, "approval_reviewer": None}},
            ) == spawn
            assert hub.http(
                "/api/commands",
                {**create, "payload": {**spec, "approval_reviewer": False}},
                expected=409,
            )["code"] == "key_reuse"
            if case == "approve":
                contract_checks(hub, create, handle)
            hub.http("/api/commands", {**create, "actor": "parent"}, expected=400)
            for override in ({"executable": ""}, {"env": {}}, {"cwd": str(fx.cwd.parent)}):
                attempt = {**create, "command_id": "invalid", "payload": {**spec, **override}}
                hub.http("/api/commands", attempt, expected=400)
            hub.http("/api/commands/invalid", expected=404)
            conflict = {**create, "payload": {**spec, "task": "Changed"}}
            assert hub.http("/api/commands", conflict, expected=409)["code"] == "key_reuse"
            for path in ("/api/commands/C1", "/api/wait/" + handle):
                hub.http(path, actor=hub.other, expected=404)
            ask = hub.cli("wait", spawn["wait_url"])
            assert ask["state"] == "ask", ask
            screen = hub.tool("read_subagent_screen", session_id=sid)["screen"]
            assert "Allow tool: bash" in screen and COMMAND in screen
            request, = ask["requests"]
            assert request["command"] == COMMAND and request["session_id"] == sid
            loaded = json.loads(fx.approval_log.read_text(encoding="utf-8").splitlines()[0])
            assert request["native_pid"] == loaded["pid"]
            assert request["root_pid"] in (loaded["pid"], parent_pid(loaded["pid"]))
            assert hub.cli("wait", handle) == ask
            assert hub.tool("wait_for_hub", wait_handle=handle, timeout_seconds=0) == ask
            rid = request["request_id"]
            target = {"session_id": sid, "request_id": rid}
            answer = {"v": 1, "command_id": "C2", "action": "respond_to_subagent",
                      "target": target, "payload": {"decision": "deny"}}
            assert hub.http("/api/commands", answer, expected=403)["code"] == "deny_reason_required"
            hub.http("/api/commands", {**answer, "actor": "desktop"}, expected=400)
            hub.http("/api/commands", answer, actor=hub.other, expected=404)
            hub.http("/api/commands", {**answer, "payload": {"decision": "approve"}}, actor=hub.other, expected=404)
            hub.http("/api/commands/C2", expected=404)
            assert hub.cli("wait", handle) == ask and ask["input_count"] == 0
            if case == "disconnect":
                decision = "approve"
            elif case == "human":
                decision = "deny"
            args = ["wait", handle, "--respond-session", sid, "--request-id", rid,
                    "--command-id", "C2", "--decision", decision]
            answer["payload"]["decision"] = decision
            if case == "deny":
                reason = "Do not run this command in this workspace"
                args.extend(["--deny-reason", reason])
                answer["payload"]["deny_reason"] = reason
            if case == "race":
                answer = race(hub, answer)
                decision = answer["payload"]["decision"]
                done = hub.cli("wait", handle)
            elif case == "disconnect":
                lose_response(hub, answer)
                done = hub.cli("wait", handle)
            else:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    first, second = [pool.submit(hub.cli, *args, actor=responder) for _ in range(2)]
                    done = first.result()
                    assert done == second.result()
            reason = answer["payload"].get("deny_reason")
            expected = "HUB_OK" if decision == "approve" else "HUB_DENIED"
            assert done["state"] == "done" and done["final_response"] == expected, done
            assert hub.cli("wait", handle) == done
            receipt = hub.cli("command", stdin=answer, actor=responder)
            assert receipt["delivery"] == "confirmed"
            assert hub.cli("receipt", answer["command_id"], actor=responder) == receipt
            assert receipt["revision"] == 5 and receipt["input_count"] == 1
            # OMP pastes the reason and submits it with a separate Enter.
            assert done["input_count"] == (3 if reason else 1)
            if reason:
                assert receipt["feedback"] == "delivered"
            else:
                assert "feedback" not in receipt
            assert receipt["status"] == "running" and done["status"] == "done"
            if case == "human":
                hub.http("/api/commands/C2", expected=404)
            payload = {**answer["payload"], "approval_principle": None}
            assert hub.http("/api/commands", {**answer, "payload": payload}, actor=responder) == receipt
            hub.http("/api/commands", {**answer, "payload": {}}, actor=responder, expected=409)
            hub.http("/api/commands", {**answer, "command_id": "new"}, actor=responder, expected=409)
            assert fx.verify(reason) == expected and list(root.parent.iterdir()) == [root]
            closed = hub.tool("collect_and_terminate", command_id="C3", session_id=sid)
            assert closed["archived"] and closed["final_response"] == expected
        except Exception:
            view = hub.tool("get_subagent_final_response", session_id=sid)
            print("Observed", view["state"], view.get("error"), flush=True)
            if view["status"] == "running":
                hub.tool("terminate_subagent", command_id="cleanup", session_id=sid)
            raise
    with hub.running():
        archive = hub.cli("archive", sid)
        assert archive["final_response"] == fx.verify(reason) == expected and archive["archived"]
        assert hub.cli("wait", handle)["final_response"] == expected
        replay = hub.cli("command", stdin=answer, actor=responder)
        assert replay["delivery"] == "confirmed" and replay.get("feedback") == receipt.get("feedback")
        hub.http("/api/archive/" + sid, actor=hub.other, expected=404)
        events = archive["events"]
        assert [e["revision"] for e in events] == list(range(1, len(events) + 1))
        assert [e["seq"] for e in events] == sorted(set(e["seq"] for e in events))
        binding = {k: spawn[k] for k in ("session_id", "session_instance", "task_id", "turn_id")}
        follow_up = ["feedback_started", "started", "engine_input", "engine_input", "turn_ended"]
        assert [e["kind"] for e in events] == [
            "spawn_accepted", "started", "approval_requested", "answer_claimed",
            "approval_resolved", "turn_ended", *(follow_up if reason else []), "close_requested", "archived"]
        assert all(e["binding"] == binding for e in events[:6])
        if reason:
            assert done["turn_id"] != binding["turn_id"]
            binding["turn_id"] = done["turn_id"]
            assert events[6]["payload"]["text"] == FEEDBACK + reason
            paste = f"\x1b[200~{FEEDBACK}{reason}\x1b[201~"
            assert events[8]["payload"]["bytes"] == len(paste.encode())
            assert events[9]["payload"]["bytes"] == 1
            for index, state in ((4, "pending"), (6, "unconfirmed"), (10, "delivered")):
                assert events[index]["payload"]["feedback"] == [{"command_id": answer["command_id"], "state": state}]
        assert all(e["binding"] == binding for e in events[6:])
        assert all(e["object_id"] == sid and e["source_instance"] == archive["source_instance"] for e in events)
        assert events[4]["payload"]["input_count"] == 1 and archive["input_count"] == done["input_count"]
        assert events[1]["payload"]["pid"] == request["root_pid"]
        claim = events[3]["payload"]["claim"]
        assert claim["actor"] == ("desktop" if case == "human" else "parent")
        assert claim["command_id"] == answer["command_id"] and events[4]["payload"]["request_id"] == rid
        assert claim["decision"] == decision and claim["deny_reason"] == reason
        assert events[4]["payload"]["approved"] is (decision == "approve")
        print(f"PASS {case} MCP → CLI {decision} → OMP {expected} → restart → archive ({len(events)} events)")


def control(hub, shutdown):
    with hub.running() as service:
        spawn = hub.tool("spawn_subagent", command_id="turn:1", agent_type="omp", task=TASK, leaf_worker=True)
        handle, sid = spawn["wait_handle"], spawn["session_id"]
        assert hub.cli("receipt", "turn:1") == spawn
        if not shutdown:
            cmd = {"v": 1, "command_id": "turn:2", "action": "terminate_subagent",
                   "target": {"wait_handle": handle}, "payload": {}}
            closed = hub.cli("command", stdin=cmd)
            assert hub.tool("terminate_subagent", command_id="turn:2", wait_handle=handle) == closed
            assert closed["state"] == "closed" and closed["status"] == "failed" and closed["error"] == "terminated"
            print("PASS successful CLI/MCP close of interrupted task")
            return
        connections = []
        try:
            for _ in range(65):
                conn = HTTPConnection("127.0.0.1", hub.port, timeout=3)
                conn.request("GET", "/api/wait/" + handle + "?timeout=120",
                             headers={"Authorization": "Bearer " + hub.token})
                connections.append(conn)
            ready, _, _ = select.select([c.sock for c in connections], [], [], 2)
            assert len(ready) == 1
            overloaded = next(c for c in connections if c.sock == ready[0])
            response = overloaded.getresponse()
            failure = json.loads(response.read())
            assert response.status == 503 and failure["code"] == "unavailable" and failure["retryable"] is True
            connections.remove(overloaded)
            overloaded.close()
            start = time.monotonic()
            service.stdin.close()
            for conn in connections:
                response = conn.getresponse()
                assert response.status == 503 and json.loads(response.read())["code"] == "unavailable"
            elapsed = time.monotonic() - start
            assert elapsed < 2, elapsed
        finally:
            for conn in connections:
                conn.close()
    # Inspect before reopening the server. Recovery must not mask a missed
    # shutdown commit. This is the fixture's own disposable SQLite database.
    db = sqlite3.connect((hub.data / "runtime.db").as_uri() + "?mode=ro", uri=True)
    try:
        row, = db.execute("SELECT image FROM sessions WHERE sid=? AND archived=1", [sid])
        saved = json.loads(row[0])
        assert saved["status"] == "failed" and saved["error"] == "interrupted"
    finally:
        db.close()
    print(f"PASS overload + graceful stop, 64 outstanding waits released in {elapsed:.3f}s")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O")
    if sys.argv[1:2] == ["--client"]:
        asyncio.run(sdk_spawn())
        sys.exit(0)
    if sys.argv[1:2] == ["--hub"] and len(sys.argv) >= 3:
        HUB = Path(sys.argv[2]).resolve(strict=True)
        del sys.argv[1:3]
    if len(sys.argv) > 3 or sys.argv[1:2] not in ([], ["--sdk"]):
        raise SystemExit("Expected [--hub path] [--sdk [trusted-site-packages]]")
    cases = ("approve", "deny")
    if "--sdk" not in sys.argv:
        for shutdown in (False, True):
            with omp_fixture() as fixture:
                control(Service(fixture), shutdown)
        cases += ("human", "race", "disconnect")
    for choice in cases:
        with omp_fixture() as fixture:
            exercise(Service(fixture, as_agent=True), choice)
