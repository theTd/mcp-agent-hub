"""Idle-only auto-recycle of Doubao's shared `doubao.exe --type=service`, entirely offline.

Process control is a fake (or a stub `kernel32`), the native logs are synthetic files under a temp
`LOCALAPPDATA`, and the terminal is `FakeTerminal`: nothing here touches a live hub or `doubao.exe`.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from ctypes import wintypes
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from doubao_recovery import RECOVERY_CONTINUATION_PROMPT
from doubao_service_recycle import (
    PS_LIST_SCRIPT,
    DoubaoProcess,
    DoubaoServiceRecycler,
    RecycleBreaker,
    RecycleSettings,
    WindowsDoubaoProcessOps,
    classify_doubao_processes,
    is_internal_helper_command_line,
    is_service_command_line,
    parse_process_json,
)
from doubao_session_record import parse_doubao_dispatch_lifecycle_row
import session_manager
from fake_terminal_core import FakeTerminal
from session_manager import AgentSession, HubSessionManager
from subprocess_no_window import CREATE_NO_WINDOW

COMPOSER = "❯  Ask Doubao to do anything"


def lifecycle_row(stamp: datetime, stage: str, reason: str = "ws closed", worker: str = "w1") -> bytes:
    body = json.dumps({"eventName": "cli_dispatch_lifecycle", "stage": stage, "reason": reason, "worker": worker})
    return (f"[86244:1:{stamp.strftime('%m%d/%H%M%S.%f')[:-3]}:INFO:x.cc:1] [cli-chat] {body}\n").encode()


def lifecycle_event(stamp: datetime, stage: str, **kw):
    return parse_doubao_dispatch_lifecycle_row(lifecycle_row(stamp, stage, **kw), year=stamp.year)


class FakeOps:
    """`list_processes` / `terminate` / `is_alive` over a scripted process table."""

    def __init__(self, procs, *, dies=True):
        self.procs, self.alive, self.dies = list(procs), {p.pid for p in procs}, dies
        self.terminated, self.on_list, self.on_terminate = [], None, None

    def list_processes(self):
        if self.on_list:
            self.on_list()
        return [p for p in self.procs if p.pid in self.alive]

    def terminate(self, proc):
        self.terminated.append(proc.pid)
        if self.on_terminate:
            self.on_terminate(proc)
        if self.dies:  # its helper processes go with it
            self.alive -= {proc.pid} | {p.pid for p in self.procs if p.ppid == proc.pid}
        return True

    def is_alive(self, proc):
        return proc.pid in self.alive


# ---------------------------------------------------------------------------------------------
# Pure building blocks
# ---------------------------------------------------------------------------------------------

ROOT = r"C:\Users\u\AppData\Local\doubao_cli"
EXE = ROOT + r"\app\current\doubao.exe"


class BuildingBlockTests(unittest.TestCase):
    def test_breaker_counts_a_rolling_window(self):
        now = [1000.0]
        breaker = RecycleBreaker(2, 600.0, clock=lambda: now[0])
        self.assertTrue(breaker.allow())
        breaker.record()
        now[0] += 100
        breaker.record()
        self.assertFalse(breaker.allow())
        now[0] += 501  # the first strike left the window
        self.assertTrue(breaker.allow())

    def test_settings_defaults_and_switches(self):
        with patch.dict(os.environ, {}, clear=False):
            for key in [k for k in os.environ if k.startswith("HUB_DOUBAO_AUTO_RECYCLE")]:
                os.environ.pop(key)
            s = RecycleSettings.from_env()
        self.assertEqual((s.enabled, s.max_per_window, s.window_sec, s.objective_trigger_sec, s.step0_enabled),
                         (True, 2, 600.0, 180.0, True))
        self.assertEqual((s.kill_wait_sec, s.kill_poll_sec, s.inspect_timeout_sec), (5.0, 0.1, 10.0))
        with patch.dict(os.environ, {"HUB_DOUBAO_AUTO_RECYCLE_SERVICE": "off",
                                     "HUB_DOUBAO_AUTO_RECYCLE_STEP0_ENABLED": "disabled",
                                     "HUB_DOUBAO_AUTO_RECYCLE_MAX_PER_WINDOW": "5"}):
            s = RecycleSettings.from_env()
        self.assertEqual((s.enabled, s.step0_enabled, s.max_per_window), (False, False, 5))
        for raw, expected in (("inf", 2), ("nan", 2), ("-3", 2), ("0.5", 1)):  # finite, positive, >= 1
            with patch.dict(os.environ, {"HUB_DOUBAO_AUTO_RECYCLE_MAX_PER_WINDOW": raw,
                                         "HUB_DOUBAO_AUTO_RECYCLE_WINDOW_SEC": raw}):
                s = RecycleSettings.from_env()
            self.assertEqual(s.max_per_window, expected, raw)
            self.assertTrue(0 < s.window_sec < float("inf"), raw)

    def test_service_tokens_are_quote_aware(self):
        yes = [f'"{EXE}" --type=service', f'"{EXE}" --TYPE service --x', f'{EXE} -a "b c" --type=service']
        no = [f'"{EXE}" -C E:\\w "please run --type=service"', f'"{EXE}" "--type service"',
              f'"{EXE}" --type=services', f'"{EXE}" -p "a \\" --type=service \\" b"', f'"{EXE} --type=service"']
        for line in yes:
            self.assertTrue(is_service_command_line(line), line)
        for line in no:
            self.assertFalse(is_service_command_line(line), line)

    def test_classification_fails_closed(self):
        procs = [
            DoubaoProcess(10, 1, EXE, f'"{EXE}" --type=service'),            # the service
            DoubaoProcess(11, 10, EXE, f'"{EXE}" --type=renderer'),          # its helper child
            DoubaoProcess(20, 900, EXE, f'"{EXE}" -C E:\\w'),               # hub client (pid 900 = hub)
            DoubaoProcess(21, 20, EXE, f'"{EXE}" --worker'),                 # hub client's child
            DoubaoProcess(30, 1, r"C:\Program Files\Doubao\Doubao.exe", "Doubao.exe"),  # desktop app
            DoubaoProcess(40, 1, "", ""),                                     # unreadable/elevated
            DoubaoProcess(41, 900, "", ""),                                   # unreadable but hub-owned
            DoubaoProcess(50, 1, EXE, f'"{EXE}" -C E:\\other'),             # someone else's CLI
            DoubaoProcess(900, 1, EXE, f'"{EXE}" --type=service'),           # a hub pid is never a service
            DoubaoProcess(60, 1, EXE.replace("doubao.exe", "helper.exe"), "x --type=service"),  # not doubao.exe
        ]
        result = classify_doubao_processes(procs, install_roots=[ROOT], hub_pids=[900])
        self.assertEqual([p.pid for p in result.service], [10])
        self.assertEqual(result.service_children, [11])
        self.assertEqual(sorted(result.hub_clients), [20, 21, 41, 900])
        self.assertEqual(sorted(result.ignored_pids), [30, 60])
        self.assertEqual(sorted(result.external_pids), [40, 50])

    def test_internal_helper_tokens_are_quote_aware(self):
        yes = [f'"{EXE}" --type=crashpad-handler --no-periodic-tasks --monitor-directory=C:\\x',
               f'"{EXE}" --TYPE Crashpad-Handler', f'"{EXE}" --type gpu-process',
               f'"{EXE}" -a "b c" --type=utility --x', f'"{EXE}" --type=sandbox-helper']
        no = [f'"{EXE}" -p "check --type=crashpad-handler"', f'"{EXE}" -p "run --type gpu-process"',
              f'"{EXE}" --type=rendererz', f'"{EXE}" --type=services', f'"{EXE}" "--type gpu-process"',
              f'"{EXE} --type=crashpad-handler"', f'"{EXE}" --type', f'"{EXE}" --type=zygote-win']
        for line in yes:
            self.assertTrue(is_internal_helper_command_line(line), line)
        for line in no:
            self.assertFalse(is_internal_helper_command_line(line), line)

    def test_sibling_internal_helpers_join_service_children_but_quoted_prompts_stay_external(self):
        dead_launcher = 71144  # crashpad-handler and --type=service share this already-exited ppid
        procs = [
            DoubaoProcess(10, dead_launcher, EXE, f'"{EXE}" --type=service'),
            DoubaoProcess(12, dead_launcher, EXE,
                          f'"{EXE}" --type=crashpad-handler --no-periodic-tasks --monitor-directory="C:\\x"'),
            DoubaoProcess(13, dead_launcher, EXE, f'"{EXE}" --type gpu-process'),
            DoubaoProcess(14, dead_launcher, EXE, f'"{EXE}" --type=utility --utility-sub-type=x'),
            DoubaoProcess(50, dead_launcher, EXE, f'"{EXE}" -p "fix --type=crashpad-handler"'),
            DoubaoProcess(51, dead_launcher, EXE, f'"{EXE}" -p "run --type gpu-process"'),
            DoubaoProcess(52, dead_launcher, EXE, f'"{EXE}" --type=not-a-helper'),
        ]
        result = classify_doubao_processes(procs, install_roots=[ROOT], hub_pids=[900])
        self.assertEqual([p.pid for p in result.service], [10])
        self.assertEqual(result.service_children, [12, 13, 14])
        self.assertEqual(result.external_pids, [50, 51, 52])

    def test_process_json_shapes_and_strict_utf8(self):
        path = "C:\\Users\\测试用户\\AppData\\Local\\doubao_cli\\app\\current\\doubao.exe"
        row = {"ProcessId": 7, "ParentProcessId": 1, "ExecutablePath": path,
               "CommandLine": "x --type=service", "CreationFileTime": 133}
        one = parse_process_json(json.dumps(row, ensure_ascii=False).encode("utf-8"))
        self.assertEqual((one[0].exe, one[0].creation_filetime), (path, 133))
        self.assertEqual(len(parse_process_json(json.dumps([row, row]).encode())), 2)
        self.assertEqual(parse_process_json(b"  \r\n"), [])
        with self.assertRaises(UnicodeDecodeError):  # a gb2312 console page never parses silently
            parse_process_json(json.dumps(row, ensure_ascii=False).encode("gb2312"))

    def test_list_processes_runs_hidden_powershell_with_forced_utf8(self):
        seen = {}

        def run(argv, **kwargs):
            seen.update(argv=argv, kwargs=kwargs)
            return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

        ops = WindowsDoubaoProcessOps(StubKernel32(), run=run)
        self.assertEqual(ops.list_processes(), [])
        script = base64.b64decode(seen["argv"][-1]).decode("utf-16-le")
        self.assertEqual(script, PS_LIST_SCRIPT)
        self.assertTrue(script.startswith("$ProgressPreference='SilentlyContinue';$ErrorActionPreference='Stop';"
                                          "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);"
                                          "$OutputEncoding=[System.Text.UTF8Encoding]::new($false);"))
        self.assertIn("CreationFileTime", script)
        self.assertTrue(seen["kwargs"]["creationflags"] & CREATE_NO_WINDOW)
        self.assertEqual(seen["kwargs"]["timeout"], 10.0)

    def test_ps_list_script_fails_closed_and_silences_progress(self):
        self.assertIn("$ErrorActionPreference='Stop'", PS_LIST_SCRIPT)
        self.assertIn("$ProgressPreference='SilentlyContinue'", PS_LIST_SCRIPT)
        self.assertTrue(PS_LIST_SCRIPT.startswith("$ProgressPreference='SilentlyContinue';"
                                                  "$ErrorActionPreference='Stop';"))

    @unittest.skipUnless(os.name == "nt" and shutil.which("powershell.exe"), "Windows PowerShell only")
    def test_real_powershell_roundtrips_a_non_ascii_path(self):
        path = "C:\\Users\\测试用户\\AppData\\Local\\doubao_cli\\app\\current\\doubao.exe"
        prefix = PS_LIST_SCRIPT.split("Get-CimInstance")[0]
        synthetic = (prefix + "[pscustomobject]@{ProcessId=4242;ParentProcessId=1;ExecutablePath='" + path
                     + "';CommandLine='x --type=service';CreationFileTime=133} | ConvertTo-Json -Compress")

        def run(argv, **kwargs):  # the real hidden PowerShell, fed a synthetic row instead of CIM
            argv = argv[:-1] + [base64.b64encode(synthetic.encode("utf-16-le")).decode("ascii")]
            return subprocess.run(argv, **kwargs)

        procs = WindowsDoubaoProcessOps(StubKernel32(), run=run, timeout_sec=60).list_processes()
        self.assertEqual([(p.pid, p.exe) for p in procs], [(4242, path)])


class StubKernel32:
    """Plain functions, so `argtypes`/`restype` can be set and inspected like ctypes functions."""

    def __init__(self, *, image=EXE, created=1_000_000, wait=0, open_ok=True, last_error=87):
        self.image, self.created, self.wait, self.open_ok, self.last_error = image, created, wait, open_ok, last_error
        self.terminated, self.closed = [], 0

        def OpenProcess(access, inherit, pid):
            return 0x1234 if self.open_ok else 0

        def QueryFullProcessImageNameW(handle, flags, buf, size):
            buf.value = self.image
            size.contents.value = len(self.image)
            return 1

        def GetProcessTimes(handle, created, exited, kernel, user):
            created.contents.dwLowDateTime = self.created & 0xFFFFFFFF
            created.contents.dwHighDateTime = self.created >> 32
            return 1

        def TerminateProcess(handle, code):
            self.terminated.append(handle)
            return 1

        def WaitForSingleObject(handle, ms):
            return self.wait

        def CloseHandle(handle):
            self.closed += 1
            return 1

        for fn in (OpenProcess, QueryFullProcessImageNameW, GetProcessTimes, TerminateProcess,
                   WaitForSingleObject, CloseHandle):
            setattr(self, fn.__name__, fn)


class WindowsOpsTests(unittest.TestCase):
    def ops(self, **kw):
        k = StubKernel32(**kw)
        return k, WindowsDoubaoProcessOps(k, get_last_error=lambda: k.last_error, run=None)

    def test_signatures_are_64_bit_safe(self):
        k, _ = self.ops()
        self.assertIs(k.OpenProcess.restype, wintypes.HANDLE)
        self.assertEqual(ctypes.sizeof(wintypes.HANDLE), ctypes.sizeof(ctypes.c_void_p))
        self.assertEqual(k.OpenProcess.argtypes, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD])
        self.assertEqual(k.TerminateProcess.argtypes, [wintypes.HANDLE, wintypes.UINT])
        self.assertEqual(k.WaitForSingleObject.argtypes, [wintypes.HANDLE, wintypes.DWORD])
        self.assertEqual(k.WaitForSingleObject.restype, wintypes.DWORD)
        self.assertEqual(k.CloseHandle.argtypes, [wintypes.HANDLE])
        self.assertEqual(k.GetProcessTimes.argtypes[0], wintypes.HANDLE)
        self.assertEqual(len(k.GetProcessTimes.argtypes), 5)
        self.assertEqual(k.QueryFullProcessImageNameW.argtypes[2], wintypes.LPWSTR)

    def test_terminate_checks_image_and_creation_time(self):
        proc = DoubaoProcess(10, 1, EXE, "x --type=service", creation_filetime=1_000_000)
        k, ops = self.ops()
        self.assertTrue(ops.terminate(proc))
        self.assertEqual(len(k.terminated), 1)
        self.assertTrue(ops.terminate(DoubaoProcess(10, 1, EXE, "", creation_filetime=1_050_000)))  # 5 ms
        for bad in (DoubaoProcess(10, 1, "", ""),                                   # unreadable image
                    DoubaoProcess(10, 1, EXE.replace("doubao_cli", "other"), ""),   # another image
                    DoubaoProcess(10, 1, EXE, "", creation_filetime=1_200_000),     # PID reused (20 ms)
                    DoubaoProcess(10, 1, EXE, "", creation_filetime=None)):         # reuse not ruled out
            k, ops = self.ops()
            self.assertFalse(ops.terminate(bad), bad)
            self.assertEqual(k.terminated, [])

    def test_terminate_matches_image_through_a_junction_and_rejects_a_different_realpath(self):
        canonical = r"E:\AppData\Local\doubao_cli\app\current\doubao.exe"  # Win32 image vs WMI junction path
        proc = DoubaoProcess(10, 1, EXE, "x --type=service", creation_filetime=1_000_000)
        k, ops = self.ops(image=canonical)
        with patch("doubao_service_recycle.os.path.realpath", side_effect=lambda p: canonical):
            self.assertTrue(ops.terminate(proc))
        self.assertEqual(len(k.terminated), 1)
        k, ops = self.ops(image=canonical)
        with patch("doubao_service_recycle.os.path.realpath", side_effect=lambda p: p):
            self.assertFalse(ops.terminate(proc))
        self.assertEqual(k.terminated, [])
        k, ops = self.ops(image="")
        with patch("doubao_service_recycle.os.path.realpath", side_effect=OSError("gone")):
            self.assertFalse(ops.terminate(proc))
        self.assertEqual(k.terminated, [])

    def test_is_alive_fails_closed(self):
        self.assertFalse(self.ops(wait=0)[1].is_alive(10))             # WAIT_OBJECT_0: gone
        self.assertTrue(self.ops(wait=0x102)[1].is_alive(10))          # WAIT_TIMEOUT
        self.assertTrue(self.ops(wait=0xFFFFFFFF)[1].is_alive(10))     # WAIT_FAILED
        self.assertFalse(self.ops(open_ok=False, last_error=87)[1].is_alive(10))  # no such pid
        self.assertTrue(self.ops(open_ok=False, last_error=5)[1].is_alive(10))    # access denied
        reused = DoubaoProcess(10, 1, EXE, "", creation_filetime=5_000_000)
        self.assertFalse(self.ops(wait=0x102)[1].is_alive(reused))     # same pid, newer process


class RecyclerTests(unittest.IsolatedAsyncioTestCase):
    async def test_terminate_and_wait_checks_abort_before_every_kill(self):
        procs = [DoubaoProcess(1, 0, EXE, ""), DoubaoProcess(2, 0, EXE, "")]
        ops = FakeOps(procs)
        recycler = DoubaoServiceRecycler(RecycleSettings(kill_wait_sec=0.2, kill_poll_sec=0.01), ops)
        self.assertFalse(await recycler.terminate_and_wait(procs, abort=lambda: True))
        self.assertEqual(ops.terminated, [])
        stop = []
        ops.on_terminate = lambda proc: stop.append(proc)
        self.assertFalse(await recycler.terminate_and_wait(procs, abort=lambda: bool(stop)))
        self.assertEqual(ops.terminated, [1])
        ops2 = FakeOps(procs, dies=False)
        recycler.process_ops = ops2
        self.assertFalse(await recycler.terminate_and_wait(procs, abort=lambda: False))  # timeout

    async def test_recycled_keys_are_bounded(self):
        recycler = DoubaoServiceRecycler(RecycleSettings())
        for n in range(40):
            recycler.mark_recycled(("k", n))
        self.assertFalse(recycler.is_recycled(("k", 0)))
        self.assertTrue(recycler.is_recycled(("k", 39)))
        self.assertFalse(recycler.active)  # no ops installed: read-only


# ---------------------------------------------------------------------------------------------
# The hub
# ---------------------------------------------------------------------------------------------

class RecycleHubCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="hub-doubao-recycle-")
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "LOCALAPPDATA": str(self.root / "local"),
            "HUB_DOUBAO_AUTO_RECOVERY": "1", "HUB_DOUBAO_AUTO_RECOVERY_MAX_ATTEMPTS": "3",
            "HUB_DOUBAO_AUTO_RECOVERY_BACKOFF_SEC": "0,0,0", "HUB_DOUBAO_AUTO_RECOVERY_SPAWN_GAP_SEC": "0",
            "HUB_DOUBAO_AUTO_RECOVERY_SERVICE_READY_WAIT_SEC": "0.2",
        })
        self.env.start()
        self.data_root = self.root / "local" / "doubao_cli"
        self.exe = self.data_root / "app" / "current" / "doubao.exe"
        self.exe.parent.mkdir(parents=True)
        self.exe.write_bytes(b"")
        (self.root / "profiles.json").write_text('{"profiles":{}}', encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(self.root / "profiles.json", base_dir=Path(__file__).parent,
                                         data_dir=self.root)
        self.fake = FakeTerminal()
        self.hub.core = self.fake
        await self.hub.start()
        self.finder = patch("session_manager.find_doubao_session_by_marker", return_value=None)
        self.finder.start()
        self.service = DoubaoProcess(7001, 1, str(self.exe), f'"{self.exe}" --type=service', 1)
        self.helper = DoubaoProcess(7002, 7001, str(self.exe), f'"{self.exe}" --type=gpu', 2)
        self.ops = FakeOps([self.service, self.helper])
        self.use_recycler()

    def use_recycler(self, **settings):
        base = dict(kill_wait_sec=0.3, kill_poll_sec=0.01)
        base.update(settings)
        self.hub.doubao_service_recycler = DoubaoServiceRecycler(RecycleSettings(**base), self.ops)

    async def asyncTearDown(self):
        self.hub._recovery_frozen = True
        for task in list(self.hub._recovery_tasks.values()):
            task.cancel()
        await asyncio.gather(*list(self.hub._recovery_tasks.values()), return_exceptions=True)
        self.finder.stop()
        await self.hub.archive_all_sessions_on_shutdown(planned=False)
        self.env.stop()
        self.temp.cleanup()

    def session(self, sid: str, status: str = "running", *, steps: int = 0, cid: str = "") -> AgentSession:
        sess = AgentSession(sid, "doubao", "doubao", "tui", "Doubao recycle", str(self.root),
                            "unused", [], core=self.fake, on_exit_cb=self.hub._exit_callback)
        sess.engine, sess.status, sess.step_count = "doubao", status, steps
        sess.wait_handle = f"wait-{sid}"
        sess.last_task = "整理日志"
        sess.last_injection = {"mode": "startup_task", "ok": True, "reason": "submitted"}
        sess.conversation_ref = {"session_id": cid, "cwd": str(self.root)} if cid else {}
        sess.profile_snapshot = {
            "profile_id": "doubao", "engine": "doubao", "kind": "tui", "command": "cmd.exe", "args": [],
            "cwd": str(self.root), "task_mode": "pty_input", "submit_key": "\r",
            "initial_prompt": f"整理日志\n\n[Hub Session: session_id={sid}]", "env": {}, "mcp_servers": {},
        }
        self.fake.spawn(sid, ["fixture"])
        self.fake.set_screen(sid, COMPOSER)
        sess._loop = asyncio.get_running_loop()
        self.hub._wire_session_slot_hook(sess)
        self.hub.sessions[sid] = sess
        self.hub._on_core_tick()
        return sess

    def successor(self, sid, record):
        """The object a recovery's resume/respawn would install under the same id."""
        new = AgentSession(sid, "doubao", "doubao", "tui", "Doubao recycle", str(self.root), "unused", [],
                           core=self.fake)
        new.engine, new.status = "doubao", "running"
        new.profile_snapshot = dict(record.get("profile_snapshot") or {})
        new.turn_id = str(record.get("turn_id") or new.turn_id)
        self.hub.sessions[sid] = new
        return new

    def degrade(self, stamp: datetime | None = None) -> dict:
        event = lifecycle_event(stamp or datetime.now(), "failed")
        self.hub._apply_doubao_dispatch_lifecycle_event(None, event, poke=False)
        return event

    def events(self, sid: str, *kinds: str) -> list:
        return [e for e in self.hub.worker_events if e.get("session_id") == sid
                and (not kinds or e.get("type") in kinds)]

    async def until(self, condition, timeout: float = 8.0):
        """Wait for `condition`, pumping the fake core the way the hub's tick loop would."""
        async with asyncio.timeout(timeout):
            while not condition():
                self.hub._on_core_tick()
                await asyncio.sleep(0.02)


class IdleRecycleTests(RecycleHubCase):
    async def test_prelaunch_recycle_kills_only_the_service_and_dedups_the_incident(self):
        stamp = datetime.now() - timedelta(seconds=30)
        log = self.data_root / "logs" / "native" / f"doubao-{stamp:%Y%m%d}.log"
        log.parent.mkdir(parents=True)
        log.write_bytes(lifecycle_row(stamp, "failed"))
        self.assertEqual(await self.hub._doubao_prelaunch_recycle("spawn"), "recycled")
        self.assertEqual(self.ops.terminated, [self.service.pid])  # never the helper child
        self.assertEqual(self.hub.doubao_dispatch_degraded, {})
        # A lagging watcher re-reading the same row never resurrects the incident.
        self.hub._apply_doubao_dispatch_lifecycle_event(None, lifecycle_event(stamp, "failed"))
        self.assertEqual(self.hub.doubao_dispatch_degraded, {})
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "idle")
        # The service is gone now: a fresh incident finds nothing to kill and clears itself.
        self.degrade(datetime.now() + timedelta(seconds=1))
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "service_absent")
        self.assertEqual(self.hub.doubao_dispatch_degraded, {})

    async def test_prelaunch_poll_reads_across_midnight(self):
        today = datetime.now().replace(hour=0, minute=1, second=0, microsecond=0)
        before = today - timedelta(seconds=90)
        log = self.data_root / "logs" / "native" / f"doubao-{before:%Y%m%d}.log"
        log.parent.mkdir(parents=True)
        log.write_bytes(lifecycle_row(before, "stopped"))
        await self.hub._doubao_prelaunch_poll(now=today.timestamp())
        self.assertTrue(self.hub.doubao_dispatch_degraded.get("degraded"))
        self.assertEqual(self.hub.doubao_dispatch_degraded["stage"], "stopped")

    async def test_ready_clears_both_triggers_and_an_older_ready_never_does(self):
        stamp = datetime.now()
        self.degrade(stamp)
        self.hub._apply_doubao_dispatch_lifecycle_event(None, lifecycle_event(stamp - timedelta(seconds=5), "ready"))
        self.assertTrue(self.hub.doubao_dispatch_degraded.get("degraded"))
        sess = self.session("db-obj")
        self.hub._doubao_objective_incident = ("objective_180s", sess.session_id, sess.turn_id)
        self.hub._apply_doubao_dispatch_lifecycle_event(None, lifecycle_event(stamp + timedelta(seconds=1), "ready"))
        self.assertEqual(self.hub.doubao_dispatch_degraded, {})
        self.assertIsNone(self.hub._doubao_objective_incident)
        self.hub._apply_doubao_dispatch_lifecycle_event(None, lifecycle_event(stamp, "failed"))
        self.assertEqual(self.hub.doubao_dispatch_degraded, {})  # older than ready
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "idle")
        self.assertEqual(self.ops.terminated, [])

    async def test_an_external_client_or_a_failed_inspection_blocks_every_kill(self):
        self.ops.procs.append(DoubaoProcess(7100, 1, str(self.exe), f'"{self.exe}" -C E:\\elsewhere'))
        self.ops.alive.add(7100)
        self.degrade()
        with self.assertLogs("mcp-agent-hub.session_manager", "WARNING") as logs:
            self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "external_blocked")
        self.assertIn("7100", "\n".join(logs.output))
        self.ops.on_list = lambda: (_ for _ in ()).throw(OSError("cim failed"))
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "external_blocked")
        self.assertEqual(self.ops.terminated, [])
        self.assertTrue(self.hub.doubao_dispatch_degraded.get("degraded"))

    async def test_a_desktop_doubao_is_ignored(self):
        desktop = Path(self.root / "Program Files" / "Doubao" / "Doubao.exe")
        self.ops.procs.append(DoubaoProcess(7200, 1, str(desktop), "Doubao.exe"))
        self.ops.alive.add(7200)
        self.degrade()
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "recycled")
        self.assertEqual(self.ops.terminated, [self.service.pid])


class SilentCloseTests(RecycleHubCase):
    async def test_an_idle_completed_tui_closes_silently_and_stays_completed(self):
        sess = self.session("db-done", "completed", steps=2, cid="conv-done")
        sess.completion_reported = True
        sess.set_final_response("交付完成：见 out.csv", "turn_completed")
        self.fake.set_screen(sess.session_id, "◆ 交付完成：见 out.csv\n" + COMPOSER)
        await self.hub.persist_session(sess)
        self.degrade()
        self.assertEqual(await self.hub._try_recycle_doubao_service("turn_completed"), "recycled")
        self.assertEqual(self.ops.terminated, [self.service.pid])
        await self.until(lambda: sess.session_id not in self.hub._exit_tasks)
        self.assertEqual((sess.status, sess.end_reason), ("completed", "exited"))
        self.assertTrue(sess.resumable)
        self.assertEqual(sess.final_response, "交付完成：见 out.csv")
        self.assertEqual(self.events(sess.session_id, "crashed", "exited", "auto_recovery"), [])
        record = await self.hub.db.get_session_record(sess.session_id)
        self.assertEqual(record["status"], "completed")
        self.assertIn("交付完成", record.get("scrollback_text") or "")
        # A code learned after the death record still never turns it into a crash.
        self.fake.late_code(sess.session_id, 1)
        self.hub._on_core_tick()
        self.assertEqual((sess.status, sess.end_reason), ("completed", "exited"))
        self.assertEqual(self.events(sess.session_id, "crashed", "exited"), [])


class BusyTests(RecycleHubCase):
    async def test_work_in_progress_answers_busy_without_waiting_or_killing(self):
        cases = {
            "step": dict(steps=1),
            "card": dict(card=True),
            "trajectory": dict(trajectory=True),
        }
        self.degrade()
        for name, case in cases.items():
            with self.subTest(name):
                sess = self.session(f"db-busy-{name}", steps=case.get("steps", 0), cid=f"conv-{name}")
                if case.get("card"):
                    sess.pending_interaction = {"kind": "approval", "metadata": {}}
                if case.get("trajectory"):
                    folder = (self.data_root / "agent_mode" / "u" / "workspace" / ".sessions" / f"conv-{name}"
                              / "agents" / "a" / "system")
                    folder.mkdir(parents=True)
                    (folder / "trajectory.jsonl").write_text('{"role":"assistant"}\n', encoding="utf-8")
                started = time.monotonic()
                self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "busy")
                self.assertLess(time.monotonic() - started, 1.0)
                self.assertEqual(self.ops.terminated, [])
                self.hub.sessions.pop(sess.session_id)
                self.fake.kill(sess.session_id)
                self.hub._on_core_tick()
                await self.until(lambda: sess.session_id not in self.hub._exit_tasks)

    async def test_the_turn_completion_poke_recycles_once_the_session_is_idle(self):
        sess = self.session("db-busy", steps=3, cid="conv-busy")
        self.degrade()
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "busy")
        sess.status = "completed"
        sess.completion_reported = True
        await self.hub.record_worker_event(sess.session_id, {"type": "turn_completed", "content": "done"})
        await self.until(lambda: self.ops.terminated == [self.service.pid])
        await self.until(lambda: not sess.is_process_alive() and sess.session_id not in self.hub._exit_tasks)
        self.assertEqual(sess.status, "completed")
        self.assertEqual(self.hub.doubao_dispatch_degraded, {})

    async def test_the_exit_poke_recycles_after_the_busy_session_ends(self):
        sess = self.session("db-busy-exit", steps=3, cid="conv-x")
        self.degrade()
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "busy")
        self.fake.set_exit(sess.session_id, 0)
        self.fake.die(sess.session_id)
        self.hub._on_core_tick()
        await self.until(lambda: self.ops.terminated == [self.service.pid])

    async def test_post_inspect_recheck_aborts_without_killing(self):
        sess = self.session("db-race", "completed", steps=1, cid="conv-race")
        self.degrade()
        self.ops.on_list = lambda: setattr(sess, "status", "running")  # a follow-up landed mid-inspect
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "busy")
        self.assertTrue(sess.is_process_alive())
        stamp = datetime.now() + timedelta(seconds=1)
        sess.status = "completed"
        self.ops.on_list = lambda: self.hub._apply_doubao_dispatch_lifecycle_event(
            None, lifecycle_event(stamp, "ready"))
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "idle")
        self.assertEqual(self.ops.terminated, [])
        self.assertTrue(sess.is_process_alive())


class Step0Tests(RecycleHubCase):
    async def test_a_bound_step0_session_is_recycled_and_resumed_in_its_conversation(self):
        sess = self.session("db-s0-bound", cid="conv-s0")
        turn = sess.turn_id
        used = []

        async def fake_resume(session_id, record, text, **kwargs):
            used.append(text)
            return {"session": self.successor(session_id, record)}

        self.degrade()
        with patch.object(self.hub, "compute_resumable", return_value=(True, "")), \
                patch.object(self.hub, "_resume_process_session", fake_resume):
            self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "recycled")
            self.assertEqual(self.ops.terminated, [self.service.pid])
            self.assertIn(sess.session_id, [call[0] for call in self.fake.kill_calls])
            self.hub._on_core_tick()
            await self.until(lambda: used)
        self.assertIn(RECOVERY_CONTINUATION_PROMPT, used[0])
        self.assertEqual(self.hub.sessions[sess.session_id].turn_id, turn)
        self.assertEqual(self.events(sess.session_id, "crashed"), [])
        self.assertEqual([e["type"] for e in self.events(sess.session_id, "auto_recovery")], ["auto_recovery"])

    async def test_an_unbound_step0_session_replays_its_first_text_on_every_attempt(self):
        sess = self.session("db-s0-new")
        exact = sess.profile_snapshot["initial_prompt"]
        prompts = []

        async def flaky_respawn(session_id, record, prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                raise RuntimeError("shared service still starting")
            return self.successor(session_id, record)

        self.degrade()
        with patch.object(self.hub, "compute_resumable", return_value=(False, "未记录到豆包会话 ID")), \
                patch.object(self.hub, "_respawn_doubao_session", flaky_respawn):
            self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "recycled")
            self.hub._on_core_tick()
            await self.until(lambda: len(prompts) == 2 and self.hub.sessions[sess.session_id] is not sess)
        self.assertEqual(prompts, [exact, exact])  # never a bare "continue" into an empty conversation
        self.assertEqual(self.events(sess.session_id, "crashed"), [])

    async def test_step0_switch_off_makes_it_busy(self):
        self.session("db-s0-off", cid="conv-off")
        self.degrade()
        self.use_recycler(step0_enabled=False)
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "busy")
        with patch.dict(os.environ, {"HUB_DOUBAO_AUTO_RECOVERY": "0"}):
            self.use_recycler()
            self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "busy")
        self.assertEqual(self.ops.terminated, [])


class ObjectiveTriggerTests(RecycleHubCase):
    def stuck_session(self, sid: str, seconds: int) -> AgentSession:
        sess = self.session(sid, cid="missing-conversation")
        sess._turn_submitted_for_turn_id = sess.turn_id
        self.fake.set_screen(sid, f"DOUBAO CLI\n◈ Running tool… ({seconds}s • esc to interrupt)\n{COMPOSER}\n"
                                  "Auto · high · E:\\work")
        return sess

    async def watch(self, sess):
        task = self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root))
        self.addAsyncCleanup(self._stop, task)
        return task

    async def _stop(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_the_180s_fallback_fires_once_per_turn_and_never_below_it(self):
        pokes = []
        with patch.object(self.hub, "_doubao_recycle_poke", side_effect=pokes.append):
            slow = self.stuck_session("db-slow", 179)
            await self.watch(slow)
            await asyncio.sleep(1.5)
            self.assertEqual(pokes, [])
            self.assertIsNone(self.hub._doubao_objective_incident)
            stuck = self.stuck_session("db-stuck", 185)
            await self.watch(stuck)
            await self.until(lambda: pokes)
            self.assertEqual(pokes, ["objective_180s"])
            self.assertEqual(self.hub._doubao_objective_incident, ("objective_180s", "db-stuck", stuck.turn_id))
            self.assertEqual(self.hub._doubao_live_incident(), self.hub._doubao_objective_incident)
            self.hub._doubao_objective_incident = None  # as if the recycle ran; the tool is still slow
            await asyncio.sleep(1.5)
            self.assertEqual(pokes, ["objective_180s"])  # a genuine slow tool is interrupted at most once
        self.assertEqual(self.hub.doubao_dispatch_degraded, {})  # no API-visible record is synthesized

    async def test_the_objective_incident_recycles_the_stuck_step0_session(self):
        sess = self.stuck_session("db-stuck2", 200)
        self.hub._doubao_objective_trigger(sess, 200.0)
        with patch.object(self.hub, "compute_resumable", return_value=(True, "")), \
                patch.object(self.hub, "_resume_process_session", side_effect=RuntimeError("held")):
            await self.until(lambda: self.ops.terminated == [self.service.pid])
            await self.until(lambda: self.events(sess.session_id, "auto_recovery"))
        self.assertIsNone(self.hub._doubao_objective_incident)
        self.hub._doubao_objective_trigger(sess, 260.0)  # same turn: never again
        self.assertIsNone(self.hub._doubao_objective_incident)


class SafetyValveTests(RecycleHubCase):
    async def test_kill_timeout_counts_the_breaker_and_keeps_the_incident(self):
        self.ops.dies = False
        sess = self.session("db-s0-timeout", cid="conv-t")
        self.degrade()
        self.use_recycler(max_per_window=1)
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "kill_timeout")
        self.assertEqual(len(self.hub.doubao_service_recycler.breaker.strikes), 1)
        self.assertTrue(self.hub.doubao_dispatch_degraded.get("degraded"))
        self.assertFalse(sess._doubao_service_recycled)
        self.assertTrue(sess.is_process_alive())
        self.assertNotIn(sess.session_id, [call[0] for call in self.fake.kill_calls])
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "circuit_open")

    async def test_switches_and_halts(self):
        self.degrade()
        with patch.dict(os.environ, {"HUB_DOUBAO_AUTO_RECYCLE_SERVICE": "0"}):
            self.hub.doubao_service_recycler = DoubaoServiceRecycler(RecycleSettings.from_env(), self.ops)
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "disabled")
        self.hub.doubao_service_recycler = DoubaoServiceRecycler(RecycleSettings())  # imported hub: no ops
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "disabled")
        self.use_recycler()
        self.hub._recovery_frozen = True
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "aborted")
        self.hub._recovery_frozen = False
        self.hub._planned_restart = True
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "aborted")
        self.hub._planned_restart = False
        self.assertEqual(self.ops.terminated, [])

    async def test_a_restart_during_terminate_and_wait_stops_the_kill_loop(self):
        second = DoubaoProcess(7003, 1, str(self.exe), f'"{self.exe}" --type service', 3)
        self.ops.procs.append(second)
        self.ops.alive.add(second.pid)
        self.ops.on_terminate = lambda proc: setattr(self.hub, "_recovery_frozen", True)
        self.degrade()
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "aborted")
        self.assertEqual(len(self.ops.terminated), 1)
        self.assertTrue(self.hub.doubao_dispatch_degraded.get("degraded"))
        self.hub._recovery_frozen = False

    async def test_poke_is_coalesced_and_cancelled_on_restart(self):
        gate = asyncio.Event()
        calls = []

        async def slow(reason):
            calls.append(reason)
            await gate.wait()
            return "idle"

        with patch.object(self.hub, "_try_recycle_doubao_service", slow):
            self.hub._doubao_recycle_poke("a")
            self.hub._doubao_recycle_poke("a2")  # not started yet: the pending run covers it
            await self.until(lambda: calls)
            self.hub._doubao_recycle_poke("b")   # mid-run: one more pass, with the latest reason
            self.hub._doubao_recycle_poke("c")
            gate.set()
            await self.until(lambda: calls == ["a", "c"] and self.hub._doubao_recycle_task.done())
            gate.clear()
            self.hub._doubao_recycle_poke("d")
            task = self.hub._doubao_recycle_task
            assert task is not None
            await self.until(lambda: calls[-1] == "d")
            self.hub._recovery_frozen = True
            self.hub._cancel_doubao_recycle()
            await asyncio.gather(task, return_exceptions=True)
            self.assertTrue(task.cancelled())
            self.hub._doubao_recycle_poke("e")
            await asyncio.sleep(0.05)
            self.assertEqual(calls, ["a", "c", "d"])
        self.hub._recovery_frozen = False


# ---------------------------------------------------------------------------------------------
# Audit R1 regressions
# ---------------------------------------------------------------------------------------------

def killing(sess, before):
    """Wrap `sess.kill` so `before()` runs (in the kill's worker thread) just before the real kill."""
    real = sess.kill

    def kill(grace_ms=None):
        before()
        return real(grace_ms) if grace_ms is not None else real()
    return patch.object(sess, "kill", kill)


class StepZeroRaceTests(RecycleHubCase):
    """B1/B3: Step-0 recovery waits for the recycle, and only provably recoverable turns qualify."""

    async def test_a_client_dying_mid_kill_respawns_only_after_the_service_is_gone(self):
        sess = self.session("db-b1", cid="conv-b1")
        loop = asyncio.get_running_loop()
        self.ops.dies = False
        seen = []

        def on_terminate(proc):  # the client dies at once; the service lingers 0.25 s
            self.fake.set_exit(sess.session_id, 1)
            loop.call_soon_threadsafe(self.fake.die, sess.session_id)
            loop.call_soon_threadsafe(loop.call_later, 0.25, self.ops.alive.discard, proc.pid)
        self.ops.on_terminate = on_terminate

        async def fake_resume(session_id, record, text, **kwargs):
            seen.append((self.service.pid in self.ops.alive, dict(self.hub.doubao_dispatch_degraded)))
            return {"session": self.successor(session_id, record)}

        self.degrade()
        with patch.object(self.hub, "compute_resumable", return_value=(True, "")), \
                patch.object(self.hub, "_resume_process_session", fake_resume):
            task = asyncio.create_task(self.hub._try_recycle_doubao_service("spawn"))
            await self.until(lambda: seen)
            self.assertEqual(await task, "recycled")
        self.assertEqual(seen, [(False, {})])

    async def test_an_exhausted_budget_or_an_unresumable_bound_turn_is_busy(self):
        sess = self.session("db-b3", cid="conv-x")
        self.degrade()
        budget = self.hub._doubao_budget(sess.session_id)
        budget.attempts = budget.max_attempts
        with patch.object(self.hub, "compute_resumable", return_value=(True, "")):
            self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "busy")
        budget.attempts = 0
        with patch.object(self.hub, "compute_resumable", return_value=(False, "Profile「doubao」不存在或已停用")):
            self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "busy")
        self.hub.profiles = {}  # an unbound turn whose profile is gone cannot be replayed either
        sess.conversation_ref = {}
        self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "busy")
        self.assertEqual(self.ops.terminated, [])
        self.assertTrue(sess.is_process_alive())

    async def test_a_truncated_brief_is_never_continued_in_an_empty_conversation(self):
        sess = self.session("db-b3-brief")
        sess._turn_submitted_for_turn_id = sess.turn_id
        sess.last_task = "do x..."
        sess.profile_snapshot.pop("initial_prompt")
        sess.profile_snapshot["brief_path"] = str(self.root / "brief.md")
        respawn = AsyncMock()
        with patch.object(self.hub, "compute_resumable", return_value=(False, "未记录到豆包会话 ID")), \
                patch.object(self.hub, "_respawn_doubao_session", respawn):
            with self.assertRaises(ValueError):
                await self.hub._recover_doubao_once(sess.session_id, 1)
        respawn.assert_not_called()
        self.assertFalse(await self.hub._doubao_step0_recoverable(sess))  # nor picked for a recycle


class CloseRaceTests(RecycleHubCase):
    """B2/N6: what changes while idle TUIs are being closed stops the kill."""

    def completed(self, sid: str) -> AgentSession:
        sess = self.session(sid, "completed", steps=1, cid=f"conv-{sid}")
        sess.completion_reported = True
        return sess

    async def test_a_ready_row_during_the_close_means_idle(self):
        sess = self.completed("db-c-ready")
        self.degrade()
        stamp = datetime.now() + timedelta(seconds=1)
        with killing(sess, lambda: self.hub._apply_doubao_dispatch_lifecycle_event(
                None, lifecycle_event(stamp, "ready"))):
            self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "idle")
        self.assertEqual(self.ops.terminated, [])

    async def test_a_step0_turn_completing_during_the_close_means_busy(self):
        sess = self.completed("db-c-one")
        step0 = self.session("db-c-step0", cid="conv-step0")
        self.degrade()
        with patch.object(self.hub, "compute_resumable", return_value=(True, "")), \
                killing(sess, lambda: setattr(step0, "status", "completed")):
            self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "busy")
        self.assertEqual(self.ops.terminated, [])
        self.assertEqual(step0.status, "completed")
        self.assertTrue(step0.is_process_alive())
        self.assertFalse(step0._doubao_service_recycled)
        self.assertEqual(self.events(step0.session_id, "crashed"), [])

    async def test_a_follow_up_landing_on_the_next_tui_stops_the_close(self):
        s1, s2 = self.completed("db-c-s1"), self.completed("db-c-s2")
        with killing(s1, lambda: setattr(s2, "status", "running")):
            self.assertFalse(await self.hub._doubao_close_completed([s1, s2]))
        self.assertNotIn(s2.session_id, [call[0] for call in self.fake.kill_calls])
        self.assertTrue(s2.is_process_alive())
        self.assertFalse(s2._planned_service_recycle)
        self.assertEqual(self.ops.terminated, [])

    async def test_a_tui_that_will_not_close_keeps_the_service(self):
        for name, kill in (("raises", patch.object(AgentSession, "kill", side_effect=OSError("denied"))),
                           ("ignores", patch.object(AgentSession, "kill", return_value=None))):
            with self.subTest(name):
                sess = self.completed(f"db-c-{name}")
                self.degrade()
                with kill:
                    self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "busy")
                self.assertFalse(sess._planned_service_recycle)
                self.assertTrue(sess.is_process_alive())
                self.assertEqual(self.ops.terminated, [])
                self.hub.sessions.pop(sess.session_id)


class PrelaunchAndOwnershipTests(RecycleHubCase):
    """B4/B5/N2: concurrent launches, who counts as the hub's own client, which roots count."""

    async def test_concurrent_launches_never_report_idle_before_the_kill(self):
        stamp = datetime.now() - timedelta(seconds=30)
        log = self.data_root / "logs" / "native" / f"doubao-{stamp:%Y%m%d}.log"
        log.parent.mkdir(parents=True)
        log.write_bytes(lifecycle_row(stamp, "failed"))
        real_poll, polls = session_manager.poll_doubao_dispatch_lifecycle, []

        def slow_poll(**kwargs):
            events = real_poll(**kwargs)  # advances the shared offsets first
            polls.append(len(events))
            if len(polls) == 1:
                time.sleep(0.2)
            return events

        async def launch():
            outcome = await self.hub._doubao_prelaunch_recycle("spawn")
            return outcome, self.service.pid in self.ops.alive

        with patch.object(session_manager, "poll_doubao_dispatch_lifecycle", slow_poll):
            results = await asyncio.gather(launch(), launch())
        self.assertEqual(results, [("recycled", False), ("idle", False)])
        self.assertEqual(polls, [1, 0])

    async def test_a_client_under_a_non_doubao_session_or_the_hub_itself_is_external(self):
        pwsh = AgentSession("pw-1", "pwsh", "pwsh", "tui", "shell", str(self.root), "unused", [], core=self.fake)
        pwsh.engine = "pwsh"
        self.fake.spawn(pwsh.session_id, ["fixture"])
        pwsh._pid = 6000
        self.hub.sessions[pwsh.session_id] = pwsh
        self.degrade()
        for name, ppid in (("pwsh child", 6000), ("untracked hub child", os.getpid())):
            with self.subTest(name):
                client = DoubaoProcess(6001, ppid, str(self.exe), f'"{self.exe}" -C E:\\w', 5)
                self.ops.procs.append(client)
                self.ops.alive.add(client.pid)
                self.assertEqual(await self.hub._try_recycle_doubao_service("spawn"), "external_blocked")
                self.assertEqual(self.ops.terminated, [])
                self.ops.procs.remove(client)
                self.ops.alive.discard(client.pid)

    async def test_install_roots_never_widen_to_a_drive(self):
        for binary, expect_extra in (("doubao", False), ("C:\\doubao.exe", False),
                                     (str(self.exe), True)):
            with self.subTest(binary), patch.object(session_manager, "resolve_doubao_binary",
                                                    return_value=binary):
                roots = self.hub._doubao_install_roots()
            self.assertEqual(len(roots), 2 if expect_extra else 1, roots)


class ResumeHookTests(RecycleHubCase):
    """N6: the pre-launch recycle runs before a dead Doubao TUI is revived, never for a live one."""

    async def test_a_live_completed_session_is_never_recycled_under_its_resume(self):
        sess = self.session("db-r-live", "completed", steps=1, cid="conv-live")
        self.degrade()
        result = await self.hub.resume_subagent(sess.session_id)
        self.assertTrue(result["already_live"])
        self.assertEqual(self.ops.terminated, [])
        self.assertTrue(sess.is_process_alive())

    async def test_a_dead_completed_session_recycles_the_service_before_it_respawns(self):
        sess = self.session("db-r-dead", "completed", steps=1, cid="conv-dead")
        record = self.hub._record_from_session(sess)
        self.fake.set_exit(sess.session_id, 0)
        self.fake.die(sess.session_id)
        await self.until(lambda: not sess.is_process_alive() and sess.session_id not in self.hub._exit_tasks)
        self.degrade()
        seen = []

        async def fake_resume(session_id, rec, text, **kwargs):
            seen.append(self.service.pid in self.ops.alive)
            return {"session": sess, "resumed": True}

        with patch.object(self.hub, "_load_record_for_resume", AsyncMock(return_value=record)), \
                patch.object(self.hub, "compute_resumable", return_value=(True, "")), \
                patch.object(self.hub, "_resume_process_session", fake_resume):
            await self.hub.resume_subagent(sess.session_id)
        self.assertEqual(seen, [False])
        self.assertEqual(self.ops.terminated, [self.service.pid])


if __name__ == "__main__":
    unittest.main()
