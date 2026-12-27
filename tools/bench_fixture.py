"""Child entry points for bench_terminal.py. Never start a configured desktop Hub."""
import asyncio
import hashlib
import importlib.util
import json
import os
import socket
import sys
import time
from pathlib import Path


# One synthetic ANSI record. Repeat this exact byte stream on an absolute clock.
RECORD = b"".join(b"\x1b[36mstep\x1b[0m %02d " % i + b"1234567890" * 8 + b"\r\n" for i in range(8))
SCENARIOS = {"idle": (0, 30), "silent": (80, 30), "stream": (50, 300), "burst": (80, 30)}
ROOT = Path(__file__).resolve().parents[1] / ".local-build" / "paired-old"
CORE_SHA256 = "cc72a5d1e742a1f9a7114708243349146253b22a563f36023ebe1fe4b4e87a2e"
MAX_HOST_CPU = 25


def plan(name, smoke):
    from load_terminal_core import HUB_COLS, HUB_ROWS

    size, seconds = SCENARIOS[name]
    if smoke:
        size, seconds = min(2, size), 6
    hz = {"stream": 5, "burst": 10}.get(name, 0)
    return dict(name=name, sessions=size, seconds=seconds, sockets=size, screen=[HUB_COLS, HUB_ROWS],
                history=64 if size else 0, hz=hz, offset=1 if name == "burst" else 0,
                count=hz * (min(seconds - 2, 8) if name == "burst" else seconds),
                cycles=2 if name == "burst" else 1, sha256=hashlib.sha256(RECORD).hexdigest())


def engine(index):
    from fake_tui_engine import write_all

    config = json.loads(Path("schedule.json").read_text())
    write_all(b"history\r\n" * config["history"] + b"LOADMARK 0.\r\n")
    observed = dict(pid=os.getpid(), screen=list(os.get_terminal_size(1)),
                    history=config["history"], sha256=hashlib.sha256(RECORD).hexdigest())
    ready = Path(f"ready-{index}.tmp")
    ready.write_text(json.dumps(observed))
    ready.rename(ready.with_suffix(""))
    while not Path("go").exists():
        time.sleep(.05)
    start = float(Path("go").read_text())
    times = []
    for n in range(config["count"]):
        due = start + config["offset"] + n / config["hz"]
        time.sleep(max(0, due - time.perf_counter()))
        write_all(RECORD + b"LOADMARK %d.\r\n" % (n + 1))
        times.append(round(time.perf_counter() - start, 5))
    Path(f"done-{index}").write_text(json.dumps(dict(times=times, screen=list(os.get_terminal_size(1)))))
    time.sleep(3600)  # DELETE ends the terminal, including in silent runs.


async def serve(core, packages):
    # The driver must have put us in its kill-on-close Job before any child can start.
    if sys.stdin.readline() != "start\n":
        return
    work = Path.cwd()
    if (work.parent != ROOT
            or os.environ.get("HUB_DATA_DIR") != str(work)
            or os.environ.get("HUB_PROFILES_PATH") != str(work / "profiles.json")
            or Path.home() != work):
        raise RuntimeError("incorrect benchmark paths")
    sys.path.extend([packages, str(Path(__file__).resolve().parents[1])])
    sys.path.extend(str(Path(packages) / sub) for sub in ("win32", "win32/lib"))
    import pywin32_bootstrap  # equivalent of pywin32.pth under -S
    spec = importlib.util.spec_from_file_location("hub_terminal_core", core)
    hub_terminal_core = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = hub_terminal_core
    spec.loader.exec_module(hub_terminal_core)
    import uvicorn
    from model_discovery import AgentModelDiscovery

    if Path(hub_terminal_core.__file__).resolve() != Path(core):
        raise RuntimeError("wrong terminal extension")
    AgentModelDiscovery.discover_all = lambda *a, **kw: {"engines": {}}
    AgentModelDiscovery.peek_cache = lambda self: {"engines": {}}
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    if port in (4444, 4445):
        raise RuntimeError("reserved port")
    os.environ.update(HUB_PORT=str(port), HUB_API_URL=f"http://127.0.0.1:{port}")
    import server

    hub = server.hub
    if (hub.data_dir != Path.cwd() or hub.profiles_path != Path.cwd() / "profiles.json"
            or Path.home() != Path.cwd() or server.hub_port() != port):
        raise RuntimeError("incorrect benchmark isolation")

    @server.app.get("/bench/stats")
    async def stats():
        return dict(core=hub.core.stats() if hub.core else {}, sessions=len(hub.sessions),
                    active=sum(s.is_process_alive() for s in hub.sessions.values()),
                    drops=sum(hub._socket_drops.values()), pid=os.getpid(),
                    version=server.HUB_VERSION, extension=hub_terminal_core.__version__)

    @server.app.post("/bench/arm")
    async def arm():
        return {sid: (await server._wait_contract([sid]))["wait_handle"] for sid in hub.sessions}

    def ready():
        pending = hub.wait_inbox._waiters
        return sum(h in pending and not pending[h][1].done()
                   for h in (s.wait_handle for s in hub.sessions.values()))

    @server.app.get("/bench/ready")
    async def barrier():
        async with asyncio.timeout(8):
            while ready() != len(hub.sessions):
                await asyncio.sleep(.01)
        return ready()

    @server.app.post("/bench/emit/{kind}")
    async def emit(kind: str):
        registered = ready()
        if kind != "clear" and registered != len(hub.sessions):
            return server.Response(status_code=409)

        async def send(session):
            if kind == "ask":
                await hub.register_pending_interaction(
                    session, "approval_request", "Synthetic", "Example", ["Allow", "Deny"], "bench")
            elif kind == "clear":
                await hub.clear_pending_interaction(session)
            elif kind == "done":
                await hub.record_worker_event(session.session_id, {"type": "turn_completed", "content": "ok"})
        await asyncio.gather(*(send(s) for s in hub.sessions.values()))
        return registered

    server.windows_accept_guard.install()

    async def controlled(scope, receive, send):
        if scope["type"] == "http" and (b"x-bench", Path.cwd().name.encode()) not in scope["headers"]:
            await server.Response(status_code=403)(scope, receive, send)
            return
        await server.app(scope, receive, send)

    runner = uvicorn.Server(uvicorn.Config(controlled, log_level="warning", access_log=False))
    task = asyncio.create_task(runner.serve(sockets=[listener]))
    while not runner.started and not task.done():
        await asyncio.sleep(.05)
    if runner.started:
        print(port, flush=True)
    await task


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    if sys.argv[1] == "engine":
        engine(int(sys.argv[2]))
    elif sys.argv[1] == "serve":
        asyncio.run(serve(*sys.argv[2:]))
