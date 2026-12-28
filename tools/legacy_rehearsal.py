"""Offline Windows cutover fixture. See docs/rust-cutover.md. Never start the desktop."""
import argparse
import asyncio
import hashlib
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import closing, contextmanager
from pathlib import Path


SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[1]
SCRATCH = ROOT / ".local-build" / "drain"
PAYLOAD = "64d8cc7e841352e86df6c09e379927b4cb56a5e76f149073196ffaa491f0aae5"
MANIFEST = "24b02b427041813260c1fafa502f2a421ff3656a"  # 01e4e76:desktop/portable/payload.txt
FLAGS = ["-I", "-B", "-S", "-X", "utf8"]


def check(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def stage(source, target):
    """Read exactly the pinned list, including the matched client and native extension."""
    # Only the parent fixture adds the checkout to sys.path. Keep it out of the legacy child.
    from tools.subprocess_no_window import hidden_window_kwargs

    manifest = subprocess.check_output(["git", "cat-file", "blob", MANIFEST], cwd=ROOT, **hidden_window_kwargs())
    names = [n.removeprefix("desktop/portable/") for n in manifest.decode().splitlines()]
    check(len(set(names)) == len(names) == 94, "unexpected manifest")
    digest = hashlib.sha256()
    target.mkdir()
    for name in sorted(names):
        path = source / name
        check(path.resolve(strict=True) == path and path.is_relative_to(source) and path.is_file(),
              "unexpected resource path")
        data = path.read_bytes()
        digest.update(name.encode() + len(data).to_bytes(8, "little") + data)
        out = target / name
        out.parent.mkdir(exist_ok=True, parents=True)
        out.write_bytes(data)
    check(digest.hexdigest() == PAYLOAD, "wrong legacy payload")


def profile(script=SCRIPT):
    worker = dict(id="drain", name="drain", engine="generic", kind="tui", enabled=True,
                  command=sys._base_executable, args=[*FLAGS, str(script), "engine"],
                  task_mode="codex_positional", startup_delay_sec=0)
    return dict(profiles={"drain": worker}, concurrency=dict(default=1, max_queue=1))


def environment(work):
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "COMSPEC")}
    env.update(dict.fromkeys("APPDATA LOCALAPPDATA HOME USERPROFILE TEMP TMP".split(), str(work)))
    env.update(PATH=str(Path(env["SystemRoot"]) / "System32"), HUB_DATA_DIR=str(work / "data"),
               FASTMCP_HOME=str(work / "fastmcp"), FASTMCP_ENV_FILE=str(work / "unused"),
               PYTHON_DOTENV_DISABLED="1", GIT_CEILING_DIRECTORIES=str(work), GIT_CONFIG_NOSYSTEM="1",
               HUB_PROFILES_PATH=str(work / "data" / "agent_profiles.json"))
    return env


def reconcile(rows, state, inbox, fresh=None):
    """Compare stopped databases to independent parent receipts, including turn bindings."""
    check(len(rows) == 2 and [r["content"] for r in rows] == ["done-A", "done-B"], "parent receipts")
    if fresh is not None:
        check(fresh["content"] == "done-R", "wrong new result")
        rows = [*rows, fresh]
    for key in ("sid", "handle", "result"):
        check(len({r[key] for r in rows}) == len(rows), f"duplicate {key}")
    archived = state.execute("SELECT session_id,final_response,archived_at IS NOT NULL FROM sessions")
    check(sorted(archived) == sorted((r["sid"], r["content"], 1) for r in rows), "archive mismatch")
    handles = inbox.execute("SELECT handle,turn_ids_json,result_id,state FROM wait_handles")
    check(sorted((h, json.loads(t), i, s) for h, t, i, s in handles)
          == sorted((r["handle"], {r["sid"]: r["turn"]}, r["result"], "done") for r in rows),
          "wait binding mismatch")
    events = inbox.execute("SELECT handle,event_type,request_id,result_id,consumed FROM wait_inbox_events ORDER BY id")
    check(list(events) == [(rows[0]["handle"], "approval_request", rows[0]["request"], None, 1),
                           *((r["handle"], "turn_completed", None, r["result"], 1) for r in rows)],
          "unexpected inbox events")


def verify_stopped(work, rows, fresh=None):
    with (closing(sqlite3.connect((work / "data/hub_state.db").as_uri() + "?mode=ro", uri=True)) as state,
          closing(sqlite3.connect((work / "data/wait_inbox.db").as_uri() + "?mode=ro", uri=True)) as inbox):
        reconcile(rows, state, inbox, fresh)


def frozen_files(root):
    """Include every file, even nested artifacts and SQLite sidecars. Never follow links."""
    files = {}

    def collect(path):
        check(path.resolve() == path, "link in frozen data")
        if path.is_dir():
            for child in path.iterdir():
                collect(child)
        else:
            check(path.is_file(), "invalid frozen file")
            with path.open("rb") as stream:
                files[path.relative_to(root).as_posix()] = hashlib.file_digest(stream, "sha256").digest()

    collect(root)
    return files


@contextmanager
def fixture(resources, packages):
    """Yield a stopped legacy installation after collection, verify on a second boot."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from tools.runtime_contract import run_child

    packages = packages.resolve(strict=True)
    check(SCRATCH.resolve() == SCRATCH, "unexpected scratch path")
    SCRATCH.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(dir=SCRATCH))
    try:
        stage(resources.resolve(strict=True), work / "legacy")
        (work / "data").mkdir()
        env = environment(work)
        Path(env["HUB_PROFILES_PATH"]).write_text(json.dumps(profile()), encoding="utf-8")

        def boot(phase):
            run_child(SCRIPT, [phase, str(packages)], cwd=work, env=env, timeout=90)

        boot("drain")
        rows = json.loads((work / "parent.json").read_text(encoding="utf-8"))
        verify_stopped(work, rows)
        frozen = frozen_files(work / "data")
        yield work
        check(frozen_files(work / "data") == frozen, "frozen legacy data changed")
        check(json.loads((work / "parent.json").read_text(encoding="utf-8")) == rows, "changed receipts")
        boot("restart")
        verify_stopped(work, rows)
    finally:
        check(work.resolve() == work and work.parent == SCRATCH, "unexpected cleanup path")
        shutil.rmtree(work)


def engine(task):
    # Generic ConPTY child. The positional task contains the Hub-generated session marker.
    letter, _, marker = task.splitlines()
    check(letter in ("A", "B", "R"), "unexpected dispatch")
    with Path("launches").open("a", encoding="utf-8") as stream:
        stream.write(letter + " " + marker + "\n")
    if letter == "A":
        check(input() == "Allow", "wrong approval key")
    Path(letter).write_text(f"done-{letter}", encoding="utf-8")
    time.sleep(60)  # the Hub closes this pane after collection


def load_payload(packages, port):
    work = Path.cwd()
    staged = (SCRIPT.parent == work and work.name in {"active", "rollback-pkg"}
              and work.parent.name.startswith("cutover-") and work.parent.parent.name == ".local-build"
              and packages == work / "packages")
    check((staged or work.parent == SCRATCH) and work.resolve() == work == Path.home() == Path(tempfile.gettempdir()),
          "wrong home")
    expected = environment(work)
    check(all(os.environ.get(k) == v for k, v in expected.items()), "wrong environment")
    check(json.loads(Path(expected["HUB_PROFILES_PATH"]).read_text(encoding="utf-8")) == profile(),
          "wrong profile")
    check(port > 0 and port not in (4444, 4445), "reserved port")
    os.environ.update(HUB_PORT=str(port), HUB_API_URL=f"http://127.0.0.1:{port}")
    base = work / "legacy"
    sys.path.extend(map(str, (base, base / "tools", packages, packages / "win32", packages / "win32/lib")))
    from importlib.metadata import version
    from packaging.requirements import Requirement
    import pywin32_bootstrap  # noqa: F401  equivalent to pywin32.pth under -S
    for line in (base / "requirements.lock").read_text(encoding="utf-8").splitlines():
        if line[:1].isalpha() and "==" in line:
            req = Requirement(line.rstrip(" \\"))
            if not req.marker or req.marker.evaluate():
                check(version(req.name) in req.specifier, f"wrong dependency {req.name}")
    from model_discovery import AgentModelDiscovery
    AgentModelDiscovery.discover_all = lambda *args, **kw: {"engines": {}}
    AgentModelDiscovery.peek_cache = lambda self: {"engines": {}}
    import server
    import hub_wait
    import hub_terminal_core
    check(Path(server.__file__) == base / "server.py" and Path(hub_wait.__file__) == base / "tools/hub_wait.py"
          and Path(hub_terminal_core.__file__) == base / "hub_terminal_core.pyd", "wrong imports")
    check(server.hub.data_dir == work / "data" and server.hub.profiles_path == Path(expected["HUB_PROFILES_PATH"])
          and server.hub_port() == port and server.hub_api_base_url() == f"http://127.0.0.1:{port}",
          "wrong server settings")
    checkout = work.parents[2]
    for entry in sys.path:
        path = Path(entry).resolve()
        check(not path.is_relative_to(checkout) or path.is_relative_to(work), "foreign legacy import path")
    return server


async def try_new_work(client, sid, spawn):
    path = f"/api/sessions/{sid}"
    attempts = [("/api/sessions", spawn), (path + "/input", {"text": "C"}),
                (path + "/message", {"text": "C"}), (path + "/resume", {}),
                (path + "/respond", {"answer": "C"}),
                ("/api/v2/commands", {"action": "send_message", "payload": {"text": "C"}})]
    for name in ("spawn_subagent", "spawn_subagents", "send_to_subagent", "resume_subagent"):
        attempts.append(("/mcp", dict(jsonrpc="2.0", id=1, method="tools/call",
                                      params=dict(name=name, arguments={"task": "C"}))))
    for route, body in attempts:
        reply = await client.post(route, json=body)
        check(reply.status_code == 403 and reply.text == "fixture cutoff", f"gate missed {route}")


async def poll(opener, url, state, sid):
    import hub_wait
    reply = await asyncio.to_thread(hub_wait.poll_once, opener, url, 5)
    check(reply["state"] == state, f"wait expected {state}, got {reply['state']}")
    item, = reply["requests" if state == "ask" else "results"]
    check(item["session_id"] == sid, "wrong recipient")
    return reply


async def drain(server, client, opener, gate):
    import hub_wait
    hub = server.hub

    def task(letter):
        return dict(profile_id="drain", task=letter, cwd=str(Path.cwd()), queue_if_full=True)

    async def launch(letter, status):
        response = await client.post("/api/sessions", json=task(letter))
        check(response.status_code == status, f"{letter} HTTP {response.status_code}")
        sid = response.json()["session"]["session_id"]
        session = hub.sessions[sid] if status == 200 else hub.queued_launches[sid]
        wait = await server._wait_contract([sid], turn_ids={sid: session.turn_id})
        check(wait["wait_handle"].startswith("wh_"), "expected a local wait handle")
        return dict(sid=sid, turn=session.turn_id, handle=wait["wait_handle"])

    base = server.hub_api_base_url()
    a = await launch("A", 200)
    sid = a["sid"]
    await hub.register_pending_interaction(hub.sessions[sid], "approval_request", "Synthetic",
                                           "Allow writing A in scratch?", ["Allow", "Deny"], "fixture")
    ask = await poll(opener, hub_wait.resolve_wait_url(a["handle"], base), "ask", sid)
    rid = ask["requests"][0]["request_id"]
    check(rid and hub.sessions[sid].pending_interaction["request_id"] == rid, "wrong request")
    a["request"] = rid
    b = await launch("B", 202)
    gate["response"] = (f"/api/sessions/{sid}/respond", dict(request_id=rid, decision="approve", agent_entry=True))
    gate["closed"] = True
    for letter, row, depth in (("A", a, 1), ("B", b, 0)):
        async with asyncio.timeout(15):
            while not Path("launches").exists() or not any(
                line.startswith(letter + " ") for line in Path("launches").read_text().splitlines()
            ):
                await asyncio.sleep(.05)
        counts = (await client.get("/api/sessions")).json()["concurrency"]
        check(counts["queue_depth"] == depth and counts["usage"]["generic"]["active"] == 1
              and counts["usage"]["generic"]["limit"] == 1,
              "wrong dispatch order")
        await try_new_work(client, row["sid"], task("C"))
        if letter == "A":
            receipt = await asyncio.to_thread(hub_wait.post_respond, opener, base,
                                              dict(session_id=sid, request_id=rid, decision="approve"))
            check(receipt["accepted"] and receipt["response"]["resolved_request_id"] == rid
                  and receipt["wait_handle"] == a["handle"], "wrong approval receipt")
        async with asyncio.timeout(10):
            while not Path(letter).exists() or not Path(letter).stat().st_size:
                await asyncio.sleep(.05)
        content = Path(letter).read_text()
        check(content == f"done-{letter}" and hub.sessions[row["sid"]].turn_id == row["turn"],
              "wrong worker or turn")
        await hub.record_worker_event(row["sid"], dict(type="turn_completed", content=content))
        result = await poll(opener, hub_wait.resolve_wait_url(row["handle"], base), "done", row["sid"])
        check(result["final_response"] == content and result["result_id"], "wrong result")
        row.update(result=result["result_id"], content=content)
        response = await client.delete("/api/sessions/" + row["sid"])
        check(response.json()["ok"], "failed to close")
    check(not hub._concurrency_state("generic")["at_capacity"], "capacity did not reopen")
    await try_new_work(client, sid, task("C"))
    Path("parent.json").write_text(json.dumps([a, b]), encoding="utf-8")


async def verify(server, client, opener):
    import hub_wait
    rows = json.loads(Path("parent.json").read_text(encoding="utf-8"))
    if Path("ticket.json").exists() and len(rows) == 1:
        # The parent lost A's response after the old inbox marked it consumed.
        a = json.loads(Path("ticket.json").read_bytes())
        url = hub_wait.resolve_wait_url(a["handle"], server.hub_api_base_url())
        recovered = await poll(opener, url, "done", a["sid"])
        rows.insert(0, dict(a, result=recovered["result_id"], content=recovered["final_response"]))
        Path("parent.json").write_text(json.dumps(rows), encoding="utf-8")
    await server.hub.db.flush()  # /api/sessions reads without the writer barrier.
    data = (await client.get("/api/sessions")).json()
    check(data["archive_total"] == 2, f"archive count {data['archive_total']}")
    check(not data["sessions"] and not data["concurrency"]["queue_depth"]
          and not server.hub._launch_reservations and not server.hub._launching_queued, "not drained")
    launches = [f"{letter} [Hub Session: session_id={row['sid']}]" for letter, row in zip("AB", rows)]
    check(Path("launches").read_text().splitlines() == launches, "launch order or identity")
    for row in rows:
        url = hub_wait.resolve_wait_url(row["handle"], server.hub_api_base_url())
        result = await poll(opener, url, "done", row["sid"])
        check(result["result_id"] == row["result"] and result["final_response"] == row["content"],
              "receipt mismatch after collection")


async def redispatch(server, client, headers, gate):
    """Use the restored MCP registration and old CLI, then check the new archive."""
    from httpx2 import AsyncClient
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from subprocess_no_window import hidden_window_kwargs

    base = server.hub_api_base_url()
    endpoint = json.loads(Path("mcp.json").read_bytes())["url"].format(port=server.hub_port())
    cli = json.loads(Path("cli.json").read_bytes())
    check(endpoint == base + "/mcp" and cli == {"path": "legacy/tools/hub_wait.py"}, "wrong old client")
    check(not Path("R").exists(), "stale dispatch output")
    async with AsyncClient(headers=headers, trust_env=False, follow_redirects=False) as http:
        async with streamable_http_client(endpoint, http_client=http) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                check("spawn_subagent" in {t.name for t in (await session.list_tools()).tools}, "old MCP list")
                spec = dict(agent_type="drain", leaf_worker=False, task="R", cwd=str(Path.cwd()))
                reply = await session.call_tool("spawn_subagent", spec)
                check(not reply.is_error and reply.structured_content, "old MCP dispatch")
                ticket = reply.structured_content
    sid, handle = ticket["session_id"], ticket["wait_handle"]
    check(ticket["accepted"] and ticket["turn_id"] and handle.startswith("wh_")
          and ticket["wait_url"] == base + "/api/wait/" + handle
          and ticket["turn_id"] == server.hub.sessions[sid].turn_id, "wrong new ticket")
    async with asyncio.timeout(10):
        while not Path("R").exists() or not Path("R").stat().st_size:
            await asyncio.sleep(.05)
    check(Path("R").read_text() == "done-R" and Path("launches").read_text().splitlines()[2:]
          == [f"R [Hub Session: session_id={sid}]"], "wrong new launch")
    await server.hub.record_worker_event(sid, dict(type="turn_completed", content="done-R"))
    # The unmodified old CLI takes no fixture headers. Only expose this exact result GET.
    gate["cli"] = "/api/wait/" + handle
    cmd = [sys._base_executable, *FLAGS, cli["path"], handle, "--hub", base, "--max-seconds", "5"]
    output = await asyncio.to_thread(subprocess.check_output, cmd, timeout=15, **hidden_window_kwargs())
    del gate["cli"]
    result = json.loads(output)
    item, = result["results"]
    check(result["state"] == "done" and item["session_id"] == sid and result["result_id"]
          and result["final_response"] == "done-R", "wrong old CLI delivery")
    fresh = dict(sid=sid, turn=ticket["turn_id"], handle=handle, result=result["result_id"], content="done-R")
    check((await client.delete("/api/sessions/" + sid)).json()["ok"], "close fresh task")
    await server.hub.db.flush()
    check((await client.get("/api/sessions")).json()["archive_total"] == 3, "new archive missing")
    Path("fresh.json").write_text(json.dumps(fresh), encoding="utf-8")


async def serve(phase, packages):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = load_payload(packages, port)
        import httpx
        import uvicorn
        headers = {"x-fixture": secrets.token_hex(24)}
        gate = {"closed": phase == "restart"}
        if phase == "redispatch":
            async def fixture_caller():
                return dict(pid=os.getpid(), process="fixture", hub_session_id=None)
            server._mcp_caller = fixture_caller  # no host process discovery

        @server.app.middleware("http")
        async def cutoff(request, call_next):
            if request.headers.get("x-fixture") != headers["x-fixture"] and not (
                    request.method == "GET" and request.url.path == gate.get("cli")):
                return server.Response(status_code=403)
            if gate["closed"] and request.method == "POST":
                allowed = gate.get("response")
                if not allowed or request.url.path != allowed[0] or await request.json() != allowed[1]:
                    return server.Response("fixture cutoff", status_code=403)
                del gate["response"]
            return await call_next(request)

        server.windows_accept_guard.install()
        runner = uvicorn.Server(uvicorn.Config(server.app, log_level="warning", access_log=False, ws="none"))
        serving = asyncio.create_task(runner.serve(sockets=[listener]))
        try:
            while not runner.started and not serving.done():
                await asyncio.sleep(.05)
            check(runner.started, "startup failed")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            opener.addheaders = list(headers.items())
            async with httpx.AsyncClient(base_url=server.hub_api_base_url(), headers=headers,
                                         trust_env=False, timeout=20) as client:
                info = (await client.get("/api/hub/info")).json()
                check(info["version"] == "1.3.7" and info["pid"] == os.getpid() and info["port"] == port
                      and Path(info["repo"]) == Path.cwd() / "legacy", "wrong Hub")
                await server.ensure_profiles_loaded()
                config = (await client.get("/api/sessions")).json()["concurrency"]["config"]
                check(config["default"] == config["max_queue"] == 1, "wrong limits")
                if phase == "drain":
                    await drain(server, client, opener, gate)
                await verify(server, client, opener)
                if phase == "redispatch":
                    await redispatch(server, client, headers, gate)
        finally:
            runner.should_exit = True
            await serving
        check(server.hub._shutting_down and listener.fileno() < 0, "shutdown incomplete")
        print(phase, info["version"], sys.version.split()[0], "stopped")


if __name__ == "__main__":
    if sys.argv[1:2] == ["engine"]:
        engine(sys.argv[2])
    elif sys.argv[1:2] in (["drain"], ["restart"], ["redispatch"]):
        asyncio.run(serve(sys.argv[1], Path(sys.argv[2])))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--resources", type=Path, required=True)
        parser.add_argument("--packages", type=Path, required=True)
        args = parser.parse_args()
        with fixture(args.resources, args.packages):
            pass
        print("PASS: 2 archives, 2 receipts, 1 approval, 3 x 10 fixture refusals, 0 redispatches")
