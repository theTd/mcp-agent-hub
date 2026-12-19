"""Idle-only auto-recycle of Doubao's shared `doubao.exe --type=service` (fail-closed building blocks).

One background service serves every Doubao CLI client. When its dispatch/WS degrades, the CLI keeps
working on polling fallback until the service restarts. The hub restarts it only when that cannot
hurt anyone: no Doubao turn is mid-work (Step-0 sessions excepted, which `doubao_recovery.py`
revives), no client outside the hub rides on the service, and a rolling breaker allows it.

This module holds the pieces with no hub state: settings, the breaker, the Windows process
inspection/kill (strictly by image, command line and creation time), and the recycler holder.
`session_manager.py` decides when; `process_ops` stays None (read-only) until the hub's
`__main__` installs the real Windows operations.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import subprocess
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, List, Optional, Sequence, Set

from subprocess_no_window import hidden_window_flags

_OFF = ("0", "false", "off", "no", "disabled")
FILETIME_TOLERANCE = 100_000  # 10 ms in 100 ns ticks
ERROR_INVALID_PARAMETER = 87
WAIT_OBJECT_0 = 0
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
RECYCLED_KEYS_MAX = 32

PS_LIST_SCRIPT = (
    "$ProgressPreference='SilentlyContinue';$ErrorActionPreference='Stop';"
    "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);"
    "$OutputEncoding=[System.Text.UTF8Encoding]::new($false);"
    "Get-CimInstance Win32_Process -Filter \"Name='doubao.exe'\" | Select-Object "
    "ProcessId,ParentProcessId,ExecutablePath,CommandLine,"
    "@{Name='CreationFileTime';Expression={if($_.CreationDate){$_.CreationDate.ToFileTimeUtc()}else{$null}}}"
    " | ConvertTo-Json -Compress -Depth 3"
)


def _env_on(name: str) -> bool:
    return str(os.environ.get(name, "1")).strip().lower() not in _OFF


def _env_num(name: str, default: float) -> float:
    try:
        value = float(str(os.environ.get(name, "")).strip())
        return value if math.isfinite(value) and value > 0 else default
    except (TypeError, ValueError):
        return default


@dataclass
class RecycleSettings:
    enabled: bool = True
    max_per_window: int = 2
    window_sec: float = 600.0
    objective_trigger_sec: float = 180.0
    step0_enabled: bool = True
    kill_wait_sec: float = 5.0
    kill_poll_sec: float = 0.1
    inspect_timeout_sec: float = 10.0

    @classmethod
    def from_env(cls) -> "RecycleSettings":
        return cls(
            enabled=_env_on("HUB_DOUBAO_AUTO_RECYCLE_SERVICE"),
            max_per_window=max(1, int(_env_num("HUB_DOUBAO_AUTO_RECYCLE_MAX_PER_WINDOW", 2.0))),
            window_sec=_env_num("HUB_DOUBAO_AUTO_RECYCLE_WINDOW_SEC", 600.0),
            objective_trigger_sec=_env_num("HUB_DOUBAO_AUTO_RECYCLE_OBJECTIVE_SEC", 180.0),
            step0_enabled=_env_on("HUB_DOUBAO_AUTO_RECYCLE_STEP0_ENABLED"),
        )


class RecycleBreaker:
    """At most `max_per_window` kill attempts inside the rolling `window_sec`."""

    def __init__(self, max_per_window: int, window_sec: float, *, clock: Callable[[], float] = time.monotonic):
        self.max_per_window = int(max_per_window)
        self.window_sec = float(window_sec)
        self.clock = clock
        self.strikes: List[float] = []

    def _prune(self) -> None:
        floor = self.clock() - self.window_sec
        self.strikes = [at for at in self.strikes if at > floor]

    def allow(self) -> bool:
        self._prune()
        return len(self.strikes) < self.max_per_window

    def record(self) -> None:
        self._prune()
        self.strikes.append(self.clock())


@dataclass(frozen=True)
class DoubaoProcess:
    pid: int
    ppid: int = 0
    exe: str = ""
    command_line: str = ""
    creation_filetime: Optional[int] = None


@dataclass
class DoubaoInspection:
    service: List[DoubaoProcess] = field(default_factory=list)
    service_children: List[int] = field(default_factory=list)
    hub_clients: List[int] = field(default_factory=list)
    external_pids: List[int] = field(default_factory=list)
    ignored_pids: List[int] = field(default_factory=list)


def incident_key(record: dict) -> tuple:
    """The identity of one degradation incident, so it is recycled at most once."""
    return ("dispatch", str(record.get("stage") or ""), str(record.get("reason") or ""),
            str(record.get("worker") or ""), record.get("timestamp") or str(record.get("timestamp_text") or ""))


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(str(path))) if path else ""


def _same_image(a: str, b: str) -> bool:
    """Same executable by spelling or by resolved path (junctions/symlinks, e.g. LocalAppData)."""
    if not a or not b:
        return False
    if _norm(a) == _norm(b):
        return True
    try:
        return _norm(os.path.realpath(a)) == _norm(os.path.realpath(b))
    except OSError:
        return False


def windows_argv(command_line: str) -> List[str]:
    """`CommandLineToArgvW` rules: quotes group, 2n backslashes + quote → n and a toggle."""
    args: List[str] = []
    current: List[str] = []
    quoted = has_token = False
    text = command_line or ""
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            run = 0
            while i < len(text) and text[i] == "\\":
                run += 1
                i += 1
            if i < len(text) and text[i] == '"':
                current.append("\\" * (run // 2))
                if run % 2:
                    current.append('"')
                    i += 1
                has_token = True
            else:
                current.append("\\" * run)
                has_token = True
            continue
        if ch == '"':
            if quoted and i + 1 < len(text) and text[i + 1] == '"':
                current.append('"')
                i += 2
                continue
            quoted = not quoted
            has_token = True
        elif ch in " \t" and not quoted:
            if has_token:
                args.append("".join(current))
                current, has_token = [], False
        else:
            current.append(ch)
            has_token = True
        i += 1
    if has_token:
        args.append("".join(current))
    return args


INTERNAL_HELPER_TYPES = frozenset({
    "crashpad-handler", "gpu-process", "utility", "renderer", "zygote", "broker", "sandbox-helper",
})


def is_service_command_line(command_line: str) -> bool:
    argv = [token.lower() for token in windows_argv(command_line)[1:]]
    return "--type=service" in argv or any(
        token == "--type" and nxt == "service" for token, nxt in zip(argv, argv[1:]))


def is_internal_helper_command_line(command_line: str) -> bool:
    """Electron-style internal helper (`--type=<helper>` / `--type <helper>`), never quoted prompt text."""
    argv = [token.lower() for token in windows_argv(command_line)[1:]]
    for token, nxt in zip(argv, argv[1:] + [""]):
        if token.startswith("--type="):
            if token[len("--type="):] in INTERNAL_HELPER_TYPES:
                return True
        elif token == "--type" and nxt in INTERNAL_HELPER_TYPES:
            return True
    return False


def classify_doubao_processes(processes: Iterable[DoubaoProcess], *,
                              install_roots: Sequence[Any], hub_pids: Iterable[int]) -> DoubaoInspection:
    """Sort enumerated `doubao.exe` processes; anything unproven is external (fail closed)."""
    # A root reached through a junction matches by either spelling; an image only counts when it
    # is `doubao.exe` itself.
    roots = {r for root in install_roots if root
             for r in (_norm(str(root)), _norm(os.path.realpath(str(root)))) if r}
    hub: Set[int] = {int(pid) for pid in hub_pids if pid}
    procs = {int(p.pid): p for p in processes}
    parent = {pid: int(p.ppid or 0) for pid, p in procs.items()}

    def ours(exe: str) -> bool:
        for candidate in {_norm(exe), _norm(os.path.realpath(exe))}:
            if os.path.basename(candidate) != _norm("doubao.exe"):
                continue
            if any(candidate.startswith(root.rstrip("\\/") + os.sep) for root in roots):
                return True
        return False

    def owner(pid: int, services: Set[int]) -> str:
        seen: Set[int] = set()
        cur = parent.get(pid, 0)
        while cur and cur not in seen:
            if cur in services:
                return "service"
            if cur in hub:
                return "hub"
            seen.add(cur)
            cur = parent.get(cur, 0)
        return ""

    result = DoubaoInspection()
    services = {pid for pid, p in procs.items()
                if p.exe and pid not in hub and ours(p.exe) and is_service_command_line(p.command_line)}
    for pid, proc in sorted(procs.items()):
        if pid in services:
            result.service.append(proc)
            continue
        who = "hub" if pid in hub else owner(pid, services)
        if not proc.exe:
            (result.hub_clients if who == "hub" else result.external_pids).append(pid)
        elif not ours(proc.exe):
            result.ignored_pids.append(pid)
        elif who == "hub":
            result.hub_clients.append(pid)
        elif who == "service" or is_internal_helper_command_line(proc.command_line):
            # Siblings (e.g. crashpad-handler) may be spawned by a dead launcher rather than by the
            # service, but they belong to it: they die with it and must never block a recycle.
            result.service_children.append(pid)
        else:
            result.external_pids.append(pid)
    return result


def parse_process_json(stdout: bytes) -> List[DoubaoProcess]:
    text = stdout.decode("utf-8").strip().lstrip("\ufeff")
    if not text:
        return []
    data = json.loads(text)
    rows = data if isinstance(data, list) else [data]
    out: List[DoubaoProcess] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("ProcessId"):
            continue
        created = row.get("CreationFileTime")
        out.append(DoubaoProcess(
            pid=int(row["ProcessId"]), ppid=int(row.get("ParentProcessId") or 0),
            exe=str(row.get("ExecutablePath") or ""), command_line=str(row.get("CommandLine") or ""),
            creation_filetime=int(created) if created not in (None, "") else None,
        ))
    return out


class WindowsDoubaoProcessOps:
    """Real Win32 enumeration and kill; every check refuses rather than guesses."""

    def __init__(self, kernel32: Any = None, *, get_last_error: Optional[Callable[[], int]] = None,
                 run: Callable[..., Any] = subprocess.run, timeout_sec: float = 10.0):
        import ctypes
        from ctypes import wintypes
        self._ctypes, self._wt = ctypes, wintypes
        self.k = kernel32 if kernel32 is not None else ctypes.WinDLL("kernel32", use_last_error=True)
        self.get_last_error = get_last_error or ctypes.get_last_error
        self.run, self.timeout_sec = run, timeout_sec
        ft = ctypes.POINTER(wintypes.FILETIME)
        sigs = {
            "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            "QueryFullProcessImageNameW": (
                [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            "GetProcessTimes": ([wintypes.HANDLE, ft, ft, ft, ft], wintypes.BOOL),
            "TerminateProcess": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            "WaitForSingleObject": ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        }
        for name, (argtypes, restype) in sigs.items():
            fn = getattr(self.k, name)
            fn.argtypes, fn.restype = argtypes, restype

    def list_processes(self) -> List[DoubaoProcess]:
        encoded = base64.b64encode(PS_LIST_SCRIPT.encode("utf-16-le")).decode("ascii")
        done = self.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-EncodedCommand", encoded],
            capture_output=True, timeout=self.timeout_sec, creationflags=hidden_window_flags(), check=True,
        )
        return parse_process_json(done.stdout or b"")

    def _image(self, handle) -> str:
        buf = self._ctypes.create_unicode_buffer(32768)
        size = self._wt.DWORD(32768)
        if not self.k.QueryFullProcessImageNameW(handle, 0, buf, self._ctypes.pointer(size)):
            return ""
        return buf.value

    def _created(self, handle) -> Optional[int]:
        times = [self._wt.FILETIME() for _ in range(4)]
        if not self.k.GetProcessTimes(handle, *[self._ctypes.pointer(t) for t in times]):
            return None
        return (int(times[0].dwHighDateTime) << 32) | int(times[0].dwLowDateTime)

    def terminate(self, process: DoubaoProcess) -> bool:
        if not process.exe or process.creation_filetime is None:
            return False  # without its creation time a reused PID cannot be ruled out
        handle = self.k.OpenProcess(PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE,
                                    False, int(process.pid))
        if not handle:
            return False
        try:
            image = self._image(handle)
            if not image or not _same_image(image, process.exe):
                return False
            created = self._created(handle)
            if created is None or abs(created - int(process.creation_filetime)) > FILETIME_TOLERANCE:
                return False
            return bool(self.k.TerminateProcess(handle, 1))
        finally:
            self.k.CloseHandle(handle)

    def is_alive(self, target: Any, creation_filetime: Optional[int] = None) -> bool:
        if isinstance(target, DoubaoProcess):
            pid, creation_filetime = target.pid, target.creation_filetime
        else:
            pid = int(target)
        handle = self.k.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return self.get_last_error() != ERROR_INVALID_PARAMETER
        try:
            if creation_filetime is not None:
                created = self._created(handle)
                if created is not None and abs(created - int(creation_filetime)) > FILETIME_TOLERANCE:
                    return False  # the PID now names another process: the original exited
            return self.k.WaitForSingleObject(handle, 0) != WAIT_OBJECT_0
        finally:
            self.k.CloseHandle(handle)


class DoubaoServiceRecycler:
    """Settings, breaker, one lock and the recycled incidents; no hub state, no state machine."""

    def __init__(self, settings: Optional[RecycleSettings] = None, process_ops: Any = None,
                 *, clock: Callable[[], float] = time.monotonic):
        self.settings = settings or RecycleSettings.from_env()
        self.process_ops = process_ops
        self.breaker = RecycleBreaker(self.settings.max_per_window, self.settings.window_sec, clock=clock)
        self.lock = asyncio.Lock()
        self._recycled: "OrderedDict[tuple, None]" = OrderedDict()

    @property
    def active(self) -> bool:
        return bool(self.settings.enabled and self.process_ops is not None)

    def is_recycled(self, key: Optional[tuple]) -> bool:
        return key is not None and key in self._recycled

    def mark_recycled(self, key: Optional[tuple]) -> None:
        if key is None:
            return
        self._recycled[key] = None
        self._recycled.move_to_end(key)
        while len(self._recycled) > RECYCLED_KEYS_MAX:
            self._recycled.popitem(last=False)

    async def inspect(self, *, install_roots: Sequence[Any], hub_pids: Iterable[int]) -> DoubaoInspection:
        processes = await asyncio.wait_for(asyncio.to_thread(self.process_ops.list_processes),
                                           timeout=self.settings.inspect_timeout_sec)
        return classify_doubao_processes(processes, install_roots=install_roots, hub_pids=list(hub_pids))

    async def terminate_and_wait(self, processes: Sequence[DoubaoProcess], *,
                                 abort: Callable[[], bool]) -> bool:
        """Kill exactly these processes and wait for every one to be gone; False on abort/timeout."""
        ops = self.process_ops
        if abort():
            return False
        for proc in processes:
            if abort():
                return False
            await asyncio.to_thread(ops.terminate, proc)
        deadline = time.monotonic() + self.settings.kill_wait_sec
        while True:
            alive = [p for p in processes if await asyncio.to_thread(ops.is_alive, p)]
            if not alive:
                return True
            if abort() or time.monotonic() >= deadline:
                return False
            await asyncio.sleep(self.settings.kill_poll_sec)
