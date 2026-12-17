"""Doubao CLI (`doubao`) session records: binary, workspace sessions, trajectory rows and export.

The CLI keeps everything under ``%LOCALAPPDATA%\\doubao_cli``:

- ``app/current/doubao.exe`` — the native binary (the npm wrapper adds update-check stalls).
- ``agent_mode/<user_id>/workspace/.sessions/<conversation_id>/agents/<agent_id>/system/assignment.md``
  — the turn's prompt, marker included, written when the turn starts.
- ``.../system/trajectory.jsonl`` — OpenAI-format rows (assistant text/tool_calls, tool results).
- ``doubao-cli-pc-login/`` — credentials. Nothing here ever reads that folder.

``--export <conversation_id>`` is the cloud-side view (``[{"query", "response"}]``); it covers a
pure-text turn that the local trajectory file does not hold.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from routing_critic_env import scrub_env
from engine_errors import classify_engine_error
from subprocess_no_window import hidden_window_kwargs

DOUBAO_APP_DIR_NAME = "doubao_cli"
DOUBAO_NATIVE_RELATIVE = Path("app") / "current" / "doubao.exe"
NO_UPDATE_CHECK_ENV = "DOUBAO_CLI_NO_UPDATE_CHECK"
# The CLI's own code for a shared-service disconnect. It is deliberately NOT in `_ERROR_CODES` and
# NOT in `_ERROR_CODE_LINE_RE`: such a row is recoverable, so `detect_doubao_error` must never turn
# it into an `engine_error` turn (7 in `FINAL_SOURCE_PRIORITY`, which would outrank the recovered
# answer forever), and it must never become a 401 `auth` failure (`auth_failed` /
# `session_expired` stay non-retryable). See `detect_doubao_service_link_loss`.
DOUBAO_SERVICE_LINK_LOSS_CODE = "auth_unavailable"
# `assignment.md` is written when a turn starts; its mtime is the only cheap ordering signal.
ASSIGNMENT_FRESH_SLACK_SEC = 5.0
MAX_ASSIGNMENT_BYTES = 1024 * 1024
MAX_TRAJECTORY_MARKER_BYTES = 64_000
NATIVE_LOG_READ_BYTES = 512_000
NATIVE_LOG_SPAWN_SLACK_SEC = 10.0
# `cli_dispatch_lifecycle` stages that mean the shared service's dispatch/WS is not healthy;
# `stage == "ready"` clears the degraded flag.
DOUBAO_DISPATCH_DEGRADED_STAGES = frozenset({"stopped", "failed", "cleanup_failed"})
DoubaoLogOffsets = Dict[Path, Tuple[Tuple[int, int], int, bytes]]

HUB_SESSION_MARKER_RE = re.compile(r"\[Hub Session:\s*session_id=([^\]\s]+)\s*\]")
_CONVERSATION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")
_NATIVE_CHAT_LOG_RE = re.compile(
    rb"^\[(\d+):\d+:(\d{4})/(\d{6}\.\d{3}):[^\]]*\].*?\[cli-chat\]\s+(\{.*)"
)
_NATIVE_SESSION_EVENTS = frozenset({
    "SSE_FULL_MSG_NOTIFY", "SSE_STREAM_MSG_NOTIFY", "im_request_started", "im_request_finished",
})
EXIT_RESUME_RE = re.compile(r"--resume\s+['\"]?([A-Za-z0-9][A-Za-z0-9_.:-]*)")
STATUS_SESSION_RE = re.compile(r"(?m)^\s*Session\s*:\s*['\"]?([A-Za-z0-9][A-Za-z0-9_.:-]*)\s*$")

# TUI glyphs the CLI draws in front of a message.
ASSISTANT_GLYPH = "◆"
USER_GLYPH = "▍"
TOOL_GLYPH = "◇"

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_RULE_ROW_RE = re.compile(r"^\s*[─━═]{3,}\s*$")
# `model · effort · cwd` under the composer; long answers that happen to hold " · " are kept.
_STATUS_ROW_RE = re.compile(r"^\S[^\n]{0,150}\s·\s\S[^\n]{0,80}\s·\s")
_CHROME_SUBSTRINGS = (
    "DOUBAO CLI",
    "Resume this session with",
    "sending is paused",
    "Responding…",
    "Responding...",
    "Processing",
    "Worked for",
    "Loading…",
    "Loading...",
    "esc to interrupt",
    "Ask Doubao to do anything",
)
# Code -> the classifier hint that names the same failure (the classifier is HTTP-worded).
_ERROR_CODES = {
    "invalid_arguments": "400",
    "auth_failed": "401",
    "session_expired": "401",
    "network_offline": "",
    "server_error": "500",
    "permission_denied": "403",
    "internal_error": "500",
    "too many requests": "429",
}
# The CLI's own failure formats, and nothing else: a line that starts with an error code and a
# colon, a known CLI banner, or a JSON error envelope. Ordinary prose that merely mentions one of
# these words (an answer explaining `internal_error`, a task titled "auth_failed") never matches.
# The Ink cursor (`❯` / `›` / `>`) may lead the CLI's own error row; it is stripped before the code
# is matched, so `❯ network_offline: …` reads as a failure while `❯ Ask Doubao …` does not.
_ERROR_CODE_LINE_RE = re.compile(
    r"^\s*(?:[❯›>]\s*)?(?:Error:\s*)?(invalid_arguments|auth_failed|session_expired|network_offline|"
    r"server_error|permission_denied|internal_error)\s*:\s*\S"
)
# The shared-service disconnect row, in its own detector: it is retryable recovery material, not an
# engine error (see `DOUBAO_SERVICE_LINK_LOSS_CODE`).
_SERVICE_LINK_LINE_RE = re.compile(
    r"^\s*(?:❯|›|>|Error:)\s*auth_unavailable\s*:\s*\S"
)
# The same disconnect row after a wide terminal's status-bar redraw overlaid it: Ink repaints
# `model · effort · cwd` and pushes the failure text into that row, so the leading `❯ ` frame is
# gone and it clips even the row's first characters (`… uth_unavailable: …`). Both forms stay
# strict because `_service_link_candidate_rows` drops every `◆`/`▍` row before they run.
_SERVICE_LINK_INLINE_RE = re.compile(
    r"(?<![\w])(?:auth_unavailable|uth_unavailable)\s*:\s*\S"
)
# The CLI's own Chinese banner for the same drop: the only part an overlay cannot swallow, since
# it is the message body itself. `，`/`,` is the renderer's; the punctuation after is not owned.
_SERVICE_LINK_BANNER_RE = re.compile(
    r"运行时与共享服务断开连接[，,]?\s*任务已停止"
)
_ERROR_BANNERS = (
    (re.compile(r"^\s*Your session has expired\b", re.IGNORECASE), "session_expired"),
    (re.compile(r"^\s*Too many requests\b", re.IGNORECASE), "too many requests"),
    (re.compile(r"^\s*交互模式需要 TTY 终端"), "invalid_arguments"),
    (re.compile(r"^\s*SESSION_EXPIRED\b"), "session_expired"),
)
_JSON_ERROR_RE = re.compile(r'"is_error"\s*:\s*true', re.IGNORECASE)
_JSON_ERRORS_KEY_RE = re.compile(r'"errors"\s*:', re.IGNORECASE)

# The idle composer of the Doubao TUI (drawn in place of typed text).
DOUBAO_COMPOSER_PLACEHOLDER = "Ask Doubao to do anything"
# The card's busy footer while the CLI is closing it (`Submitting, waiting for confirmation…`).
DOUBAO_SUBMITTING_TEXT = "Submitting, waiting for confirmation"
# Negations that must beat every affirmative token in a rendered label (`不允许` holds `允许`).
_DOUBAO_NEGATION_TOKENS = (
    "不允许",
    "禁止",
    "不同意",
    "不批准",
    "不继续",
    "拒绝",
    "取消",
    "跳过",
)
# Ink wraps the card footer at narrow widths: at most this many trailing rows are one footer.
_DOUBAO_FOOTER_MAX_LINES = 3
# Below the live card (or the idle composer) Doubao 2.37.2 draws two persistent status regions: a
# single queued-message row, then an active-agent block (`marginTop: 1`) of a header plus at most
# three contiguous summary rows. Both wrap `truncate-end`, so a narrow terminal cuts their tail
# (`Ctrl+Q manage` becomes `…`, `Ctrl+T view agents` may be clipped); only the prefix is reliable.
_DOUBAO_QUEUED_ROW_RE = re.compile(
    r"^\s*(?:Queue paused\s*·\s*)?\d+\s+queued(?:\s*·|\s*…|$)", re.IGNORECASE
)
_DOUBAO_AGENTS_HEAD_RE = re.compile(
    r"^\s*(?:\d+\s+active\s+agents?|Loading agents(?:…|\.\.\.)|load_failed:\s*无法加载子\s*Agent\s*列表)(?:\s*·|\s*…|$)",
    re.IGNORECASE,
)
_CURSOR_GLYPHS = ("❯", "›")
# One rendered card row: an optional Ink cursor, then nothing else this parser owns.
_CURSOR_PREFIX_RE = re.compile(r"^(?P<cursor>[❯›>])[ ]?(?P<rest>.*)$")
# The server sends the confirmation labels; the TUI never numbers them.
_DOUBAO_CONFIRM_LABELS = (
    "allow once",
    "allow similar commands",
    "allow similar actions",
    "allow folder access once",
    "allow listed folders once",
    "always allow",
    "allow always",
    "allow all",
    "reject and stop",
    "deny and stop",
    "reject",
    "deny",
    "skip",
    "cancel",
    "允许一次",
    "仅允许一次",
    "允许类似",
    "允许类似操作",
    "本会话允许",
    "允许所有",
    "全部允许",
    "始终允许",
    "总是允许",
    "拒绝并停止",
    "拒绝并终止",
    "拒绝",
    "取消",
    "跳过",
)
_DOUBAO_ACTION_LABELS = {
    "submit": "submit",
    "answer": "submit",
    "skip": "skip",
    "cancel": "deny",
    "reject": "deny",
    "reject and stop": "deny_feedback",
    "deny": "deny",
    "deny and stop": "deny_feedback",
    "提交": "submit",
    "回答": "submit",
    "跳过": "skip",
    "取消": "deny",
    "拒绝": "deny",
    "拒绝并停止": "deny_feedback",
    "拒绝并终止": "deny_feedback",
}
_DOUBAO_TOOL_NAMES = frozenset({
    "bash", "terminal", "powershell", "shell", "cmd", "read", "write", "edit",
    "glob", "grep", "webfetch", "websearch", "web_fetch", "web_search",
    "delete", "move", "copy", "task", "agent", "patch",
})
# Trailing `[Enter]` / `[Esc]` / `[1]` shortcut badge the server may attach to an action.
_SHORTCUT_BADGE_RE = re.compile(r"\s*\[[^\]\n]{1,16}\]\s*$")
# The dim placeholder the renderer appends to a text option: `Other:  [type your answer]`.
_TEXT_PLACEHOLDER_RE = re.compile(r"\s*\[[^\]\n]{0,80}\]\s*$")
_RADIO_MARK_RE = re.compile(r"^\(([ ●✓]?)\)\s?(.*)$")
_CHECKBOX_MARK_RE = re.compile(r"^\[([ ✓xX]?)\]\s?(.*)$")
# Rows the CLI draws above a card while a tool runs; the payload after the verb is the command.
_DOUBAO_COMMAND_VERB_RE = re.compile(
    r"^(?P<verb>正在执行代码|正在执行命令|执行终端命令|执行代码|执行命令|运行命令|"
    r"Running command|Running code|Executing command|Executing code)\s+(?P<cmd>.+)$",
    re.IGNORECASE,
)
_RUNNING_SUFFIX_RE = re.compile(r"\s*[·•]\s*Running\s*$")
# A tool row the CLI already finished; such a row belongs to an earlier step, not to a pending card.
_FINISHED_TOOL_SUFFIX_RE = re.compile(
    r"\s*[·•]\s*(?:Done|Failed|Handled|Cancelled|Canceled|Skipped|Error|Completed)\s*$",
    re.IGNORECASE,
)
# Tools whose card names a raw command right under the tool badge (module-5501 layout).
_DOUBAO_SHELL_TOOL_NAMES = frozenset({"powershell", "bash", "shell", "terminal", "cmd"})
# Doubao TUI process-flow rows and status glyphs. A `◆` reply block can carry these at its start
# (tool echoes, spinner/status rows) and they must never become part of `final_response`.
_DOUBAO_STATUS_GLYPH_CHARS = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏✦✧⋄◈"
_DOUBAO_STATUS_GLYPH_START_RE = re.compile(r"^[\u2800-\u28FF✦✧⋄◈]")
_DOUBAO_PROCESS_NOISE_RES = (
    re.compile(r"^Processing(?:\s+command)?(?:…|\.\.\.)?\s*$", re.IGNORECASE),
    re.compile(r"^Running tool(?:…|\.\.\.|\b).*$", re.IGNORECASE),
    re.compile(r"^Running a command(?:\s*\([^)]*\))?\s*$", re.IGNORECASE),
    re.compile(r"^Responding(?:…|\.\.\.)(?:\s*\([^)]*\))?\s*$"),
    re.compile(r"^Worked for\s+\d+(?:\.\d+)?s\s*$", re.IGNORECASE),
    re.compile(r"^(?:Loading|Thinking)(?:…|\.\.\.)\s*$"),
    re.compile(r"^(?:已)?(?:读取|查找|搜索|查看|列出|打开)(?:文件内容|目录内容|文件|目录)(?:\s*[·•]\s*(?:Running|Done))?$"),
    re.compile(r"^继续处理任务中(?:\s*[·•]\s*Running)?$"),
    re.compile(
        r"^正在(?:执行代码|执行命令|执行操作|处理任务|读取文件|查找文件|搜索文件|查看文件|修改文件|"
        r"写入文件|编辑文件|运行命令)[^\n]{0,160}$"
    ),
    re.compile(r"^(?:执行|运行|请求执行)(?:删除操作指令?|命令|代码|终端命令)$"),
    re.compile(r"^(?:已)?(?:修改|编辑|写入|创建|删除)(?:文件|目录)(?:内容)?(?:\s*[·•]\s*(?:Running|Done))?$"),
    re.compile(r"^(?:已)?(?:执行|运行)(?:命令|代码|操作)(?:完成|完毕)?(?:\s*[·•]\s*(?:Running|Done))?$"),
    re.compile(r"^已查找文件内容$"),
    re.compile(r"^读取文件内容$"),
)
# Live-activity markers. Kept in step with `session_manager.DOUBAO_TURN_BUSY_RE` (this module
# cannot import session_manager: session_manager imports this module), plus the tool-row verb.
_DOUBAO_ACTIVITY_BUSY_RE = re.compile(
    r"Responding…|Responding\.\.\.|esc to interrupt|Running a command"
    r"|Running tool…|Running tool\.\.\.|Running tool\b"
    r"|^\s*[◇⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏✦✧⋄◈]\s+Processing\b"
)
_DOUBAO_ACTIVITY_GLYPH_RE = re.compile(r"^[\s\u2800-\u28FF✦✧⋄◇◈]+")
_DOUBAO_PROCESSING_RE = re.compile(r"^Processing\b", re.IGNORECASE)


def doubao_data_root() -> Path:
    """`%LOCALAPPDATA%\\doubao_cli`, the CLI's whole local state."""
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    root = Path(base) if base else Path(os.path.expanduser("~")) / "AppData" / "Local"
    return root / DOUBAO_APP_DIR_NAME


def resolve_doubao_binary(configured: Optional[str] = None) -> str:
    """The native `doubao.exe`, else the configured command, else `doubao` on PATH."""
    native = doubao_data_root() / DOUBAO_NATIVE_RELATIVE
    if native.is_file():
        return str(native)
    text = str(configured or "").strip()
    if text:
        expanded = os.path.expandvars(os.path.expanduser(text))
        found = shutil.which(expanded)
        return found or expanded
    return shutil.which("doubao") or "doubao"


def _read_head(path: Path, limit: int = MAX_ASSIGNMENT_BYTES) -> str:
    try:
        with path.open("rb") as stream:
            return stream.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


def _trajectories_in(conversation_dir: Path) -> List[Path]:
    try:
        paths = sorted(conversation_dir.glob("agents/*/system/trajectory.jsonl"))
    except OSError:
        return []
    return [path for path in paths if path.is_file()]


def parse_doubao_dispatch_lifecycle_row(
    row: bytes, *, year: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """The `cli_dispatch_lifecycle` event payload on one native-log row, or None.

    Reads the JSON envelope after `[cli-chat]` when present and otherwise scans only the JSON
    objects on this one already-bounded row, so a lifecycle row logged under another tag is still
    read. No credential path is ever opened here.
    """
    try:
        text = row.decode("utf-8", "replace") if isinstance(row, (bytes, bytearray)) else str(row or "")
    except Exception:
        return None
    if "cli_dispatch_lifecycle" not in text:
        return None
    payload: Optional[Dict[str, Any]] = None
    stamp_epoch: Optional[float] = None
    stamp_text = ""
    row_bytes = row if isinstance(row, (bytes, bytearray)) else text.encode("utf-8", "replace")
    match = _NATIVE_CHAT_LOG_RE.match(row_bytes)
    if match:
        try:
            candidate = json.loads(match[4])
        except Exception:
            candidate = None
        if isinstance(candidate, dict):
            payload = candidate
        try:
            stamp = datetime.strptime(
                f"{int(year) if year is not None else datetime.now().year}{match[2].decode()}{match[3].decode()}",
                "%Y%m%d%H%M%S.%f",
            )
            stamp_epoch = stamp.timestamp()
            stamp_text = stamp.isoformat(timespec="milliseconds")
        except (ValueError, OverflowError, OSError):
            pass
    if payload is None:
        decoder = json.JSONDecoder()
        pos = text.find("{")
        while pos != -1:
            try:
                candidate, end = decoder.raw_decode(text, pos)
            except ValueError:
                pos = text.find("{", pos + 1)
                continue
            if isinstance(candidate, dict):
                if candidate.get("eventName") == "cli_dispatch_lifecycle":
                    payload = candidate
                    break
                for nested_key in ("event", "data", "payload"):
                    nested = candidate.get(nested_key)
                    if isinstance(nested, dict) and nested.get("eventName") == "cli_dispatch_lifecycle":
                        payload = nested
                        break
                if payload is not None:
                    break
            pos = text.find("{", end)
    elif payload.get("eventName") != "cli_dispatch_lifecycle":
        for nested_key in ("event", "data", "payload"):
            nested = payload.get(nested_key)
            if isinstance(nested, dict) and nested.get("eventName") == "cli_dispatch_lifecycle":
                payload = nested
                break
    if not isinstance(payload, dict) or payload.get("eventName") != "cli_dispatch_lifecycle":
        return None
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}

    def pick(key: str) -> Any:
        for source in (payload, meta, data):
            value = source.get(key)
            if value is not None:
                return value
        return None

    stage = str(pick("stage") or "").strip().lower()
    enabled = pick("enabled")
    reason = ""
    for key in ("reason", "error", "message", "detail"):
        value = pick(key)
        if value not in (None, ""):
            reason = str(value)
            break
    worker = ""
    for key in ("worker", "worker_id", "workerId", "worker_name", "name"):
        value = pick(key)
        if value not in (None, ""):
            worker = str(value)
            break
    if stamp_epoch is None:
        for source in (payload, meta, data):
            for key in ("timestamp", "ts", "time", "at"):
                value = source.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    stamp_epoch = float(value) / 1000.0 if value > 1e12 else float(value)
                    stamp_text = str(value)
                    break
            if stamp_epoch is not None:
                break
    return {
        "eventName": "cli_dispatch_lifecycle",
        "stage": stage,
        "enabled": enabled,
        "reason": reason,
        "worker": worker,
        "timestamp": stamp_epoch,
        "timestamp_text": stamp_text,
    }


def doubao_dispatch_lifecycle_transition(event: Dict[str, Any]) -> Optional[str]:
    """`degraded`, `ready`, or None for one parsed `cli_dispatch_lifecycle` event.

    `stage == "ready"` clears a degraded flag; `stage` in stopped/failed/cleanup_failed or
    `enabled == False` marks the shared service dispatch/WS degraded.
    """
    if not isinstance(event, dict):
        return None
    stage = str(event.get("stage") or "").strip().lower()
    if stage == "ready":
        return "ready"
    enabled = event.get("enabled")
    disabled = enabled is False or (
        isinstance(enabled, int) and not isinstance(enabled, bool) and enabled == 0
    ) or (
        isinstance(enabled, str) and enabled.strip().lower() in ("false", "0", "off", "no")
    )
    if stage in DOUBAO_DISPATCH_DEGRADED_STAGES or disabled:
        return "degraded"
    return None


def poll_doubao_dispatch_lifecycle(
    *,
    data_root: Optional[Path] = None,
    created_at: Optional[float] = None,
    now: Optional[float] = None,
    offsets: DoubaoLogOffsets,
) -> List[Dict[str, Any]]:
    """Incrementally read `cli_dispatch_lifecycle` rows appended to the native logs.

    Uses `_read_native_chat_rows`'s bounded recent-tail start, saved offsets, copy-truncate reset
    and partial-line handling; it never scans a whole log and never reads `doubao-cli-pc-login/`.
    """
    root = Path(data_root) if data_root is not None else doubao_data_root()
    dates = set()
    if created_at:
        floor = float(created_at) - NATIVE_LOG_SPAWN_SLACK_SEC
        dates.add(datetime.fromtimestamp(floor).date())
        dates.add(datetime.fromtimestamp(float(created_at)).date())
    dates.add((datetime.now() if now is None else datetime.fromtimestamp(now)).date())
    events: List[Dict[str, Any]] = []
    for date in sorted(dates):
        path = root / "logs" / "native" / f"doubao-{date:%Y%m%d}.log"
        if "doubao-cli-pc-login" in path.parts:
            continue
        for row in _read_native_chat_rows(path, offsets):
            event = parse_doubao_dispatch_lifecycle_row(row, year=date.year)
            if event is not None:
                events.append(event)
    return events


def doubao_conversation_has_trajectory_data(
    conversation_id: str, *, data_root: Optional[Path] = None,
) -> bool:
    """True when the conversation has at least one non-empty `trajectory.jsonl`."""
    if not conversation_id:
        return False
    directory = find_doubao_conversation_dir(conversation_id, data_root=data_root)
    if directory is None:
        return False
    for path in _trajectories_in(directory):
        try:
            if path.stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


def find_doubao_conversation_dir(
    conversation_id: str, *, data_root: Optional[Path] = None,
) -> Optional[Path]:
    """Find a known conversation even when its agents have yet to write trajectories."""
    if not _CONVERSATION_ID_RE.fullmatch(conversation_id or ""):
        return None
    root = Path(data_root) if data_root is not None else doubao_data_root()
    try:
        for sessions in sorted((root / "agent_mode").glob("*/workspace/.sessions")):
            directory = sessions / conversation_id
            if directory.is_dir():
                return directory
    except OSError:
        pass
    return None


def find_doubao_trajectories(conversation_id: str, *, data_root: Optional[Path] = None) -> List[Path]:
    directory = find_doubao_conversation_dir(conversation_id, data_root=data_root)
    return _trajectories_in(directory) if directory is not None else []


def _read_native_chat_rows(path: Path, offsets: DoubaoLogOffsets) -> List[bytes]:
    try:
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            identity = (stat.st_dev, stat.st_ino)
            previous = offsets.get(path)
            if previous is None:
                start = max(0, stat.st_size - NATIVE_LOG_READ_BYTES)
            else:
                old_identity, start, anchor = previous
                if identity != old_identity or stat.st_size < start:
                    start = 0
                elif anchor:
                    # Detect a copy-truncate that has already regrown past the saved offset.
                    stream.seek(start - len(anchor))
                    if stream.read(len(anchor)) != anchor:
                        start = 0
            stream.seek(max(0, start - 1))
            at_line_start = not start or stream.read(1) == b"\n"
            chunk = stream.read(NATIVE_LOG_READ_BYTES)
            end = chunk.rfind(b"\n") + 1
            if not end and len(chunk) == NATIVE_LOG_READ_BYTES:
                # Skip an overlong row without blocking the rest of the log.
                offsets[path] = (identity, start + len(chunk), chunk[-64:])
                return []
            if end:
                offsets[path] = (identity, start + end, chunk[max(0, end - 64):end])
            elif previous is None or identity != previous[0] or start != previous[1]:
                stream.seek(max(0, start - 64))
                offsets[path] = (identity, start, stream.read(min(start, 64)))
            rows = chunk[:end].splitlines()
            return rows if at_line_start else rows[1:]
    except OSError:
        return []


def find_doubao_conversation_from_native_log(
    pid: int, *, created_at: float, offsets: DoubaoLogOffsets,
    data_root: Optional[Path] = None, now: Optional[float] = None,
) -> Optional[str]:
    """Read appended native chat events for the exact client PID and its launch time.

    A batch can hold both the plumbing RPCs of a request (`im_request_started` /
    `im_request_finished`, e.g. the `mark_conv_read_uplink_body` call) and the answer stream's own
    SSE notifications. The SSE events name the conversation being answered, so they win; the
    plumbing RPC still binds instantly when it is the only thing that has landed yet (Nit 1).
    """
    if not pid or not created_at:
        return None
    root = Path(data_root) if data_root is not None else doubao_data_root()
    floor = created_at - NATIVE_LOG_SPAWN_SLACK_SEC
    dates = {
        datetime.fromtimestamp(floor).date(),
        datetime.fromtimestamp(created_at).date(),
        (datetime.now() if now is None else datetime.fromtimestamp(now)).date(),
    }
    pid_bytes = str(pid).encode("ascii")
    sse_conversation: Optional[str] = None
    request_conversation: Optional[str] = None
    for date in sorted(dates):
        path = root / "logs" / "native" / f"doubao-{date:%Y%m%d}.log"
        for row in _read_native_chat_rows(path, offsets):
            match = _NATIVE_CHAT_LOG_RE.match(row)
            if not match or match[1] != pid_bytes:
                continue
            try:
                stamp = datetime.strptime(f"{date.year}{match[2].decode()}{match[3].decode()}",
                                          "%Y%m%d%H%M%S.%f")
                if stamp.date() != date or stamp.timestamp() < floor:
                    continue
                event = json.loads(match[4])
            except (ValueError, OverflowError, OSError):
                continue
            if not isinstance(event, dict):
                continue
            name = event.get("eventName")
            if not isinstance(name, str) or name not in _NATIVE_SESSION_EVENTS:
                continue
            meta = event.get("meta")
            if not isinstance(meta, dict) or meta.get("scope") not in ("session", "agent"):
                continue
            conversation = next((
                value for value in (meta.get("root_conversation_id"), meta.get("conversation_id"),
                                    event.get("conversation_id"))
                if isinstance(value, str) and _CONVERSATION_ID_RE.fullmatch(value)
            ), None)
            if conversation is None:
                continue
            if name.startswith("SSE_"):
                sse_conversation = sse_conversation or conversation
            else:
                request_conversation = request_conversation or conversation
    return sse_conversation or request_conversation


def find_doubao_session_by_marker(
    hub_session_id: str,
    *,
    created_at: Optional[float],
    data_root: Optional[Path] = None,
    pid: Optional[int] = None,
    native_log_offsets: Optional[DoubaoLogOffsets] = None,
    trajectory_claimed: Optional[Callable[[Path], bool]] = None,
) -> Optional[Tuple[str, List[Path]]]:
    """`(conversation_id, trajectory_paths)` for the conversation whose prompt carries this marker.

    A fresh assignment marker takes priority. Doubao 2.38.4 may leave the assignment empty,
    so try the client's native PID event next and the exact marker or brief path in its
    initial trajectory rows last.
    """
    marker = str(hub_session_id or "").strip()
    if not marker:
        return None
    root = Path(data_root) if data_root is not None else doubao_data_root()
    agents_root = root / "agent_mode"
    floor = float(created_at or 0.0) - ASSIGNMENT_FRESH_SLACK_SEC
    try:
        assignments = list(agents_root.glob("*/workspace/.sessions/*/agents/*/system/assignment.md"))
    except OSError:
        assignments = []

    best_mtime = float("-inf")
    best_conversation: Optional[Path] = None
    empty_assignments = []
    for path in assignments:
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_size == 0:
            empty_assignments.append(path)
            continue
        if stat.st_mtime < floor:
            continue
        text = _read_head(path)
        if not any(match.group(1).strip() == marker for match in HUB_SESSION_MARKER_RE.finditer(text)):
            continue
        conversation = path.parents[3]
        if stat.st_mtime > best_mtime:
            best_mtime, best_conversation = stat.st_mtime, conversation
    if best_conversation is not None:
        return best_conversation.name, _trajectories_in(best_conversation)
    if pid and created_at and native_log_offsets is not None:
        conversation_id = find_doubao_conversation_from_native_log(
            pid, created_at=created_at, offsets=native_log_offsets, data_root=root,
        )
        if conversation_id:
            return conversation_id, find_doubao_trajectories(conversation_id, data_root=root)

    brief_path = re.compile(rf"(?<![\w.-])briefs(?:/|\\+){re.escape(marker)}\.md(?![\w./-])")
    for assignment in empty_assignments:
        path = assignment.with_name("trajectory.jsonl")
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime < floor or mtime <= best_mtime or (trajectory_claimed and trajectory_claimed(path)):
            continue
        head = "\n".join(_read_head(path, MAX_TRAJECTORY_MARKER_BYTES).splitlines()[:8])
        if brief_path.search(head) or any(match[1] == marker for match in HUB_SESSION_MARKER_RE.finditer(head)):
            best_mtime, best_conversation = mtime, path.parents[3]
    if best_conversation is not None:
        return best_conversation.name, _trajectories_in(best_conversation)
    return None


def parse_doubao_exit_resume_id(text: str) -> Optional[str]:
    """The id in the exit banner `Resume this session with: doubao --resume '<id>'`."""
    match = EXIT_RESUME_RE.search(str(text or ""))
    return match.group(1) if match else None


def parse_doubao_status_session_id(text: str) -> Optional[str]:
    """The id in `/status`'s `Session: <id>` row."""
    match = STATUS_SESSION_RE.search(str(text or ""))
    return match.group(1) if match else None


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("text"):
                parts.append(str(part["text"]))
        return "\n".join(text.strip() for text in parts if text.strip()).strip()
    if content is None:
        return ""
    return str(content).strip()


def _tool_arguments(raw: Any) -> Any:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ""
        try:
            return json.loads(text)
        except Exception:
            return raw
    return raw


def parse_doubao_trajectory_record(record: Any) -> List[Dict[str, Any]]:
    """One OpenAI-format trajectory row as normalized events.

    Events: `{"kind": "assistant_text" | "reasoning" | "tool_call" | "tool_result" | "user_text"}`.
    A row that names no role (or an unknown one) yields nothing.
    """
    if not isinstance(record, dict):
        return []
    role = str(record.get("role") or "").strip().lower()
    events: List[Dict[str, Any]] = []
    if role == "assistant":
        reasoning = record.get("reasoning_content") or record.get("reasoning")
        if reasoning:
            events.append({"kind": "reasoning", "text": str(reasoning).strip()})
        text = _content_text(record.get("content"))
        if text:
            events.append({"kind": "assistant_text", "text": text})
        calls = record.get("tool_calls")
        for call in calls if isinstance(calls, list) else []:
            if not isinstance(call, dict):
                continue
            function = call.get("function") if isinstance(call.get("function"), dict) else call
            events.append(
                {
                    "kind": "tool_call",
                    "call_id": str(call.get("id") or call.get("tool_call_id") or ""),
                    "name": str(function.get("name") or call.get("name") or "tool"),
                    "arguments": _tool_arguments(
                        function.get("arguments") if "arguments" in function else call.get("arguments")
                    ),
                }
            )
    elif role == "tool":
        events.append(
            {
                "kind": "tool_result",
                "call_id": str(record.get("tool_call_id") or record.get("id") or ""),
                "name": str(record.get("name") or ""),
                "content": _content_text(record.get("content")),
            }
        )
    elif role == "user":
        text = _content_text(record.get("content"))
        if text:
            events.append({"kind": "user_text", "text": text})
    return events


def _json_array_payload(text: str) -> Optional[List[Dict[str, Any]]]:
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    rows: List[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        rows.append({"query": str(item.get("query") or ""), "response": str(item.get("response") or "")})
    return rows


def export_doubao_session(
    binary: str,
    conversation_id: str,
    *,
    timeout: float = 15.0,
) -> Optional[List[Dict[str, str]]]:
    """Run `doubao --export <id>`; the `[{"query", "response"}]` rows, or None on any failure."""
    cid = str(conversation_id or "").strip()
    command = str(binary or "").strip()
    if not cid or not command:
        return None
    env = dict(os.environ)
    env.setdefault(NO_UPDATE_CHECK_ENV, "1")
    try:
        result = subprocess.run(
            [command, "--export", cid],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=scrub_env(env),
            **hidden_window_kwargs(),
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    return _json_array_payload(str(result.stdout or ""))


def _screen_lines(lines: Any) -> List[str]:
    if isinstance(lines, str):
        raw = lines.splitlines()
    elif isinstance(lines, Iterable):
        raw = [str(line) for line in lines]
    else:
        raw = []
    return [_ANSI_RE.sub("", line).rstrip() for line in raw]


def _is_chrome(line: str) -> bool:
    text = line.strip()
    if not text:
        return False
    if text.startswith((USER_GLYPH, TOOL_GLYPH, "❯", ">", "?")):
        return True
    if _RULE_ROW_RE.match(text) or _STATUS_ROW_RE.match(text):
        return True
    return any(needle in text for needle in _CHROME_SUBSTRINGS)


def _is_doubao_process_noise(line: str) -> bool:
    """True for a Doubao TUI process-flow row (tool echo / spinner / status), never reply prose."""
    text = str(line or "").strip()
    if not text:
        return False
    if text[0] == TOOL_GLYPH or text[0] in "◈✦✧⋄" or _DOUBAO_STATUS_GLYPH_START_RE.match(text):
        return True
    if _RUNNING_SUFFIX_RE.search(text) or _FINISHED_TOOL_SUFFIX_RE.search(text):
        return True
    return any(pattern.match(text) for pattern in _DOUBAO_PROCESS_NOISE_RES)


def extract_doubao_screen_reply(lines: Any) -> str:
    """The latest assistant (`◆`) block from sanitized TUI rows, chrome and process noise dropped.

    Doubao's terminal draws tool calls, spinner/status rows and process-flow echoes (`读取文件内容`,
    `已查找文件内容`, `继续处理任务中 · Running`, `◇ ...`, `◈ Running tool…`) around the answer; those
    rows never belong in `final_response`.
    """
    rows = _screen_lines(lines)
    start = None
    for index in range(len(rows) - 1, -1, -1):
        if rows[index].strip().startswith(ASSISTANT_GLYPH):
            start = index
            break
    if start is None:
        return ""
    parts: List[str] = []
    first = rows[start].strip()[len(ASSISTANT_GLYPH):].strip()
    if first and not _is_doubao_process_noise(first):
        parts.append(first)
    for row in rows[start + 1:]:
        text = row.strip()
        if not text:
            if parts:
                break
            continue
        if text.startswith(ASSISTANT_GLYPH):
            break
        if _is_doubao_process_noise(text):
            continue
        if _is_chrome(row):
            break
        parts.append(text)
    return "\n".join(parts).strip()


def _non_assistant_rows(text: str) -> List[str]:
    """Rows of a screen outside every `◆` assistant block and without `▍` user echoes.

    An assistant answer may quote `internal_error`, `auth_failed` or a whole approval card in its
    prose; only the CLI's own status/error/exit rows can identify an engine failure.
    """
    rows: List[str] = []
    in_block = False
    for raw in str(text or "").splitlines():
        row = raw.strip()
        if not row:
            in_block = False
            continue
        if row.startswith(ASSISTANT_GLYPH):
            in_block = True
            continue
        if in_block:
            if row.startswith((USER_GLYPH, TOOL_GLYPH, "❯")):
                in_block = False
            else:
                continue
        if row.startswith(USER_GLYPH):
            continue
        rows.append(row)
    return rows


def _without_doubao_user_blocks(text: str) -> str:
    """Drop `▍` user prompt echo blocks (their wrapped rows included) from screen lines.

    A blank row, a rule row, an assistant/tool row or a spinner/status row closes the echo block, so
    a real status line drawn directly under a user prompt is never swallowed.
    """
    kept: List[str] = []
    in_user = False
    for raw in str(text or "").splitlines():
        row = raw.strip()
        if not row or _RULE_ROW_RE.match(row):
            in_user = False
            kept.append(raw)
            continue
        if (
            row.startswith(ASSISTANT_GLYPH)
            or row.startswith(TOOL_GLYPH)
            or _DOUBAO_STATUS_GLYPH_START_RE.match(row)
        ):
            in_user = False
            kept.append(raw)
            continue
        if row.startswith(USER_GLYPH):
            in_user = True
            continue
        if in_user:
            continue
        kept.append(raw)
    return "\n".join(kept)


def _doubao_activity_rows(text: str) -> List[str]:
    """Non-empty rows outside `◆` assistant blocks and `▍` user prompt echo blocks."""
    return _non_assistant_rows(_without_doubao_user_blocks(text))


def _clean_doubao_busy_status(row: str) -> str:
    """A TUI busy row with its spinner glyph and `• esc to interrupt` suffix stripped."""
    status = _DOUBAO_ACTIVITY_GLYPH_RE.sub("", str(row or "").strip(), count=1).strip()
    status = re.sub(r"\s*[•·]?\s*esc to interrupt\s*\)", ")", status)
    status = re.sub(r"\s*[•·]?\s*esc to interrupt.*$", "", status)
    status = re.sub(r"\(\s*\)", "", status)
    status = re.sub(r"\s+\)", ")", status)
    status = re.sub(r"\s{2,}", " ", status).strip(" \t•·-—")
    return status


def doubao_activity_elapsed_seconds(text: str) -> float:
    """Elapsed seconds from a Doubao `(425s)` / `(2m)` style timer, or 0.0 when absent."""
    match = re.search(r"\((\d+(?:\.\d+)?)\s*(ms|s|m|h)?\b", str(text or ""), re.IGNORECASE)
    if not match:
        return 0.0
    value = float(match.group(1))
    unit = (match.group(2) or "s").lower()
    if unit == "ms":
        return value / 1000.0
    if unit == "m":
        return value * 60.0
    if unit == "h":
        return value * 3600.0
    return value


def extract_doubao_screen_activity_details(screen_text: str) -> Dict[str, Any]:
    """Split the live Doubao TUI activity out of one screen read.

    Returns `{busy, status, tool, activity, timer, generic, running_tool}`. The bottom busy status
    row (in the bottom ~12 non-empty non-blocked rows) is compacted (`Running tool… (425s)`); the
    latest `◇` tool/phase row is taken (preferring `· Running`, else the latest non-`Processing`
    line). Text inside `◆` reply blocks and `▍` user prompt echoes is ignored. Idle screens return
    `activity: None`. Pure: never touches a session, never bumps a step counter, never records
    telemetry.
    """
    text = _ANSI_RE.sub("", str(screen_text or ""))
    rows = _doubao_activity_rows(text)
    tail = rows[-12:]
    busy = False
    status = ""
    for row in reversed(tail):
        if _DOUBAO_ACTIVITY_BUSY_RE.search(row):
            busy = True
            cleaned = _clean_doubao_busy_status(row)
            if cleaned:
                status = cleaned
                break
    payloads: List[str] = []
    for row in rows:
        stripped = row.strip()
        if not stripped.startswith(TOOL_GLYPH):
            continue
        payload = stripped[len(TOOL_GLYPH):].strip()
        if not payload or payload.endswith(("?", "？")):
            continue
        if _DOUBAO_PROCESSING_RE.match(payload):
            continue
        payloads.append(payload)
    running_payloads = [payload for payload in payloads if _RUNNING_SUFFIX_RE.search(payload)]
    if running_payloads:
        tool = running_payloads[-1]
    elif payloads:
        tool = payloads[-1]
    else:
        tool = ""
    if not busy and not running_payloads:
        return {
            "busy": False, "status": "", "tool": "", "activity": None,
            "timer": "", "generic": False, "running_tool": False,
        }
    generic = bool(tool and "继续处理任务中" in tool)
    if tool and status:
        activity = f"{tool} — {status}"
    else:
        activity = tool or status
    timer_match = re.search(r"\((\d+(?:\.\d+)?\s*(?:ms|s|m|h)?)\)", status or activity, re.IGNORECASE)
    timer = timer_match.group(1).strip() if timer_match else ""
    return {
        "busy": True,
        "status": status,
        "tool": tool,
        "activity": activity or None,
        "timer": timer,
        "generic": generic,
        "running_tool": "running tool" in (status or activity or "").lower(),
    }


def extract_doubao_screen_activity(screen_text: str) -> Optional[str]:
    """The compact live Doubao TUI activity string, or None when the screen is idle.

    Pure screen reading: a `◆` assistant reply or `▍` user echo never becomes activity, an idle
    screen (`❯ Ask Doubao to do anything` with no busy line) returns None, and screen text never
    fabricates a `Step N` or records telemetry.
    """
    return extract_doubao_screen_activity_details(screen_text).get("activity")


def detect_doubao_error(text: Any) -> Optional[Dict[str, Any]]:
    """`classify_engine_error` for a Doubao CLI error code/message on screen; None when absent.

    Only the CLI's own failure formats count (a line-start `<code>:` row, a CLI banner, or a JSON
    error envelope), and only outside `◆` assistant prose. A reply that merely mentions a code
    name is an answer, never an engine error.
    """
    rows = _non_assistant_rows(str(text or ""))
    if not rows:
        return None
    for row in rows:
        match = _ERROR_CODE_LINE_RE.match(row)
        if match:
            return _doubao_error_info(row, match.group(1))
    for row in rows:
        for pattern, code in _ERROR_BANNERS:
            if pattern.search(row):
                return _doubao_error_info(row, code)
    payload = "\n".join(rows)
    if _JSON_ERROR_RE.search(payload) and _JSON_ERRORS_KEY_RE.search(payload):
        row = next(row for row in rows if _JSON_ERROR_RE.search(row))
        return _doubao_error_info(row, "server_error")
    return None


def _doubao_error_info(line: str, code: str) -> Dict[str, Any]:
    info = classify_engine_error(line or code, code=_ERROR_CODES.get(code) or None)
    info["code"] = code
    return info


def _service_link_candidate_rows(text: str) -> List[str]:
    """Rows of a screen that can carry the CLI's own `auth_unavailable` row.

    The Doubao TUI draws a submitted text with the `❯` composer glyph and keeps drawing it while the
    answer streams in, so a `❯` row is not by itself the CLI talking: it may be the echoed task, the
    user's own follow-up, or a line inside an answer. Both blocks therefore continue across `❯`
    rows:

    - a `◆` assistant block runs until a blank row, a rule row (`───`), a `◇` tool row or a `▍`
      user row -- so an answer quoting `❯ auth_unavailable: …` stays prose;
    - a `▍` user block runs the same way until a blank row, a rule row, a `◆` or a `◇` row -- so a
      user echo spanning several lines (a `❯` continuation among them) stays an echo.

    Outside both blocks (at the top of the screen, after a blank row, after a rule row, or below a
    tool row) a `❯ auth_unavailable: …` row is the CLI's own failure frame and is kept: the real
    layout is a rule row, the row, and another rule row.
    """
    rows: List[str] = []
    in_assistant = False
    in_user = False
    for raw in str(text or "").splitlines():
        row = raw.strip()
        if not row or _RULE_ROW_RE.match(row):
            # A blank row or a rule row closes whichever block was open.
            in_assistant = False
            in_user = False
            continue
        if row.startswith(ASSISTANT_GLYPH):
            in_assistant, in_user = True, False
            continue
        if row.startswith(TOOL_GLYPH):
            in_assistant = in_user = False
            continue
        if row.startswith(USER_GLYPH):
            in_assistant, in_user = False, True
            continue
        if in_assistant or in_user:
            # The block is still open: this row is its continuation, never the CLI's own frame.
            continue
        rows.append(row)
    return rows


def detect_doubao_service_link_loss(text: Any) -> Optional[Dict[str, Any]]:
    """The CLI's `auth_unavailable: …` shared-service disconnect row, or None.

    It is a RETRYABLE `network` failure the hub can recover from by itself, so it is read by its
    own detector and never by `detect_doubao_error` (which would end the turn with an engine error
    that outranks the recovered answer). Only the CLI's own row counts: a `◆` assistant answer
    quoting `auth_unavailable` and a `▍` user echo of it are prose, and never match (see
    `_service_link_candidate_rows`). The CLI's row also counts once Ink's status-bar redraw has
    overlaid or clipped it (see `_SERVICE_LINK_INLINE_RE` / `_SERVICE_LINK_BANNER_RE`).
    """
    for row in _service_link_candidate_rows(_ANSI_RE.sub("", str(text or ""))):
        if (_SERVICE_LINK_LINE_RE.match(row)
                or _SERVICE_LINK_INLINE_RE.search(row)
                or _SERVICE_LINK_BANNER_RE.search(row)):
            return {
                "kind": "network",
                "retryable": True,
                "code": DOUBAO_SERVICE_LINK_LOSS_CODE,
                "message": row,
            }
    return None


def _doubao_clean_label(label: str) -> str:
    """A rendered row label without its cursor, radio/checkbox marker or shortcut badge."""
    text = str(label or "").strip()
    match = _CURSOR_PREFIX_RE.match(text)
    if match:
        text = match.group("rest").strip()
    for pattern in (_RADIO_MARK_RE, _CHECKBOX_MARK_RE):
        match = pattern.match(text)
        if match:
            text = match.group(2).strip()
            break
    return _SHORTCUT_BADGE_RE.sub("", text).strip()


def _doubao_question_label(raw: str) -> str:
    """Display label of a question row: placeholder and the renderer's ` · description` gone."""
    text = _doubao_clean_label(raw)
    text = _TEXT_PLACEHOLDER_RE.sub("", text).strip()
    if " · " in text:
        text = text.split(" · ", 1)[0].strip()
    if text.lower().rstrip(":：") == "other":
        return "Other"
    return text


def _doubao_question_detail(raw: str) -> str:
    """Signature material of a question row: cursor, checked mark, typed text and placeholder gone.

    The renderer draws `(●) label · description`, `Other: <typed>`/`Answer: <typed>`, so both the
    checked state and whatever the user typed must not reach the card identity; the description
    and the label itself must.
    """
    text = _SHORTCUT_BADGE_RE.sub("", str(raw or "").strip()).strip()
    low = text.lower()
    if low.startswith("answer:"):
        return "Answer"
    if low.startswith("other:"):
        return "Other"
    return _TEXT_PLACEHOLDER_RE.sub("", text).strip()


def _doubao_action_decision(raw: str) -> Optional[str]:
    """The decision (`submit` / `skip` / `deny` / `deny_feedback`) of a trailing action row."""
    low = _SHORTCUT_BADGE_RE.sub("", str(raw or "").strip()).strip().rstrip(":：").lower()
    return _DOUBAO_ACTION_LABELS.get(low)


def _doubao_question_row(raw: str) -> Tuple[Optional[str], bool, bool, str, str]:
    """(kind, cursor, checked, text, marker) for one rendered card row; kind may be None."""
    body = str(raw or "").lstrip()
    cursor = body[:1] in _CURSOR_GLYPHS
    if cursor:
        body = body[1:].lstrip(" ")
    radio = _RADIO_MARK_RE.match(body)
    check = _CHECKBOX_MARK_RE.match(body)
    marker = radio or check
    if marker:
        text = marker.group(2).strip()
        checked = marker.group(1).strip().lower() in ("●", "✓", "x")
        kind = "option"
        low = text.lower()
        if low.startswith(("other:", "answer:")):
            kind = "text"
        return kind, cursor, checked, text, "checkbox" if check else "radio"
    text = body.strip()
    if text.lower().startswith(("other:", "answer:")):
        return "text", cursor, False, text, ""
    if _doubao_action_decision(text):
        return "action", cursor, False, text, ""
    return None, cursor, False, text, ""


def _doubao_confirm_row(raw: str) -> Optional[Tuple[bool, str]]:
    """(cursor, label) for one confirmation-card row, else None.

    A real confirmation card draws only the server's own action labels, unnumbered, optionally
    with a trailing `[Enter]`/`[Esc]` shortcut badge. Numbered prose never matches.
    """
    body = str(raw or "").lstrip()
    cursor = body[:1] in _CURSOR_GLYPHS
    if cursor:
        body = body[1:].lstrip(" ")
    text = _SHORTCUT_BADGE_RE.sub("", body.strip()).strip()
    low = text.lower()
    if not text or not any(low.startswith(label) for label in _DOUBAO_CONFIRM_LABELS):
        return None
    return cursor, text


def _doubao_is_stop_label(label: str) -> bool:
    """True for the card row that rejects AND stops the whole turn.

    `Reject and stop` / `拒绝并停止` is the CLI's `reject_and_stop` decision: it ends the run instead
    of only denying this one command, which is what a cancel-before-kill needs.
    """
    low = _doubao_clean_label(label).lower()
    return low.startswith(("reject and stop", "deny and stop")) or any(
        token in low for token in ("拒绝并停止", "拒绝并终止")
    )


def doubao_stop_row_index(parsed: Optional[Dict[str, Any]]) -> Optional[int]:
    """1-based row index of the card's `Reject and stop` option, or None.

    Pure: the caller decides what a card without that row means (the CLI's own `Esc stop`). A card
    that only offers `Reject` is NOT this row -- rejecting one command leaves the turn running.
    """
    if not isinstance(parsed, dict):
        return None
    for index, label in enumerate(parsed.get("options") or []):
        if _doubao_is_stop_label(label):
            return index + 1
    return None


def classify_doubao_option(label: str) -> str:
    """approve_once | approve_session | persist | deny | deny_feedback | submit for one label.

    A negation wins over every affirmative token: `不允许` / `禁止删除` carry `允许` / `删除` as
    substrings, and loose substring matching would read them as approvals. English affirmatives are
    the label's leading word, Chinese ones its opening characters.

    `persist` (`Always allow` / `Allow all`) is the CLI's global, account-wide allow setting: it is
    reported so the responder can refuse it, never folded into a session approval. An unknown label
    is a deny, never an approval.
    """
    if _doubao_is_stop_label(label):
        return "deny_feedback"
    low = _doubao_clean_label(label).lower()
    if any(token in low for token in _DOUBAO_NEGATION_TOKENS) or low.startswith(
        ("reject", "deny", "cancel", "skip", "no")
    ):
        return "deny"
    if low.startswith(("always allow", "allow always", "allow all")) or any(
        token in low for token in ("始终允许", "总是允许", "允许所有", "全部允许")
    ):
        return "persist"
    if low.startswith("allow similar") or any(token in low for token in ("允许类似", "本会话允许")):
        return "approve_session"
    if low.startswith(("allow once", "allow folder access once", "allow listed folders once")) or any(
        token in low for token in ("允许一次", "仅允许一次")
    ):
        return "approve_once"
    if low.startswith(("submit", "提交")):
        return "submit"
    if low.startswith(
        ("yes", "allow", "approve", "proceed", "delete", "continue",
         "允许", "批准", "同意", "继续", "删除")
    ):
        return "approve_once"
    return "deny"


def _doubao_signature(kind: str, *parts: Any) -> str:
    """Card identity: the cursor (and checked state) are deliberately not part of it."""
    payload = json.dumps([kind, *parts], ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _doubao_collapsed(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _doubao_running_command(rows: List[str]) -> str:
    """The command the CLI drew above the card (`◇ 正在执行代码 … · Running`), wrapped rows kept.

    The scan walks up from the card and stops at the first row that is finished or that is the
    turn's own status: a completed tool (`◇ 正在执行代码 old · Done`) and a command-less running
    row (`◇ 继续处理任务中 · Running`) both belong to an earlier step, so neither may lend its
    command (or the absence of one) to the approval card drawn below them.
    """
    for pos in range(len(rows) - 1, -1, -1):
        text = rows[pos].strip()
        if not text.startswith(TOOL_GLYPH):
            continue
        payload = text[len(TOOL_GLYPH):].strip()
        # An older finished tool cannot be the pending approval's command: never reach past it.
        if _FINISHED_TOOL_SUFFIX_RE.search(payload):
            return ""
        # The card's own confirmation question, drawn as a `◇ …？` row above the rule.
        if payload.endswith(("?", "？")):
            continue
        match = _DOUBAO_COMMAND_VERB_RE.match(payload)
        if match:
            parts = [_RUNNING_SUFFIX_RE.sub("", match.group("cmd").strip())]
            for continuation in rows[pos + 1:]:
                stripped = continuation.strip()
                if (
                    not stripped
                    or stripped.startswith((TOOL_GLYPH, ASSISTANT_GLYPH, USER_GLYPH))
                    or _RULE_ROW_RE.match(stripped)
                ):
                    break
                parts.append(_RUNNING_SUFFIX_RE.sub("", stripped))
            return "\n".join(part for part in parts if part).strip()
        # The running tool exposed no command (`◇ 继续处理任务中 · Running`): stop here rather
        # than attributing some older row's command to this card.
        if _RUNNING_SUFFIX_RE.search(payload):
            return ""
    return ""


def _doubao_last_question(rows: List[str]) -> str:
    """The `◇ …？` question above a card, including a wrap that Ink re-prefixed with `◇`."""
    blocks = [
        row.strip()[len(TOOL_GLYPH):].strip()
        for row in rows
        if row.strip().startswith(TOOL_GLYPH)
    ]
    for end in range(len(blocks) - 1, -1, -1):
        payload = blocks[end]
        if not payload.endswith(("?", "？")):
            continue
        parts = [payload]
        for start in range(end - 1, max(-1, end - 4), -1):
            previous = blocks[start]
            if (
                not previous
                or previous.endswith(("?", "？", "。", "！", "!", ".", "· Running"))
                or _DOUBAO_COMMAND_VERB_RE.match(previous)
            ):
                break
            parts.insert(0, previous)
        return "\n".join(parts)
    return ""


def _doubao_permissions_menu(rows: List[str]) -> bool:
    """The `/permissions` setting menu is a numbered list, never a card."""
    texts = [row.strip() for row in rows]
    if any("Permissions ·" in text or text.startswith("Permissions") for text in texts):
        if any(re.match(r"^[❯›>]?\s*[1-9]\.\s", text) for text in texts):
            return True
    return False


def _parse_doubao_confirm_card(
    lines: List[str], mask: List[bool], rule_line: int, footer_line: int, footer: str
) -> Optional[Dict[str, Any]]:
    body = [lines[i] for i in range(rule_line + 1, footer_line) if not mask[i]]
    while body and not body[-1].strip():
        body.pop()
    block: List[Tuple[bool, str]] = []
    index = len(body) - 1
    while index >= 0:
        if not body[index].strip():
            break
        row = _doubao_confirm_row(body[index])
        if row is None:
            break
        block.insert(0, row)
        index -= 1
    if not block:
        return None
    selected = next((i + 1 for i, (cursor, _text) in enumerate(block) if cursor), None)
    if selected is None:
        return None
    options = [text for _cursor, text in block]
    actions = [classify_doubao_option(text) for text in options]
    header_rows = [row.strip() for row in body[: index + 1] if row.strip()]
    # Backwards compatible: some builds draw the environment and tool name as dim rows ABOVE the
    # server's title.
    tool = ""
    while header_rows and header_rows[0].lower() in _DOUBAO_TOOL_NAMES:
        name = header_rows.pop(0)
        if name.lower() not in ("terminal", "shell", "cmd"):
            tool = tool or name
    above = [lines[i] for i in range(0, rule_line) if not mask[i]]
    command = _doubao_running_command(above)
    # Doubao CLI 2.37.2 (module 5501) draws the title FIRST and the dim detail rows BELOW it:
    # `[environment, toolName, content, ...paths, consequence, access, suggestedScope, riskType]`.
    # The tool badge and the raw command therefore live under the title, and a card parsed without
    # them would only carry a natural-language summary -- exactly what invites a blind approval.
    for pos in range(1, len(header_rows)):
        name = header_rows[pos].lower()
        if name not in _DOUBAO_TOOL_NAMES:
            continue
        if name not in ("terminal", "shell", "cmd"):
            tool = tool or header_rows[pos]
        if command or name not in _DOUBAO_SHELL_TOOL_NAMES:
            continue
        content = header_rows[pos + 1] if pos + 1 < len(header_rows) else ""
        # The row right under `PowerShell`/`bash` is the raw command. A prose row (the consequence,
        # the access note, the title itself) ends with `。`/`？`/`?` and is never a command.
        if (
            content
            and content.lower() not in _DOUBAO_TOOL_NAMES
            and not re.search(r"[。？?]\s*$", content)
        ):
            command = content
    question_text = "\n".join(header_rows).strip()
    fallback = _doubao_last_question(above)
    details = question_text or fallback
    title = ""
    if question_text:
        title = question_text.splitlines()[0].strip()
    elif fallback:
        title = fallback.splitlines()[0].strip()
    if not title:
        title = "Doubao Confirmation"
    prompt_parts: List[str] = []
    if command and _doubao_collapsed(command) not in _doubao_collapsed(details):
        prompt_parts.append(command)
    if details:
        prompt_parts.append(details)
    if not prompt_parts:
        prompt_parts.append(title)
    return {
        "kind": "approval_request",
        "title": title,
        "prompt": "\n".join(prompt_parts),
        "options": options,
        "option_actions": actions,
        "selected_index": selected,
        "tool": tool,
        "command": command,
        "esc_action": _doubao_esc_action(footer),
        # The card's own details are part of its identity: two folder-access cards that differ only
        # in the directory (or the consequence text) they name must never share a signature.
        "signature": _doubao_signature(
            "approval_request",
            _doubao_collapsed(title),
            # `details` (header text or the whole multi-line `◇` fallback question), never just the
            # first line: two cards differing only in a later fallback line are different cards.
            _doubao_collapsed(details),
            _doubao_collapsed(command),
            options,
        ),
        "doubao_prompt": "approval",
        "raw_options_count": len(options),
    }


def _doubao_question_header_row(text: str) -> bool:
    """A `◆`-less body row that reads as a question title rather than a wrapped row's tail."""
    low = str(text or "").strip().lower()
    return low.startswith("(required)") or bool(re.search(r"[?？]\s*$", low))


def _parse_doubao_question_card(
    lines: List[str], mask: List[bool], rule_line: int, footer_line: int, footer: str
) -> Optional[Dict[str, Any]]:
    if rule_line >= 0:
        start = rule_line + 1
    else:
        last_tool = max(
            (
                i
                for i in range(0, footer_line)
                if not mask[i] and lines[i].strip().startswith(TOOL_GLYPH)
            ),
            default=-1,
        )
        start = last_tool + 1
    body = [lines[i] for i in range(start, footer_line) if not mask[i]]
    first = next(
        (i for i, row in enumerate(body) if _doubao_question_row(row)[0] is not None), None
    )
    if first is None:
        return None
    header_rows = [row.strip() for row in body[:first] if row.strip()]
    entries: List[Dict[str, Any]] = []
    # Rows between two card rows: a wrapped label's tail, or the next question's title.
    interleaved: List[str] = []
    for row in body[first:]:
        if not row.strip():
            if entries:
                break
            continue
        kind, cursor, checked, text, marker = _doubao_question_row(row)
        if kind is None:
            if not entries:
                continue
            if _doubao_question_header_row(text):
                interleaved.append(text)
            else:
                entries[-1]["text"] = f"{entries[-1]['text']} {text}".strip()
            continue
        entries.append(
            {"kind": kind, "cursor": cursor, "checked": checked, "text": text, "marker": marker}
        )
    # The renderer flattens every question of the card into ONE list in visual order: each
    # question's options, then that question's text row (`Other:`/`Answer:`), then the actions.
    # Row numbers must come from that list, never from `len(options) + 1`.
    nav_rows: List[Dict[str, Any]] = []
    options: List[str] = []
    actions: List[str] = []
    action_decisions: List[str] = []
    checked_indices: List[int] = []
    other_index: Optional[int] = None
    answer_rows = 0
    option_rows = 0
    multi_select = False
    selected: Optional[int] = None
    for entry in entries:
        detail = _doubao_question_detail(entry["text"])
        if entry["kind"] == "option":
            label = _doubao_question_label(entry["text"])
            option_rows += 1
            options.append(label)
            nav_rows.append(
                {"kind": "option", "label": label, "detail": detail,
                 "checked": bool(entry["checked"]), "marker": entry["marker"]}
            )
            if entry["marker"] == "checkbox":
                multi_select = True
            if entry["checked"]:
                checked_indices.append(len(nav_rows))
        elif entry["kind"] == "text":
            kind = "Answer" if entry["text"].lower().startswith("answer") else "Other"
            if kind == "Answer":
                answer_rows += 1
            else:
                options.append("Other")
                if other_index is None:
                    other_index = len(nav_rows) + 1
            nav_rows.append({"kind": "text", "label": kind, "detail": kind})
        else:
            label = _doubao_question_label(entry["text"])
            decision = _doubao_action_decision(entry["text"]) or ""
            actions.append(label)
            action_decisions.append(decision)
            nav_rows.append(
                {"kind": "action", "label": label, "detail": label, "decision": decision}
            )
        if entry["cursor"]:
            selected = len(nav_rows)
    prompt_text = "\n".join(header_rows).strip()
    if prompt_text.startswith("(required)"):
        prompt_text = prompt_text[len("(required)"):].strip()
    if not prompt_text:
        return None
    # A text row BEFORE a later option row, an `Answer:` row beside radio/checkbox rows, two
    # `Answer:` rows or two question titles can only come from several questions flattened into
    # one card: an answer keyed to the wrong question would be submitted otherwise.
    text_before_option = any(
        row["kind"] == "text"
        and any(later["kind"] == "option" for later in nav_rows[pos + 1:])
        for pos, row in enumerate(nav_rows)
    )
    header_count = 1 + sum(1 for row in interleaved if _doubao_question_header_row(row))
    multi_question = bool(
        answer_rows > 1
        or (answer_rows >= 1 and option_rows >= 1)
        or text_before_option
        or header_count > 1
    )
    # Structural, never from the footer: the footer switches to `Type to answer` only while the
    # cursor sits on the text row, and moving onto `Skip` must keep the same card identity.
    free_text_only = answer_rows > 0 and not options
    if not (nav_rows or free_text_only):
        return None
    if not (options or free_text_only):
        return None
    if selected is None:
        selected = 1
    return {
        "kind": "question",
        "title": "Doubao Question",
        "prompt": prompt_text,
        "options": options,
        "option_actions": [],
        "actions": actions,
        "action_decisions": action_decisions,
        "nav_rows": nav_rows,
        "selected_index": selected,
        "other_option_index": other_index,
        "multi_select": multi_select,
        "multi_question": multi_question,
        "free_text_only": free_text_only,
        "checked_indices": checked_indices,
        "esc_action": _doubao_esc_action(footer),
        # Identity: the prompt, every row's label/description and its kind. The cursor, the
        # checked marks, the typed text and the footer's `Type to answer` switch all move without
        # changing which card this is.
        "signature": _doubao_signature(
            "question",
            _doubao_collapsed(prompt_text),
            [[row["kind"], _doubao_collapsed(row["detail"])] for row in nav_rows],
            # Every later question's heading is part of the card's identity too.
            [_doubao_collapsed(row) for row in interleaved],
        ),
        "doubao_prompt": "question",
        "raw_options_count": len(options) - (1 if other_index else 0),
    }


def _doubao_esc_action(footer: str) -> str:
    match = re.search(r"\bEsc\s+(stop|skip|back)\b", str(footer or ""), re.IGNORECASE)
    return match.group(1).lower() if match else ""


def _doubao_footer_kind(text: str) -> str:
    """`confirm` / `question` / "" for one footer text (a joined wrapped footer included)."""
    low = str(text or "").lower()
    if "number to select" in low:
        return ""
    if (
        ("↑↓" in text or "navigate" in low)
        and ("enter / shortcut confirm" in low or "enter confirm" in low)
        and "esc" in low
        and "ctrl+s submit" not in low
    ):
        return "confirm"
    if (
        "ctrl+s submit" in low
        and "esc" in low
        and ("space/enter select" in low or "type to answer" in low or "↑↓ move" in low)
    ):
        return "question"
    return ""


def _doubao_card_owned_row(text: str) -> bool:
    """A row a live card (or the idle composer / busy footer) owns, never part of status chrome."""
    text = str(text or "").strip()
    return (
        not text
        or bool(_RULE_ROW_RE.match(text))
        or text[:1] in _CURSOR_GLYPHS
        or bool(_RADIO_MARK_RE.match(text))
        or bool(_CHECKBOX_MARK_RE.match(text))
        or _doubao_confirm_row(text) is not None
        or _doubao_action_decision(text) is not None
        or DOUBAO_COMPOSER_PLACEHOLDER in text
        or bool(_doubao_footer_kind(text))
        or DOUBAO_SUBMITTING_TEXT.lower() in text.lower()
    )


def _doubao_trailing_agents_block_start(lines: List[str], indexes: List[int]) -> Optional[int]:
    """Index in `indexes` where a trailing active-agent status block begins, or None."""
    end = len(indexes) - 1
    for start in range(max(0, end - 3), end + 1):
        block = indexes[start:end + 1]
        if not _DOUBAO_AGENTS_HEAD_RE.match(lines[block[0]].strip()):
            continue
        if any(block[pos + 1] - block[pos] != 1 for pos in range(len(block) - 1)):
            continue
        if any(_doubao_card_owned_row(lines[i]) for i in block):
            continue
        return start
    return None


def _doubao_without_trailing_agents_block(lines: List[str]) -> List[str]:
    """Drop the bottom `k.FU` active-agent block before scanning for `◆` assistant blocks.

    Doubao 2.37.2 renders an organizer sub-agent row prefixed with `◆` (`ASSISTANT_GLYPH`)
    directly below the `N active agent(s) · Ctrl+T view agents` header. Leaving it in `lines`
    makes `_assistant_block_mask()` treat that chrome row as the newest assistant message,
    hiding the live card, idle composer, or submitting footer above it — and makes
    `doubao_screen_reply_after_user_prompt()` mistake it for a real assistant reply.
    """
    indexes = [i for i, row in enumerate(lines) if row.strip()]
    start = _doubao_trailing_agents_block_start(lines, indexes)
    if start is None:
        return lines
    head_line = indexes[start]
    in_fence = False
    for row in lines[:head_line]:
        if _FENCE_RE.match(row):
            in_fence = not in_fence
    if in_fence:
        return lines
    return lines[:head_line]


def _doubao_trim_status_chrome(lines: List[str], active: List[int]) -> List[int]:
    """`active` without the status chrome Doubao draws below the live card / idle composer.

    Verified against `doubao` 2.37.2 (`entry-cli-router/main.js`): the `conversation` container
    renders, AFTER the card (or the input box), a queued-message row

        {Queue paused · }{N} queued · {oldest prompt} · Ctrl+Q manage

    and, directly below it (`marginTop: 1`), an active-agent block: a header (`N active agent(s)
    · Ctrl+T view agents`, `Loading agents… · Ctrl+T view agents`, `load_failed: 无法加载子 Agent
    列表 · Ctrl+T view agents`) followed by 0–2 summary rows and, for more than two agents,
    `… {n - 2} more` — no blank rows inside the block, at most three rows under the header. Both
    regions are drawn with `truncate-end`, so a narrow terminal leaves only their prefix intact.

    `_doubao_footer()` reads the BOTTOM of the region: left in place, either region would be taken
    for the card's footer, hide the real one and make `parse_doubao_prompt()` return None while the
    CLI is still waiting for an answer. The block is anchored by its header and rejected when any
    row inside it belongs to a real card (footer, rule, cursor, option or action row), so a real
    footer is never swallowed.
    """
    indexes = [i for i in active if lines[i].strip()]
    end = len(indexes) - 1
    # The active-agent block is the lowest region; the queued row, when present, sits above it.
    agents_start = _doubao_trailing_agents_block_start(lines, indexes)
    if agents_start is not None:
        end = agents_start - 1
    if end >= 0 and _DOUBAO_QUEUED_ROW_RE.match(lines[indexes[end]].strip()):
        end -= 1
    return indexes[:end + 1]


def _doubao_footer(lines: List[str], active: List[int]) -> Tuple[Optional[int], str]:
    """`(first row of the footer, joined footer text)` for the bottom of the active region.

    Ink wraps the footer at narrow widths (`↑↓ navigate | Enter / shortcut confirm` /
    `| Esc stop`), so the last 1..3 contiguous non-empty rows are joined; a blank row, a card row,
    a rule, the idle composer or a row that is already a whole footer above them ends the footer.
    The CLI's own queued-message and active-agent regions below the card are stripped first
    (`_doubao_trim_status_chrome`), so they are never mistaken for the footer.
    """
    indexes = _doubao_trim_status_chrome(lines, active)
    if not indexes:
        return None, ""
    end = len(indexes) - 1
    start = end
    while end - start + 1 < _DOUBAO_FOOTER_MAX_LINES and start - 1 >= 0:
        previous = indexes[start - 1]
        if indexes[start] - previous != 1:
            break
        text = lines[previous].strip()
        if (
            _RULE_ROW_RE.match(text)
            or text[:1] in _CURSOR_GLYPHS
            or _RADIO_MARK_RE.match(text)
            or _CHECKBOX_MARK_RE.match(text)
            or _doubao_confirm_row(text) is not None
            or _doubao_action_decision(text) is not None
            or DOUBAO_COMPOSER_PLACEHOLDER in text
            or bool(_doubao_footer_kind(text))
        ):
            break
        start -= 1
    return indexes[start], " ".join(lines[i].strip() for i in indexes[start:end + 1])


def _doubao_active_lines(lines: List[str]) -> List[int]:
    """Rows below the newest `◆`/`▍` block: the region the CLI draws its live UI in."""
    trimmed = _doubao_without_trailing_agents_block(lines)
    mask = _assistant_block_mask(trimmed)
    last_content = max((i for i in range(len(trimmed)) if mask[i]), default=-1)
    return [i for i in range(last_content + 1, len(trimmed)) if not mask[i]]


def doubao_card_submitting(screen_text: str) -> bool:
    """True while a card's busy footer (`Submitting, waiting for confirmation…`) is on screen.

    The busy footer replaces the card's own footer, so the card no longer parses; it is still the
    same card being closed by the CLI, never proof that the answer landed.
    """
    lines = [line.rstrip() for line in str(screen_text or "").splitlines()]
    needle = DOUBAO_SUBMITTING_TEXT.lower()
    return any(
        needle in lines[i].lower() for i in _doubao_active_lines(lines)
    )


def doubao_has_idle_composer(screen_text: str) -> bool:
    """True only when the LIVE region (below the last answer) draws the idle composer.

    An answer that quotes `Ask Doubao to do anything` must not look like the composer: that phrase
    above a live card is prose, not proof that the card is gone.
    """
    lines = [line.rstrip() for line in str(screen_text or "").splitlines()]
    return any(
        lines[i].strip()[:1] in _CURSOR_GLYPHS
        and DOUBAO_COMPOSER_PLACEHOLDER in lines[i]
        for i in _doubao_active_lines(lines)
    )


_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
# A row that starts a genuine top-level TUI region, so a `◆` block ends above it.
_BLOCK_BOUNDARY_PREFIXES = (ASSISTANT_GLYPH, USER_GLYPH, TOOL_GLYPH, "❯", "›", ">")


def _doubao_top_level_row(line: str) -> bool:
    """A row the CLI draws as chrome around the conversation rather than inside an answer."""
    text = line.strip()
    return (
        not text
        or text.startswith(_BLOCK_BOUNDARY_PREFIXES)
        or bool(_RULE_ROW_RE.match(line))
        or _doubao_question_row(text)[0] is not None
        or _doubao_confirm_row(text) is not None
        or _doubao_action_decision(text) is not None
        or bool(re.search(r"(?:↑↓.*Esc|Ctrl\+S submit|Enter / shortcut confirm)", text))
        or DOUBAO_SUBMITTING_TEXT.lower() in text.lower()
    )


def _assistant_block_mask(lines: List[str]) -> List[bool]:
    """True for rows that are `◆` assistant prose (the glyph row, its wrapped rows, its fences).

    An answer may quote a whole card — rule, `❯ Allow once`, even its footer — and it may be
    separated by a single blank line. Inside a Markdown code fence nothing is a boundary; outside
    one, a real top-level row (`▍`, `◇`, `◆`, the composer cursor, a card row, a card footer, a
    horizontal rule) ends the block. A card the CLI draws BELOW an answer therefore still parses:
    its rows are outside every fence.
    """
    mask = [False] * len(lines)
    index = 0
    while index < len(lines):
        text = lines[index].strip()
        if not text.startswith((ASSISTANT_GLYPH, USER_GLYPH)):
            index += 1
            continue
        mask[index] = True
        in_fence = False
        index += 1
        while index < len(lines):
            row = lines[index].strip()
            if _FENCE_RE.match(lines[index]):
                in_fence = not in_fence
                mask[index] = True
                index += 1
                continue
            if in_fence:
                mask[index] = True
                index += 1
                continue
            if not row:
                # One blank line inside a paragraph; a genuine boundary below still ends the block.
                following = next(
                    (lines[i] for i in range(index + 1, len(lines)) if lines[i].strip()), ""
                )
                mask[index] = True
                index += 1
                if not following or _doubao_top_level_row(following):
                    break
                continue
            if _doubao_top_level_row(lines[index]):
                break
            mask[index] = True
            index += 1
    return mask


def parse_doubao_prompt(screen_text: str) -> Optional[Dict[str, Any]]:
    """The live Ink card on a Doubao screen, or None.

    Verified against `doubao` 2.37.2 (`entry-cli-router/main.js`, module 5501): a real card ends
    with its own footer row and replaces the composer while it is open —

    - confirmation: `↑↓ navigate | Enter / shortcut confirm | Esc stop|skip|back`, options are the
      server's unnumbered labels (`Allow once`, `Reject`, …) with the Ink cursor on one of them;
    - question (`ask`): `Ctrl+S submit | Space/Enter select | ↑↓ move | Esc skip` (or
      `Type to answer | Ctrl+S submit`), radio `( )`/`(●)` and checkbox `[ ]`/`[✓]` rows, then
      `Submit` / `Skip` / `Reject and stop` action rows.

    The footer must be the bottom row of the active region (below the last `◆`/`▍` block): a card
    that scrolled above the idle composer, a half-drawn frame, assistant prose quoting a card and
    the numbered `/permissions` menu all fail that anchor and return None. A footer Ink wrapped
    over 2–3 rows at a narrow width is joined before it is matched, and the CLI's queued-message /
    active-agent rows BELOW the card are treated as chrome, never as the footer.
    """
    if not str(screen_text or "").strip():
        return None
    lines = _doubao_without_trailing_agents_block(
        [line.rstrip() for line in str(screen_text).splitlines()]
    )
    mask = _assistant_block_mask(lines)
    last_content = max((i for i in range(len(lines)) if mask[i]), default=-1)
    active = _doubao_trim_status_chrome(
        lines, [i for i in range(last_content + 1, len(lines)) if not mask[i]]
    )
    if not active:
        return None
    footer_line, footer = _doubao_footer(lines, active)
    if footer_line is None:
        return None
    kind = _doubao_footer_kind(footer)
    if not kind:
        return None
    if _doubao_permissions_menu([lines[i] for i in active]):
        return None
    rule_line = next(
        (i for i in reversed(active) if i < footer_line and _RULE_ROW_RE.match(lines[i])), -1
    )
    if kind == "confirm":
        if rule_line < 0:
            return None
        return _parse_doubao_confirm_card(lines, mask, rule_line, footer_line, footer)
    return _parse_doubao_question_card(lines, mask, rule_line, footer_line, footer)


def doubao_screen_reply_after_user_prompt(lines: Any) -> bool:
    """True when the screen's newest `◆` block was drawn below its newest `▍` user prompt."""
    rows = _doubao_without_trailing_agents_block(_screen_lines(lines))
    last_user = -1
    last_assistant = -1
    for index, row in enumerate(rows):
        text = row.strip()
        if text.startswith(USER_GLYPH):
            last_user = index
        elif text.startswith(ASSISTANT_GLYPH):
            last_assistant = index
    return last_assistant > last_user >= 0
