"""Isolated Windows terminal baseline. See docs/rust-baseline.md for scenarios and units."""
import argparse
import asyncio
import ctypes
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import psutil
from websockets.asyncio.client import connect

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench_fixture as fixture
import load_terminal_core as load
from bench_report import HostNoise, summarize

ROOT = fixture.ROOT
PYTHON = sys._base_executable  # avoid a Windows venv redirector outside the Job
SCRIPT = str(Path(fixture.__file__).resolve())
SCREEN = [load.HUB_COLS, load.HUB_ROWS]


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def job_pids(job):
    # JobObjectBasicProcessIdList, including nested children (e.g. console hosts).
    buf = (ctypes.c_size_t * 1024)()
    if not load.kernel32.QueryInformationJobObject(ctypes.c_void_p(job.handle), 3, buf,
                                                  ctypes.sizeof(buf), None):
        raise ctypes.WinError()
    count = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint32))[1]
    return set(buf[1:1 + count])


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


def sample(job, hub, engines, previous=None):
    at = time.perf_counter()
    pids = job_pids(job)
    threads = thread_snapshot(pids)
    groups = {name: dict(n=0, cpu=0, rss=0, threads=0, read=0, write=0, switches=0)
              for name in ("hub", "aux", "engine")}
    for pid in pids:
        row = groups["hub" if pid == hub else "engine" if pid in engines else "aux"]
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


async def request(client, path, method="GET", **kwargs):
    response = await client.request(method, path, **kwargs)
    require(response.status_code == 200, f"{method} {path.split('/')[1]} HTTP {response.status_code}")
    return response.json()


async def terminal(client, sid, consumer):
    ticket = await request(client, f"/api/sessions/{sid}/terminal-ticket")
    addr = urlsplit(ticket["url"])
    require(addr.scheme == "ws" and addr.hostname == "127.0.0.1"
            and addr.port not in load.LIVE_PORTS, "invalid local socket")
    async with connect(ticket["url"], proxy=None, max_size=None, close_timeout=2,
                       ping_interval=None) as ws:
        consumer.connects += 1
        await ws.send(json.dumps(dict(type="resize", cols=SCREEN[0], rows=SCREEN[1])))
        async for message in ws:
            consumer.on_message(message)


async def notifications(client, start, sessions):
    handles = await request(client, "/bench/arm", "POST")
    require(set(handles) == sessions and len(set(handles.values())) == len(sessions), "wrong waiters")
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
            require(await request(client, "/bench/ready") == len(sessions), "waiters not ready")
            started = time.perf_counter()
            ready = await request(client, f"/bench/emit/{state}", "POST")
        output[state] = dict(at=round(started - start, 5), ready=ready,
                             ms=[round((t.result() - started) * 1000, 3) for t in waiting])
    return output


async def cycle(client, job, pid, work, cfg):
    directory = work / f"cycle-{time.time_ns()}"
    directory.mkdir()
    (directory / "schedule.json").write_text(json.dumps(cfg))
    count = cfg["sessions"]
    consumers, tasks = [], []
    notification = None
    _, before = sample(job, pid, set())
    spawn = time.perf_counter()
    try:
        for i in range(count):
            body = dict(profile_id="bench", cwd=str(directory), extra_args=[str(i)])
            sid = (await request(client, "/api/sessions", "POST", json=body))["session"]["session_id"]
            consumer = load.Consumer(sid, None, asyncio.Event())
            consumers.append(consumer)
            tasks.append(asyncio.create_task(terminal(client, sid, consumer)))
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
        expected = {k: cfg[k] for k in ("screen", "history", "sha256")}
        require(all(row == expected for row in ready), "wrong engine configuration")
        spawn = round(time.perf_counter() - spawn, 3)
        start = time.perf_counter() + 1
        (directory / "next").write_text(str(start))
        (directory / "next").rename(directory / "go")
        samples = []
        previous = {}
        psutil.cpu_percent()  # prime the main thread's interval before the first sample
        for sec in range(0, cfg["seconds"] + 1, 3):
            await asyncio.sleep(max(0, start + sec - time.perf_counter()))
            host = psutil.cpu_percent()
            at, groups = await asyncio.to_thread(sample, job, pid, engines, previous)
            elapsed = at - start
            gap = elapsed - samples[-1]["at"] if samples else 3
            if abs(elapsed - sec) >= .5 or abs(gap - 3) >= .5:
                raise HostNoise(f"sampling delay at {sec}s: actual {elapsed:.4f}, gap {gap:.4f}, CPU {host}%")
            stats = await request(client, "/bench/stats")
            require(stats.pop("pid") == pid and groups["hub"]["n"] == 1, "wrong Hub")
            sockets = sum(not t.done() for t in tasks)
            actual = (stats["sessions"], stats["active"], groups["engine"]["n"],
                      stats["core"].get("alive", 0), sockets)
            require(actual == (count,) * 5,
                    f"at {elapsed:.2f}s expected {count}, sessions/active/engines/core/sockets={actual}")
            require(not stats["drops"] and not stats["core"].get("panics"), "loss or core panic")
            seen = sum(len(c.first_appearance) - 1 for c in consumers)
            samples.append(dict(at=round(elapsed, 4), received_at=round(time.perf_counter()-start, 4),
                                sockets=sockets, cpu_pct=host, seen=seen, **groups, **stats))
            if cfg["name"] == "burst" and sec == 3:
                notification = asyncio.create_task(notifications(client, start, {c.session_id for c in consumers}))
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
                      producer_s=times, duplicates=sum(c.duplicates for c in consumers),
                      live_bytes=sum(c.bytes_live for c in consumers), checked=count * cfg["count"])
    finally:
        if notification:
            tasks.append(notification)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    closing = time.perf_counter()
    for c in consumers:
        await request(client, f"/api/sessions/{c.session_id}", "DELETE")
    await asyncio.sleep(2)
    after = await request(client, "/bench/stats")
    require(after["sessions"] == after["core"].get("alive", 0) == 0, "sessions left")
    at, groups = sample(job, pid, engines)
    output.update(recovery_s=round(at - closing, 3), after=groups, retired=after["core"])
    require(not groups["engine"]["n"], "engines left")
    return output


async def run(core, cfg, work):
    job = load.JobTree()
    require(not job.error, job.error)
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "COMSPEC")}
    env["PATH"] = str(Path(env["SystemRoot"]) / "System32")
    for key in ("APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "HOME", "USERPROFILE", "HUB_DATA_DIR"):
        env[key] = str(work)
    env["HUB_PROFILES_PATH"] = str(work / "profiles.json")
    profile = dict(id="bench", name="bench", engine="generic", kind="tui", command=PYTHON,
                   args=["-I", "-B", "-S", SCRIPT, "engine"], task_mode="pty_input",
                   startup_delay_sec=0, enabled=True)
    (work / "profiles.json").write_text(json.dumps(dict(profiles=dict(bench=profile))))
    args = [PYTHON, "-I", "-B", "-S", SCRIPT, "serve", str(core), str(Path(httpx.__file__).parents[1])]
    proc = subprocess.Popen(args, cwd=work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            **load.hidden_window_kwargs())
    try:
        require(job.assign(proc), job.error)
        proc.stdin.write(b"start\n")
        proc.stdin.close()
        port = int(await asyncio.wait_for(asyncio.to_thread(proc.stdout.readline), 60))
        require(port not in load.LIVE_PORTS and port > 0, "reserved port")
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False,
                                     headers={"x-bench": work.name}, timeout=30) as client:
            require((await request(client, "/bench/stats"))["pid"] == proc.pid, "wrong PID")
            return [await cycle(client, job, proc.pid, work, cfg) for _ in range(cfg["cycles"])]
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--scenario", choices=fixture.SCENARIOS, nargs="+", default=list(fixture.SCENARIOS))
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--max-host-cpu", type=float,
                        help="opt into strict all-sample CPU ceiling (up to 25 percent)")
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    core = args.core.resolve(strict=True)
    paired = args.max_host_cpu is None
    limit = 50 if paired else args.max_host_cpu
    require(core.name == "hub_terminal_core.pyd" and args.rounds > 0
            and (paired or 0 < limit <= fixture.MAX_HOST_CPU), "invalid parameters")
    digest = hashlib.sha256(core.read_bytes()).hexdigest()
    require(digest == fixture.CORE_SHA256, "expected Hub 1.3.7 portable extension")
    ROOT.mkdir(parents=True, exist_ok=True)
    for name in args.scenario:
        i = rejected = 0
        while i < args.rounds:
            cfg = fixture.plan(name, args.smoke)
            quiet = 0
            while True:
                load_pct = psutil.cpu_percent(interval=3)
                free = psutil.virtual_memory().available // 2**20
                quiet = quiet + 1 if load_pct < limit and free > 8192 else 0
                if quiet == 2:
                    break
            print(name, i+1, "CPU%", load_pct, "available MiB", free, flush=True)
            work = ROOT / uuid.uuid4().hex
            work.mkdir()
            try:
                try:
                    rows = asyncio.run(run(core, cfg, work))
                finally:
                    require(work.resolve() == work and work.parent == ROOT, "unexpected scratch path")
                    shutil.rmtree(work)
                result = dict(config=cfg, cycles=rows, core_sha256=digest, python=sys.version.split()[0],
                              host_mode="paired" if paired else "strict",
                              max_host_cpu=limit, cpu_pct=load_pct, free_mib=free,
                              end_cpu_pct=psutil.cpu_percent(interval=3), leftovers=0)
                summary = summarize(result, args.smoke)
            except HostNoise as exc:
                rejected += 1
                print(name, "REJECT", exc, flush=True)
                if rejected >= 2:
                    raise
                continue
            rejected = 0
            i += 1
            if not args.smoke:
                out = ROOT / f"{name}-{time.time_ns()}.json"
                out.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
            print("SMOKE" if args.smoke else out.name, "PASS", json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
