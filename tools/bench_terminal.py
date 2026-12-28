"""Isolated Windows terminal benchmark of the old Hub (--core) or of hub.exe (--hub).

See docs/rust-baseline.md for scenarios, units and what the two sides have in common.
"""
import argparse
import asyncio
import ctypes
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import uuid
from importlib.metadata import distributions
from pathlib import Path
from urllib.parse import urlsplit

# Read before the imports below, because -S leaves no installed packages to import.
FOLDERS = argparse.ArgumentParser(add_help=False)
FOLDERS.add_argument("--packages", type=Path,
                     help="site-packages with httpx, websockets and what the old Hub needs. Requires python -I -S")
FOLDERS.add_argument("--psutil", type=Path, help="site-packages to take psutil from, and nothing else")
folders = FOLDERS.parse_known_args()[0]
if (folders.packages or folders.psutil) and not (sys.flags.isolated and sys.flags.no_site):
    FOLDERS.error("--packages and --psutil require python -I -S")
if folders.packages:
    sys.path.append(str(folders.packages.resolve(strict=True)))
if folders.psutil:
    # The folder may belong to another Python, so it is gone again before the next import.
    sys.path.append(str(folders.psutil.resolve(strict=True)))
    import psutil
    sys.path.pop()

import httpx
import psutil
from websockets.asyncio.client import connect

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench_fixture as fixture
import load_terminal_core as load
from bench_fixture import request, require
from bench_report import HostNoise, summarize, thread_delta
from bench_rust import RustHub
from legacy_rehearsal import PAYLOAD, stage
from tools.subprocess_no_window import hidden_window_kwargs

PYTHON = sys._base_executable  # avoid a Windows venv redirector outside the Job
SCRIPT = str(Path(fixture.__file__).resolve())
SCREEN = [load.HUB_COLS, load.HUB_ROWS]


def job_pids(job):
    # JobObjectBasicProcessIdList, including nested children (e.g. console hosts).
    buf = (ctypes.c_size_t * 1024)()
    if not load.kernel32.QueryInformationJobObject(ctypes.c_void_p(job.handle), 3, buf,
                                                  ctypes.sizeof(buf), None):
        raise ctypes.WinError()
    count = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint32))[1]
    return set(buf[1:1 + count])


def job_cpu(job):
    # JobObjectBasicAccountingInformation. Unlike the groups it keeps processes that have ended.
    buf = (ctypes.c_longlong * 6)()
    if not load.kernel32.QueryInformationJobObject(ctypes.c_void_p(job.handle), 1, buf,
                                                  ctypes.sizeof(buf), None):
        raise ctypes.WinError()
    return (buf[0] + buf[1]) / 1e7


def thread_snapshot(pids):
    # Windows x64 SystemProcessInformation (5). One scan for the whole Job.
    # 256-byte process header, followed by 80-byte SYSTEM_THREAD_INFORMATION
    # records with UniqueThread at +48 and ContextSwitches at +64.
    size = 8 << 20
    required = ctypes.c_ulong()
    while True:
        buffer = ctypes.create_string_buffer(size)
        status = ctypes.windll.ntdll.NtQuerySystemInformation(5, buffer, size, ctypes.byref(required))
        if status != -1073741820:  # STATUS_INFO_LENGTH_MISMATCH
            break
        size = required.value + (1 << 20)
    if status or ctypes.sizeof(ctypes.c_void_p) != 8:
        raise RuntimeError(f"Windows x64 process snapshot failed: {status}")
    result = {}
    offset = 0
    while True:
        step, count, pid = struct.unpack_from("<II72xQ", buffer, offset)
        if pid in pids:
            if not count or 256 + count * 80 > (step or required.value - offset):
                raise RuntimeError("unexpected thread record layout")
            result[pid] = dict(struct.unpack_from("<Q8xI", buffer, offset + 256 + i * 80 + 48)
                               for i in range(count))
            if len(result[pid]) != count or 0 in result[pid]:
                raise RuntimeError("invalid thread identifiers")
        if not step:
            return result
        offset += step


def switch_delta(previous, current):
    # Count only surviving threads, dropping resets and wrap-around.
    return sum(max(0, n - previous.get(tid, n)) for tid, n in current.items())


def thread_kinds(pid, switches):
    """{thread: (kind, CPU s, switches)} of one process, for --diagnose. A kind is a name without its number."""
    rows = {}
    for t in psutil.Process(pid).threads():
        name = ctypes.c_wchar_p()
        handle = load.kernel32.OpenThread(0x0800, False, t.id)  # THREAD_QUERY_LIMITED_INFORMATION
        if not handle:
            continue  # It has ended.
        try:
            ctypes.windll.kernel32.GetThreadDescription(ctypes.c_void_p(handle), ctypes.byref(name))
            kind = re.sub(r"^(core-(?:read|write|reap))-.*|^(ws(?:-handshake)?)-\d+$", r"\1\2", name.value or "")
            rows[t.id] = (kind or "unnamed", t.user_time + t.system_time, switches.get(t.id, 0))
        finally:
            ctypes.windll.kernel32.LocalFree(name)
            load.kernel32.CloseHandle(ctypes.c_void_p(handle))
    return rows


def sample(job, hub, engines, wrappers=(), previous=None):
    at = time.perf_counter()
    pids = job_pids(job)
    threads = thread_snapshot(pids)
    groups = {name: dict(n=0, cpu=0, rss=0, threads=0, read=0, write=0, switches=0)
              for name in ("hub", "aux", "engine", *(["wrapper"] if wrappers else []))}
    for pid in pids:
        row = groups["hub" if pid == hub else "engine" if pid in engines
                     else "wrapper" if pid in wrappers else "aux"]
        try:
            proc = psutil.Process(pid)
            with proc.oneshot():
                cpu = proc.cpu_times()
                io = proc.io_counters()
                rss = proc.memory_info().rss
        except psutil.NoSuchProcess:
            continue
        row["n"] += 1
        row["cpu"] += cpu.user + cpu.system
        row["rss"] += rss
        row["threads"] += len(threads[pid])
        if previous is not None:
            row["switches"] += switch_delta(previous.get(pid, {}), threads[pid])
        row["read"] += io.read_bytes
        row["write"] += io.write_bytes
    if previous is not None:
        previous.clear()
        previous.update(threads)
    return at, groups


def find_wrappers(target, hub, engines):
    """cmd.exe between the Hub and each engine, or nothing where the Hub starts engines itself."""
    parents = {pid: psutil.Process(pid).ppid() for pid in engines}
    if target.engine != "shell":
        require(set(parents.values()) == {hub}, "engine is not a child of the Hub")
        return set()
    wrappers = {psutil.Process(pid) for pid in parents.values()}
    require(len(wrappers) == len(engines) and all(p.name().lower() == "cmd.exe" and p.ppid() == hub
                                                  for p in wrappers), "unexpected engine parents")
    return {p.pid for p in wrappers}


async def terminal(target, client, sid, consumer):
    url, origin = await target.ticket(client, sid)
    addr = urlsplit(url)
    require(addr.scheme == "ws" and addr.hostname == "127.0.0.1"
            and addr.port not in load.LIVE_PORTS, "invalid local socket")
    async with connect(url, origin=origin, proxy=None, max_size=None, close_timeout=2,
                       ping_interval=None) as ws:
        consumer.connects += 1
        await ws.send(json.dumps(dict(type="resize", cols=SCREEN[0], rows=SCREEN[1])))
        async for message in ws:
            consumer.on_message(message)


async def notifications(client, start):
    handles = await request(client, "/bench/arm", "POST")
    require(len(set(handles.values())) == len(handles), "wrong waiters")
    output = {}
    for state in ("ask", "done"):
        if state == "done":
            await request(client, "/bench/emit/clear", "POST")

        async def receive(sid, handle):
            reply = await request(client, f"/api/wait/{handle}?timeout=15&ask_coalesce_ms=0")
            at = time.perf_counter()
            entries = reply.get("requests" if state == "ask" else "results", [])
            require(reply["state"] == state and len(entries) == 1 and entries[0]["session_id"] == sid,
                    f"expected {state}, got {reply['state']} ({len(entries)} entries)")
            return at
        async with asyncio.TaskGroup() as group:
            waiting = [group.create_task(receive(*item)) for item in handles.items()]
            require(await request(client, "/bench/ready") == len(handles), "waiters not ready")
            started = time.perf_counter()
            ready = await request(client, f"/bench/emit/{state}", "POST")
        output[state] = dict(at=round(started - start, 5), ready=ready,
                             ms=[round((t.result() - started) * 1000, 3) for t in waiting])
    return output


def off_lock(lock):
    """Packages that are not what the old release pinned. The old Hub gets the folder that we import from."""
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name as canonical
    pins = [Requirement(line.rstrip(" \\")) for line in lock.read_text(encoding="utf-8").splitlines()
            if line[:1].isalpha() and "==" in line]
    found = {canonical(d.metadata["Name"]): d.version for d in distributions(path=[str(Path(httpx.__file__).parents[1])])}
    return [p.name for p in pins if (not p.marker or p.marker.evaluate())
            and found.get(canonical(p.name)) not in p.specifier]


class OldHub:
    """The released Python Hub 1.3.7, driven through the /bench routes of bench_fixture.py.

    The folder of the extension is the installed package. Its 94 files are checked against the
    pinned digest and copied for each round, so that this needs no Python source in the checkout.
    """
    runtime, engine, root, exe, server = "old", "generic", fixture.ROOT, Path(PYTHON), None

    def __init__(self, core, scenario):
        self.core, self.scenario = core, scenario
        digest = hashlib.sha256(core.read_bytes()).hexdigest()
        require(core.name == "hub_terminal_core.pyd" and digest == fixture.CORE_SHA256,
                "expected Hub 1.3.7 portable extension")
        self.identity = dict(core_sha256=digest, package=PAYLOAD)

    def launch(self, work, env):
        stage(self.core.parent, work / "legacy")
        env["HUB_PROFILES_PATH"] = str(work / "profiles.json")
        profile = dict(id="bench", name="bench", engine="generic", kind="tui", command=PYTHON,
                       args=[*fixture.FLAGS, SCRIPT, "engine"], task_mode="pty_input",
                       startup_delay_sec=0, enabled=True)
        (work / "profiles.json").write_text(json.dumps(dict(profiles=dict(bench=profile))))
        self.headers = {"x-bench": work.name}
        self.off_lock = off_lock(work / "legacy/requirements.lock")
        require(not self.off_lock or fixture.runtime()["python"] == "3.12.13", f"not the release's: {self.off_lock}")
        return ([PYTHON, *fixture.FLAGS, SCRIPT, "serve", str(work / "legacy" / self.core.name),
                 str(Path(httpx.__file__).parents[1])], env, 0)

    def begin(self, proc, resume):
        proc.stdin.write(b"start\n")
        proc.stdin.close()

    def address(self, line):
        self.server = json.loads(line)
        port = self.server.pop("port")
        require(self.server == fixture.runtime() | dict(flags=[1] * 4), "wrong interpreter")
        self.server["off_lock"] = self.off_lock
        return f"http://127.0.0.1:{port}", self.headers

    async def check(self, client, pid):
        await self.stats(client, pid)

    def stop(self, proc):
        pass  # The Job ends it.

    async def spawn(self, client, directory, index):
        body = dict(profile_id="bench", cwd=str(directory), extra_args=[str(index)])
        return (await request(client, "/api/sessions", "POST", json=body))["session"]["session_id"]

    async def ticket(self, client, sid):
        return (await request(client, f"/api/sessions/{sid}/terminal-ticket"))["url"], None

    async def stats(self, client, pid):
        stats = await request(client, "/bench/stats")
        require(stats.pop("pid") == pid, "wrong Hub")
        return stats

    async def drops(self, client):
        return (await request(client, "/bench/stats"))["drops"]

    async def close(self, client, sid):
        await request(client, f"/api/sessions/{sid}", "DELETE")

    async def notify(self, client, start):
        return await notifications(client, start)

    async def audit(self, client, output):
        pass


async def cycle(target, client, job, pid, work, cfg, diagnose):
    directory = work / f"cycle-{time.time_ns()}"
    directory.mkdir()
    (directory / "schedule.json").write_text(json.dumps(cfg))
    count = cfg["sessions"]
    consumers, tasks = [], []
    notification = None
    _, before = sample(job, pid, set())
    wrappers = set()
    spawn = time.perf_counter()
    try:
        for i in range(count):
            sid = await target.spawn(client, directory, i)
            consumer = load.Consumer(sid, None, asyncio.Event())
            consumers.append(consumer)
            tasks.append(asyncio.create_task(terminal(target, client, sid, consumer)))
        async with asyncio.timeout(20):
            while not all(c.replay_done and c.first_appearance == [0] and
                          (directory / f"ready-{i}").exists() for i, c in enumerate(consumers)):
                for task in tasks:
                    if task.done():
                        task.result()
                        raise RuntimeError("early socket close")
                await asyncio.sleep(.05)
        ready = [json.loads((directory / f"ready-{i}").read_text()) for i in range(count)]
        engines = {row.pop("pid") for row in ready}
        require(len(engines) == count and engines <= job_pids(job), "missing engines")
        expected = {k: cfg[k] for k in ("screen", "history", "sha256")} | fixture.runtime() | dict(flags=[1] * 4)
        require(all(row == expected for row in ready), "wrong engine configuration")
        if target.runtime == "rust" and engines:
            wrappers = find_wrappers(target, pid, engines)
        spawn = round(time.perf_counter() - spawn, 3)
        start = time.perf_counter() + 1
        (directory / "next").write_text(str(start))
        (directory / "next").rename(directory / "go")
        samples, threads = [], []
        previous = {}
        psutil.cpu_percent()  # prime the main thread's interval before the first sample
        for sec in range(0, cfg["seconds"] + 1, 3):
            await asyncio.sleep(max(0, start + sec - time.perf_counter()))
            host = psutil.cpu_percent()
            at, groups = await asyncio.to_thread(sample, job, pid, engines, wrappers, previous)
            total = job_cpu(job)
            if diagnose and sec in (0, cfg["seconds"]):
                threads.append(await asyncio.to_thread(thread_kinds, pid, previous[pid]))
            elapsed = at - start
            gap = elapsed - samples[-1]["at"] if samples else 3
            if abs(elapsed - sec) >= .5 or abs(gap - 3) >= .5:
                raise HostNoise(f"sampling delay at {sec}s: actual {elapsed:.4f}, gap {gap:.4f}, CPU {host}%")
            stats = await target.stats(client, pid)
            require(groups["hub"]["n"] == 1, "wrong Hub")
            sockets = sum(not t.done() for t in tasks)
            actual = [stats["sessions"], stats["active"], groups["engine"]["n"], sockets]
            if "core" in stats:  # hub.exe does not publish these.
                actual.append(stats["core"].get("alive", 0))
                require(not stats["drops"] and not stats["core"].get("panics"), "loss or core panic")
            require(set(actual) == {count},
                    f"at {elapsed:.2f}s expected {count}, sessions/active/engines/sockets/core={actual}")
            seen = sum(len(c.first_appearance) - 1 for c in consumers)
            samples.append(dict(at=round(elapsed, 4), received_at=round(time.perf_counter()-start, 4),
                                sockets=sockets, cpu_pct=host, seen=seen, job_cpu=total,
                                live_bytes=sum(c.bytes_live for c in consumers), **groups, **stats))
            if target.scenario in ("burst", "burst-agent") and sec == 3:
                notification = asyncio.create_task(target.notify(client, start))
        notify = await notification if notification else {}
        await asyncio.sleep(.25)
        times = []
        for i, c in enumerate(consumers):
            end = json.loads((directory / f"done-{i}").read_text())
            require(end["screen"] == SCREEN and len(end["times"]) == cfg["count"], "producer mismatch")
            times.append(end["times"])
            require(c.connects == 1 and c.first_appearance == list(range(cfg["count"] + 1)),
                    f"session {i} sequence mismatch ({len(c.first_appearance)-1}/{cfg['count']})")
        output = dict(spawn_s=spawn, before=before, samples=samples, notifications=notify,
                      observed=ready[:1], socket_dropped_bytes=await target.drops(client),
                      producer_s=times, duplicates=sum(c.duplicates for c in consumers),
                      live_bytes=sum(c.bytes_live for c in consumers), checked=count * cfg["count"])
    finally:
        if notification:
            tasks.append(notification)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if diagnose:
        output["threads"] = thread_delta(*threads)
    closing = time.perf_counter()
    for c in consumers:
        await target.close(client, c.session_id)
    await asyncio.sleep(2)
    after = await target.stats(client, pid)
    retired = after.get("core", {})
    require(after["sessions"] == retired.get("alive", 0) == 0, "sessions left")
    at, groups = sample(job, pid, engines, wrappers)
    output.update(recovery_s=round(at - closing, 3), after=groups, retired=retired)
    require(not groups["engine"]["n"] and not groups.get("wrapper", {}).get("n"), "engines left")
    await target.audit(client, output)
    return output


async def run(target, cfg, work, diagnose):
    job = load.JobTree()
    require(not job.error, job.error)
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "COMSPEC")}
    env["PATH"] = str(Path(env["SystemRoot"]) / "System32")
    for key in ("APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "HOME", "USERPROFILE", "HUB_DATA_DIR"):
        env[key] = str(work)
    args, env, flags = target.launch(work, env)
    proc = subprocess.Popen(args, cwd=work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            **hidden_window_kwargs(flags))
    try:
        require(job.assign(proc), job.error)
        target.begin(proc, psutil.Process(proc.pid).resume)
        base, headers = target.address(
            await asyncio.wait_for(asyncio.to_thread(proc.stdout.readline), 60))
        require(urlsplit(base).hostname == "127.0.0.1" and urlsplit(base).port not in load.LIVE_PORTS,
                "reserved port")
        async with httpx.AsyncClient(base_url=base, trust_env=False, headers=headers, timeout=30) as client:
            require(os.path.samefile(psutil.Process(proc.pid).exe(), target.exe), "wrong program")
            await target.check(client, proc.pid)
            rows = [await cycle(target, client, job, proc.pid, work, cfg, diagnose) for _ in range(cfg["cycles"])]
        target.stop(proc)
        return rows
    finally:
        try:
            owned = [psutil.Process(pid) for pid in job_pids(job) if psutil.pid_exists(pid)]
        finally:
            load.kernel32.CloseHandle(job.handle)
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
        proc.wait(10)
        proc.stdout.close()
        require(not psutil.wait_procs(owned, timeout=10)[1], "job cleanup failed")


def driver():
    """Which version of the workload and of its measurement made a round."""
    names = ("bench_fixture.py", "bench_rust.py", "bench_terminal.py", "fake_tui_engine.py", "load_terminal_core.py")
    data = b"".join(Path(SCRIPT).with_name(name).read_bytes().replace(b"\r\n", b"\n") for name in names)
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__, parents=[FOLDERS])
    side = parser.add_mutually_exclusive_group(required=True)
    side.add_argument("--core", type=Path, help="hub_terminal_core.pyd in the installed package of the old Hub 1.3.7")
    side.add_argument("--hub", type=Path, help="a release build of hub.exe, or any build with --smoke")
    parser.add_argument("--scenario", choices=sorted({n for names in fixture.NAMES.values() for n in names}),
                        nargs="+", help="default: all of this side. burst is the old Hub's, burst-agent the new one's")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--max-host-cpu", type=float,
                        help="opt into strict all-sample CPU ceiling (up to 25 percent)")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--diagnose", action="store_true",
                        help="also split the Hub's CPU and switches by thread name. Such a round is never a result")
    args = parser.parse_args()
    known = fixture.NAMES["rust" if args.hub else "old"]
    names = args.scenario or known
    path = (args.hub or args.core).resolve(strict=True)
    paired = args.max_host_cpu is None
    limit = 50 if paired else args.max_host_cpu
    require(args.rounds > 0 and (paired or 0 < limit <= fixture.MAX_HOST_CPU)
            and set(names) <= set(known), "invalid parameters")
    python = fixture.runtime()["python"]
    client = {name: sys.modules[name].__version__ for name in fixture.CLIENT}
    require(python in fixture.PYTHONS and sys.implementation.name == "cpython" and sys.maxsize > 2**32
            and client == fixture.CLIENT, f"unregistered runtime: {python}, {client}")
    require(args.core or args.smoke or path.parent.name != "debug", "measure a release build")

    def prepare():  # For every round, because a build may replace the file in between.
        return RustHub(path, PYTHON, name) if args.hub else OldHub(path, name)

    first = None
    for name in names:
        root = prepare().root
        root.mkdir(parents=True, exist_ok=True)
        i = rejected = 0
        while i < args.rounds:
            cfg = fixture.plan(name, args.smoke)
            quiet = 0
            while True:
                load_pct = psutil.cpu_percent(interval=3)
                free = psutil.virtual_memory().available // 2**20
                quiet = quiet + 1 if load_pct < limit and free > 8192 else 0
                if quiet == 2 or args.smoke and free > 8192:  # A smoke run measures nothing.
                    break
            print(name, i+1, "CPU%", load_pct, "available MiB", free, flush=True)
            target = prepare()
            digest = target.identity.get("hub_sha256") or target.identity["core_sha256"]
            first = first or digest
            require(digest == first, "another build appeared, start again")
            result = dict(scenario=name, config=cfg, **target.identity, driver_sha256=driver(),
                          diagnose=args.diagnose, python=python, packages=client,
                          host_mode="paired" if paired else "strict",
                          max_host_cpu=limit, cpu_pct=load_pct, free_mib=free)
            work = root / uuid.uuid4().hex
            work.mkdir()

            def save(kind):
                """One folder per build. What did not pass is kept too, or the choice of rounds is hidden."""
                if args.smoke:
                    return "SMOKE"
                out = root / digest[:12] / f"{kind}{name}-{time.time_ns()}.json"
                out.parent.mkdir(exist_ok=True)
                out.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
                return out.name

            try:
                try:
                    result["cycles"] = asyncio.run(run(target, cfg, work, args.diagnose))
                finally:
                    require(work.resolve() == work and work.parent == root, "unexpected scratch path")
                    shutil.rmtree(work)
                result.update(server=target.server, end_cpu_pct=psutil.cpu_percent(interval=3), leftovers=0)
                require(prepare().identity == target.identity, "the build changed during the round")
                summary = summarize(result, args.smoke)
            except HostNoise as exc:
                rejected += 1
                result["reason"] = str(exc)
                save("rejected-")
                print(name, "REJECT", exc, flush=True)
                if rejected >= 2:
                    raise
                continue
            except BaseException as exc:
                result["reason"] = type(exc).__name__
                save("failed-")
                raise
            rejected = 0
            i += 1
            print(save("diag-" if args.diagnose else ""), "PASS", json.dumps(summary), flush=True)
            if args.diagnose:
                print("THREADS", json.dumps([c["threads"] for c in result["cycles"]]), flush=True)


if __name__ == "__main__":
    main()
