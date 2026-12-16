"""Restart the Agent Hub without losing the sessions it was running.

Three subcommands, one JSON object on stdout, and the exit code says what happened:

  status       read-only: the portable root, the running hub, the restart phase, the last
               resume/update result and the desktop update bridge summary. It never prints
               the shutdown token.
  restart      ask the hub to restart itself. A v2 desktop shell owns the whole transaction:
               the request is queued through `POST /api/hub/desktop-update/cli`, the shell
               applies a staged update (journal, known-good helper, rollback), and the CLI
               follows `<portable_root>/updates/cli/<request_id>.result.json` plus the attempt
               journal. `--no-auto-upgrade` keeps it a plain hub restart. An older hub (404 on
               the CLI route) falls back to `POST /api/hub/graceful-restart`.
  replace-exe  do every check before stopping anything, then hand the swap to the capable
               desktop shell when it offers the v2 bridge; a shell without `/cli` keeps the
               legacy path that stages the new EXE next to the old one, asks for a
               `replace-exe` restart and starts the detached helper (`ReplaceFileW`, rollback
               on failure).

Exit codes: 0 all good (a skipped session is not a failure), 2 restarted but at least one
session could not be resumed, 1 refused or failed (and, for a refusal, nothing was touched).

Standard library only (Python 3.8+); loopback requests bypass the system proxy. Windows-only
steps (`QueryFullProcessImageNameW`, `ShellExecuteW`) are isolated behind small functions so a
test can inject a stub.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from subprocess_no_window import hidden_window_kwargs  # noqa: E402

PLAN_SEC = 600.0
RESTART_TIMEOUT_SEC = 300.0
REPLACE_TIMEOUT_SEC = 600.0
POLL_SEC = 1.0
# How long a failed helper launch waits for the old hub to leave before it brings back the old EXE.
RECOVERY_WAIT_SEC = 30.0
LIVE_STATUSES = ("starting", "running", "waiting_parent", "completed")
TERMINAL_PHASES = ("ready", "failed")
# The plan results that mean the swap did not happen: waiting for the hub to come back is pointless.
PLAN_FAILURE_PHASES = ("validate_failed", "wait_exit_timeout", "swap_failed", "rolled_back")
EXIT_OK, EXIT_PARTIAL, EXIT_ERROR = 0, 2, 1

# The desktop update bridge (desktop_update_bridge.py). Its CLI route exists only on a v2 shell.
DESKTOP_UPDATE_PATH = "/api/hub/desktop-update"
DESKTOP_UPDATE_CLI_PATH = DESKTOP_UPDATE_PATH + "/cli"
RECEIPT_DIR = "updates/cli"
ATTEMPT_DIR = "updates/attempts"
# A receipt in one of these phases is final: nothing is being applied any more.
RECEIPT_FAILURE_PHASES = ("rejected", "failed", "rolled_back", "recovery_required")
# The attempt journal phases that end a wait (the shell's Wave 2A transaction).
ATTEMPT_FAILURE_PHASES = ("rolled_back", "failed", "recovery_required")
ATTEMPT_COMMITTED_PHASES = ("committed",)
# The shell normalizes a failed attempt into these codes; a journal phase is the raw cause.
JOURNAL_ERROR_CODES = {
    "rolled_back": "update_rolled_back",
    "failed": "update_failed",
    "recovery_required": "update_recovery_required",
}
# The v1 helper's own failure phases (`restart_plan.result.json`) for the legacy swap.
LEGACY_ERROR_CODES = {
    "validate_failed": "update_failed",
    "wait_exit_timeout": "update_failed",
    "swap_failed": "update_failed",
    "rolled_back": "update_rolled_back",
    "recovery_required": "update_recovery_required",
    "failed": "update_failed",
}
# The bridge answers the queue request in-process; a read timeout is the only slow case.
BRIDGE_TIMEOUT_SEC = 20.0
# `--no-wait` still gives the shell a moment to write its first receipt.
NO_WAIT_GRACE_SEC = 5.0
DESKTOP_UPDATE_FIELDS = ("schema_version", "bridge_id", "supported", "current_version", "activity",
                         "available_version", "staged_version", "stage_id", "received_bytes",
                         "total_bytes", "auto_apply_eligible", "checked_at", "error_code")

# Every shutdown token this invocation saw or sent. A restart can rotate launch.json's token
# before the answer is printed, so the whole answer is scrubbed against all of them.
_USED_TOKENS: Set[str] = set()


def remember_token(value) -> str:
    token = str(value or "").strip()
    if token:
        _USED_TOKENS.add(token)
    return token


def used_tokens() -> List[str]:
    return sorted(_USED_TOKENS)


def forget_tokens() -> None:
    _USED_TOKENS.clear()


def normalized_error_code(phase, codes: Optional[Dict[str, str]] = None,
                         fallback: str = "update_failed") -> str:
    """The shell's stable error code for an attempt phase, keeping the phase as the reason."""
    return (codes or JOURNAL_ERROR_CODES).get(str(phase or ""), fallback)


class CliError(Exception):
    """A refusal or failure the user must see; the message is the whole story."""


class LegacyBridge(Exception):
    """The Hub has no v2 CLI route: the caller falls back to the legacy restart endpoint."""


# ---------------------------------------------------------------------------------------------
# Files and identity
# ---------------------------------------------------------------------------------------------
def launch_path(portable_root: Path) -> Path:
    return Path(portable_root) / "launch.json"


def plan_path(portable_root: Path) -> Path:
    return Path(portable_root) / "restart_plan.json"


def plan_result_path(portable_root: Path) -> Path:
    return Path(portable_root) / "restart_plan.result.json"


def receipt_path(portable_root: Path, request_id: str) -> Path:
    return Path(portable_root) / RECEIPT_DIR / f"{request_id}.result.json"


def attempt_dir(portable_root: Path, restart_id: str) -> Path:
    return Path(portable_root) / ATTEMPT_DIR / restart_id


def load_launch(portable_root: Path) -> Dict[str, Any]:
    path = launch_path(portable_root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise CliError(f"没有 {path}：{portable_root} 不是一个便携版的运行目录")
    except (OSError, ValueError) as exc:
        raise CliError(f"{path} 无法读取：{exc}")
    if not isinstance(raw, dict):
        raise CliError(f"{path} 不是 JSON 对象")
    remember_token(raw.get("shutdown_token"))
    try:
        port = int(raw.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65535:
        raise CliError(f"{path} 缺少有效 port")
    return raw


def redacted_launch(raw: Dict[str, Any]) -> Dict[str, Any]:
    """launch.json without its secret: whether a token exists, never the token itself."""
    redacted = {key: value for key, value in raw.items() if key != "shutdown_token"}
    redacted["shutdown_token_set"] = bool(raw.get("shutdown_token"))
    return redacted


def data_dir_of(launch: Dict[str, Any], portable_root: Path) -> Path:
    value = launch.get("data_dir")
    return Path(value) if value else Path(portable_root) / "data"


def read_json_file(path: Path) -> Optional[Dict[str, Any]]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def write_json_atomic(path: Path, body: Dict[str, Any]) -> None:
    path = Path(path)
    temp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    temp.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def pending_plan(portable_root: Path, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """A plan that is still valid; an expired or unreadable one is a leftover, not a plan."""
    raw = read_json_file(plan_path(portable_root))
    if raw is None:
        return None
    try:
        expires = float(raw.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        expires = 0.0
    if not expires or expires <= (time.time() if now is None else now):
        return None
    return raw


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def first_hex_token(text: str) -> str:
    for token in text.replace("\t", " ").split():
        if len(token) == 64 and all(c in "0123456789abcdefABCDEF" for c in token):
            return token.lower()
    return ""


def sidecar_sha256(new_exe: Path) -> Optional[str]:
    for suffix in (".sha256", ".sha256.txt"):
        path = Path(str(new_exe) + suffix)
        if path.is_file():
            try:
                return first_hex_token(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                return None
    return None


def same_path(a: Path, b: Path) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return os.path.normcase(str(a)) == os.path.normcase(str(b))


def query_process_image(pid: int) -> Optional[str]:
    """The real executable path of a live process (`QueryFullProcessImageNameW`)."""
    if os.name != "nt" or not pid:
        return None
    import ctypes
    from ctypes import wintypes

    class FileTime(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(FileTime), ctypes.POINTER(FileTime),
        ctypes.POINTER(FileTime), ctypes.POINTER(FileTime)]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        # An exited process whose handle someone still holds (a zombie) answers the image query
        # too. Its non-zero exit FILETIME is decisive; a final code other than STILL_ACTIVE (259)
        # only corroborates it, because a process may legitimately exit with 259.
        times = [FileTime() for _ in range(4)]
        if not kernel32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            return None
        if times[1].dwLowDateTime or times[1].dwHighDateTime:
            return None
        code = wintypes.DWORD()
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259:
            return None
        buffer = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buffer))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return None
        return buffer.value or None
    finally:
        kernel32.CloseHandle(handle)


def shell_execute_helper(helper_exe: Path, plan: Path) -> None:
    """Start the helper outside this process' job object, so it survives its parent."""
    if os.name != "nt":
        raise CliError("replace-exe 只能在 Windows 上运行")
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteW.restype = ctypes.c_void_p
    shell32.ShellExecuteW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                      wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int]
    result = shell32.ShellExecuteW(None, "open", str(helper_exe),
                                   f'--apply-update "{plan}"', None, 0)
    if not result or int(result) <= 32:
        raise CliError(f"无法启动升级助手 {helper_exe}（ShellExecuteW 返回 {result}）")


def probe_build_info(exe: Path, timeout: float = 30.0) -> Dict[str, Any]:
    """`<exe> --print-build-info`: proves the new EXE is a portable build of this payload."""
    try:
        proc = subprocess.run([str(exe), "--print-build-info"], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              **hidden_window_kwargs())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CliError(f"无法运行 {exe} --print-build-info：{exc}")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise CliError(f"{exe} --print-build-info 退出码 {proc.returncode}：{detail}")
    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    for line in reversed(lines):
        try:
            info = json.loads(line)
        except ValueError:
            continue
        if isinstance(info, dict):
            return info
    raise CliError(f"{exe} --print-build-info 没有输出 JSON")


# ---------------------------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------------------------
class HubUnreachable(Exception):
    """The hub did not answer at all (down, restarting, or not listening yet).

    `reason` keeps the transport exception: a refused connection proves the request never landed,
    while a read timeout or a dropped response does not, and the two must be handled differently.
    """

    def __init__(self, message: str, *, reason: Optional[BaseException] = None):
        super().__init__(message)
        self.reason = reason


def _exception_chain(exc: Optional[BaseException]) -> List[BaseException]:
    """The exception and everything it wraps (`URLError.reason`, `__cause__`, `__context__`)."""
    seen: List[BaseException] = []
    while exc is not None and len(seen) < 8 and exc not in seen:
        seen.append(exc)
        if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
            exc = exc.reason
        else:
            exc = exc.__cause__ or exc.__context__
    return seen


def request_may_have_arrived(exc: BaseException) -> bool:
    """True when the POST may have reached the hub (a timeout, or a connection cut mid-answer).

    A refused connection, a DNS failure or a socket that never opened means the request was never
    sent: the hub did not accept a stop for this restart, so its plan may go.
    """
    kinds = (TimeoutError, socket.timeout, http.client.IncompleteRead,
             http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError,
             BrokenPipeError)
    return any(isinstance(inner, kinds) for inner in _exception_chain(exc))


def hub_looks_idle(opener, base: str) -> bool:
    """True only when the hub answers and is still `idle`: proof it never took the restart.

    No answer (the hub is gone, or its port is closing) and any other phase (`stopping`) both mean
    the request may well have been accepted, so the plan must survive.
    """
    status = get_json(opener, base + "/api/hub/restart-status")
    if not status or status.get("http_status"):
        return False
    return str(status.get("phase") or "") == "idle"


def post_verdict(opener, base: str, exc: BaseException) -> str:
    """`"dropped"` when the request never reached the hub, else `"maybe_accepted"`."""
    if not request_may_have_arrived(exc):
        return "dropped"
    if hub_looks_idle(opener, base):
        return "dropped"
    return "maybe_accepted"


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """A 3xx is never followed: an authenticated call must not be replayed at another URL.

    Returning `None` from `redirect_request` stops urllib from building a second request, so the
    3xx surfaces as an `HTTPError` the caller can report instead of silently leaking
    `X-Hub-Shutdown-Token` to whatever `Location` names.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def make_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirectHandler())


def _decode_body(raw: bytes) -> Dict[str, Any]:
    text = raw.decode("utf-8", errors="replace")
    try:
        body = json.loads(text)
    except ValueError:
        return {"_body": text[:2000]}
    return body if isinstance(body, dict) else {"_body": body}


def request_json(opener, url: str, *, method: str = "GET", body: Optional[Dict[str, Any]] = None,
                 headers: Optional[Dict[str, str]] = None,
                 timeout: float = 5.0) -> Tuple[int, Dict[str, Any]]:
    """(status code, JSON object); an HTTP error is an answer, an unreachable hub raises."""
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    merged = {"Content-Type": "application/json"}
    merged.update(headers or {})
    request = urllib.request.Request(url, data=payload, headers=merged, method=method)
    try:
        with opener.open(request, timeout=timeout) as response:
            return int(getattr(response, "status", 200) or 200), _decode_body(response.read())
    except urllib.error.HTTPError as exc:
        return int(exc.code), _decode_body(exc.read())
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
        raise HubUnreachable(str(exc), reason=exc)


def hub_base(port: int) -> str:
    return f"http://127.0.0.1:{int(port)}"


def token_headers(launch: Dict[str, Any]) -> Dict[str, str]:
    token = remember_token(launch.get("shutdown_token"))
    if not token:
        raise CliError("launch.json 没有 shutdown_token：这个 Hub 未启用远程停止/重启，"
                       "请从托盘退出后重新启动桌面版")
    return {"x-hub-shutdown-token": token}


def get_json(opener, url: str) -> Optional[Dict[str, Any]]:
    try:
        status, payload = request_json(opener, url, timeout=3.0)
    except HubUnreachable:
        return None
    return payload if status == 200 else {"http_status": status, "detail": payload}


def plan_result_for(portable_root: Path, restart_id: str) -> Optional[Dict[str, Any]]:
    """The `restart_plan.result.json` that answers *this* run, if the helper already wrote one.

    It is `None` while the helper has nothing to say, and never another restart's result: a
    leftover from an earlier run must not end this one.
    """
    raw = read_json_file(plan_result_path(portable_root))
    if not isinstance(raw, dict):
        return None
    rid = str(raw.get("restart_id") or "")
    if restart_id and rid and rid != restart_id:
        return None
    return raw


def plan_result_failure(portable_root: Path, restart_id: str) -> Optional[Dict[str, Any]]:
    """The result, when it already says the swap failed: no hub is coming back from it.

    The helper writes `ok: false` for `validate_failed`, `wait_exit_timeout`, `swap_failed` and a
    rollback; the CLI must stop waiting there instead of spending the whole timeout on a restart
    that will never happen.
    """
    raw = plan_result_for(portable_root, restart_id)
    if not isinstance(raw, dict) or raw.get("ok") is not False:
        return None
    return raw


def wait_for_restart(opener, base: str, before: Dict[str, Any], timeout: float, *,
                     portable_root: Optional[Path] = None, restart_id: str = "",
                     poll: float = POLL_SEC, clock=time.monotonic, sleep=time.sleep,
                     ) -> Tuple[Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]]:
    """(restart-status, hub info, plan result that failed) for a *new* hub that finished resuming.

    `before` is the old hub's /api/hub/info: the new one must differ in `started_at` (or the old
    one had none to compare), so a stop that never happened is not mistaken for a restart.

    The plan result is read first on every poll: a helper that already reported a failure (a
    rejected build, the old hub that would not exit, a failed or rolled-back swap) stops the loop
    at once, and the caller reports that instead of a generic timeout.
    """
    deadline = clock() + max(0.05, timeout)
    last: Dict[str, Any] = {}
    root = Path(portable_root) if portable_root else None
    while clock() < deadline:
        if root is not None:
            failure = plan_result_failure(root, restart_id)
            if failure is not None:
                return last, {}, failure
        status = get_json(opener, base + "/api/hub/restart-status")
        if status and str(status.get("phase") or "") in TERMINAL_PHASES:
            info = get_json(opener, base + "/api/hub/info")
            if hub_is_newer(before, info):
                return status, info, None
        last = status or last
        sleep(poll)
    raise CliError("等待 Hub 重启完成超时（最后一次看到的阶段："
                   f"{last.get('phase') if last else 'Hub 无应答'}）")


def wait_for_terminal(opener, base: str, before: Dict[str, Any], timeout: float,
                      *, poll: float = POLL_SEC, clock=time.monotonic,
                      sleep=time.sleep) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """`wait_for_restart` without a plan to watch: (restart-status, hub info)."""
    status, info, _failure = wait_for_restart(opener, base, before, timeout, poll=poll,
                                              clock=clock, sleep=sleep)
    return status, info


def exit_code_for(status: Optional[Dict[str, Any]]) -> int:
    if not status:
        return EXIT_ERROR
    if str(status.get("phase") or "") != "ready":
        return EXIT_PARTIAL if status.get("phase") == "failed" else EXIT_ERROR
    return 0


def continue_fields(args) -> Dict[str, Any]:
    fields: Dict[str, Any] = {"continue_unfinished_turns": not bool(getattr(args, "no_continue", False)),
                              "resume_crashed": bool(getattr(args, "resume_crashed", False))}
    session_ids = getattr(args, "session_id", None)
    if session_ids:
        fields["session_ids"] = list(session_ids)
    return fields


def hub_is_newer(before: Dict[str, Any], info: Optional[Dict[str, Any]]) -> bool:
    """True when `info` is a hub other than the one described by `before`."""
    if not info or info.get("http_status"):
        return False
    old_started = str((before or {}).get("started_at") or "")
    old_pid = (before or {}).get("pid")
    # `started_at` is second-resolution, so a quick restart can keep it: the pid is the second
    # witness that this is the new hub, not the old one answering a stale poll.
    return bool((old_started and str(info.get("started_at") or "") != old_started)
                or (old_pid and info.get("pid") and info.get("pid") != old_pid)
                or (not old_started and not old_pid))


# ---------------------------------------------------------------------------------------------
# Desktop update bridge (read-only status, CLI queue, receipt and attempt journal)
# ---------------------------------------------------------------------------------------------
def desktop_update_status(opener, base: str) -> Optional[Dict[str, Any]]:
    """`GET /api/hub/desktop-update`, or None when the route is absent or the hub is silent.

    Read-only callers (`status`) may treat every miss alike; a restart or a swap must use
    `probe_desktop_update`, which tells an absent bridge from a probe that never answered.
    """
    payload = get_json(opener, base + DESKTOP_UPDATE_PATH)
    if not payload or payload.get("http_status"):
        return None
    return payload


def probe_desktop_update(opener, base: str,
                         timeout: float = 5.0) -> Optional[Dict[str, Any]]:
    """The bridge status; `None` only when the route is absent or says `supported: false`.

    A connection error, a timeout, a 5xx or a body that is not the bridge's JSON is a probe
    failure, and it raises: falling back to the legacy route on the strength of an unanswered
    probe would stop a Hub for no reason (and could strand it).
    """
    try:
        status, payload = request_json(opener, base + DESKTOP_UPDATE_PATH, timeout=timeout)
    except HubUnreachable as exc:
        raise CliError(f"读取桌面更新状态失败（{exc}）："
                       "没有回退到旧路径，也没有停止 Hub；稍后重试或先用 status 核对")
    if status == 404:
        return None
    if status != 200:
        raise CliError(f"桌面更新状态查询失败（HTTP {status}）："
                       f"{payload.get('detail') or payload}；没有回退到旧路径，也没有停止 Hub")
    supported = payload.get("supported")
    if supported is True:
        return payload
    if supported is False:
        return None
    raise CliError("桌面更新状态的应答不是有效 JSON（没有 supported）："
                   "没有回退到旧路径，也没有停止 Hub")


def remaining_seconds(deadline: float, clock=time.monotonic, *, minimum: float = 0.05) -> float:
    """Time left inside the one deadline `--timeout-seconds` sets for the whole command."""
    return max(minimum, float(deadline) - clock())


def bridge_supported(status: Optional[Dict[str, Any]]) -> bool:
    return bool(status) and status.get("supported") is True


def desktop_update_summary(status: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if status is None:
        return {"available": False}
    summary = {"available": True}
    summary.update({key: status.get(key) for key in DESKTOP_UPDATE_FIELDS if key in status})
    return summary


def staged_candidate(status: Optional[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    """The staged update as the bridge reports it, or None when nothing is fully staged."""
    if not bridge_supported(status):
        return None
    stage_id = str((status or {}).get("stage_id") or "")
    version = str((status or {}).get("staged_version") or "")
    if not stage_id or not version:
        return None
    return {"stage_id": stage_id, "version": version}


def cli_command(args, *, operation: str, candidate: Optional[Dict[str, str]] = None,
                local_exe: Optional[str] = None, target_exe: Optional[str] = None,
                sha256: Optional[str] = None, dry_run: bool = False) -> Dict[str, Any]:
    """The exact `command` object `desktop_update_bridge._cli_command` accepts."""
    command: Dict[str, Any] = {
        "operation": operation,
        "no_auto_upgrade": bool(getattr(args, "no_auto_upgrade", False)),
        "candidate": candidate,
        "local_exe": local_exe,
        "target_exe": target_exe,
        "sha256": sha256,
        "dry_run": bool(dry_run),
        **continue_fields(args),
    }
    return command


def post_cli_request(opener, base: str, headers: Dict[str, str], request_id: str,
                     command: Dict[str, Any],
                     timeout: float = BRIDGE_TIMEOUT_SEC) -> Tuple[int, Dict[str, Any]]:
    """Queue the request on the desktop shell. No `Origin`: the bridge refuses browser calls."""
    body = {"request_id": request_id, "command": command}
    return request_json(opener, base + DESKTOP_UPDATE_CLI_PATH, method="POST", body=body,
                        headers=headers, timeout=timeout)


def read_receipt(portable_root: Path, request_id: str) -> Optional[Dict[str, Any]]:
    raw = read_json_file(receipt_path(portable_root, request_id))
    if not isinstance(raw, dict):
        return None
    if str(raw.get("request_id") or "") != request_id:
        return None
    return raw


def read_journal(portable_root: Path, restart_id: str) -> Optional[Dict[str, Any]]:
    """`<portable_root>/updates/attempts/<restart_id>/journal.json` for this restart only."""
    if not restart_id:
        return None
    raw = read_json_file(attempt_dir(portable_root, restart_id) / "journal.json")
    if not isinstance(raw, dict) or str(raw.get("restart_id") or "") != restart_id:
        return None
    return raw


def read_attempt_result(portable_root: Path, restart_id: str) -> Optional[Dict[str, Any]]:
    """The v2 helper's answer inside this attempt's directory, never a v1 leftovers.

    `<portable_root>/restart_plan.result.json` belongs to the legacy in-process swap; reading it
    here would let an old v1 answer end (or fail) a v2 journal wait that it knows nothing about.
    """
    if not restart_id:
        return None
    raw = read_json_file(attempt_dir(portable_root, restart_id) / "restart_plan.result.json")
    if not isinstance(raw, dict):
        return None
    rid = str(raw.get("restart_id") or "")
    if rid and rid != restart_id:
        return None
    return raw


def wait_for_receipt(opener, base: str, headers: Dict[str, str], portable_root: Path,
                     request_id: str, command: Dict[str, Any], *, timeout: float, poll: float,
                     resubmit: bool = False, soft: bool = False,
                     clock=time.monotonic, sleep=time.sleep) -> Optional[Dict[str, Any]]:
    """The shell's receipt for this request, resubmitting the same id while it is missing.

    `resubmit` is set when the first POST ended in a read timeout or a dropped answer: the request
    may already be queued, so the same `request_id` goes out again — the bridge answers with the
    receipt or `replayed: true`, never with a second command. `soft` turns the deadline into a
    `None` answer (`--no-wait`) instead of a refusal.
    """
    deadline = clock() + max(0.2, float(timeout))
    pending = bool(resubmit)
    while True:
        receipt = read_receipt(portable_root, request_id)
        if receipt is not None:
            return receipt
        if clock() >= deadline:
            break
        if pending:
            try:
                status, answer = post_cli_request(
                    opener, base, headers, request_id, command,
                    timeout=min(BRIDGE_TIMEOUT_SEC, max(0.05, deadline - clock())))
            except HubUnreachable:
                pass
            else:
                if status == 202:
                    pending = False
                    result = answer.get("result")
                    if isinstance(result, dict) and str(result.get("request_id") or "") == request_id:
                        return result
                elif status == 404:
                    # The first POST timed out, so it may have been queued; a 404 now means the
                    # route is gone, not that nothing was accepted. Falling back would send a
                    # second restart command, so say what is actually known instead.
                    raise CliError(
                        "更新请求的结果无法确认：POST /api/hub/desktop-update/cli 先超时、"
                        "重试时返回 404。先用 status 确认这次重启是否已经发生，不要重复提交")
                else:
                    raise CliError(f"桌面壳拒绝了更新请求（HTTP {status}）："
                                   f"{answer.get('detail') or answer}")
        sleep(poll)
    if soft:
        return None
    raise CliError(f"等待桌面壳确认更新请求超时（request_id={request_id}）")


def status_matches(status: Dict[str, Any], restart_id: str) -> bool:
    """True only when the restart-status names exactly this restart.

    A status with another id — or with no id at all — is some other run's leftover and never
    answers this one; the shell knows the id it queued, so a terminal `ready` without it is
    not evidence about this restart.
    """
    if not restart_id:
        return False
    return str(status.get("restart_id") or "") == str(restart_id)


def wait_for_correlated_ready(opener, base: str, before: Dict[str, Any], restart_id: str,
                              timeout: float, *, poll: float = POLL_SEC,
                              clock=time.monotonic,
                              sleep=time.sleep) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """(restart-status, hub info) once the *new* hub finished resuming this restart.

    The status must name this `restart_id`, so a ready left over from an earlier restart of the
    same installation never answers this run.
    """
    deadline = clock() + max(0.05, timeout)
    last: Dict[str, Any] = {}
    while clock() < deadline:
        status = get_json(opener, base + "/api/hub/restart-status")
        if (status and not status.get("http_status")
                and str(status.get("phase") or "") in TERMINAL_PHASES
                and status_matches(status, restart_id)):
            info = get_json(opener, base + "/api/hub/info")
            if hub_is_newer(before, info):
                return status, info
        last = status or last
        sleep(poll)
    raise CliError("等待 Hub 重启完成超时（最后一次看到的阶段："
                   f"{last.get('phase') if last else 'Hub 无应答'}）")


def verify_committed_target(journal: Optional[Dict[str, Any]], expected_sha: Optional[str],
                            target: Optional[Path],
                            sha: Callable[[Path], str] = sha256_file) -> Dict[str, Any]:
    """Check the swapped EXE against `new_exe_sha256`, when either side is known."""
    plan = (journal or {}).get("plan")
    plan = plan if isinstance(plan, dict) else {}
    digest = str(expected_sha or plan.get("new_exe_sha256") or "").strip().lower()
    path_text = str(target or plan.get("target_exe") or "").strip()
    if not digest or not path_text:
        return {"ok": True, "checked": False}
    try:
        actual = sha(Path(path_text)).lower()
    except OSError as exc:
        return {"ok": False, "checked": True, "error": f"无法读取目标 EXE {path_text}：{exc}"}
    if actual != digest:
        return {"ok": False, "checked": True, "sha256": actual,
                "error": f"目标 EXE 的 SHA-256 与升级结果不一致：实际 {actual}，期望 {digest}"}
    return {"ok": True, "checked": True, "sha256": actual}


def wait_for_update_restart(opener, base: str, portable_root: Path, restart_id: str,
                            before: Dict[str, Any], *, timeout: float, poll: float,
                            expected_sha: Optional[str] = None,
                            target: Optional[Path] = None,
                            sha: Callable[[Path], str] = sha256_file,
                            clock=time.monotonic, sleep=time.sleep) -> Dict[str, Any]:
    """Follow the shell's attempt journal, then the restarted hub.

    Returns one of `{"state": "ready"|"failed_resume"|"failed"|"timeout", ...}`:
    `ready` means the new EXE is committed and the hub resumed, `failed_resume` means it is
    committed but at least one session could not come back, `failed` means the transaction was
    rejected, rolled back or left in `recovery_required`, `timeout` means we never learned.

    A trial hub can answer `ready` while the journal is still `booting` — the helper may yet
    decide to roll back — so `committed` (for this `restart_id`) is required *first*, then the
    swapped EXE's SHA-256, and only then a terminal `/api/hub/restart-status` that names exactly
    this restart. Nothing is ever reported as committed on the strength of the hub alone.
    """
    deadline = clock() + max(0.05, float(timeout))
    last_status: Dict[str, Any] = {}
    journal: Optional[Dict[str, Any]] = None
    journal_phase = ""
    committed = False
    while clock() < deadline:
        journal = read_journal(portable_root, restart_id) or journal
        if journal is not None:
            journal_phase = str(journal.get("phase") or "") or journal_phase
            if journal_phase in ATTEMPT_FAILURE_PHASES:
                return {"state": "failed", "phase": journal_phase, "journal": journal,
                        "journal_phase": journal_phase,
                        "journal_error": str(journal.get("error") or "") or None,
                        "error": str(journal.get("error") or "") or None,
                        "error_code": normalized_error_code(journal_phase)}
            if journal_phase in ATTEMPT_COMMITTED_PHASES and not committed:
                verdict = verify_committed_target(journal, expected_sha, target, sha=sha)
                if not verdict["ok"]:
                    return {"state": "failed", "phase": "committed", "journal": journal,
                            "journal_phase": journal_phase,
                            "journal_error": str(journal.get("error") or "") or None,
                            "error": verdict["error"], "error_code": "exe_hash_mismatch"}
                committed = True
        if not committed:
            result = read_attempt_result(portable_root, restart_id)
            if isinstance(result, dict) and result.get("ok") is False:
                phase = str(result.get("phase") or "") or "failed"
                reason = str(result.get("message") or result.get("detail")
                             or result.get("error") or "") or None
                return {"state": "failed", "phase": phase, "journal": journal,
                        "result": result, "journal_phase": phase, "journal_error": reason,
                        "error": reason, "error_code": (str(result.get("error_code") or "")
                                                        or normalized_error_code(
                                                            phase, LEGACY_ERROR_CODES))}
        status = get_json(opener, base + "/api/hub/restart-status")
        if (committed and status and not status.get("http_status")
                and str(status.get("phase") or "") in TERMINAL_PHASES
                and status_matches(status, restart_id)):
            info = get_json(opener, base + "/api/hub/info")
            if hub_is_newer(before, info):
                return {"state": "ready" if str(status.get("phase")) == "ready"
                        else "failed_resume",
                        "phase": str(status.get("phase")), "status": status, "info": info,
                        "journal": journal, "committed": True}
        last_status = status or last_status
        sleep(poll)
    return {"state": "timeout", "journal": journal, "committed": committed,
            "phase": journal_phase or (last_status.get("phase") if last_status else ""),
            "error": ("等待桌面壳完成 EXE 替换超时（最后阶段："
                      f"{journal_phase or (last_status.get('phase') if last_status else '无记录')}）")}


# ---------------------------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------------------------
def session_summary(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    if isinstance(payload, dict) and isinstance(payload.get("sessions"), list):
        rows = [row for row in payload["sessions"] if isinstance(row, dict)]
    live = [row for row in rows if str(row.get("status") or "") in LIVE_STATUSES]
    return {
        "count": len(rows),
        "live_count": len(live),
        "live": [{"session_id": row.get("session_id"), "engine": row.get("engine"),
                  "status": row.get("status"), "title": row.get("title")} for row in live],
    }


def cmd_status(args, *, opener=None) -> Tuple[int, Dict[str, Any]]:
    opener = opener or make_opener()
    root = Path(args.portable_root)
    out: Dict[str, Any] = {"ok": True, "command": "status", "portable_root": str(root)}
    try:
        launch = load_launch(root)
    except CliError as exc:
        launch = None
        out["ok"] = False
        out["launch_error"] = str(exc)
    out["launch"] = redacted_launch(launch) if launch else None
    port = int(args.port or (launch or {}).get("port") or 4444)
    out["port"] = port
    base = hub_base(port)
    for key, path in (("hub", "/api/hub/info"), ("health", "/health"),
                      ("restart_status", "/api/hub/restart-status"), ("sessions", "/api/sessions")):
        value = get_json(opener, base + path)
        out[key] = value if value is not None else {"error": "Hub 没有应答"}
    out["desktop_update"] = desktop_update_summary(desktop_update_status(opener, base))
    out["session_summary"] = session_summary(out.get("sessions"))
    out["restart_plan"] = pending_plan(root)
    data_dir = data_dir_of(launch, root) if launch else root / "data"
    out["resume_on_start"] = {
        "pending_request": (data_dir / "resume_on_start.json").is_file(),
        "result": read_json_file(data_dir / "resume_on_start.result.json"),
    }
    out["restart_plan_result"] = read_json_file(plan_result_path(root))
    return (0 if launch else EXIT_ERROR), out


# ---------------------------------------------------------------------------------------------
# restart
# ---------------------------------------------------------------------------------------------
def hub_plan(root: Path, launch: Dict[str, Any], restart_id: str, mode: str,
             *, wall=time.time) -> Dict[str, Any]:
    app_pid = int(launch.get("app_pid") or 0)
    requested_at = wall()
    return {
        "version": 1,
        "restart_id": restart_id,
        "mode": mode,
        "requested_at": requested_at,
        "expires_at": requested_at + PLAN_SEC,
        "port": int(launch["port"]),
        "app_pid": app_pid,
        "app_creation_time": int(launch.get("app_creation_time") or 0),
        "hub_pid": int(launch.get("pid") or 0),
        "hub_creation_time": int(launch.get("creation_time") or 0),
        "data_dir": str(data_dir_of(launch, root)),
        # Null for a hub restart: the shell reads these as optional, and only `replace-exe` fills
        # them. A `null` is never mistaken for a real path.
        "target_exe": None,
        "old_exe_sha256": None,
        "new_exe": None,
        "new_exe_sha256": None,
        "staged_exe": None,
        "backup_exe": None,
    }


def restart_outcome_fields(out: Dict[str, Any], receipt: Optional[Dict[str, Any]],
                               *, hub_version: Optional[str], fallback_to: Optional[str] = None,
                               ) -> None:
    """`auto_upgraded` / `from_version` / `to_version` / `rolled_back`, from the receipt."""
    receipt = receipt or {}
    out["from_version"] = receipt.get("from_version") or hub_version
    out["to_version"] = receipt.get("to_version") or fallback_to or out["from_version"]
    out["rolled_back"] = receipt.get("rolled_back") is True


def cmd_restart(args, *, opener=None, clock=time.monotonic, sleep=time.sleep,
                wall=time.time, query_exe: Callable[[int], Optional[str]] = query_process_image,
                ) -> Tuple[int, Dict[str, Any]]:
    opener = opener or make_opener()
    root = Path(args.portable_root)
    # One deadline for the whole command: POST, receipt, journal and resume share it.
    deadline = clock() + max(0.0, float(args.timeout_seconds))
    out: Dict[str, Any] = {"ok": False, "command": "restart", "portable_root": str(root)}
    launch = load_launch(root)
    stale = pending_plan(root)
    if stale is not None:
        raise CliError(f"已有未过期的 restart_plan.json（restart_id={stale.get('restart_id')}），"
                       "先等它过期或确认上一次重启的进程已结束")
    port = int(launch["port"])
    base = hub_base(port)
    headers = token_headers(launch)
    before = get_json(opener, base + "/api/hub/info")
    if before is None or before.get("http_status"):
        raise CliError("Hub 没有应答 /api/hub/info：先确认它正在运行")
    hub_version = str(before.get("version") or "") or None
    status = probe_desktop_update(opener, base,
                                  timeout=min(5.0, remaining_seconds(deadline, clock)))
    if bridge_supported(status):
        try:
            return restart_via_bridge(args, out=out, opener=opener, root=root, launch=launch,
                                     before=before, status=status, headers=headers,
                                     hub_version=hub_version, deadline=deadline,
                                     clock=clock, sleep=sleep)
        except LegacyBridge as fallback:
            out["note"] = f"{fallback}；改用 /api/hub/graceful-restart"
            # The bridge never queued anything: drop its half-filled fields before the legacy run.
            for key in ("receipt", "request_id", "receipt_mode", "auto_upgrade_requested",
                        "staged_version"):
                out.pop(key, None)
    out["route"] = "legacy"
    return restart_legacy(args, out=out, opener=opener, root=root, launch=launch, before=before,
                          headers=headers, hub_version=hub_version, deadline=deadline,
                          clock=clock, sleep=sleep, wall=wall, query_exe=query_exe)


def restart_via_bridge(args, *, out: Dict[str, Any], opener, root: Path, launch: Dict[str, Any],
                       before: Dict[str, Any], status: Dict[str, Any], headers: Dict[str, str],
                       hub_version: Optional[str], deadline: float, clock, sleep,
                       ) -> Tuple[int, Dict[str, Any]]:
    """Queue the restart on the v2 shell and follow its receipt, journal and hub."""
    out["route"] = "desktop-update-cli"
    candidate = None
    if (not bool(args.no_auto_upgrade) and status.get("auto_apply_eligible") is True
            and str(status.get("stage_id") or "") and str(status.get("staged_version") or "")):
        candidate = {"stage_id": str(status["stage_id"]), "version": str(status["staged_version"])}
    out["auto_upgrade_requested"] = candidate is not None
    out["staged_version"] = candidate["version"] if candidate else None
    command = cli_command(args, operation="restart", candidate=candidate)
    request_id = uuid.uuid4().hex
    out["request_id"] = request_id
    out["from_version"] = hub_version
    out["to_version"] = candidate["version"] if candidate else hub_version
    base = hub_base(int(launch["port"]))
    status_code: Optional[int] = None
    answer: Dict[str, Any] = {}
    resubmit = False
    try:
        status_code, answer = post_cli_request(
            opener, base, headers, request_id, command,
            timeout=min(BRIDGE_TIMEOUT_SEC, remaining_seconds(deadline, clock)))
    except HubUnreachable as exc:
        # The queue write may have landed; the same request_id goes out again and the bridge
        # answers with the receipt or `replayed: true` instead of a second command.
        resubmit = True
        out["note"] = f"更新请求没有得到确认响应（可能已排队）；用同一 request_id 继续等待：{exc}"
    if status_code == 404:
        raise LegacyBridge("POST /api/hub/desktop-update/cli 返回 404（没有 CLI 更新通道）")
    if status_code not in (202, None):
        raise CliError(f"桌面壳拒绝了更新请求（HTTP {status_code}）："
                       f"{answer.get('detail') or answer}")
    # A 202 is the only proof the shell queued the request; a timeout is not, and the answer
    # must say so rather than pretend the command is on its way.
    acknowledged = status_code == 202

    receipt = answer.get("result") if isinstance(answer.get("result"), dict) else None
    if isinstance(receipt, dict) and str(receipt.get("request_id") or "") != request_id:
        receipt = None
    if receipt is None:
        grace = (min(NO_WAIT_GRACE_SEC, remaining_seconds(deadline, clock, minimum=0.0))
                 if args.no_wait else remaining_seconds(deadline, clock))
        receipt = wait_for_receipt(
            opener, base, headers, root, request_id, command,
            timeout=max(0.05, grace), poll=args.poll_seconds, resubmit=resubmit,
            soft=bool(args.no_wait), clock=clock, sleep=sleep)
    if receipt is None:
        if not acknowledged:
            out.update({"ok": False, "phase": "unconfirmed", "auto_upgraded": None,
                        "rolled_back": False, "error_code": "queue_unconfirmed",
                        "error": ("POST /api/hub/desktop-update/cli 没有得到 202 确认，"
                                  "也没有等到回执：这次请求是否已经排队无法确认；"
                                  "先用 status 核对，不要重复提交")})
            return EXIT_ERROR, out
        if not args.no_wait:
            raise CliError(f"等待桌面壳确认更新请求超时（request_id={request_id}）")
        auto_upgraded = False if bool(args.no_auto_upgrade) else None
        out.update({"ok": True, "phase": "queued", "auto_upgraded": auto_upgraded,
                    "rolled_back": False,
                    "note": "更新请求已排队；没有等待桌面壳写回结果（--no-wait）"})
        return EXIT_OK, out

    out["receipt"] = receipt
    mode = str(receipt.get("mode") or "")
    phase = str(receipt.get("phase") or "")
    restart_id = str(receipt.get("restart_id") or "")
    out["receipt_mode"] = mode or None
    out["restart_id"] = restart_id or None
    restart_outcome_fields(out, receipt, hub_version=hub_version,
                           fallback_to=candidate["version"] if candidate else hub_version)

    if phase in RECEIPT_FAILURE_PHASES and not (mode == "hub" and phase == "failed"
                                               and restart_id):
        # `failed` from a plain restart is the one failure the hub itself may contradict (it is
        # the resume, not the command, that failed); everything else ends here. Without a
        # restart_id there is nothing to correlate, so the receipt's own verdict stands.
        out.update({"phase": phase, "auto_upgraded": False,
                    "rolled_back": phase == "rolled_back" or receipt.get("rolled_back") is True,
                    "error_code": receipt.get("error_code") or None,
                    "error": (receipt.get("error") or receipt.get("error_code")
                              or f"桌面壳拒绝了更新请求（{phase}）")})
        return EXIT_ERROR, out

    if args.no_wait:
        auto_upgraded = receipt_auto_upgraded(receipt, mode)
        if auto_upgraded is None and not mode and not candidate:
            # No mode at all means a plain restart: nothing was swapped in.
            auto_upgraded = False
        if mode == "hub" and phase == "failed":
            # The shell already reported an incomplete restart; the sessions are what failed.
            out.update({"ok": False, "phase": phase, "auto_upgraded": False,
                        "rolled_back": False,
                        "error_code": receipt.get("error_code") or "resume_failed",
                        "error": receipt.get("error") or "桌面壳报告这次重启没有完成"})
            return EXIT_PARTIAL, out
        out.update({"ok": True, "phase": phase or "queued", "auto_upgraded": auto_upgraded,
                    "rolled_back": receipt.get("rolled_back") is True})
        out["note"] = "更新请求已交给桌面壳；没有等待结果（--no-wait）"
        return EXIT_OK, out

    if mode == "replace-exe":
        return follow_replace_receipt(args, out=out, opener=opener, root=root, before=before,
                                      receipt=receipt, restart_id=restart_id, base=base,
                                      deadline=deadline, clock=clock, sleep=sleep)

    if not restart_id:
        out.update({"ok": False, "phase": "failed", "auto_upgraded": False,
                    "error_code": "restart_id_missing",
                    "error": "桌面壳的回执没有 restart_id：无法把这次重启和 Hub 的 restart-status 对上"})
        return EXIT_ERROR, out
    try:
        final_status, final_info = wait_for_correlated_ready(
            opener, base, before, restart_id, remaining_seconds(deadline, clock),
            poll=args.poll_seconds, clock=clock, sleep=sleep)
    except CliError as exc:
        if phase in RECEIPT_FAILURE_PHASES:
            # The receipt already said the restart failed and the hub never confirmed: keep
            # the shell's own code instead of inventing a success or a timeout.
            out.update({"ok": False, "phase": phase,
                        "auto_upgraded": receipt_auto_upgraded(receipt, mode),
                        "error_code": receipt.get("error_code") or "restart_unconfirmed",
                        "error": str(exc)})
        else:
            out.update({"ok": False, "phase": "timeout", "auto_upgraded": None,
                        "error_code": "restart_timeout", "error": str(exc)})
        return EXIT_ERROR, out
    out.update({"hub": final_info, "status": final_status,
                "sessions": final_status.get("result") or {},
                "phase": final_status.get("phase")})
    code = exit_code_for(final_status)
    out.update({"ok": code == EXIT_OK,
                "auto_upgraded": receipt_auto_upgraded(receipt, mode),
                "rolled_back": False})
    if code != EXIT_OK:
        failed = final_status.get("failed_count")
        out["error_code"] = "resume_failed"
        out["error"] = ("Hub 已重启，但有会话没有恢复"
                        + (f"（failed_count={failed}）" if failed is not None else ""))
    return code, out


def receipt_auto_upgraded(receipt: Dict[str, Any], mode: str) -> Optional[bool]:
    """What the receipt proved about the EXE; `None` when it only says "accepted"."""
    value = receipt.get("auto_upgraded")
    if value is True or value is False:
        return value
    if mode == "hub":
        return False
    return None


def follow_replace_receipt(args, *, out: Dict[str, Any], opener, root: Path,
                           before: Dict[str, Any], receipt: Dict[str, Any], restart_id: str,
                           base: str, deadline: float, clock, sleep) -> Tuple[int, Dict[str, Any]]:
    """Wait for the shell's journal to commit, then for the hub it started to resume."""
    if not restart_id:
        out.update({"ok": False, "phase": "failed", "auto_upgraded": False,
                    "error_code": "restart_id_missing",
                    "error": "桌面壳的回执没有 restart_id：无法把这次换 EXE 和 attempt 日志对上"})
        return EXIT_ERROR, out
    expected_sha = str(receipt.get("new_exe_sha256") or "") or None
    target_text = str(receipt.get("target_exe") or "")
    outcome = wait_for_update_restart(
        opener, base, root, restart_id, before,
        timeout=remaining_seconds(deadline, clock), poll=args.poll_seconds,
        expected_sha=expected_sha, target=Path(target_text) if target_text else None,
        clock=clock, sleep=sleep)
    state = str(outcome.get("state") or "")
    journal = outcome.get("journal") if isinstance(outcome.get("journal"), dict) else {}
    out["journal"] = outcome.get("journal")
    if state == "failed":
        phase = str(outcome.get("phase") or "failed")
        out.update({"ok": False, "phase": phase, "auto_upgraded": False,
                    "rolled_back": phase == "rolled_back",
                    "error_code": outcome.get("error_code") or normalized_error_code(phase),
                    "journal_error": (outcome.get("journal_error") or journal.get("error")
                                      or None),
                    "error": outcome.get("error") or f"桌面壳报告更新失败（{phase}）",
                    "attempt_result": outcome.get("result")})
        return EXIT_ERROR, out
    if state == "timeout":
        out.update({"ok": False, "phase": outcome.get("phase") or "timeout",
                    "auto_upgraded": True if outcome.get("committed") else None,
                    "error_code": "update_timeout",
                    "error": outcome.get("error") or "等待桌面壳完成更新超时"})
        return EXIT_ERROR, out
    code = EXIT_OK if state == "ready" else EXIT_PARTIAL
    out.update({"ok": code == EXIT_OK, "phase": str(outcome.get("phase") or state),
                "status": outcome.get("status"), "hub": outcome.get("info"),
                "sessions": (outcome.get("status") or {}).get("result") or {},
                "auto_upgraded": True, "rolled_back": False})
    if code == EXIT_PARTIAL:
        failed = (outcome.get("status") or {}).get("failed_count")
        out["error_code"] = "resume_failed"
        out["error"] = ("新版本已换好并重启，但有会话没有恢复"
                        + (f"（failed_count={failed}）" if failed is not None else ""))
    return code, out


def restart_legacy(args, *, out: Dict[str, Any], opener, root: Path, launch: Dict[str, Any],
                   before: Dict[str, Any], headers: Dict[str, str],
                   hub_version: Optional[str], deadline: float, clock, sleep, wall,
                   query_exe: Callable[[int], Optional[str]]) -> Tuple[int, Dict[str, Any]]:
    """The pre-bridge restart: a v1 `restart_plan.json` and `POST /api/hub/graceful-restart`."""
    base = hub_base(int(launch["port"]))
    restart_id = uuid.uuid4().hex
    plan = hub_plan(root, launch, restart_id, "hub", wall=wall)
    app_pid = int(launch.get("app_pid") or 0)
    try:
        image = query_exe(app_pid) if app_pid else None
    except Exception:
        image = None
    if image:
        plan["target_exe"] = image
    out["plan"] = plan
    write_json_atomic(plan_path(root), plan)

    body = {"mode": "hub", "restart_id": restart_id, **continue_fields(args)}
    unconfirmed = ""
    try:
        status, answer = request_json(
            opener, base + "/api/hub/graceful-restart", method="POST", body=body,
            headers=headers, timeout=min(10.0, remaining_seconds(deadline, clock)))
    except HubUnreachable as exc:
        verdict = post_verdict(opener, base, exc)
        if verdict == "dropped":
            clear_plan(root, restart_id)
            raise CliError(f"重启请求发不出去：{exc}")
        # A read timeout or a cut response: the hub may already be stopping for this restart, so
        # dropping the plan would leave the shell with an unexplained stop. Wait for it instead.
        unconfirmed = str(exc)
        status, answer = 0, {"unconfirmed": True, "reason": unconfirmed}
    if status not in (200, 202, 0):
        clear_plan(root, restart_id)
        raise CliError(f"Hub 拒绝了重启请求（HTTP {status}）：{answer.get('detail') or answer}")
    out["accepted"] = {"http_status": status, **answer}
    out["restart_id"] = restart_id
    if unconfirmed:
        out["accepted"]["unconfirmed"] = True
        out["note"] = ("重启请求没有得到确认响应（可能已被受理，Hub 正在关停）；"
                       f"保留 restart_plan.json 并继续等待：{unconfirmed}")

    if args.no_wait:
        out.update({"ok": True, "phase": "stopping", "auto_upgraded": False,
                    "from_version": hub_version, "to_version": hub_version, "rolled_back": False})
        note = "已请求重启；桌面壳会自动拉起新 Hub。没有等待恢复结果（--no-wait）"
        out["note"] = f"{out['note']} {note}" if unconfirmed else note
        return EXIT_OK, out

    started = clock()
    final_status, final_info = wait_for_terminal(
        opener, base, before, remaining_seconds(deadline, clock), poll=args.poll_seconds,
        clock=clock, sleep=sleep)
    out["hub"] = final_info
    out["status"] = final_status
    out["phase"] = final_status.get("phase")
    out["sessions"] = final_status.get("result") or {}
    code = exit_code_for(final_status)
    out["ok"] = code == EXIT_OK
    out.update({"auto_upgraded": False, "from_version": hub_version, "to_version": hub_version,
                "rolled_back": False})
    if code != EXIT_OK:
        out["error_code"] = "resume_failed"
        out["error"] = "Hub 已重启，但有会话没有恢复"
    out["waited_seconds"] = round(clock() - started, 1)
    # The shell has started the new hub by now; this plan has done its job.
    clear_plan(root, restart_id)
    return code, out


def clear_plan(root: Path, restart_id: str) -> None:
    """Remove the plan this run wrote, never someone else's."""
    try:
        raw = read_json_file(plan_path(root))
    except Exception:
        return
    if raw is None or str(raw.get("restart_id") or "") != restart_id:
        return
    try:
        plan_path(root).unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------------------------------------
# replace-exe
# ---------------------------------------------------------------------------------------------
def resolve_target_exe(args, launch: Dict[str, Any],
                       query_exe: Callable[[int], Optional[str]]) -> Path:
    if args.target_exe:
        return Path(args.target_exe).expanduser().resolve()
    app_pid = int(launch.get("app_pid") or 0)
    image = query_exe(app_pid) if app_pid else None
    if not image:
        raise CliError("无法确定桌面 App 的 EXE 路径（launch.json 的 app_pid 已退出？）；"
                       "用 --target-exe 指定要替换的 EXE")
    return Path(image).resolve()


def is_dist_build(path: Path) -> bool:
    parts = [part.lower() for part in Path(path).parts]
    return "desktop" in parts and "dist" in parts and parts.index("dist") > parts.index("desktop")


def precheck_replace(args, *, probe: Optional[Callable[[Path], Dict[str, Any]]],
                     query_exe: Callable[[int], Optional[str]],
                     sha: Callable[[Path], str]) -> Dict[str, Any]:
    """Everything that can refuse the update; it never writes, copies or stops anything."""
    new_exe = Path(args.new_exe).expanduser().resolve()
    if not new_exe.is_file():
        raise CliError(f"找不到新 EXE：{new_exe}")
    new_sha = sha(new_exe).lower()
    expected = str(args.sha256 or "").strip().lower() or sidecar_sha256(new_exe)
    if expected and expected != new_sha:
        raise CliError(f"新 EXE 的 SHA-256 与期望不符：实际 {new_sha}，期望 {expected}")
    build: Dict[str, Any] = {}
    if not args.skip_build_probe:
        build = (probe or probe_build_info)(new_exe)
        if build.get("portable") is not True:
            raise CliError("新 EXE 不是便携构建（--print-build-info 没有 portable:true）")
        reported = str(build.get("exe_sha256") or "").strip().lower()
        if reported != new_sha:
            raise CliError(f"新 EXE 自报的 exe_sha256 与文件不符：{reported or '（空）'} != {new_sha}")
    root = Path(args.portable_root)
    launch = load_launch(root)
    target = resolve_target_exe(args, launch, query_exe)
    if not target.is_file():
        raise CliError(f"要替换的 EXE 不存在：{target}")
    if same_path(target, new_exe):
        raise CliError("--target-exe 与新 EXE 是同一个文件：这不是升级")
    if is_dist_build(target):
        raise CliError(f"拒绝升级运行在 {target.parent} 的构建产物；请先部署到正式位置")
    stale = pending_plan(root)
    if stale is not None:
        raise CliError(f"已有未过期的 restart_plan.json（restart_id={stale.get('restart_id')}）")
    return {"new_exe": new_exe, "new_sha256": new_sha, "target_exe": target,
            "launch": launch, "build": build}


def relaunch_via_explorer(exe: Path) -> bool:
    """Start `exe` through the shell, outside this process, as a last resort.

    Windows-only; the call is isolated here so a test can inject its own hook. `explorer.exe`
    starts the app the way a user double-clicking it would, and the new process is not in this
    CLI's job object, so it survives the CLI's exit.
    """
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteW.restype = ctypes.c_void_p
    shell32.ShellExecuteW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                      wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int]
    result = shell32.ShellExecuteW(None, "open", str(exe), None, None, 1)
    return bool(result) and int(result) > 32


def wait_for_old_hub_gone(opener, base: str, before: Dict[str, Any], timeout: float, *,
                          poll: float = POLL_SEC, clock=time.monotonic,
                          sleep=time.sleep) -> bool:
    """True once the hub that was running before is no longer answering on its port."""
    old_pid = str((before or {}).get("pid") or "")
    deadline = clock() + max(0.5, float(timeout))
    while True:
        info = get_json(opener, base + "/api/hub/info")
        if not info or info.get("http_status"):
            return True
        pid = str(info.get("pid") or "")
        if not old_pid or not pid or pid != old_pid:
            # Another hub answers where the old one was: it is already gone.
            return True
        if clock() >= deadline:
            return False
        sleep(poll)


def hub_pid_now(opener, base: str) -> Optional[int]:
    """The pid of the hub that answers on this port right now, or None when none answers."""
    info = get_json(opener, base + "/api/hub/info")
    if not info or info.get("http_status"):
        return None
    try:
        pid = int(info.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    return pid or None


def recover_after_helper_failure(opener, base: str, before: Dict[str, Any], target: Path, *,
                                 helper_error: str, launch_exe: Callable[[Path], bool],
                                 timeout: float, poll: float = POLL_SEC,
                                 clock=time.monotonic, sleep=time.sleep) -> Dict[str, Any]:
    """What the CLI reports and does after the helper failed to start, with the hub already told to stop.

    The new EXE was never swapped in, so the honest outcome is "no upgrade": the old EXE is
    started again once the old hub has left, unless the shell has already brought a hub back.
    """
    out: Dict[str, Any] = {"ok": False, "phase": "helper_launch_failed",
                           "helper_launch_failed": True, "helper_error": helper_error,
                           "exe_replaced": False, "auto_upgraded": False}
    if not wait_for_old_hub_gone(opener, base, before, timeout, poll=poll, clock=clock, sleep=sleep):
        out.update({"recovered": False,
                    "recovery": "旧 Hub 仍未退出，未尝试兜底拉起；请稍后手动启动，或检查 restart_plan.json"})
        return out
    old_pid = (before or {}).get("pid")
    pid_now = hub_pid_now(opener, base)
    if pid_now and (not old_pid or str(pid_now) != str(old_pid)):
        out.update({"recovered": True, "recovery": "桌面壳已拉起新的 Hub（pid 已变化），无需兜底"})
        return out
    try:
        started = bool(launch_exe(target))
    except Exception as exc:  # a fallback that fails must still answer, not traceback
        out.update({"recovered": False, "recovery": f"兜底拉起原 EXE 失败：{exc}"})
        return out
    out.update({"recovered": started,
                "recovery": ("已用 explorer 兜底拉起原 EXE（旧版本重新运行）" if started
                             else "兜底拉起原 EXE 未成功：请手动启动")})
    return out


def cmd_replace_exe(args, *, opener=None, probe=None,
                    query_exe: Callable[[int], Optional[str]] = query_process_image,
                    sha: Callable[[Path], str] = sha256_file,
                    spawn_helper: Callable[[Path, Path], None] = shell_execute_helper,
                    launch_exe: Callable[[Path], bool] = relaunch_via_explorer,
                    clock=time.monotonic, sleep=time.sleep, wall=time.time,
                    ) -> Tuple[int, Dict[str, Any]]:
    opener = opener or make_opener()
    root = Path(args.portable_root)
    # One deadline for the whole command: POST, receipt, journal and resume share it.
    deadline = clock() + max(0.0, float(args.timeout_seconds))
    out: Dict[str, Any] = {"ok": False, "command": "replace-exe", "portable_root": str(root)}
    staged = bool(getattr(args, "staged", False))
    option_exe = str(getattr(args, "new_exe_option", "") or "")
    positional_exe = str(getattr(args, "new_exe", "") or "")
    if staged and (option_exe or positional_exe):
        raise CliError("--staged 与本地 EXE 路径只能二选一")
    if option_exe and positional_exe:
        raise CliError("<new_exe> 与 --new-exe 只能给一个")
    if not staged and not (option_exe or positional_exe):
        raise CliError("replace-exe 需要 <new_exe> 或 --new-exe（或者 --staged）")
    args.new_exe = option_exe or positional_exe

    if staged:
        return replace_staged_via_bridge(
            args, out=out, opener=opener, root=root, query_exe=query_exe, sha=sha,
            deadline=deadline, clock=clock, sleep=sleep, wall=wall)
    checked = precheck_replace(args, probe=probe, query_exe=query_exe, sha=sha)
    new_exe, new_sha = checked["new_exe"], checked["new_sha256"]
    target, launch = checked["target_exe"], checked["launch"]
    out["new_exe"] = str(new_exe)
    out["new_exe_sha256"] = new_sha
    out["target_exe"] = str(target)
    out["build"] = checked["build"]
    base = hub_base(int(launch["port"]))
    status = probe_desktop_update(opener, base,
                                  timeout=min(5.0, remaining_seconds(deadline, clock)))
    if bridge_supported(status):
        try:
            return replace_via_bridge(args, out=out, opener=opener, root=root, launch=launch,
                                      status=status, new_exe=new_exe, new_sha=new_sha,
                                      target=target, deadline=deadline, clock=clock,
                                      sleep=sleep, sha=sha)
        except LegacyBridge as fallback:
            out["note"] = f"{fallback}；改用本地暂存 + 升级助手"
            # Nothing was queued; the legacy route rewrites the fields it needs.
            for key in ("receipt", "request_id", "receipt_mode"):
                out.pop(key, None)
    out["route"] = "legacy"
    return replace_legacy(args, out=out, opener=opener, root=root, launch=launch,
                          new_exe=new_exe, new_sha=new_sha, target=target, sha=sha,
                          spawn_helper=spawn_helper, launch_exe=launch_exe,
                          deadline=deadline, clock=clock, sleep=sleep, wall=wall,
                          checked=checked)


def replace_staged_via_bridge(args, *, out: Dict[str, Any], opener, root: Path,
                              query_exe: Callable[[int], Optional[str]], sha: Callable[[Path], str],
                              deadline,
                              clock, sleep,
                              wall) -> Tuple[int, Dict[str, Any]]:
    """`--staged`: upgrade to what the shell already downloaded, without a local EXE path."""
    out["route"] = "desktop-update-cli"
    launch = load_launch(root)
    base = hub_base(int(launch["port"]))
    status = probe_desktop_update(opener, base,
                                  timeout=min(5.0, remaining_seconds(deadline, clock)))
    if not bridge_supported(status):
        raise CliError("--staged 需要支持桌面更新的桌面壳：这个 Hub 没有 /api/hub/desktop-update 桥")
    candidate = staged_candidate(status)
    if candidate is None:
        raise CliError("桌面壳没有已暂存的更新（stage_id / staged_version 为空）：先让它完成检查与下载")
    target = None
    if args.target_exe:
        target = Path(args.target_exe).expanduser().resolve()
    else:
        try:
            target = resolve_target_exe(args, launch, query_exe)
        except CliError:
            target = None
    out.update({"new_exe": None, "new_exe_sha256": None, "staged_version": candidate["version"],
                "stage_id": candidate["stage_id"],
                "target_exe": str(target) if target else None, "build": {}})
    return replace_via_bridge(args, out=out, opener=opener, root=root, launch=launch,
                              status=status, new_exe=None, new_sha=None, target=target,
                              deadline=deadline, clock=clock, sleep=sleep, sha=sha,
                              candidate=candidate)


def replace_via_bridge(args, *, out: Dict[str, Any], opener, root: Path, launch: Dict[str, Any],
                       status: Dict[str, Any], new_exe: Optional[Path],
                       new_sha: Optional[str], target: Optional[Path], deadline: float,
                       clock, sleep,
                       sha: Callable[[Path], str],
                       candidate: Optional[Dict[str, str]] = None
                       ) -> Tuple[int, Dict[str, Any]]:
    """Hand `replace-exe` to the v2 shell: it owns the plan, the journal and the apply lock."""
    out["route"] = "desktop-update-cli"
    if candidate is None and new_exe is not None:
        candidate = staged_candidate(status)
    base = hub_base(int(launch["port"]))
    before = get_json(opener, base + "/api/hub/info")
    if before is None or before.get("http_status"):
        raise CliError("Hub 没有应答 /api/hub/info：先确认它正在运行")
    headers = token_headers(launch)
    command = cli_command(args, operation="replace-exe", candidate=candidate,
                          local_exe=str(new_exe) if new_exe else None,
                          target_exe=str(target) if target else None,
                          sha256=new_sha, dry_run=bool(args.dry_run))
    request_id = uuid.uuid4().hex
    out["request_id"] = request_id
    out["from_version"] = (str(before.get("version") or "") or None)
    out["to_version"] = (candidate or {}).get("version")
    status_code: Optional[int] = None
    answer: Dict[str, Any] = {}
    resubmit = False
    try:
        status_code, answer = post_cli_request(
            opener, base, headers, request_id, command,
            timeout=min(BRIDGE_TIMEOUT_SEC, remaining_seconds(deadline, clock)))
    except HubUnreachable as exc:
        resubmit = True
        out["note"] = f"更新请求没有得到确认响应（可能已排队）；用同一 request_id 继续等待：{exc}"
    if status_code == 404:
        raise LegacyBridge("POST /api/hub/desktop-update/cli 返回 404（没有 CLI 更新通道）")
    if status_code not in (202, None):
        raise CliError(f"桌面壳拒绝了更新请求（HTTP {status_code}）："
                       f"{answer.get('detail') or answer}")

    receipt = answer.get("result") if isinstance(answer.get("result"), dict) else None
    if isinstance(receipt, dict) and str(receipt.get("request_id") or "") != request_id:
        receipt = None
    if receipt is None:
        receipt = wait_for_receipt(
            opener, base, headers, root, request_id, command,
            timeout=remaining_seconds(deadline, clock), poll=args.poll_seconds,
            resubmit=resubmit, clock=clock, sleep=sleep)

    out["receipt"] = receipt
    mode = str(receipt.get("mode") or "")
    phase = str(receipt.get("phase") or "")
    restart_id = str(receipt.get("restart_id") or "")
    out["receipt_mode"] = mode or None
    out["restart_id"] = restart_id or None
    out["from_version"] = receipt.get("from_version") or out.get("from_version")
    out["to_version"] = receipt.get("to_version") or out.get("to_version")
    out["rolled_back"] = receipt.get("rolled_back") is True

    if phase in RECEIPT_FAILURE_PHASES:
        out.update({"phase": phase,
                    "auto_upgraded": False,
                    "rolled_back": phase == "rolled_back" or receipt.get("rolled_back") is True,
                    "error_code": receipt.get("error_code") or None,
                    "error": (receipt.get("error") or receipt.get("error_code")
                              or f"桌面壳拒绝了更新请求（{phase}）")})
        return EXIT_ERROR, out

    if args.dry_run:
        if phase != "dry_run_ok":
            out.update({"phase": phase or "failed", "auto_upgraded": False,
                        "error_code": receipt.get("error_code") or "dry_run_failed",
                        "error": receipt.get("error")
                        or f"桌面壳没有按 --dry-run 处理（阶段 {phase or '未知'}）"})
            return EXIT_ERROR, out
        out.update({"ok": True, "phase": "dry_run_ok", "auto_upgraded": False, "dry_run": True})
        return EXIT_OK, out

    if phase == "dry_run_ok":
        out.update({"ok": True, "phase": "dry_run_ok", "auto_upgraded": False})
        return EXIT_OK, out

    if not restart_id:
        out.update({"ok": False, "phase": "failed", "auto_upgraded": False,
                    "error_code": "restart_id_missing",
                    "error": "桌面壳的回执没有 restart_id：无法把这次换 EXE 和 attempt 日志对上"})
        return EXIT_ERROR, out
    code, payload = follow_replace_receipt(args, out=out, opener=opener, root=root,
                                          before=before, receipt=receipt,
                                          restart_id=restart_id, base=base,
                                          deadline=deadline, clock=clock, sleep=sleep)
    if target is not None and new_sha:
        try:
            payload["exe_sha256"] = sha(target).lower()
        except OSError as exc:
            payload["exe_sha256"] = None
            payload["exe_sha256_error"] = str(exc)
        payload["exe_replaced"] = payload.get("exe_sha256") == new_sha
    return code, payload


def refuse_v2_only_helper(args, build: Optional[Dict[str, Any]]) -> None:
    """Refuse a legacy swap whose helper would be a v2-only EXE.

    A v2 build rejects a v1 `restart_plan.json`, so copying it into `%TEMP%` as the helper and
    stopping the v1 hub would leave the user with no hub at all. The build probe tells us before
    anything is staged or stopped; `--skip-build-probe` leaves the caller on its own.
    """
    if getattr(args, "skip_build_probe", False):
        return
    versions = (build or {}).get("update_plan_versions")
    if not isinstance(versions, list):
        return
    numbers = set()
    for value in versions:
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            numbers.add(value)
        elif isinstance(value, str) and value.strip().isdigit():
            numbers.add(int(value.strip()))
    if 1 in numbers or 2 not in numbers:
        return
    raise CliError(
        "新 EXE 只支持 v2 更新计划（update_plan_versions=[2]），而这个 Hub 没有 v2 桌面更新桥："
        "v1→v2 迁移必须停机替换 EXE，或改用支持 v1 计划的升级助手；"
        "为了避免把 Hub 停掉之后起不来，这次没有暂存、没有停止任何进程")


def replace_legacy(args, *, out: Dict[str, Any], opener, root: Path, launch: Dict[str, Any],
                   new_exe: Path, new_sha: str, target: Path,
                   sha: Callable[[Path], str],
                   spawn_helper: Callable[[Path, Path], None],
                   launch_exe: Callable[[Path], bool], deadline: float, clock, sleep, wall,
                   checked: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    """The pre-bridge swap: stage the EXE beside the old one and start the detached helper."""
    # Nothing below this line may stop the hub unless the candidate can consume a v1 plan.
    refuse_v2_only_helper(args, checked.get("build"))
    port = int(launch["port"])
    base = hub_base(port)
    restart_id = uuid.uuid4().hex
    nonce = restart_id[:12]
    staged = target.parent / f".hub-update-{nonce}.exe"
    helper = Path(tempfile.gettempdir()) / f"hub-update-helper-{nonce}.exe"
    backup = Path(str(target) + ".bak")
    out["restart_id"] = restart_id

    if args.dry_run:
        plan = hub_plan(root, launch, restart_id, "replace-exe", wall=wall)
        plan.update({"target_exe": str(target), "old_exe_sha256": sha(target).lower(),
                     "new_exe": str(new_exe), "new_exe_sha256": new_sha,
                     "staged_exe": str(staged), "backup_exe": str(backup)})
        out.update({"ok": True, "phase": "dry-run", "plan": plan, "auto_upgraded": False,
                    "rolled_back": False,
                    "note": "所有预检通过；--dry-run 没有写文件、没有停止任何进程"})
        return EXIT_OK, out

    headers = token_headers(launch)
    before = get_json(opener, base + "/api/hub/info")
    if before is None or before.get("http_status"):
        raise CliError("Hub 没有应答 /api/hub/info：先确认它正在运行")

    old_sha = sha(target).lower()
    plan = hub_plan(root, launch, restart_id, "replace-exe", wall=wall)
    plan.update({"target_exe": str(target), "old_exe_sha256": old_sha,
                 "new_exe": str(new_exe), "new_exe_sha256": new_sha,
                 "staged_exe": str(staged), "backup_exe": str(backup)})
    out["plan"] = plan
    out["from_version"] = str(before.get("version") or "") or None
    out["to_version"] = status_version(checked.get("build"))

    def drop_files() -> None:
        """Remove the staged EXE and the helper copy; the plan is the caller's decision."""
        for path in (staged, helper):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def drop_staged() -> None:
        """Nothing has been asked of the hub, so the plan goes with the staged files."""
        drop_files()
        clear_plan(root, restart_id)

    # Stage on the target's own volume first, so the helper's ReplaceFileW is a same-volume move.
    try:
        shutil.copy2(new_exe, staged)
    except OSError as exc:
        drop_staged()
        raise CliError(f"无法暂存新 EXE 到 {staged}：{exc}")
    if sha(staged).lower() != new_sha:
        drop_staged()
        raise CliError("暂存文件复制后 SHA-256 不一致，已清理")
    try:
        shutil.copy2(new_exe, helper)
    except OSError as exc:
        drop_staged()
        raise CliError(f"无法把升级助手复制到 {helper}：{exc}")
    try:
        write_json_atomic(plan_path(root), plan)
    except OSError as exc:
        drop_staged()
        raise CliError(f"无法写入 {plan_path(root)}：{exc}")

    body = {"mode": "replace-exe", "restart_id": restart_id, **continue_fields(args)}
    try:
        status, answer = request_json(
            opener, base + "/api/hub/graceful-restart", method="POST", body=body,
            headers=headers, timeout=min(10.0, remaining_seconds(deadline, clock)))
    except HubUnreachable as exc:
        verdict = post_verdict(opener, base, exc)
        if verdict == "dropped":
            drop_staged()
            raise CliError(f"重启请求发不出去：{exc}")
        # The hub may already be stopping for this restart: keep the plan the helper needs.
        out["accepted"] = {"http_status": None, "unconfirmed": True, "reason": str(exc)}
        out["note"] = ("重启请求没有得到确认响应（可能已被受理，Hub 正在关停）；"
                       f"保留 restart_plan.json 并继续：{exc}")
    else:
        if status not in (200, 202):
            drop_staged()
            raise CliError(f"Hub 拒绝了重启请求（HTTP {status}）：{answer.get('detail') or answer}")
        out["accepted"] = {"http_status": status, **answer}

    try:
        spawn_helper(helper, plan_path(root))
    except Exception as exc:
        # The hub was already told to stop. Dropping the plan and walking away would leave the
        # user with no hub at all, so the staged files go, the plan stays (the shell sees a
        # planned stop), and the old EXE is started again once the old hub has left.
        drop_files()
        out.update(recover_after_helper_failure(
            opener, base, before, target, helper_error=str(exc), launch_exe=launch_exe,
            timeout=min(RECOVERY_WAIT_SEC, remaining_seconds(deadline, clock)),
            poll=args.poll_seconds, clock=clock, sleep=sleep))
        return EXIT_ERROR, out

    started = clock()
    final_status, final_info, plan_failure = wait_for_restart(
        opener, base, before, remaining_seconds(deadline, clock), portable_root=root,
        restart_id=restart_id, poll=args.poll_seconds, clock=clock, sleep=sleep)
    out["hub"] = final_info
    out["status"] = final_status
    out["phase"] = final_status.get("phase")
    out["sessions"] = final_status.get("result") or {}
    out["waited_seconds"] = round(clock() - started, 1)
    try:
        out["exe_sha256"] = sha(target).lower()
        out["exe_replaced"] = out["exe_sha256"] == new_sha
    except OSError as exc:
        out["exe_sha256"] = None
        out["exe_replaced"] = False
        out["exe_sha256_error"] = str(exc)
    plan_result = plan_result_for(root, restart_id) or plan_failure
    out["plan_result"] = plan_result
    out["auto_upgraded"] = bool(out["exe_replaced"])
    out["rolled_back"] = bool((plan_result or {}).get("rolled_back"))
    if plan_failure is not None:
        # The helper answered before the timeout: the swap never happened, and waiting on for
        # the hub to come back would hide that behind "timed out".
        failed_phase = str(plan_failure.get("phase") or "") or None
        reason = (plan_failure.get("message") or plan_failure.get("detail")
                  or plan_failure.get("error"))
        out["phase"] = "plan_failed"
        out["ok"] = False
        out["auto_upgraded"] = False
        out["plan_failed_phase"] = failed_phase
        out["error_code"] = normalized_error_code(failed_phase, LEGACY_ERROR_CODES)
        out["plan_error"] = str(reason) if reason else None
        out["error"] = (f"升级助手报告失败（{failed_phase or 'unknown'}）："
                        f"{reason or plan_failure}")
        if failed_phase == "rolled_back" or plan_failure.get("rolled_back"):
            out["rollback"] = "升级失败，已自动回滚至旧版本"
        elif out["exe_replaced"]:
            out["rollback"] = None
        return EXIT_ERROR, out
    if not out["exe_replaced"]:
        # Only claim a usable `.bak` when nothing was rolled back: after a rollback the old file is
        # already in place, and pointing at a backup that does not exist sends the user nowhere.
        rolled_back = bool((plan_result or {}).get("rolled_back"))
        if rolled_back:
            out["rollback"] = "升级失败，已自动回滚至旧版本"
        elif backup.exists():
            out["rollback"] = f"{backup} 仍在；确认后可用它换回旧 EXE"
        else:
            out["rollback"] = "未找到 .bak 备份；新 EXE 未生效，旧版本可能已被替换，请重新部署"
        return EXIT_ERROR, out
    code = exit_code_for(final_status)
    out["ok"] = code == EXIT_OK
    out["auto_upgraded"] = True
    out["rolled_back"] = False
    clear_plan(root, restart_id)
    return code, out


def status_version(build: Optional[Dict[str, Any]]) -> Optional[str]:
    value = str((build or {}).get("version") or "").strip()
    return value or None


# ---------------------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    default_root = str(Path(os.environ.get("LOCALAPPDATA") or Path.home())
                       / "mcp-agent-hub-portable" / "portable")
    root_help = ("含 launch.json 的便携版运行目录"
                 "（默认 %%LOCALAPPDATA%%\\mcp-agent-hub-portable\\portable）")
    # The root is accepted before the verb and after it; a subparser default would otherwise
    # overwrite a value parsed on the top-level parser, so the subparser's is SUPPRESS.
    sub_root = argparse.ArgumentParser(add_help=False)
    sub_root.add_argument("--portable-root", default=argparse.SUPPRESS, help=root_help)
    parser = argparse.ArgumentParser(
        description="优雅重启 Agent Hub（便携版）并恢复它的会话。")
    parser.add_argument("--portable-root", default=default_root, help=root_help)
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", parents=[sub_root],
                            help="只读：Hub、会话、桌面更新与最近一次重启的状态")
    status.add_argument("--port", type=int, default=0, help="覆盖 launch.json 的端口")

    for name, help_text in (("restart", "请求 Hub 优雅重启并等待会话恢复"),
                            ("replace-exe", "换掉便携版 EXE 并重启")):
        cmd = sub.add_parser(name, parents=[sub_root], help=help_text)
        if name == "replace-exe":
            cmd.add_argument("new_exe", nargs="?", default="",
                             help="新构建的便携版 EXE（也可用 --new-exe 或 --staged）")
            cmd.add_argument("--new-exe", dest="new_exe_option", default="",
                             help="新构建的便携版 EXE（等价于位置参数）")
            cmd.add_argument("--staged", action="store_true",
                             help="升级到桌面版已下载暂存的更新，不用给本地 EXE")
            cmd.add_argument("--target-exe", default="", help="要替换的 EXE（默认查 launch.json 的 app_pid）")
            cmd.add_argument("--sha256", default="", help="期望的新 EXE SHA-256（默认读 <new_exe>.sha256）")
            cmd.add_argument("--skip-build-probe", action="store_true",
                             help="跳过新 EXE 的 --print-build-info 校验（仅测试用）")
            cmd.add_argument("--dry-run", action="store_true", help="只做预检并打印计划")
            cmd.add_argument("--timeout-seconds", type=float, default=REPLACE_TIMEOUT_SEC,
                             help=f"等待换 EXE 与恢复的上限秒数（默认 {REPLACE_TIMEOUT_SEC:g}）")
        else:
            cmd.add_argument("--no-auto-upgrade", action="store_true",
                             help="只用普通 Hub 重启，不应用已下载暂存的更新")
            cmd.add_argument("--timeout-seconds", type=float, default=RESTART_TIMEOUT_SEC,
                             help=f"等待重启与恢复的上限秒数（默认 {RESTART_TIMEOUT_SEC:g}）")
            cmd.add_argument("--no-wait", action="store_true", help="只发出请求，不等待恢复结果")
        cmd.add_argument("--no-continue", action="store_true",
                         help="不向被打断回合的会话送继续消息")
        cmd.add_argument("--resume-crashed", action="store_true",
                         help="连历史 crashed 会话也恢复")
        cmd.add_argument("--session-id", action="append", default=[],
                         help="只恢复这些会话（可重复）")
        cmd.add_argument("--poll-seconds", type=float, default=POLL_SEC,
                         help=f"轮询间隔秒数（默认 {POLL_SEC:g}）")
    return parser


def scrub_secret(value, tokens):
    """Replace every shutdown token anywhere in an answer payload; never print one.

    `tokens` may be one token or all tokens this invocation saw: a restart can rotate
    `launch.json`'s token, and an answer written before the rotation may quote the old one.
    Dictionary *keys* are scrubbed too — a token used as a field name leaks just as well.
    """
    if isinstance(tokens, str):
        tokens = [tokens]
    secrets = [str(token) for token in (tokens or []) if str(token or "")]
    if not secrets:
        return value

    def clean(text: str) -> str:
        for secret in secrets:
            text = text.replace(secret, "***")
        return text

    if isinstance(value, str):
        return clean(value)
    if isinstance(value, list):
        return [scrub_secret(item, secrets) for item in value]
    if isinstance(value, dict):
        return {clean(str(key)): scrub_secret(item, secrets) for key, item in value.items()}
    return value


def launch_token_for(root_text: str) -> str:
    """The token `launch.json` holds now; it may differ from the one this run sent."""
    try:
        raw = json.loads(launch_path(Path(root_text)).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    return remember_token(raw.get("shutdown_token")) if isinstance(raw, dict) else ""


def main(argv=None, *, opener=None) -> int:
    args = build_parser().parse_args(argv)
    forget_tokens()
    try:
        if args.command == "status":
            code, payload = cmd_status(args, opener=opener)
        elif args.command == "restart":
            code, payload = cmd_restart(args, opener=opener)
        else:
            code, payload = cmd_replace_exe(args, opener=opener)
    except CliError as exc:
        code, payload = EXIT_ERROR, {"ok": False, "command": args.command, "phase": "failed",
                                     "error": str(exc)}
    except Exception as exc:  # a bug must still answer in JSON, with a non-zero code
        code, payload = EXIT_ERROR, {"ok": False, "command": args.command, "phase": "failed",
                                     "error": f"{type(exc).__name__}: {exc}"}
    if args.command in ("restart", "replace-exe") and "phase" not in payload:
        # Every terminal answer names the phase it stopped in; only the crash paths above miss it.
        payload["phase"] = "failed" if code != EXIT_OK else "completed"
    # The token may have rotated during the restart: scrub against every one this run saw.
    launch_token_for(str(args.portable_root))
    payload = scrub_secret(payload, used_tokens())
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
