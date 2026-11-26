import asyncio
import datetime
import fnmatch
import hashlib
import json
import logging
import math
import os
import re
import unicodedata
import shutil
import sys
import tempfile
import threading
import time
import uuid
import zlib
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

# §5.1: the hub's one terminal core. The wrapper turns a missing build into the build command, and
# there is no Python PTY or parser behind it after step 3b.
from terminal_core import Core

from transcript_tail import TranscriptTail, read_complete_lines, read_complete_records
from transcript_feed import (
    FEED_DEFAULT_LIMIT, FEED_MAX_LIMIT, build_transcript_feed, json_valued_arguments, tool_output_text,
    tool_title, interaction_view as transcript_interaction_view,
)
from restart_resume_request import (REQUEST_NAME as RESTART_REQUEST_NAME,
                                    RestartResumeGate, RestartResumeRequest, wait_for_port)
from native_session_launch import normalize_extra_args, strip_legacy_worker_bridge_args
from spawn_extra_roots import extra_root_args, normalize_extra_roots
from compaction_threshold import (
    CLAUDE_PCT_ENV, CODEX_TOKEN_LIMIT_KEY, check_compaction_conflicts, check_compaction_support,
    format_compaction_threshold, normalize_compaction_threshold, write_omp_compaction_overlay,
)
from session_mcp_config import (
    normalize_mcp_config, mcp_config_active, validate_mcp_engine, check_mcp_arg_conflicts,
    build_mcp_args, merge_claude_settings, replace_claude_settings,
)
from mcp_session_pool import PoolRegistry, error_result, spec_secrets, scrub_secrets
from session_mcp_bridge import (
    build_mcp_bridge_note, derive_mcp_bridge_token, load_or_create_bridge_secret,
    mcp_cli_script_path, prune_stale_bridge_dirs, remove_session_bridge_dir,
    session_bridge_jobs_dir, session_bridge_output_dir, uses_mcp_bridge,
    verify_mcp_bridge_token, with_mcp_bridge_note, write_session_bridge_file,
)
from agent_guidance import PROFILE_DESCRIPTIONS, ROUTING_RULES, with_leaf_worker_note
from parent_waiting import session_targets
from hub_database import HubDatabase, END_REASON_LABELS, ARCHIVE_COLUMNS
from hub_persistence import HubPersistence, PersistenceRecordTooLarge, PersistenceUnavailable, logical_write
from retired_engine_purge import purge_retired_engine_data
from wait_inbox import WaitInbox, WAKE_EVENT_TYPES, UNDELIVERED_EVENT_TYPE, engine_errors_of
from engine_errors import classify_engine_error, engine_error_summary
from doubao_session_record import (
    DOUBAO_COMPOSER_PLACEHOLDER,
    classify_doubao_option,
    detect_doubao_error,
    detect_doubao_service_link_loss,
    doubao_card_submitting,
    doubao_data_root,
    doubao_has_idle_composer,
    doubao_stop_row_index,
    export_doubao_session,
    extract_doubao_screen_reply,
    find_doubao_session_by_marker,
    parse_doubao_exit_resume_id,
    parse_doubao_prompt,
    parse_doubao_status_session_id,
    parse_doubao_trajectory_record,
    resolve_doubao_binary,
)
from doubao_recovery import (
    DOUBAO_LINK_LOSS_CODE,
    RECOVERING_STATUS,
    DoubaoServiceGate,
    RecoveryBudget,
    attempt_activity,
    continuation_prompt,
    doubao_auto_recovery_enabled,
    exhaustion_event_data,
    exhaustion_message,
    link_loss_detail,
    recovery_event_data,
    sleep_with_abort,
)

from model_discovery import AgentModelDiscovery
from context_window_usage import (
    ContextWindowCatalog,
    ContextWindowTracker,
    SUPPORTED_CONTEXT_ENGINES,
    context_window_signature,
    resolve_native_transcript_path,
    scan_file_into_tracker,
)
from transcript_summarizer import (
    ENGINE_BUSY_LINE_RES,
    ENGINE_BUSY_PHRASES,
    TranscriptSummarizerRegistry,
    sanitize_tui_screen_text,
)

logger = logging.getLogger("mcp-agent-hub.session_manager")

# Native answers outrank derived summaries and screen snapshots.
FINAL_SOURCE_PRIORITY = {
    None: 0,
    "terminal_turn_snapshot": 1,
    "transcript_summarizer": 2,
    # Keep the source label of a stronger native record when multiple observers see the same turn.
    "turn_completed": 3,
    "native_transcript": 4,
    "doubao_native": 4,
    "doubao_export": 4,
    # The screen block is the turn's only answer when the CLI wrote no row; the turn_completed
    # event that follows must not relabel it (equal-or-lower rank would).
    "doubao_screen": 4,
    "codex_task_complete": 5,
    "report_complete_mcp": 6,  # Historical saved results only; no reporting interface remains.
    # An engine error is the turn's outcome, not an answer: no screen, summarizer or native row
    # may replace it, including after a terminate/archive writes the final record.
    "engine_error": 7,
}

NATIVE_TRANSCRIPT_DRAIN_SEC = 3.0
# Tool arguments/output kept on a worker event for the console transcript (characters).
TOOL_DETAIL_LIMIT = 4000


def _clip_detail(text: str) -> str:
    """Keep the head of a long tool detail and say that the rest was cut."""
    if len(text) <= TOOL_DETAIL_LIMIT:
        return text
    return f"{text[:TOOL_DETAIL_LIMIT]}\n…（已截断，原文 {len(text)} 字符）"


def _stored_telemetry(data: Dict[str, Any]) -> Dict[str, Any]:
    """`data` for record_telemetry with the tool input/output reduced to the forms that get stored.

    The write is sized from its arguments before it runs (logical_write: 1 MB + 8 x their pickle).
    A raw tool output of ~4 MB (a Codex `view_image` result is several MB of base64) sized past the
    32 MB queue, the write raised, and the transcript watcher that made it ended for good: the
    session stayed "running" and its later turn ends were never seen (codex-732d4e3a and five
    more, 2026-11-10..13). Only the summaries, the clipped details and the title below are kept,
    so they are made here, from the full values, and the raw ones never reach the write.
    """
    tool_input = data.get("tool_input")
    tool_response = data.get("tool_response")
    hook_event = data.get("hook_event", "")
    if isinstance(tool_input, (dict, list)):
        input_str = json.dumps(tool_input, ensure_ascii=False)[:600]
        input_detail = json.dumps(tool_input, ensure_ascii=False, indent=2)
    else:
        input_str = "" if tool_input is None else str(tool_input)[:600]
        input_detail = "" if tool_input is None else str(tool_input)
    if isinstance(tool_response, (dict, list)):
        resp_str = json.dumps(tool_response, ensure_ascii=False)[:600]
    else:
        resp_str = "" if tool_response is None else str(tool_response)[:600]
    full_title = ""
    if (hook_event not in ("PostToolUse", "ReportStep") and not data.get("tool_title")
            and len(input_detail) > TOOL_DETAIL_LIMIT):
        # The stored arguments are clipped and may lose the describing one (a long Bash command
        # ahead of its description): name the call from the whole text now.
        full_title = tool_title(str(data.get("tool_name") or ""), input_detail)[:300]
    stored = {key: value for key, value in data.items() if key not in ("tool_input", "tool_response")}
    stored["_tool"] = {
        "has_response": tool_response is not None,
        "input_str": input_str,
        "resp_str": resp_str,
        "input_detail": _clip_detail(input_detail),
        "output_detail": (
            _clip_detail(tool_output_text(tool_response)) if hook_event == "PostToolUse" and tool_response is not None
            else ""
        ),
        "full_title": full_title,
    }
    if data.get("reasoning") is not None:
        stored["reasoning"] = _clip_detail(str(data["reasoning"]).strip())
    return stored

# Heuristic regex for detecting TUI tool calls on terminal lines when native hooks aren't present
TUI_TOOL_PATTERN = re.compile(
    r"^\s*[●•✦⚡▶]\s*(Bash|Read|Edit|Write|Grep|Glob|LS|WebSearch|Fetch|Task|MultiEdit|NotebookEdit|cmd|powershell)\s*(?:\((.+?)\)|:\s*(.+))?$",
    re.IGNORECASE,
)

DEFAULT_HUB_PORT = 4444
KNOWN_ENGINES = ("omp", "kimi", "agy", "codex", "claude", "doubao", "pwsh")
AGY_THINKING_LEVELS = ("low", "medium", "high", "xhigh")
AGY_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh)$")
# A profile with an absurdly long argument list is a mistake, not a launch recipe.
MAX_LAUNCH_ARGS = 4096
MAX_ENV_VARS = 256
_ENV_KEY_INVALID_RE = re.compile(r"[\s=\x00]")

AUTO_APPROVAL_MAX_RULES = 64
AUTO_APPROVAL_MAX_USES = 10000
AUTO_APPROVAL_MAX_TTL_SEC = 7 * 24 * 60 * 60
# Approve-once-by-command-prefix (owner decision, 2026-11-15): a spawn may name command prefixes
# the hub answers "approve once" for, and never "approve for the session". Strict on purpose: the
# prefix names the program's absolute path, the command must be a complete transcript record, and
# shell composition is never auto-approved.
AUTO_APPROVE_ONCE_MAX_PREFIXES = 32
AUTO_APPROVE_ONCE_MAX_USES = 20
AUTO_APPROVE_ONCE_ENGINES = ("omp", "agy")
AUTO_APPROVE_ONCE_ENGINE_ERROR = (
    "auto_approve_once_prefixes applies to omp and agy only, not {engine}: "
    "its approvals would still come to you. Spawn without it, or use an omp or agy profile."
)
# `(` and `)` are blocked too: PowerShell runs `(...)` / `@(...)` in argument position, so
# `tool.exe (Remove-Item x -Recurse)` would otherwise pass the plain shell-composition check.
AUTO_APPROVE_ONCE_BLOCKED_TOKENS = (";", "|", "&", ">", "<", "`", "$(", "(", ")", "\n", "\r")
_AUTO_APPROVE_WINDOWS_ABSOLUTE_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\[^\\/]+[\\/][^\\/]+)")
# A brief larger than this is a mistake, not a task description.
BRIEF_MARKDOWN_MAX_CHARS = 200_000
BRIEF_POINTER_LINE = "Read the full brief first: "
# A graceful stop keeps the brief of every session it interrupts and records the ids here; the next
# start keeps those briefs once more and deletes the file (a forced stop leaves no file: its rows
# are still live in the store, which the start itself reports).
BRIEFS_KEPT_AT_STOP_FILE = "kept-at-stop.json"
AUTO_APPROVAL_SHELL_META_RE = re.compile(r"[;&|<>`]|\$\(|\b(?:bash|sh|cmd|powershell|pwsh)\s+-c\b", re.IGNORECASE)
AUTO_APPROVAL_HARD_RISK_RE = re.compile(
    r"\b(?:rm|del|erase|rmdir|remove-item|format|diskpart|shutdown|restart-computer|"
    r"stop-computer|stop-process|kill|taskkill|git\s+(?:reset\s+--hard|clean\s+-\S*f|push\s+(?:--force|-f|\+)|branch\s+-D)|"
    r"sudo|runas|publish|invoke-webrequest|curl|wget|invoke-restmethod|irm)\b",
    re.IGNORECASE,
)


def normalize_auto_approval_rules(raw_rules: Any) -> List[Dict[str, Any]]:
    """Validate and normalize session-scoped automatic approval rules."""
    if raw_rules is None:
        return []
    if not isinstance(raw_rules, list):
        raise ValueError("auto_approval_rules must be a list")
    if len(raw_rules) > AUTO_APPROVAL_MAX_RULES:
        raise ValueError(f"auto_approval_rules accepts at most {AUTO_APPROVAL_MAX_RULES} rules")
    normalized: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for raw in raw_rules:
        if not isinstance(raw, dict):
            raise ValueError("each auto approval rule must be an object")
        rule_id = str(raw.get("id") or "").strip()
        if not rule_id or rule_id in seen:
            raise ValueError("auto approval rule ids must be non-empty and unique")
        effect = str(raw.get("effect") or "approve_once").strip().lower()
        if effect != "approve_once":
            raise ValueError("automatic rules currently support only effect=approve_once")
        match = raw.get("match")
        if not isinstance(match, dict):
            raise ValueError(f"auto approval rule {rule_id!r} requires a match object")
        raw_tools = match.get("tool") or []
        if (not isinstance(raw_tools, list) or not raw_tools
                or any(not isinstance(item, str) or not item.strip() for item in raw_tools)):
            raise ValueError(f"auto approval rule {rule_id!r} match.tool must be a list of names")
        command_argv = match.get("command_argv") or []
        if not isinstance(command_argv, list) or any(
            not isinstance(pattern, list) or not pattern or any(not isinstance(token, str) for token in pattern)
            for pattern in command_argv
        ):
            raise ValueError(f"auto approval rule {rule_id!r} command_argv must be a list of argv patterns")
        constraints = raw.get("constraints") or {}
        if not isinstance(constraints, dict):
            raise ValueError(f"auto approval rule {rule_id!r} constraints must be an object")
        cwd_scope = str(match.get("cwd_scope") or "workspace").strip().lower()
        if cwd_scope != "workspace":
            raise ValueError(f"auto approval rule {rule_id!r} cwd_scope must be 'workspace'")
        if any(bool(constraints.get(key)) for key in ("network", "outside_workspace", "shell_composition")):
            raise ValueError(
                f"auto approval rule {rule_id!r} may only permit network=false, "
                "outside_workspace=false and shell_composition=false"
            )
        try:
            max_uses = int(raw.get("max_uses", 1))
            ttl = int(raw.get("expires_in_seconds", 0))
        except (TypeError, ValueError):
            raise ValueError(f"auto approval rule {rule_id!r} max_uses/expires_in_seconds must be integers")
        if max_uses < 1 or max_uses > AUTO_APPROVAL_MAX_USES:
            raise ValueError(f"auto approval rule {rule_id!r} max_uses is out of range")
        if ttl < 0 or ttl > AUTO_APPROVAL_MAX_TTL_SEC:
            raise ValueError(f"auto approval rule {rule_id!r} expires_in_seconds is out of range")
        normalized.append({
            "id": rule_id,
            "effect": effect,
            "match": {
                "tool": [str(item).strip() for item in raw_tools],
                "command_argv": [list(pattern) for pattern in command_argv],
                "cwd_scope": cwd_scope,
                "path_glob": str(match.get("path_glob") or ""),
            },
            "constraints": {
                "network": bool(constraints.get("network", False)),
                "outside_workspace": bool(constraints.get("outside_workspace", False)),
                "shell_composition": bool(constraints.get("shell_composition", False)),
            },
            "max_uses": max_uses,
            "expires_in_seconds": ttl,
            "_uses": 0,
            "_created_at": time.time(),
        })
        seen.add(rule_id)
    return normalized


def _is_absolute_program_prefix(prefix: str) -> bool:
    """True when `prefix` starts with the program's full path, never a bare PATH name."""
    return bool(_AUTO_APPROVE_WINDOWS_ABSOLUTE_RE.match(prefix) or prefix.startswith("/"))


def normalize_auto_approve_once_prefixes(raw_prefixes: Any) -> List[str]:
    """Validate the spawn-time `approve once` command prefixes; a bad one is refused here.

    Each entry must start with the program's absolute path (`C:\\tools\\adb.exe shell`,
    `\\\\server\\share\\run.exe`, `/d/tools/run.sh`). A bare name would be resolved through PATH and
    could run something else entirely, so it is refused. Shell syntax is refused in the prefix too:
    a command that composes a shell is never auto-approved anyway.
    """
    if raw_prefixes is None:
        return []
    if not isinstance(raw_prefixes, list):
        raise ValueError("auto_approve_once_prefixes must be a list of strings")
    if len(raw_prefixes) > AUTO_APPROVE_ONCE_MAX_PREFIXES:
        raise ValueError(
            f"auto_approve_once_prefixes accepts at most {AUTO_APPROVE_ONCE_MAX_PREFIXES} prefixes"
        )
    normalized: List[str] = []
    for raw in raw_prefixes:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("each auto_approve_once_prefixes entry must be a non-empty string")
        prefix = raw.strip()
        if any(ord(ch) < 32 or ord(ch) == 0x7F for ch in prefix):
            raise ValueError(f"auto approve prefix {prefix!r} contains a control character")
        if not _is_absolute_program_prefix(prefix):
            raise ValueError(
                f"auto approve prefix {prefix!r} must start with the program's absolute path "
                "(for example 'C:\\\\tools\\\\adb.exe shell' or '/d/tools/run.sh'); a bare program "
                "name would be resolved through PATH"
            )
        if any(token in prefix for token in AUTO_APPROVE_ONCE_BLOCKED_TOKENS):
            raise ValueError(
                f"auto approve prefix {prefix!r} contains shell syntax; such a command is never "
                "auto-approved"
            )
        if prefix not in normalized:
            normalized.append(prefix)
    return normalized


def command_starts_with_prefix(command: str, prefix: str) -> bool:
    """`command` starts with `prefix` and the prefix ends at a word boundary."""
    if not command or not prefix or not command.startswith(prefix):
        return False
    if len(command) == len(prefix):
        return True
    return command[len(prefix)].isspace()


def normalize_brief_markdown(raw_brief: Any) -> Optional[str]:
    """The spawn-time long task description, bounded to a size a session file can carry.

    A blank brief is no brief: it would write an empty file and point the worker at it.
    """
    if raw_brief is None:
        return None
    if not isinstance(raw_brief, str):
        raise ValueError("brief_markdown must be a string")
    if len(raw_brief) > BRIEF_MARKDOWN_MAX_CHARS:
        raise ValueError(
            f"brief_markdown is {len(raw_brief)} characters; the limit is {BRIEF_MARKDOWN_MAX_CHARS}"
        )
    return raw_brief if raw_brief.strip() else None


def screen_echo_key(text: Optional[str]) -> str:
    """Text as the hub compares it with a terminal's echo of it.

    Whitespace is dropped (an engine wraps a composer wherever it likes), and so are the characters
    terminals draw differently: zero-width marks, and East Asian ambiguous-width punctuation and
    symbols (— … “ ” → × │, one cell or two depending on the renderer). Ambiguous-width letters
    (Greek, Cyrillic) stay, so a message in those scripts is still compared letter by letter.
    A Codex composer once showed a typed em dash as nothing, so an exact match never held and
    the message was never submitted (codex-624fde89, 2026-11-16). Text made of nothing but such
    characters is compared as typed, whitespace aside.
    """
    raw = str(text or "")
    kept = "".join(
        ch for ch in raw
        if not ch.isspace()
        and unicodedata.category(ch) not in ("Mn", "Me", "Cf")
        and not (unicodedata.east_asian_width(ch) == "A" and not unicodedata.category(ch).startswith("L"))
    )
    return kept or "".join(ch for ch in raw if not ch.isspace())


def brief_first_line(brief_text: Optional[str]) -> str:
    """The brief's first nonblank line without Markdown heading marks, for task lists."""
    for line in (brief_text or "").splitlines():
        shown = line.strip().lstrip("#").strip()
        if shown:
            return shown
    return ""


def parent_interaction_view(interaction: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """An interaction as a parent agent receives it: engine cursor state stays inside the hub.

    `metadata.selected_index` is omp's 0-based cursor position; the hub still needs it to move the
    cursor for `approve_session` (see `_answer_omp_approval`), but it is not a parent-facing choice
    and made `option_index` look 0/1-based.
    """
    if not isinstance(interaction, dict):
        return interaction
    view = dict(interaction)
    metadata = dict(view.get("metadata") or {})
    metadata.pop("selected_index", None)
    view["metadata"] = metadata
    return view


def parent_turn_outcome_fields(record: Dict[str, Any]) -> Dict[str, Any]:
    """turn_outcome / turn_error for a status, collect or list reply (empty for a normal answer).

    A live session keeps the ended turn's outcome (`last_turn_outcome`); a *row stored before that
    state was persisted* (`completion_reported` NULL) only keeps the final response and its source,
    and an engine error always wrote that source, so such an archived error turn is still named as
    one (its kind is not stored). Every live `to_dict` and every row written now carries a bool:
    a follow-up that ends with an empty turn_completed reports completion under the previous
    turn's answer and its source (D2), and must not read as that answer's engine error.
    """
    outcome = str(record.get("last_turn_outcome") or "")
    if (
        outcome not in ("error", "aborted")
        and record.get("final_response_source") == "engine_error"
        and record.get("completion_reported") is None
    ):
        outcome, record = "error", {**record, "last_turn_error": None}
    if outcome not in ("error", "aborted"):
        return {}
    fields: Dict[str, Any] = {"turn_outcome": outcome}
    if outcome == "error":
        error = record.get("last_turn_error")
        fields["turn_error"] = (
            dict(error) if isinstance(error, dict)
            else {"kind": "other", "retryable": False, "message": str(record.get("final_response") or "")}
        )
    return fields


def normalize_env_map(raw_env: Any, *, field_label: str = "环境变量（env）") -> Dict[str, str]:
    """Normalizes and validates a profile or launch environment variable map.

    Accepts a `Dict[str, str]` (or scalar values), a list of `KEY=VALUE` strings, or a multiline
    `KEY=VALUE` string (ignoring empty lines and `#` comment lines). Raises a Chinese ValueError on
    malformed keys or unsupported value types.
    """
    if raw_env is None or raw_env == "" or raw_env == {} or raw_env == []:
        return {}

    pairs: List[tuple[Any, Any]] = []
    if isinstance(raw_env, dict):
        pairs = list(raw_env.items())
    elif isinstance(raw_env, (str, list)):
        lines = raw_env.splitlines() if isinstance(raw_env, str) else list(raw_env)
        for raw_line in lines:
            if not isinstance(raw_line, str):
                raise ValueError(f"{field_label} 的每一项都必须是 KEY=VALUE 字符串。")
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                raise ValueError(f"{field_label} 格式无效（缺少 '='，应为 KEY=VALUE）：{line}")
            k_part, v_part = line.split("=", 1)
            pairs.append((k_part.strip(), v_part.strip()))
    else:
        raise ValueError(f"{field_label} 必须是键值字典（Dict[str, str]）或每行一个 KEY=VALUE。")

    if len(pairs) > MAX_ENV_VARS:
        raise ValueError(f"{field_label} 数量过多（最多 {MAX_ENV_VARS} 项）。")

    result: Dict[str, str] = {}
    for raw_key, raw_val in pairs:
        if not isinstance(raw_key, str):
            raise ValueError(f"{field_label} 的变量名必须是字符串：{raw_key!r}")
        key = raw_key.strip()
        if not key:
            raise ValueError(f"{field_label} 的变量名不能为空。")
        if _ENV_KEY_INVALID_RE.search(key):
            raise ValueError(f"{field_label} 的变量名「{key}」不能包含空格、等号或空字符。")
        if raw_val is None:
            result.pop(key, None)
            continue
        if isinstance(raw_val, bool):
            val = "true" if raw_val else "false"
        elif isinstance(raw_val, (str, int, float)):
            val = str(raw_val)
        else:
            raise ValueError(f"{field_label} 中「{key}」的值必须是字符串。")
        if "\x00" in val:
            raise ValueError(f"{field_label} 中「{key}」的值不能包含空字符（\\0）。")
        result[key] = val
    return result

# Q6: Windows refuses `os.replace` / an open-for-write while another process holds the file. A short
# retry covers the millisecond window of a concurrent reader; a lock that survives it is reported as
# a 400 (「配置文件被其他程序占用，请稍后重试」), never as a 500 and never as a parse error.
PROFILE_FILE_RETRY_ATTEMPTS = 10
PROFILE_FILE_RETRY_DELAY_SEC = 0.03
PROFILE_FILE_LOCKED_MESSAGE = "配置文件被其他程序占用，请稍后重试"

# Q8: keep looking for a session's own transcript for as long as its process lives, backing off to
# one scan every 5 s after the first minute instead of giving up after 30/40/90 s.
TRANSCRIPT_SCAN_FAST_WINDOW_SEC = 60.0
TRANSCRIPT_SCAN_FAST_INTERVAL_SEC = 1.0
TRANSCRIPT_SCAN_SLOW_INTERVAL_SEC = 5.0
# Once attached, a reader looks for new lines this often (one small incremental read per file), so
# the console sees a step within about a quarter second of the engine writing it.
TRANSCRIPT_TAIL_INTERVAL_SEC = 0.25
# Folder scans a reader repeats while it is attached (a resumed Codex starting a new rollout, a
# marked rollout appearing, a resumed AGY opening a new conversation) stay at about once a second.
TRANSCRIPT_RESCAN_INTERVAL_SEC = 1.0
# Q2: the hub session marker travels in the task text, i.e. near the beginning of the transcript.
# Codex 0.167+ writes ~160 KB of tool schemas, skills, and AGENTS.md before the first user message,
# so scan up to 512 KB to never miss the session_id marker.
TRANSCRIPT_MARKER_SCAN_BYTES = 512 * 1024
TRANSCRIPT_MARKER_RE = re.compile(r"session_id\s*=\s*([A-Za-z0-9_.\-]+)")
# An unmarked Codex rollout can only be this session's own while it is still being created around
# the spawn. Hours later it belongs to another conversation (a `--approve-for-me` session's
# guardian_review rollout was claimed by a session stuck on the trust page and read as "completed").
CODEX_UNMARKED_CLAIM_WINDOW_SEC = 180.0
# User-role text an engine writes itself (Codex AGENTS.md and environment blocks, Claude command
# wrappers and reminders, interrupt markers); not something the user typed.
ENGINE_INJECTED_PROMPT = re.compile(
    r"^(?:<[a-z][\w-]*>|# AGENTS\.md instructions|Caveat: The messages below|\[Request interrupted)",
    re.IGNORECASE,
)

# ---- Archive & resume (spec archive-spec.md §1-§5) ------------------------------------------
# Live statuses keep their meaning; an ended session carries one of these end reasons.
LIVE_STATUSES = ("starting", "running", "waiting_parent", "completed")
END_REASONS = ("exited", "crashed", "terminated", "interrupted")
# K5: the `terminated` event says who ended the session. The console pane and an MCP caller are two
# different actors and must not share one sentence.
TERMINATED_MESSAGES = {
    "console": "用户在总控台终止了会话",
    "mcp": "主 Agent 终止了会话",
    "auto_cleanup": "Sub Agent 完成后闲置超时，Hub 自动关闭了会话",
}
DEFAULT_SUBAGENT_IDLE_TIMEOUT_MINUTES = 60
SUBAGENT_CLEANUP_INTERVAL_SEC = 30.0
INACTIVE_SESSION_STATUSES = frozenset({"completed", *END_REASONS})


def normalize_subagent_idle_timeout(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("subagent_idle_timeout_minutes 必须是非负整数（分钟，0 表示禁用自动关闭）。")
    return value
# Engines with a revive recipe (spec §4). Anything else cannot be resumed.
RESUME_ENGINES = ("omp", "kimi", "agy", "codex", "claude", "doubao")
ENGINE_RESUME_BLOCK_REASONS = {
    "pwsh": "PowerShell 会话结束后无法找回上下文",
    # The engine was dropped on 2026-11-15. Its rows are purged at the next start, but a start
    # whose purge was skipped (a failed backup) still lists the old row, and it must say why.
    "dsh": "DSH 已不再支持，无法恢复此会话。",
}
DEFAULT_RESUME_BLOCK_REASON = "该引擎的会话结束后无法恢复上下文"
RESUME_SCROLLBACK_MAX_BYTES = 512 * 1024
RESUME_SCROLLBACK_INTERVAL_SEC = 60.0
# D1: archive records are kept forever. There is no age/count limit and no pruning loop; the only
# way a record leaves the hub is the manual delete (console 删除记录 / DELETE /api/archive/{id}).
# R5/R6: a graceful stop must not hang on a CLI that ignores the first signal or takes its time;
# each session is bounded and so is the whole loop.
SHUTDOWN_MAX_SEC = 8.0
SHUTDOWN_JOB_CANCEL_TIMEOUT_SEC = 2.0
# How long the shutdown gives the core to snapshot the screens and to stop itself, both off the loop;
# the rest of the shared budget is left for `kill_all` and the archive.
SHUTDOWN_SNAPSHOT_MAX_SEC = 2.0
SHUTDOWN_CORE_STOP_MAX_SEC = 1.5
# The kill's own cap, and the share of the budget kept for writing the final rows: every core call
# of the stop is bounded by what is left of the one 8 s budget, never by a fresh timeout.
SHUTDOWN_KILL_MAX_SEC = 2.0
SHUTDOWN_ARCHIVE_RESERVE_SEC = 1.0
# W7 at the stop: one batch of `close_sockets` calls, off the loop and inside the shared budget, so
# every open pane is told its socket ended before the process ends.
SHUTDOWN_CLOSE_SOCKETS_MAX_SEC = 0.5
# r2-kimi 2: a death that preceded the stop can be published one drain later (core contract 5). The stop
# drains this many times, one drain interval apart, before it decides any reason, so such a death still
# takes the ordinary exit path instead of being archived as an interruption.
SHUTDOWN_RECONCILE_DRAINS = 2
SHUTDOWN_RECONCILE_GAP_SEC = 0.05
# A last row exists only if the store can flush it: the archive loop and the forced final write stop
# this far before the deadline, so `db.close` still gets one commit batch (it keeps 0.2 s of its own).
SHUTDOWN_FINAL_ROW_RESERVE_SEC = 0.6
SHUTDOWN_STORE_RESERVE_SEC = 0.3
# r4 #8: when the budget is already spent, a step still runs, but on this floor instead of a fresh
# 1 s share it no longer has. The floors are what the stop can overrun its 8 s deadline by.
SHUTDOWN_STEP_FLOOR_SEC = 0.05
# r3-kimi 1: a session the stop's snapshot reads could not cover is archived from this one, so no
# archive or forced final row reads the core on the loop. Empty text and revision 0 make every
# persisted column keep what an earlier write stored (the upserts keep non-empty values only).
EMPTY_SNAPSHOT = {
    "screen_text": "",
    "scrollback_text": "",
    "raw_text": "",
    "raw_rev": 0,
}
# rtc-retire: a refused retire is retried on this timer, so a quiet id (one that publishes no
# record of its own) is not stranded in the core's table for the hub's life. The attempt cap
# counts the timer's own attempts only: a busy drain publishes records of its own, and counting those
# would reach the cap in about a second instead of the nominal ten.
RETIRE_RETRY_INTERVAL_SEC = 0.25
RETIRE_RETRY_MAX_ATTEMPTS = 40
# r2-kimi 6: a drop the core keeps refusing is still the truth; the cap only slows it down. The fast
# attempts are logged once and the retries continue on this interval until the entry is gone.
RETIRE_RETRY_SLOW_SEC = 5.0
# A retire goes after the row write it may be waiting for (r2-kimi 5): the code the core learned late
# belongs to that row, and after `retire` there is nothing left to read it from.
LATE_CODE_WRITE_WAIT_SEC = 1.0
# r4b #2: the console's resize and typed input are applied by one consumer per session, so no drain
# tick ever waits on the core. A consumer with nothing for `IDLE_SEC x IDLE_TICKS` ends itself (the
# next record creates a new one), and a close or the stop gives what the id already queued this long
# before it cancels the consumer and goes on to `close_sockets`/`retire`.
REQUEST_CONSUMER_IDLE_SEC = 1.0
REQUEST_CONSUMER_IDLE_TICKS = 10
REQUEST_CONSUMER_DRAIN_SEC = 0.5
# The one value a queue carries to end its consumer; it holds no request and is compared by
# identity, so no console request can be mistaken for it.
_REQUESTS_CLOSED = object()
# The core may withhold a death record for one tick (contract 5), and a resume's spawn drops whatever
# record the table still holds for the id: `_end_predecessor` drains again, one drain interval apart,
# until the predecessor's death has been applied, then proceeds without it.
PREDECESSOR_DEATH_WAIT_SEC = 0.25
PREDECESSOR_DEATH_POLL_SEC = 0.05
# Core contract 1: a spawn/attach_text that overlapped another lifecycle call of the same id is
# refused with `ValueError("... in flight; retry")`. The hub causes that overlap itself (a retried
# retire), so a resume waits the claim out instead of turning a transient collision into 恢复失败.
LIFECYCLE_CLAIM_RETRY_DELAYS_SEC = (0.05, 0.1)
AGY_RESUME_FAILURE_MESSAGE = "恢复失败：agy 没有接上原会话，开了一个新会话"
CODEX_ARCHIVED_MESSAGE = "codex 已把该会话归档，请先运行 codex unarchive {sid}"
KIMI_LOCKED_MESSAGE = "该 Kimi 会话正被另一个进程使用"
RESUME_FAILED_PREFIX = "恢复失败："
# A4: a resume failure that no re-check can undo is sticky. agy opened a different conversation
# (only a real resume can fix it) and codex archived the conversation (only codex unarchive can);
# _finalize_session and compute_resumable must keep these instead of recomputing "resumable".
# The codex message carries the session id, so it is matched by its prefix.
STICKY_RESUME_BLOCK_REASONS = (AGY_RESUME_FAILURE_MESSAGE,)
STICKY_RESUME_BLOCK_PREFIXES = ("codex 已把该会话归档",)
# A3: after a resumed agy process starts, a brand-new conversation dir can only be that process
# opening an empty conversation for an id it does not know. The window keeps the scan bounded.
AGY_RESUME_VERIFY_WINDOW_SEC = 30.0
# agy writes an ERROR_MESSAGE row for every failed model call and retries on its own; most runs recover
# within seconds (retry backoff seen up to ~25 s). When it gives up (8 failed attempts, then "There was a
# network issue" on screen) it writes nothing more and sits idle at its prompt. An error row followed by
# this long a silence ends the turn, so the parent's wait does not stay "running" for good.
AGY_ERROR_TURN_END_SEC = 60.0
# agy hands a long `run_command` to its own background task and ends the turn with "I have
# launched ... and will wait for it": that planner response is not the end of the turn, the
# task's callback is. The start row names the task; the callback is a SYSTEM_MESSAGE whose
# sender is that task and whose text says it finished.
AGY_BG_TASK_START_RE = re.compile(r"Tool is running as a background task with task id:\s*(\S+)")
AGY_MESSAGE_SENDER_RE = re.compile(r"sender=(\S+)")
AGY_BG_TASK_DONE_RE = re.compile(r"\bfinished with result\b")
# The omp session file is the durable answer to "did the turn end"; the tail watcher only makes
# it immediate. A finished turn whose last record the watcher never applied is completed from
# the file's own tail this often, so one unreadable/lost record cannot strand the session.
OMP_TURN_END_SWEEP_INTERVAL_SEC = 5.0
OMP_TURN_END_TAIL_SCAN_BYTES = 1024 * 1024
OMP_TURN_END_STOP_REASONS = ("stop", "end_turn", "stop_sequence")
# omp persists an assistant message with stopReason "error" and then usually retries on its own
# (its "auto-retry" recovery row follows the same record). A later record means the retry started,
# so only an error record still last after this long ends the turn as an engine error.
OMP_ERROR_TURN_END_SEC = 60.0
# The hub's anchor (time.time()) and the filesystem's birth time are different clock sources and can
# round against each other; a dir born in the same tick as the spawn is still the new conversation.
AGY_CONVERSATION_ANCHOR_SLACK_SEC = 0.05
# A11: the archive thread keeps every worker→parent message per session, outside the 2000-event ring.
MAILBOX_EVENT_TYPES = frozenset({
    "message", "message_to_parent", "question", "approval_request", "completed", "turn_completed",
})
WORKER_MESSAGE_LOG_CAP = 2000
# V2: the startup injection waits for a settled TUI with a visible prompt instead of a fixed delay,
# then proves the Enter really submitted the text.
TUI_READY_STABLE_SEC = 1.5
TUI_STARTUP_WINDOW_SEC = 90.0
# W2: the composer rows found in the real captures. kimi draws a boxed row; omp and codex (and
# agy, which uses the same Go TUI shape) draw a bare prompt glyph with status lines below it.
TUI_INPUT_BOX_RE = re.compile(r"^\s*[│┃|]\s*>\s?(.*?)\s*[│┃|]\s*$")
TUI_INPUT_BOX_OPEN_RE = re.compile(r"^\s*[│┃|]\s*>\s?(.*?)\s*$")
TUI_INPUT_GLYPH_RE = re.compile(r"^\s*(?:[│┃|]\s*)?(?:[>❯›»])\s?(.*)$")
# K2 (fix 9): how each engine draws its composer. "box" is a framed box whose first content row is
# "│ > …" and whose height grows with the text; every other engine draws a bare prompt glyph row.
# K6 (fix 9c): the table is also the list of engines whose composer the hub KNOWS from real
# captures. A live message is typed through the checked submit only for an engine listed here AND in
# TUI_LIVE_SUBMIT_CHECKED; any other TUI (pwsh, a generic CLI, where a "> " output row is not a
# composer) keeps the old unchecked write + Enter.
TUI_COMPOSER_SHAPES = {
    "kimi": "box",
    "omp": "glyph",
    "codex": "glyph",
    "agy": "glyph",
    "claude": "glyph",
    "doubao": "glyph",
}
# Owner decision engines-checked (2026-11-06, decision page kimi-injection-2026-11-06; revised
# 2026-11-07 to kimi + codex): only these engines type a LIVE message through the checked submit
# (K5 settle -> Enter -> K3 proof). kimi lost its Enter first; the approval live check of 2026-11-07
# saw codex leave a live message in its composer 2 of 5 times. omp and agy keep the old write +
# Enter, recorded as ok:null "live_write_unchecked". Their composers stay in TUI_COMPOSER_SHAPES for
# reading the screen.
TUI_LIVE_SUBMIT_CHECKED = frozenset({"kimi", "codex", "claude", "omp", "agy", "doubao"})
# K7 (fix 9d): a "glyph" composer wraps a long text onto the rows under its prompt row, and those
# rows end at the engine's own closing row (real screens of the 22b0573 live check):
#   omp    rule, "❯ …", wrapped rows indented two columns, rule, status line   (o1l2_screens.txt)
#   agy    rule, "> …", wrapped rows indented two columns, rule, status line   (a1l_screens.txt)
#   codex  "› …", wrapped rows indented two columns, a blank row, status lines (c1l_screens.txt)
# "top" is the row that must sit right above the prompt row, "bottom" the row that must follow the
# wrapped rows ("rule" = a run of ─, "blank" = an empty row, "" = not checked). The wrapped rows are
# read only when that closing row follows them; a prompt row above the bottom TUI_PROMPT_SCAN_ROWS
# rows is accepted only when its whole frame is there and the closing row lies in those rows, so a
# history row higher up (agy draws its submitted messages as "> …" rows too) is never the composer.
TUI_GLYPH_COMPOSER_FRAMES = {
    "omp": {"top": "rule", "bottom": "rule"},
    "agy": {"top": "rule", "bottom": "rule"},
    "codex": {"top": "", "bottom": "blank"},
    "claude": {"top": "rule", "bottom": "rule", "require_frame": True},
}
TUI_RULE_ROW_RE = re.compile(r"^\s*[─━═]{8,}")
# K7 (fix 9d): a row under a glyph composer's closing row that starts an answer or a tool line
# means the "composer" above it is submitted history, not the input row.
TUI_GLYPH_HISTORY_BELOW_RE = re.compile(r"^\s*[•●✗⏺]")
# K7 (fix 9d): codex shows a long typed burst as "[Pasted Content N chars]" instead of the text, so
# the text's end never appears. That row with N (summed over all such rows) within a few chars of
# the typed length counts as the typed text being on the composer (live check: 1,027 for the
# 1,027-char longc.txt).
TUI_PASTE_PLACEHOLDER_RES = {
    "codex": re.compile(r"\[Pasted Content (\d+) chars\]"),
    "claude": re.compile(
        r"\[(?:Pasted (?:text|Content)|\.{3}Truncated text)\s*#\d+(?:\s+\+\d+\s*(?:lines|chars)(?:\.{3})?)?\]"
        r"|\[Pasted (?:text|Content)[^\]]*?(\d+)\s*(?:chars|lines)\]",
        re.IGNORECASE,
    ),
    "agy": re.compile(
        r"\[Pasted text #\d+(?:\s+(?:(\d+)\s*chars|\+\d+\s*lines))?\]",
        re.IGNORECASE,
    ),
}
TUI_PASTE_PLACEHOLDER_SLACK_CHARS = 4
TUI_BOX_TOP_RE = re.compile(r"^\s*╭─.*╮\s*$")
TUI_BOX_BOTTOM_RE = re.compile(r"^\s*╰─.*╯\s*$")
TUI_BOX_SIDE_RE = re.compile(r"^\s*[│┃]")
TUI_SUBMIT_CONFIRM_SEC = 3.0
TUI_SUBMIT_CONFIRM_POLL_SEC = 0.25
TUI_SUBMIT_MAX_TRIES = 3
TUI_SUBMIT_RETRY_STEP_SEC = 1.0
# K5 (fix 9b): after typing, Enter waits until the typed text has SETTLED on the composer: the
# composer (or the rows it wrapped onto) holds the text's last chars and has not changed for
# TUI_TYPE_SETTLE_SEC. The live check of 30a638e pressed Enter 0.8 s after typing kimi's 1,073-char
# task while its box was still empty; kimi took that Enter as a newline inside the typed burst and
# every fresh spawn needed 2-3 Enters (probe k5-fixed-01: Enter at 0.83 s, tail drawn at 1.03 s,
# Enter lost; k5-settle-01..05: tail at 0.4-2.2 s, Enter after it, submitted on the first press).
# A text that never shows is pressed after TUI_TYPE_SETTLE_CAP_SEC anyway (the old behaviour) and
# the result records that the echo never settled.
TUI_TYPE_SETTLE_SEC = 0.8
TUI_TYPE_SETTLE_POLL_SEC = 0.1
TUI_TYPE_SETTLE_CAP_SEC = 10.0
# Codex on Windows takes a paste in a few words per frame (live: ~60 chars/s, an 850-char follow-up
# still growing at the 10 s cap). Past the cap the wait goes on while the composer keeps changing,
# and gives up once it has stood still this long or at the hard cap.
TUI_TYPE_STALL_SEC = 3.0
TUI_TYPE_SETTLE_HARD_CAP_SEC = 120.0
# Codex caps its composer's height; a taller draft scrolls and marks the hidden rows with an arrow
# in the last column of its top visible row. The visible end must then be at least this long.
# The arrow sits flush against the text when that row is full ("…without changing↑", live
# capture live-codex-scrolled-paste), so only whitespace after it is required: the row's end, or
# the space _tui_wrapped_glyph_composer joins rows with.
TUI_CODEX_SCROLL_MARK_RE = re.compile(r"↑(?=\s)")
TUI_CODEX_SCROLLED_MIN_CHARS = 40
# A live message handed to the background submit (state "queued" in the send reply).
LIVE_QUEUED_NOTE = (
    "Queued, not read yet: the hub types it into the worker's composer when its turn comes and "
    "submits it once the composer shows all of it. If that fails, or the hub cannot prove the worker got it, "
    "wait_url wakes with state=undelivered naming this message's id (delivery.submit_id); its outcome also "
    "replaces last_injection (get_subagent_status_and_trace)."
)
# D3: when the evidence window ends with ok:null/"unconfirmed" the hub presses Enter once more and
# watches this short window. The press counts toward TUI_SUBMIT_MAX_TRIES.
TUI_SUBMIT_EXTRA_PRESS_SEC = 5.0
# K6 (fix 9c): a live message to a TUI whose composer the hub cannot locate (an engine it does not
# know, or a screen without a composer) keeps the old unchecked delivery: the text, then Enter this
# long after it, and last_injection says it was not checked.
TUI_UNCHECKED_ENTER_DELAY_SEC = 0.25
# K6 (fix 9c): a live message the engine refused (kimi "Error: LLM not set") is typed again after
# this pause, within the same attempt limit.
TUI_LIVE_RETYPE_PAUSE_SEC = 1.5
# K8 (fix 9d): how many recent submit records (startup text, live messages) a session keeps beside
# last_injection, newest last. In memory only, like last_injection.
TUI_RECENT_INJECTIONS_MAX = 5
# W2: engine input boxes do not live on the last line (kimi draws two status lines under its
# composer), so the prompt is searched in the bottom rows of the screen, per engine.
TUI_PROMPT_SCAN_ROWS = 10
# R1/W4: the dialog watcher ticks at this interval for the whole startup window.
TUI_DIALOG_POLL_SEC = 0.5
TUI_TRUST_CONFIRM_SETTLE_SEC = 0.5
# The trust dialogs seen in the real captures (agy, codex, omp, kimi). Enter confirms the
# highlighted "Yes, I trust this folder"-style option; the same handler must be alive for the
# whole startup window, not only for the first half second (R1/W4).
TUI_TRUST_DIALOG_PHRASES = (
    "Trust this folder?",
    "Trust and continue",
    "Do you trust the contents of this project?",
    "Do you trust the authors of the files in this folder?",
    "Do you trust the files in this folder?",
    "Yes, I trust this folder",
    "Yes, I trust these settings",
    "Allow external CLAUDE.md file imports?",
    "WARNING: Claude Code running in Bypass Permissions mode",
    # Codex 0.169.0's folder page (the capture this fix is based on): the title, and the
    # "back" row the page offers next to "Trust and continue".
    "Folder access",
    "Back to Agent Command Center",
)
# The question wraps on a narrow terminal ("Trust\nthis\nfolder?"), so it is matched as
# whitespace-separated words rather than as one literal line.
TUI_TRUST_FOLDER_RE = re.compile(r"Trust\s+this\s+folder\s*\?", re.IGNORECASE)
# Codex 0.169.0 draws its folder-trust page after the TUI is up and then calls
# discard_pending_input_before_interactive_screen(), throwing away typeahead pressed before the page
# settled. One Enter therefore proves nothing: wait for the page text to hold still this long, press
# Enter, re-read the screen, and retry this often until the page is gone (TUI_TRUST_MAX_ATTEMPTS).
TUI_TRUST_STABLE_SEC = 0.4
TUI_TRUST_RETRY_INTERVAL_SEC = 1.0
TUI_TRUST_MAX_ATTEMPTS = 5


def tui_trust_dialog_visible(screen: str) -> bool:
    """True when the screen shows one of the known trust dialogs (wrapped question included)."""
    text = str(screen or "")
    if TUI_TRUST_FOLDER_RE.search(text):
        return True
    return any(phrase in text for phrase in TUI_TRUST_DIALOG_PHRASES)


# Claude Code 2.1+ startup dialogs (workspace trust, external CLAUDE.md imports, bypass permissions
# warning) render `Jn` with `cancelFirst: true, focus: "cancel"` so the cursor `❯` starts on row 0
# ("No, exit" / "No, continue..." / "No, disable...") and also remount `Jn` 150ms after opening
# (`remountKey: "held" -> "settled"`), resetting focus to "cancel" if Down was pressed too early.
TUI_TRUST_NO_FOCUSED_RE = re.compile(r"^\s*[❯>›▶]\s*(?:\d+\.\s*)?No\b", re.MULTILINE | re.IGNORECASE)
TUI_TRUST_OPEN_GUARD_SEC = 0.35
# D3: a known dialog must never receive the extra Enter. The omp ready capture carries this banner
# right above the composer ("Update Available / New version 18.17.0 is available"), so it counts.
TUI_UPDATE_DIALOG_PHRASES = (
    "Update Available",
    "New version ",
)
# W3/K2: the screen proves the agent is working or answering when one of these is visible.
# K2 removed the words that are NOT evidence, and every one of them came from a real capture:
#   - a bare "thinking": kimi's status bar permanently reads "K3.1 Pro thinking: low";
#   - a bare braille glyph: omp's status bar opens with one (" ⠧ 0s · ◒ DeepSeek Flash …"), so a
#     spinner-shaped rule would call omp busy forever.
# The phrases below were checked against the round-3 replays; each is only drawn while working.
# kimi "⠋ Working…" / "⠋ thinking…", omp "⎋ Working…", agy "⣷  Generating...",
# codex "Worked for 35s" / "esc to interrupt".
TUI_AGENT_ACTIVE_RE = re.compile(
    r"(?:Working…|Working\.\.\.|Working \(|Generating|Running a command|esc to interrupt|esc to cancel|Worked for"
    r"|thinking…|thinking\.\.\.)",
    re.IGNORECASE,
)
# K1: a visible composer does not mean the engine can take input yet. Every engine draws its
# prompt while it is still starting up and swallows the first Enter until that startup ends, so the
# readiness gate also waits for these indicators to leave the screen. F3: the lists live in
# transcript_summarizer, beside the screen filter that must ignore the same rows, so readiness and
# final-response extraction can never disagree about what "busy" or "still starting" looks like.
TUI_BUSY_PHRASES = ENGINE_BUSY_PHRASES
TUI_BUSY_LINE_RES = ENGINE_BUSY_LINE_RES
# K1 (fix 9): the banner an engine draws once a FRESH spawn can really take input. kimi draws a bare
# composer ~10 s before that, then "Preparing Kimi Code…", then (22-48 s after spawn in the probes)
# the Welcome box. An Enter before the Welcome box is swallowed or answered with "Error: LLM not
# set" (runs hub-03, early-01/02); one Enter after it submitted every time (welcome-01/02/03).
# A resume is not gated on it: kimi -S draws no composer until its Welcome box, the box scrolls off
# within seconds, and an Enter typed right at Welcome was still swallowed (resume probes, fix 9),
# while the ordinary composer + busy + stable gate submitted with one Enter.
TUI_READY_BANNERS = {
    "kimi": "Welcome to Kimi Code!",
    # Doubao draws its title as Unicode block art (`█▀▄ █▀█`), never as "DOUBAO CLI"; the old
    # banner never matched and every fresh spawn burned the 60 s fallback before its first prompt.
    # The composer placeholder is drawn by the same screen that can take input (wide and narrow).
    "doubao": "Ask Doubao to do anything",
}
# Doubao's turn markers. "Loading… / sending is paused" is the startup pause, not work on a turn:
# it must hold the readiness gate (TUI_BUSY_PHRASES) but never counts as a turn in progress here.
# "Worked for" is deliberately absent: it can be drawn mid-turn and never means idle.
# `Processing` is a tool/status row drawn with a leading glyph (`◇ Processing …`); a bare
# substring would let an answer like "Processing is complete" hold a finished turn open forever.
DOUBAO_TURN_BUSY_RE = re.compile(
    r"Responding…|Responding\.\.\.|esc to interrupt|Running a command"
    r"|^\s*[◇⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏✦✧⋄◈]\s+Processing\b"
)
# A turn is over only after the composer has stood idle this long: the CLI appends a tool turn's
# trajectory rows right around the last spinner frame, and a pure-text turn writes nothing at all.
DOUBAO_IDLE_SETTLE_SEC = 1.2
DOUBAO_SCREEN_POLL_SEC = 0.5
# A live turn whose `--export` row count may have moved without a busy frame: probe the cloud view
# at this cadence while the composer is idle, so a fast text turn still has native evidence.
DOUBAO_EXPORT_PROBE_SEC = 3.0
# The marker scan only has to catch the first turn's `assignment.md`; after this window the screen
# banner/`/status` (and the resume ref) are the remaining sources.
DOUBAO_DISCOVERY_WINDOW_SEC = 300.0
# Ink drops key input for 400 ms after it paints a card (`Date.now() + 400` in module 5501); the
# hub waits this long before the first key so an arrow or Enter is never lost.
DOUBAO_PROMPT_KEY_GUARD_SEC = 0.55
# An unanswered card the user dismissed in the console/terminal is cleared only after this long
# without a repaint; the idle composer returning clears it at once.
DOUBAO_CARD_DISAPPEAR_GRACE_SEC = 1.0
# One arrow step per option row, with a pause so Ink repaints the cursor before the next read.
DOUBAO_ARROW_STEP_DELAY_SEC = 0.08
# A card whose answer was sent but never natively confirmed cannot wedge the parent forever: after
# this long with the same card still drawn (and no busy footer) the interaction is dropped and the
# live card is registered again under a brand-new request id, never the old one.
DOUBAO_UNCONFIRMED_TIMEOUT_SEC = 15.0
# Auto-recovery (`doubao_recovery`): after a `auth_unavailable` row is recorded the CLI usually dies
# at once. One that keeps running only draws the row again, so the watcher kills that session
# object (never the job tree: `job_policy=client_only` is what leaves the shared service alive)
# this long after the row, and the ordinary exit path then starts the recovery.
DOUBAO_LINK_LOSS_KILL_AFTER_SEC = 3.0
# How often a waiting recovery re-reads the terminal name of a recovering session; a cheap loop
# guard for the backoff wait, which is abandoned the moment a terminate/shutdown asks it to stop.
DOUBAO_RECOVERY_ABORT_POLL_SEC = 0.2
# P0-1: `last_injection.mode` values that mean a text of THIS turn was submitted (or a follow-up
# continuing a turn whose own text already landed). Only `startup_task` starts a turn's first text;
# the others are proof the turn is not a brand-new turn 1 and must never replay its initial prompt.
DOUBAO_SUBMITTING_INJECTION_MODES = frozenset({
    "parent_message", "resume_task", "resume_prompt", "recovery_prompt",
})
# P0-2: how long `close_session` waits for a cancelled recovery to unwind out of the resume lock.
# A cancelled task releases it at its next await, so this is a backstop, never a normal wait.
CLOSE_RESUME_LOCK_WAIT_SEC = 5.0
# Cancel-before-kill (a user/parent terminate). Doubao runs with `JobPolicy::ClientOnly`, so killing
# the TUI spares `doubao.exe --type=service` -- and the cloud turn the client started keeps running
# in the background, executing local tools through that surviving daemon. Its next `ask_risky`
# permission prompt then waits inside Doubao for an approval no TUI is left to give. So one cancel
# action goes out first: Enter on the card's own `Reject and stop` row when there is one, else a
# lone Esc (`S.stop()`). Never `Ctrl+C`: two presses quit the CLI and one clears drafts.
DOUBAO_CANCEL_CLAIM_TIMEOUT_SEC = 0.75
# A lone `\x1b` must not merge into an escape sequence: the CLI's 30 ms sequence timer turns any
# byte arriving within it into one key, so every cancel keystroke is spaced this far apart.
DOUBAO_CANCEL_KEY_GAP_SEC = 0.05
# How long the first cancel action gets to prove itself (`esc to interrupt` row gone, no card).
DOUBAO_CANCEL_SETTLE_SEC = 2.5
# The one allowed escalation's settle window (a `stop_failed` row, or a card drawn mid-cancel).
DOUBAO_CANCEL_ESCALATE_SETTLE_SEC = 1.5
DOUBAO_CANCEL_POLL_SEC = 0.10
# Cancel actions per terminate: the primary one plus at most one escalation.
DOUBAO_CANCEL_MAX_KEYS = 2
# The hard ceiling around the whole helper: the kill runs after it whatever the CLI does.
DOUBAO_CANCEL_TOTAL_MAX_SEC = 4.5
# The CLI's own receipt for a cloud stop it could not carry out; the busy row may already be gone.
# The row is drawn with a leading TUI status glyph (`✗ stop_failed: …`), so any non-word run is
# skipped -- but the match stays anchored to the line start, so prose quoting `stop_failed:` is
# never a receipt (a transcript row says "…: stop_failed:" or "the stop_failed row appears").
DOUBAO_CANCEL_FAILED_RE = re.compile(r"(?m)^\s*[^\w\r\n]*\s*stop_failed\s*:")


def _doubao_bottom_is_busy(screen_text: str) -> bool:
    """True when the bottom rows of a Doubao screen still carry a turn-in-progress marker.

    A busy marker is only drawn near the composer, and `Processing` only as a status row with a
    leading glyph; a transcript row that merely quotes it must not read as work in progress. One
    predicate for the turn watcher and the terminate cancel, so "busy" cannot mean two things.
    """
    rows = str(screen_text or "").splitlines()[-12:]
    return any(DOUBAO_TURN_BUSY_RE.search(row) for row in rows)


# What the lifecycle event and the log line say about a pre-kill cloud cancel, per state.
_DOUBAO_CANCEL_STATE_TEXT = {
    "stopped": "已停止云端任务",
    "failed": "云端任务停止失败",
    "timeout": "云端任务未在预算内停下",
    "not_sent": "取消按键未能发出",
    "process_exited": "进程在取消确认前已退出",
    "error": "取消过程异常",
}


def doubao_cancel_content(result: Dict[str, Any]) -> str:
    """One line naming what the pre-kill cancel did (state, the keys sent and the evidence)."""
    state = str(result.get("state") or "not_needed")
    keys = "+".join(str(key) for key in (result.get("keys") or [])) or "无按键"
    evidence = str(result.get("evidence") or "").strip()
    label = _DOUBAO_CANCEL_STATE_TEXT.get(state, "无需取消")
    parts = [keys]
    if evidence:
        parts.append(evidence)
    parts.append(f"{int(result.get('elapsed_ms') or 0)}ms")
    return f"豆包{label}（{'，'.join(parts)}）"


class DoubaoRecoveryAborted(Exception):
    """The recovery loop must stop without spawning (terminate, close, shutdown, planned restart)."""
# The states in which a prompt already has an answer in flight: a second respond call must not
# write another keystroke, and the parent must not be asked again.
APPROVAL_ANSWERED_STATES = ("sending", "sent", "unconfirmed", "confirmed")
# K1 (fix 9): a banner that never shows (a kimi update that changes the text) must not hang the
# spawn: this long after the trust dialog was answered (or after spawn without one) the gate falls
# back to composer + busy + stable, with a warning in the log. The fallback always leaves the
# reserve below inside the startup window, so the old gate still gets its chance to type.
TUI_READY_BANNER_FALLBACK_SEC = 60.0
TUI_READY_BANNER_RESERVE_SEC = 10.0
# K1 (fix 9): the banner may scroll above the visible screen before a poll sees it, so the recent
# scrollback is searched too, this many rows deep.
TUI_READY_BANNER_HISTORY_ROWS = 200
# K3 (fix 9): what proves (or refutes) one Enter, per engine. The defaults are the W3/K2 proofs.
#   cleared_composer  a composer that held the text and is now empty proves the submit. Not for
#                     kimi: it clears its box when it REJECTS an Enter ("Error: LLM not set", and no
#                     session is ever created -- early-01/02).
#   transcript        "growth": the transcript file grew after the Enter. "user_message": the
#                     transcript watcher recorded a new user message holding the text -- kimi's
#                     resumed wire.jsonl grows by itself at startup (MCP tool lists), so growth alone
#                     proves nothing there.
#   history_glyph     a submitted message is redrawn as a history row starting with this glyph; a
#                     new such row holding the text counts as screen evidence.
#   reject_phrases    the engine's refusal of an Enter; a new one on screen means "not submitted, the
#                     box was cleared" -- the caller waits for readiness and types the text again.
TUI_DEFAULT_SUBMIT_PROOF = {
    "cleared_composer": True,
    "transcript": "growth",
    "history_glyph": "",
    "reject_phrases": (),
}
TUI_SUBMIT_PROOF_RULES = {
    "kimi": {
        "cleared_composer": False,
        "transcript": "exact_user_message",
        "history_glyph": "",
        "reject_phrases": ("LLM not set",),
    },
    "claude": {
        "cleared_composer": False,
        "transcript": "exact_user_message",
        "history_glyph": "",
        "reject_phrases": (),
    },
    "omp": {
        "cleared_composer": False,
        "transcript": "exact_user_message",
        "history_glyph": "",
        "reject_phrases": (),
    },
    "agy": {
        "cleared_composer": False,
        "transcript": "exact_user_message",
        "history_glyph": "",
        "reject_phrases": (),
    },
    "codex": {
        "cleared_composer": False,
        "transcript": "exact_user_message",
        "history_glyph": "",
        "reject_phrases": (),
    },
    "doubao": {
        # The composer clears when Ink accepts the Enter. trajectory.jsonl only holds whole rows
        # written at the end of a turn, so its growth proves a submit later, not at once; the
        # submitted user row (`▍`) is the other on-screen proof.
        "cleared_composer": True,
        "transcript": "growth",
        "history_glyph": "▍",
        "reject_phrases": ("invalid_arguments", "auth_failed", "SESSION_EXPIRED"),
    },
}
# K2: how long a submit whose text was never seen on the composer keeps waiting for evidence. The
# kimi spawn in evidence round 3 typed into a box that was still booting, so the first look proved
# nothing; a redraw can also clear the bottom rows and put the text back a moment later.
TUI_SUBMIT_EVIDENCE_SEC = 15.0
# W9: the raw history is a bounded 512 KB window. Trimming rebuilds the joined text, so it runs
# with a little slack instead of on every 4 KB PTY chunk (the cap is still enforced on the tail).
HISTORY_TRIM_SLACK_BYTES = 64 * 1024
# R7: an agy resume whose archived transcript is still locked by another watcher gets this long
# to become claimable, then the watcher stops instead of spinning for the session's lifetime.
AGY_RESUME_TRANSCRIPT_WAIT_SEC = 120.0
# The terminal seam's own bounds (design §5.2). The submit diagnostic keeps the newest
# SUBMIT_DIAGNOSTIC_TAIL_CHARS characters of the raw stream, as the `raw_tail` call's max_chars;
# a user terminate gives a kill KILL_GRACE_MS to report an exit code (shutdown passes its budget).
SUBMIT_DIAGNOSTIC_TAIL_CHARS = 65536
KILL_GRACE_MS = 1500
# The screen's history rows every spawn asks the core for (`history=3000`, design §8), and how often
# a generic engine's watched screen may be rendered for the tool-line scan (§5.6).
TERMINAL_HISTORY_ROWS = 3000
TOOL_LINE_SCAN_INTERVAL_MS = 250


class ScreenRead(NamedTuple):
    """What one screen read returns (design §5.2 `screen`): the visible text and where the cursor is.

    The cursor is what tells a native placeholder from a typed draft (Codex's "Ask Codex to do
    anything" is painted after a cursor at column 3), so it travels with the text it belongs to.
    """

    text: str
    cursor_x: int
    cursor_y: int
    cols: int
    rows: int
    rev: int


class ScrollbackRead(NamedTuple):
    """What one scrollback read returns (design §5.2 `scrollback`): visible screen + history rows."""

    text: str
    rev: int


class RawRead(NamedTuple):
    """The whole raw stream, already trimmed to the archive cap (design §5.2 `raw`)."""

    text: str
    bytes: int
    rev: int


def resume_banner(resume_count: int) -> str:
    """The separator a revived pane shows between the archived output and the new one (spec §5.3)."""
    return f"\r\n\x1b[90m── 已恢复（第 {int(resume_count)} 次）──\x1b[0m\r\n"


def _store_root(env_name: str, default: Path) -> Path:
    """A CLI store root; the HUB_* override lets tests point at a synthetic copy (never the real store)."""
    raw = os.environ.get(env_name)
    if raw and raw.strip():
        return Path(os.path.expanduser(raw.strip()))
    return default


def _directory_is_writable(path: Path) -> bool:
    """Check whether a child process can create files below *path*.

    ``os.access`` is not sufficient on Windows when the Hub runs under a restricted token, so
    use the same create/delete operation the CLI will perform.  The probe is deliberately tiny
    and is removed immediately.
    """
    probe = None
    try:
        path = Path(path)
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".hub-write-probe-{uuid.uuid4().hex}"
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except (OSError, PermissionError):
        try:
            if probe is not None:
                probe.unlink(missing_ok=True)
        except Exception:
            pass
        return False
def codex_sessions_root() -> Path:
    return _store_root("HUB_CODEX_SESSIONS_ROOT", Path(os.path.expanduser("~")) / ".codex" / "sessions")


def kimi_store_root() -> Path:
    return _store_root("HUB_KIMI_STORE_ROOT", Path(os.path.expanduser("~")) / ".kimi-code")


def claude_config_dir(override: Optional[str] = None) -> Path:
    raw = (override or os.environ.get("CLAUDE_CONFIG_DIR") or "").strip()
    if raw:
        return Path(os.path.abspath(os.path.expandvars(os.path.expanduser(raw))))
    return Path(os.path.expanduser("~")) / ".claude"


def claude_projects_root(config_dir: Optional[str] = None) -> Path:
    env_override = (os.environ.get("HUB_CLAUDE_PROJECTS_ROOT") or "").strip()
    if env_override:
        return Path(os.path.expanduser(env_override))
    if config_dir and str(config_dir).strip():
        return claude_config_dir(str(config_dir)) / "projects"
    return claude_config_dir() / "projects"


def agy_brain_root() -> Path:
    """V3: agy 1.5.2 writes conversations to ~/.gemini/antigravity-cli/brain.

    The old ~/.gemini/antigravity/brain is only the fallback for an install that still uses it;
    HUB_AGY_BRAIN_ROOT keeps overriding either for tests.
    """
    raw = os.environ.get("HUB_AGY_BRAIN_ROOT")
    if raw and raw.strip():
        return Path(os.path.expanduser(raw.strip()))
    cli_root = Path(os.path.expanduser("~")) / ".gemini" / "antigravity-cli"
    if (cli_root / "brain").is_dir():
        return cli_root / "brain"
    return Path(os.path.expanduser("~")) / ".gemini" / "antigravity" / "brain"


_READ_EXEC_RE = re.compile(
    r"^read\s+(?:[\"'`]?[A-Za-z]:[\\/][^\s\"'`]+[\"'`]?|[\"'`]?[^\s\"'`:]+[\"'`]?)"
    r"(?:\s+whole)?\s+and\s+(?:execute|run|implement|verify|fix|complete)\b\s*[:：]?\s*(.*)$",
    re.IGNORECASE | re.DOTALL,
)
_LEADING_QUOTED_SUBJECT_RE = re.compile(r"^[\"'“”‘’《》]([^\"'“”‘’《》\r\n]{2,36})[\"'“”‘’《》]")
_INLINE_PATH_RE = re.compile(r"[\"'`]?(?:[A-Za-z]:[\\/]|/[A-Za-z0-9._-]+/)[^\s\"'`，,。；;)]+[\"'`]?")
_POLITE_PREFIX_RE = re.compile(
    r"^(?:请你|请帮我|帮我|麻烦你|麻烦|请先|现在请|请|你需要|需要你|任务[:：]|目标[:：]|背景[:：]|please\s+(?:help\s+me\s+)?)\s*",
    re.IGNORECASE,
)


def derive_readable_session_title(
    title: Optional[str],
    task: Optional[str],
    prof_name: str = "",
    session_id: str = "",
    max_len: int = 24,
) -> str:
    """Returns a short, human-readable session title instead of raw prompt prefixes or bare IDs."""
    raw_title = " ".join(str(title or "").splitlines()).strip()
    auto_default = f"{prof_name} ({session_id})".strip() if (prof_name or session_id) else ""
    if (
        raw_title
        and raw_title != auto_default
        and raw_title != session_id
        and not (session_id and raw_title.endswith(f"({session_id})"))
        and not re.search(r"\([a-z0-9_-]+-[0-9a-f]{6,}\)\s*$", raw_title, re.IGNORECASE)
    ):
        if len(raw_title) > 40:
            return raw_title[:39].rstrip() + "…"
        return raw_title

    raw_task = re.sub(r"\[Sub-Agent Bridge Info[\s\S]*$", "", str(task or ""), flags=re.IGNORECASE).strip()
    if not raw_task:
        return prof_name or "交互会话"

    m_exec = _READ_EXEC_RE.match(raw_task.strip())
    if m_exec:
        rest = (m_exec.group(1) or "").strip()
        m_quote = _LEADING_QUOTED_SUBJECT_RE.match(rest)
        if m_quote:
            subject = m_quote.group(1).strip()
            return subject[: max_len - 1].rstrip() + "…" if len(subject) > max_len else subject
        if rest:
            raw_task = rest

    chosen = ""
    for line in raw_task.splitlines():
        cleaned = re.sub(r"^[#>*\-\d.)\s`]+", "", line.strip()).replace("`", "").strip()
        if not cleaned:
            continue
        m_line_exec = _READ_EXEC_RE.match(cleaned)
        if m_line_exec:
            rest = (m_line_exec.group(1) or "").strip()
            m_quote = _LEADING_QUOTED_SUBJECT_RE.match(rest)
            if m_quote:
                chosen = m_quote.group(1).strip()
                break
            cleaned = rest
        cleaned = _INLINE_PATH_RE.sub("", cleaned).strip(" ，,。；;:-—·")
        cleaned = _POLITE_PREFIX_RE.sub("", cleaned).strip(" ，,。；;:-—·")
        if cleaned:
            chosen = cleaned
            break

    if not chosen:
        chosen = _INLINE_PATH_RE.sub("", re.sub(r"\s+", " ", raw_task)).strip()

    first_clause = re.split(r"[。！？!?；;\n]|，|,\s+", chosen, maxsplit=1)[0].strip() or chosen
    if len(first_clause) > max_len:
        return first_clause[: max_len - 1].rstrip() + "…"
    return first_clause or prof_name or "交互会话"


def _pid_alive(pid: int) -> bool:
    """True while a process with this pid exists (used for the kimi per-session lock)."""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
    except Exception:
        return False


def _is_file_lock_error(exc: BaseException) -> bool:
    """True for the Windows errors a held file raises: sharing/lock violations (32/33) and EACCES."""
    if isinstance(exc, PermissionError):
        return True
    return isinstance(exc, OSError) and getattr(exc, "winerror", None) in (32, 33)


def hub_port() -> int:
    """The port this hub really listens on (`HUB_PORT`, default 4444)."""
    try:
        return int(os.environ.get("HUB_PORT") or DEFAULT_HUB_PORT)
    except ValueError:
        return DEFAULT_HUB_PORT


def hub_api_base_url() -> str:
    return os.environ.get("HUB_API_URL") or f"http://127.0.0.1:{hub_port()}"


def default_profiles_path(base_dir: Optional[Path] = None) -> Path:
    """User-local profile storage path outside the git repo (`%APPDATA%\\mcp-agent-hub\\agent_profiles.json`).

    `HUB_PROFILES_PATH` overrides the path for tests. On first run (when the user-local file does
    not exist yet), seeds it from `<repo>/agent_profiles.json` if present so existing local edits
    migrate seamlessly without dirtying the git working tree.
    """
    override = (os.environ.get("HUB_PROFILES_PATH") or "").strip()
    if override:
        target = Path(override).expanduser().resolve()
    else:
        appdata = os.environ.get("APPDATA")
        config_root = Path(appdata) if appdata else (Path.home() / ".config")
        target = config_root / "mcp-agent-hub" / "agent_profiles.json"

    target.parent.mkdir(parents=True, exist_ok=True)
    repo_root = (base_dir or Path(__file__).parent).resolve()
    legacy_seed = repo_root / "agent_profiles.json"
    if not target.exists() and legacy_seed.exists() and legacy_seed.resolve() != target.resolve():
        try:
            shutil.copyfile(legacy_seed, target)
        except OSError:
            pass
    return target


def split_agy_model_id(model_id: str) -> tuple:
    """`gpt-oss-120b-medium` -> ("gpt-oss-120b", "medium"); a bare base id keeps a None level."""
    mid = model_id or ""
    m = AGY_SUFFIX_RE.search(mid)
    if not m:
        return mid, None
    return mid[: m.start()], m.group(1)


def extract_model_group(model_id: Any) -> str:
    """Aggregator channel prefix of a model id: `google/gemini-3.1-pro` -> `google`.

    Single source of truth for model grouping (backend, console and the routing guide). Only the
    FIRST `/` splits: a nested id keeps its remaining slashes in the model name, so
    `zenmux/anthropic/claude-sonnet-5` and `cloudflare-ai-gateway/workers-ai/@cf/x` still group by
    their aggregator. A prefix or a remainder that is empty/whitespace means "not grouped", which
    keeps every unprefixed engine (`gemini-4-argon`, `gpt-5`) rendering exactly as before.
    """
    text = str(model_id or "")
    if "/" not in text:
        return ""
    prefix, rest = text.split("/", 1)
    prefix = prefix.strip()
    if not prefix or not rest.strip():
        return ""
    return prefix


def _clean_string_list(value: Any) -> List[str]:
    """A persisted string list, tolerating a hand-edited file: non-list/non-str/blank entries drop."""
    if not isinstance(value, list):
        return []
    result: List[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if cleaned and cleaned not in result:
            result.append(cleaned)
    return result


def _clean_id(value: Any) -> str:
    """One hand-supplied model id: anything but a string has no id at all."""
    return value.strip() if isinstance(value, str) else ""


def _store_optional_policy_list(policy: Dict[str, Any], key: str, values: List[str]) -> None:
    """Writes an optional policy list, or removes the key when it is empty (clean configs stay clean)."""
    if values:
        policy[key] = list(values)
    else:
        policy.pop(key, None)


def effective_disabled_models(
    all_models: List[str],
    disabled_models: List[str],
    disabled_model_groups: Optional[List[str]],
    enabled_models: Optional[List[str]],
) -> List[str]:
    """The per-model disable list after applying whole-group policy and its allow-list overrides.

    Without any disabled group this is exactly the persisted `disabled_models`, so clean configs
    keep their shape. With a disabled group, every discovered model of that group joins the list
    (a newly discovered model is therefore disabled automatically), except the models the user
    explicitly re-enabled in `enabled_models`.
    """
    result = list(dict.fromkeys(str(m) for m in (disabled_models or [])))
    groups = set(str(g) for g in (disabled_model_groups or []))
    if not groups:
        return result
    allow = set(str(m) for m in (enabled_models or []))
    for model in all_models or []:
        mid = str(model)
        group = extract_model_group(mid)
        if group and group in groups and mid not in allow and mid not in result:
            result.append(mid)
    return result


def _injected_flag_tokens(engine: str, args: List[str]):
    """Yields (index, flag label) for every argument the hub injects itself, for one engine."""
    eng = (engine or "").strip().lower()
    i = 0
    total = len(args)
    while i < total:
        a = str(args[i])
        if eng == "omp":
            if a.startswith("--model=") or a.startswith("--thinking="):
                yield i, a.split("=", 1)[0] + "="
                i += 1
                continue
        elif eng == "kimi":
            if a in ("-m", "--model"):
                yield i, a
                if i + 1 < total:
                    yield i + 1, a
                i += 2
                continue
        elif eng == "agy":
            if a in ("--model", "--effort"):
                yield i, a
                if i + 1 < total:
                    yield i + 1, a
                i += 2
                continue
        elif eng == "codex":
            if a in ("-m", "--model"):
                yield i, a
                if i + 1 < total:
                    yield i + 1, a
                i += 2
                continue
            if a == "-c" and i + 1 < total:
                nxt = str(args[i + 1]).strip().lstrip('"').lstrip("'")
                if nxt.startswith("model_reasoning_effort") or nxt.startswith("model="):
                    yield i, "-c"
                    yield i + 1, "-c"
                    i += 2
                    continue
        elif eng == "claude" or eng == "doubao":
            if a in ("--model", "--effort"):
                yield i, a
                if i + 1 < total:
                    yield i + 1, a
                i += 2
                continue
            if a.startswith("--model=") or a.startswith("--effort="):
                yield i, a.split("=", 1)[0] + "="
                i += 1
                continue
        i += 1


def injected_flags_in_args(engine: str, args: List[str]) -> List[str]:
    """Every distinct flag in `args` that the hub injects at launch time, in first-appearance order."""
    labels: List[str] = []
    for _idx, label in _injected_flag_tokens(engine, args):
        if label not in labels:
            labels.append(label)
    return labels


def strip_injected_flags(engine: str, args: List[str]) -> List[str]:
    """Removes every hub-injected model/thinking flag, so old profile files still launch cleanly."""
    drop = {idx for idx, _label in _injected_flag_tokens(engine, args)}
    return [str(a) for i, a in enumerate(args) if i not in drop]


def strip_doubao_cwd(args: List[str]) -> List[str]:
    """Every `-C <dir>` / `-C=<dir>` token pair removed, so the hub can put the real one first."""
    kept: List[str] = []
    index = 0
    total = len(args)
    while index < total:
        token = str(args[index])
        if token == "-C":
            index += 2
            continue
        if token.startswith("-C="):
            index += 1
            continue
        kept.append(token)
        index += 1
    return kept


def doubao_launch_args(engine: str, args: List[str], cwd: str) -> List[str]:
    """Doubao takes `-C <dir>` before every business flag; a later one is an invalid argument."""
    if (engine or "").strip().lower() != "doubao":
        return list(args)
    return ["-C", str(cwd)] + strip_doubao_cwd(args)


# ── Approval modes (owner decisions 2026-11-07 D1-D5/D9, 2026-11-12 D13) ──────────────────────
# The hub strips each engine's bypass/mode flags from the profile (or the archived snapshot on
# resume) and injects its own, in the same place as the model/thinking injection. What it injects
# depends on the session's approval mode:
# - auto (default, D13): the engine's own auto-approval reviewer decides (codex --approve-for-me,
#   claude --permission-mode auto); only what it escalates reaches the main agent. Engines without
#   one run ask instead.
# - ask: routine work runs on its own and high-risk operations stop for the main agent
#   (respond_to_subagent).
# - bypass: no checks (the profile's `bypass_approvals: true`, or a session override).
ENGINE_POLICIES_DIR = Path(__file__).resolve().parent / "engine_policies"
OMP_APPROVAL_OVERLAY_NAME = "omp-approval.yml"
# The omp extension that appends omp's own tool approval events to the file named by
# OMP_APPROVAL_LOG_ENV (one per hub session): approval boxes are learnt from omp, not the screen.
OMP_APPROVAL_EXTENSION_NAME = "omp_approval_event_log.ts"
OMP_APPROVAL_LOG_ENV = "HUB_OMP_APPROVAL_LOG"
CLAUDE_APPROVAL_SETTINGS_NAME = "claude-approval.json"
CLAUDE_AUTO_SETTINGS_NAME = "claude-auto-approval.json"
APPROVAL_MODES = ("auto", "ask", "bypass")
NATIVE_AUTO_APPROVAL_ENGINES = ("codex", "claude")
# D5: agy's `--mode auto` falls back to `default` at launch (its check runs before sign-in ends);
# `--settings` (this session only, never saved) applies agentMode after sign-in, before turn one.
AGY_SESSION_SETTINGS: Dict[str, Any] = {"agentMode": "auto"}


def omp_approval_overlay_path() -> Path:
    """D2: the omp settings overlay shipped in the repo (bash allowed, high-risk patterns prompt)."""
    return ENGINE_POLICIES_DIR / OMP_APPROVAL_OVERLAY_NAME


def omp_approval_extension_path() -> Path:
    """The omp extension shipped in the repo that logs omp's tool approval events for the hub."""
    return ENGINE_POLICIES_DIR / OMP_APPROVAL_EXTENSION_NAME


def _console_python_executable(executable: Optional[str] = None) -> str:
    """The console (`python.exe`) twin of this interpreter, so a `pythonw` hub's hooks still run.

    The desktop/portable hub launches under `pythonw.exe` to outlive `Stop-Process -Name python`.
    A `pythonw` child has no console, so any command written into an engine's config that relies on
    stdout/stderr (the Claude hook, the MCP bridge note) dies silently there; those commands must
    name the sibling `python.exe`. Any other interpreter, or a build with no sibling, is returned
    unchanged.
    """
    exe = str(executable or sys.executable or "")
    if not exe:
        return exe
    if Path(exe).name.lower() != "pythonw.exe":
        return exe
    sibling = Path(exe).with_name("python.exe")
    try:
        if sibling.is_file():
            return str(sibling)
    except OSError:  # pragma: no cover - an unreadable path is simply not a sibling
        return exe
    return exe


def _render_claude_overlay(name: str, events: tuple) -> Path:
    """A shipped Claude settings overlay with this interpreter's hook command, written to
    .runtime_mcp_configs; the shipped template itself when that fails."""
    template_path = ENGINE_POLICIES_DIR / name
    hook_script = ENGINE_POLICIES_DIR / "claude_pre_tool_hook.py"
    if template_path.is_file() and hook_script.is_file():
        expected_cmd = f'"{_console_python_executable()}" "{hook_script}"'
        try:
            data = json.loads(template_path.read_text(encoding="utf-8"))
            hooks_map = data.setdefault("hooks", {})
            for event_key, default_matcher in events:
                entries = hooks_map.get(event_key)
                if not isinstance(entries, list) or not entries:
                    hooks_map[event_key] = [
                        {
                            "matcher": default_matcher,
                            "hooks": [{"type": "command", "command": expected_cmd}],
                        }
                    ]
                elif isinstance(entries[0], dict):
                    inner = entries[0].get("hooks") or []
                    if inner and isinstance(inner[0], dict):
                        inner[0]["command"] = expected_cmd
            runtime_dir = ENGINE_POLICIES_DIR.parent / ".runtime_mcp_configs"
            runtime_dir.mkdir(exist_ok=True)
            runtime_path = runtime_dir / name
            rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            if not runtime_path.is_file() or runtime_path.read_text(encoding="utf-8", errors="replace") != rendered:
                runtime_path.write_text(rendered, encoding="utf-8")
            return runtime_path
        except Exception:
            pass
    return template_path


def claude_approval_settings_path() -> Path:
    """The Claude Code settings overlay shipped in the repo (high-risk PowerShell/Bash patterns ask)."""
    return _render_claude_overlay(
        CLAUDE_APPROVAL_SETTINGS_NAME, (("PreToolUse", "Bash|PowerShell"), ("PermissionRequest", "")))


def claude_auto_settings_path() -> Path:
    """D13: the overlay for Claude's auto mode. Only the PermissionRequest hook, so a prompt the
    classifier escalates still reaches the main agent; no ask rules and no PreToolUse hook, which
    would pull the hub's high-risk list back out of the classifier's hands."""
    return _render_claude_overlay(CLAUDE_AUTO_SETTINGS_NAME, (("PermissionRequest", ""),))


def claude_overlay_path(mode: Optional[str]) -> Optional[Path]:
    """The hub settings overlay a Claude launch carries in `mode` (none when bypassed)."""
    if mode == "bypass":
        return None
    return claude_auto_settings_path() if mode == "auto" else claude_approval_settings_path()


def _is_omp_overlay_path(value: str) -> bool:
    raw = str(value or "").strip().strip('"').strip("'")
    return bool(raw) and os.path.basename(raw.replace("\\", "/")).lower() == OMP_APPROVAL_OVERLAY_NAME


def _is_omp_approval_extension_path(value: str) -> bool:
    raw = str(value or "").strip().strip('"').strip("'")
    return bool(raw) and os.path.basename(raw.replace("\\", "/")).lower() == OMP_APPROVAL_EXTENSION_NAME


def _is_claude_approval_settings_path(value: str) -> bool:
    raw = str(value or "").strip().strip('"').strip("'")
    return bool(raw) and os.path.basename(raw.replace("\\", "/")).lower() in (
        CLAUDE_APPROVAL_SETTINGS_NAME, CLAUDE_AUTO_SETTINGS_NAME)


def _approval_flag_tokens(engine: str, args: List[str]):
    """Yields (index, flag label) for every approval/bypass/mode argument of one engine (D1)."""
    eng = (engine or "").strip().lower()
    total = len(args)
    i = 0

    def nxt(k: int) -> str:
        return str(args[k + 1]) if k + 1 < total else ""

    while i < total:
        a = str(args[i])
        width = 0
        label = a
        if eng == "omp":
            if a == "--auto-approve" or a.startswith("--approval-mode="):
                width, label = 1, a.split("=", 1)[0]
            elif a == "--approval-mode":
                width = 2
            elif a.startswith("--config=") and _is_omp_overlay_path(a.split("=", 1)[1]):
                width, label = 1, "--config="
            elif a == "--config" and _is_omp_overlay_path(nxt(i)):
                width = 2
            elif a.startswith("--extension=") and _is_omp_approval_extension_path(a.split("=", 1)[1]):
                width, label = 1, "--extension="
            elif a in ("--extension", "-e") and _is_omp_approval_extension_path(nxt(i)):
                width = 2
        elif eng == "kimi":
            if a in ("--auto", "--yolo", "-y"):
                width = 1
        elif eng == "codex":
            if a in ("--dangerously-bypass-approvals-and-sandbox", "--full-auto", "--approve-for-me"):
                width = 1
            elif a in ("-a", "--ask-for-approval", "-s", "--sandbox"):
                width = 2
            elif a.startswith("--ask-for-approval=") or a.startswith("--sandbox="):
                width, label = 1, a.split("=", 1)[0]
            elif a in ("-c", "--config"):
                value = nxt(i).strip().lstrip('"').lstrip("'")
                if value.startswith("approval_policy") or value.startswith("sandbox_mode"):
                    width, label = 2, f"{a} {value.split('=', 1)[0].strip()}"
        elif eng == "agy":
            if a == "--dangerously-skip-permissions":
                width = 1
            elif a in ("--mode", "--settings"):
                width = 2
            elif a.startswith("--mode=") or a.startswith("--settings="):
                width, label = 1, a.split("=", 1)[0]
        elif eng == "doubao":
            if a in ("--dangerously-bypass-approvals-and-sandbox",):
                width = 1
            elif a == "--permission-mode":
                width = 2
            elif a.startswith("--permission-mode="):
                width, label = 1, "--permission-mode"
        elif eng == "claude":
            if a in ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"):
                width = 1
            elif a == "--permission-mode":
                width = 2
            elif a.startswith("--permission-mode="):
                width, label = 1, "--permission-mode"
            elif a.startswith("--settings=") and _is_claude_approval_settings_path(a.split("=", 1)[1]):
                width, label = 1, "--settings="
            elif a == "--settings" and _is_claude_approval_settings_path(nxt(i)):
                width = 2
        if width:
            for k in range(i, min(i + width, total)):
                yield k, label
            i += width
            continue
        i += 1


def approval_flags_in_args(engine: str, args: List[str]) -> List[str]:
    """The approval/bypass/mode flags present in `args` (labels, first-appearance order)."""
    labels: List[str] = []
    for _idx, label in _approval_flag_tokens(engine, args):
        if label not in labels:
            labels.append(label)
    return labels


def _agy_settings_object(raw: str) -> Optional[Dict[str, Any]]:
    """A `--settings` value (inline JSON object or a JSON file path) as a dict; None if unreadable."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        if text.startswith("{"):
            obj = json.loads(text)
        else:
            obj = json.loads(Path(os.path.expanduser(text.strip('"').strip("'"))).read_text(encoding="utf-8"))
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _agy_profile_settings(args: List[str]) -> Dict[str, Any]:
    """Every readable `--settings` object in the profile args, merged in order (later keys win)."""
    merged: Dict[str, Any] = {}
    total = len(args)
    i = 0
    while i < total:
        a = str(args[i])
        value: Optional[str] = None
        if a == "--settings" and i + 1 < total:
            value = str(args[i + 1])
            i += 1
        elif a.startswith("--settings="):
            value = a.split("=", 1)[1]
        if value is not None:
            merged.update(_agy_settings_object(value) or {})
        i += 1
    return merged


def approval_launch_flags(engine: str, profile_args: Optional[List[str]] = None) -> List[str]:
    """The flags the hub injects so `engine` runs with high-risk approval on (D2-D5)."""
    eng = (engine or "").strip().lower()
    if eng == "omp":
        return ["--approval-mode=write", f"--config={omp_approval_overlay_path()}",
                f"--extension={omp_approval_extension_path()}"]
    if eng == "kimi":
        return ["-y"]
    if eng == "codex":
        return ["-a", "on-request", "-s", "workspace-write"]
    if eng == "claude":
        return [
            "--permission-mode",
            "acceptEdits",
            f"--settings={claude_approval_settings_path()}",
        ]
    if eng == "agy":
        settings = _agy_profile_settings(list(profile_args or []))
        settings.update(AGY_SESSION_SETTINGS)
        return ["--settings", json.dumps(settings, ensure_ascii=False, separators=(",", ":"))]
    if eng == "doubao":
        # `ask_risky` is the CLI's own high-risk gate; `ask_always` would stop every tool call.
        return ["--permission-mode", "ask_risky"]
    return []


def auto_approval_launch_flags(engine: str) -> List[str]:
    """D13: the flags that hand approvals to the engine's own reviewer; [] if it has none."""
    eng = (engine or "").strip().lower()
    if eng == "codex":
        # Approval requests go to Codex's automatic review; the sandbox stays workspace-write.
        return ["--approve-for-me"]
    if eng == "claude":
        # The classifier decides each tool call; the overlay only relays what it escalates.
        return ["--permission-mode", "auto", f"--settings={claude_auto_settings_path()}"]
    return []


# Round 2 (owner, decision page approval-by-default-2026-11-07): a profile may switch approval off
# with `bypass_approvals: true`. The hub then injects that engine's full-bypass flag instead of the
# approval flags. Only the engines below have approval flags; pwsh ignores the key.
APPROVAL_ENGINES = ("omp", "kimi", "codex", "claude", "agy", "doubao")
BYPASS_APPROVALS_KEY = "bypass_approvals"
BYPASS_ON_NOTE = "bypass_approvals is on：本次会话已关闭高风险审批（全自动），高风险操作不会暂停等待审批"
AUTO_ON_NOTE = "approval_mode=auto：由引擎自带的自动审批审核每次操作，只有它升级出来的审批才会交给主 Agent"
AUTO_UNSUPPORTED_NOTE = "approval_mode=auto：{engine} 没有原生自动审批，本次以 ask 模式启动（高风险操作交给主 Agent 审批）"
BYPASS_NO_EFFECT_NOTE = "approval_mode / bypass_approvals 对 {engine} 引擎不适用（该引擎没有 Hub 注入的审批参数），已忽略"


def profile_bypasses_approvals(profile: Optional[Dict[str, Any]]) -> bool:
    """True only for a stored boolean true; a missing key (or anything else) means approval stays on."""
    return isinstance(profile, dict) and profile.get(BYPASS_APPROVALS_KEY) is True


def normalize_approval_mode(value: Any) -> Optional[str]:
    """None, or one of APPROVAL_MODES; anything else is rejected."""
    if value is None:
        return None
    mode = value.strip().lower() if isinstance(value, str) else None
    if mode not in APPROVAL_MODES:
        raise ValueError(f"approval_mode 只能是 auto、ask、bypass 或 null，收到的是 {json.dumps(value, ensure_ascii=False)}")
    return mode


def resolve_session_approval(engine: str, profile: Dict[str, Any], override: Optional[bool],
                             mode_override: Any = None) -> Dict[str, Any]:
    """Resolve a session-only choice without changing the stored profile (D11, D13).

    approval_mode wins; bypass_approvals is its legacy alias (true = bypass, false = not bypassed,
    which is the default). With neither, the profile's bypass switch decides, else auto. Auto on an
    engine without its own reviewer runs ask."""
    if override is not None and type(override) is not bool:
        raise ValueError("bypass_approvals 只能是 true、false 或 null")
    mode_override = normalize_approval_mode(mode_override)
    if mode_override is not None and override is not None and override != (mode_override == "bypass"):
        raise ValueError("approval_mode 与 bypass_approvals 冲突：只传 approval_mode 即可")
    if engine not in APPROVAL_ENGINES:
        return {"approval_mode": None, "approval_mode_override": mode_override,
                "bypass_approvals_override": override, "bypass_approvals": False,
                "approval_source": "not_applicable"}
    if mode_override is not None:
        requested, source = mode_override, "session"
    elif override is not None:
        requested, source = ("bypass" if override else "auto"), "session"
    else:
        requested, source = ("bypass" if profile_bypasses_approvals(profile) else "auto"), "profile"
    mode = "ask" if requested == "auto" and engine not in NATIVE_AUTO_APPROVAL_ENGINES else requested
    return {
        "approval_mode": mode,
        "approval_mode_override": mode_override,
        "bypass_approvals_override": override,
        "bypass_approvals": mode == "bypass",
        "approval_source": source,
    }


def approval_mode_notes(engine: str, policy: Dict[str, Any]) -> List[str]:
    """The launch notes that say which approval mode a session runs in."""
    mode = policy.get("approval_mode")
    if mode == "bypass":
        return [BYPASS_ON_NOTE]
    if mode == "auto":
        return [AUTO_ON_NOTE]
    if mode == "ask" and policy.get("approval_mode_override") == "auto":
        return [AUTO_UNSUPPORTED_NOTE.format(engine=engine)]
    return []


def high_risk_approval_state(engine: Optional[str], bypass: bool) -> Optional[bool]:
    """What the session runs with: True = high-risk approval on, False = bypassed, None = the engine
    has no hub-injected approval (pwsh)."""
    eng = (engine or "").strip().lower()
    if eng not in APPROVAL_ENGINES:
        return None
    return not bypass


def resolve_session_approval_fields(snapshot: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Public launch policy fields; old snapshots keep inheriting the profile on resume."""
    if isinstance(snapshot, str):
        try:
            snapshot = json.loads(snapshot) if snapshot else {}
        except (TypeError, ValueError):
            snapshot = {}
    if not isinstance(snapshot, dict):
        snapshot = {}
    snapshot = snapshot or {}
    bypass = snapshot.get("bypass_approvals") is True
    mode = snapshot.get("approval_mode")
    if mode not in APPROVAL_MODES:
        # Launches from before D13 ran either the ask flags or the bypass flags.
        mode = ("bypass" if bypass else "ask") if snapshot.get("engine") in APPROVAL_ENGINES else None
    return {"approval_mode": mode,
            "approval_mode_override": snapshot.get("approval_mode_override"),
            "bypass_approvals": bypass,
            "bypass_approvals_override": snapshot.get("bypass_approvals_override"),
            "approval_source": snapshot.get("approval_source") or (
                "profile" if snapshot.get("engine") in APPROVAL_ENGINES else "not_applicable")}


def bypass_launch_flags(engine: str, profile_args: Optional[List[str]] = None) -> List[str]:
    """The engine's old full-bypass flag, injected instead of the approval flags when bypassed."""
    eng = (engine or "").strip().lower()
    if eng == "omp":
        return ["--auto-approve"]
    if eng == "kimi":
        return ["--auto"]
    if eng == "codex":
        return ["--dangerously-bypass-approvals-and-sandbox"]
    if eng == "claude":
        return ["--dangerously-skip-permissions"]
    if eng == "agy":
        # The profile's own --settings keys survive; agentMode is the bypass flag's business now.
        settings = _agy_profile_settings(list(profile_args or []))
        settings.pop("agentMode", None)
        extra = ["--settings", json.dumps(settings, ensure_ascii=False, separators=(",", ":"))] if settings else []
        return ["--dangerously-skip-permissions"] + extra
    if eng == "doubao":
        # Mutually exclusive with --permission-mode; apply_approval_flags strips both first.
        return ["--dangerously-bypass-approvals-and-sandbox"]
    return []


def apply_approval_flags(engine: str, args: List[str], bypass: bool = False,
                         mode: Optional[str] = None) -> List[str]:
    """D1/D9/D13: strip every approval/bypass/mode flag, then inject the hub's own at the front for
    `mode` (auto / ask / bypass; without one, `bypass` picks bypass or ask)."""
    mode = mode or ("bypass" if bypass else "ask")
    raw = [str(a) for a in args]
    drop = {idx for idx, _label in _approval_flag_tokens(engine, raw)}
    kept = [a for i, a in enumerate(raw) if i not in drop]
    if mode == "bypass":
        inject = bypass_launch_flags(engine, raw)
    else:
        inject = (mode == "auto" and auto_approval_launch_flags(engine)) or approval_launch_flags(engine, raw)
    return inject + kept


# ── D7: reading the engines' approval prompts and answering them ──────────────────────────────
# What an option of an approval prompt does when chosen. "persist" writes a permanent rule (agy
# option 3 -> settings.json, codex `p` -> ~/.codex/rules/default.rules): the hub never sends it.
APPROVAL_APPROVE_DECISIONS = ("approve", "allow", "allow_once", "approve_once", "yes", "y", "ok", "accept")
APPROVAL_SESSION_DECISIONS = (
    "approve_session", "allow_session", "always", "a", "session",
    "approve_for_this_session", "allow_for_this_session",
)
APPROVAL_DENY_DECISIONS = ("deny", "reject", "no", "n", "cancel")
# omp ignores keys for 500 ms after its prompt opens (research 2026-11-07); the hub waits longer.
OMP_PROMPT_KEY_GUARD_SEC = 0.6
# agy, claude and codex: a deny ends the turn; the feedback is typed as the next message once the
# composer is back.
AGY_DENY_FEEDBACK_DELAY_SEC = 1.2
# codex: the abort of a deny with feedback is held this long for that message (its checked submit
# included); if none arrives, the abort ends the turn as a plain deny does.
CODEX_DENY_FEEDBACK_HOLD_SEC = 30.0
# codex's "Reconnecting..." status line is shown as progress; the hub never interrupts that turn
# (owner decision 2026-11-16, item codex_network_stall).
# A machine record (kimi wire) of a prompt the screen detector already registered and the parent
# already answered is the same prompt if it arrives this soon after the screen registration.
SCREEN_ADOPT_WINDOW_SEC = 20.0
# After an interaction is answered or resolved, the screen detector waits this long before it
# reads prompts again, so the closing prompt still on screen is not registered a second time.
TUI_PROMPT_REDETECT_QUIET_SEC = 2.5
_OPTION_LINE_RE = re.compile(r"^\s*[>❯›▶]?\s*(\d+)\.\s+(.*\S)\s*$")


def classify_approval_label(label: str) -> str:
    """approve_once | approve_session | persist | deny | deny_feedback for one option label."""
    low = (
        str(label or "")
        .strip()
        .lower()
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u02bc", "'")
    )
    if "with feedback" in low or "deny and send" in low:
        return "deny_feedback"
    # Round 3: checked before the deny prefixes, because agy also has deny options that persist
    # (`No, and always deny tool '…' (Persist to settings.json)`); those are never sent either.
    if "persist" in low or "settings.json" in low or low.endswith("(p)"):
        return "persist"
    if low.startswith("no") or low.startswith("reject") or low.startswith("deny") or "cancel" == low:
        # agy's `No, and always deny … in this conversation` is a conversation-wide deny rule, not
        # the plain deny the parent asks for: it is kept apart and not offered.
        if "always deny" in low:
            return "deny_session"
        return "deny"
    if ("for this session" in low or "during this session" in low or "in this conversation" in low
            or "don't ask again for these files" in low):
        return "approve_session"
    if "always" in low or "don't ask again" in low:
        return "persist"
    return "approve_once"


def _normalized_approval_action(action: str, label: str) -> str:
    """The action a row really performs once its never-sent variants are folded in.

    A permanent rule is the owner's call, never a sub-agent approval, so a persisting row is never
    sent as itself: a persisting allow becomes `approve_once`, a persisting deny becomes `deny`
    (round 3). `deny_session` is not offered either; a caller naming it gets a plain deny. Both the
    conflict check and the chosen row go through this one mapping.
    """
    if action == "persist":
        low = str(label or "").strip().lower()
        return "deny" if low.startswith(("no", "deny", "reject")) else "approve_once"
    if action == "deny_session":
        return "deny"
    return action


def _numbered_options(lines: List[str]) -> List[Dict[str, Any]]:
    """The last block of `N. label` lines; a wrapped label's continuation lines are joined to it."""
    blocks: List[List[Dict[str, Any]]] = []
    current: Optional[List[Dict[str, Any]]] = None
    for raw in lines:
        m = _OPTION_LINE_RE.match(raw)
        if m:
            key, label = m.group(1), m.group(2).strip()
            if current is None or key == "1":
                current = []
                blocks.append(current)
            current.append({"key": key, "label": label})
            continue
        stripped = raw.strip()
        # A continuation of the previous label (agy wraps long ones at the screen edge); a blank
        # line or the prompt's own key hint line ends the block.
        if current and stripped and not any(
            h in stripped for h in ("Navigate", "Press enter", "choose", "esc to cancel")
        ):
            current[-1]["label"] = f"{current[-1]['label']} {stripped}"
            continue
        current = None
    return blocks[-1] if blocks else []


def parse_omp_approval_prompt(screen: str) -> Optional[Dict[str, Any]]:
    """omp's tool approval box: `Allow tool: <name>` header, `Approve…` and `Deny` rows (D7).

    Returns {tool, reason, command, options, session_label, deny_label} or None. The optional
    `Approve <subject> for this session` row only shows for plain write-mode prompts, not for
    pattern / critical-pattern prompts.
    """
    lines = str(screen or "").splitlines()
    head = None
    for idx, line in enumerate(lines):
        if "Allow tool:" in line:
            head = idx
    if head is None:
        return None
    tool = lines[head].split("Allow tool:", 1)[1].strip(" ─━│╮╭").strip()
    rows: List[str] = []
    for line in lines[head + 1:]:
        s = line.strip()
        if s.startswith(("├", "╰", "└", "┣", "┗")):
            break
        s = s.strip("│┃║").strip()
        rows.append(s)
    options: List[str] = []
    details: List[str] = []
    selected_index = 0
    for s in rows:
        label = s.lstrip("❯>›").strip()
        if label == "Approve" or label.startswith(("Approve ", "Always Approve")) or label.startswith("Deny"):
            if s[:1] in ("❯", ">", "›"):
                selected_index = len(options)
            options.append(label)
        elif not options and s:
            details.append(s)
    approve = [o for o in options if o.startswith(("Approve", "Always Approve"))]
    deny = [o for o in options if o.startswith("Deny")]
    if not approve or not deny:
        return None
    reason = ""
    command_lines: List[str] = []
    for s in details:
        if s.startswith("Reason:"):
            reason = s.split(":", 1)[1].strip()
        elif s.startswith("Command:"):
            command_lines.append(s.split(":", 1)[1].strip())
        elif command_lines:
            command_lines.append(s)
    session_label = next(
        (o for o in approve if o.startswith("Approve ") and o.endswith("for this session")), None
    )
    return {
        "tool": tool,
        "reason": reason,
        "command": " ".join(command_lines).strip(),
        "details": details,
        "options": options,
        "selected_index": selected_index,
        "session_label": session_label,
        "deny_label": deny[0],
    }


# How long an omp approval box waits for its tool call to reach the transcript watcher before it is
# registered with the box's own text. omp writes the call before it draws the box; the watcher reads
# the transcript every TRANSCRIPT_TAIL_INTERVAL_SEC.
OMP_BOX_CALL_WAIT_SEC = 1.0
# How long an agy command prompt waits for its own transcript record: agy writes the tool call
# before it draws the prompt, and the watcher reads the file every TRANSCRIPT_TAIL_INTERVAL_SEC.
AGY_BOX_CALL_WAIT_SEC = 1.0
# omp's approval events (engine_policies/omp_approval_event_log.ts). omp writes the request just
# before it draws the box, after the call is in its transcript: a request waits this long for the
# box (its option rows) and for the call (the full command) before it is registered without them.
OMP_EVENT_BOX_WAIT_SEC = 1.5
# With the events working, a box on screen that no open request covers is registered from the
# screen only once it has stayed this long (omp stopped sending the events, or one went missing).
OMP_SCREEN_FALLBACK_GRACE_SEC = 3.0
CLIPPED_COMMAND_NOTE = (
    "The command is cut off on the worker's screen and its full text was not found in the "
    "worker's transcript: inspect the session before approving."
)
UNREAD_OMP_BOX_NOTE = (
    "omp asked for approval, but its box could not be read and the call is not in the worker's "
    "transcript yet: inspect the session before approving."
)
# The options offered for an omp approval whose box could not be read (the answer keys still work).
OMP_UNREAD_BOX_OPTIONS = ("Approve", "Deny")


def omp_approval_request_id(call_id: str) -> str:
    """The interaction id of omp's approval request for one tool call (stable across reads)."""
    return "omp-" + hashlib.sha1(str(call_id).encode("utf-8")).hexdigest()[:12]


def screen_command_clipped(command: str) -> bool:
    """A command read off a TUI box that the box cut short (omp: `…` and `[…Nch elided…]`)."""
    return "…" in str(command or "")


def _without_whitespace(text: Any) -> str:
    return "".join(str(text or "").split())


def tool_call_for_approval_box(
    tool: str, screen_command: str, calls: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """The open transcript tool call an approval box asks about, or None.

    The box's command up to its first `…` must start the call's full command; whitespace is
    ignored because the box wraps lines and the parser joins them. A box without a command (edit /
    write boxes show `File:` rows) fits every call of its tool; a call of another tool never fits.
    When the box fits calls with different commands, it is unclear which one asks: None.
    """
    prefix = _without_whitespace(str(screen_command or "").split("…", 1)[0]).removesuffix("[")
    fits = [
        call for call in calls
        if not (tool and call.get("tool_name") and str(call.get("tool_name")) != tool)
        and (not prefix or _without_whitespace(call.get("command")).startswith(prefix))
    ]
    if not fits or len({str(call.get("command") or "") for call in fits}) > 1:
        return None
    return fits[-1]


def agy_transcript_command(screen_command: str, calls: List[Dict[str, Any]]) -> Optional[str]:
    """The full command from agy's transcript when exactly one open call is this prompt's.

    The screen text that is not cut must equal the call's command with whitespace ignored; a cut
    copy must start exactly one open call. Two open calls of one planner response that both fit
    means the record cannot say which one asks, so the screen copy stays.
    """
    screen = str(screen_command or "").strip()
    if not screen:
        return None
    commands = [
        str(call.get("command") or "").strip() for call in calls
        if isinstance(call, dict) and str(call.get("command") or "").strip()
    ]
    if not screen_command_clipped(screen):
        wanted = _without_whitespace(screen)
        exact = [command for command in commands if _without_whitespace(command) == wanted]
        return exact[0] if len({_without_whitespace(c) for c in exact}) == 1 else None
    prefix = _without_whitespace(screen.split("…", 1)[0]).removesuffix("[")
    if not prefix:
        return None
    fits = [command for command in commands if _without_whitespace(command).startswith(prefix)]
    return fits[0] if len({_without_whitespace(c) for c in fits}) == 1 else None


def parse_agy_approval_prompt(screen: str) -> Optional[Dict[str, Any]]:
    """agy's permission prompt (`Run this command?` + numbered Yes/No options, digits act at once).

    The options are read from the screen and mapped by label, so a prompt with another option
    count still gets the right key. Returns {header, reason, command, options:[{key,label,action}]}.
    """
    lines = str(screen or "").splitlines()
    text = "\n".join(lines)
    head = None
    for idx, line in enumerate(lines):
        s = line.strip()
        # Round 3: agy's other prompt questions (its string table): `Allow calling this tool?`
        # (MCP tools not covered by an allow rule, 6 options), `Allow access to this file?`,
        # `Allow creation of this file?`, `Allow sandbox bypass for command execution?`, ...
        if s.startswith(("Run this command?", "Requesting permission for", "Allow access to",
                         "Accept this file edit")) or (s.startswith("Allow ") and s.endswith("?")):
            head = idx
    if head is None:
        # A prompt worded differently (file / URL access, not captured yet): Yes/No options with
        # agy's "esc to cancel" hint, and not its ask_question selector.
        if "esc to cancel" not in text or "Question 1/" in text:
            return None
        head = 0
    opts = _numbered_options(lines[head:])
    if not opts and "Yes, allow" in text and "No, deny" in text:
        # The older two-row prompt without numbers: Enter takes the first row, Down+Enter the second.
        opts = [{"key": "\r", "label": "Yes, allow"}, {"key": "\x1b[B\r", "label": "No, deny"}]
    if not opts:
        return None
    for o in opts:
        o["action"] = classify_approval_label(o["label"])
    if not any(o["action"] == "approve_once" for o in opts) or not any(o["action"] == "deny" for o in opts):
        return None
    reason = ""
    command_lines: List[str] = []
    collecting = False
    for line in lines:
        s = line.strip()
        if s.startswith("Reason:"):
            reason = s.split(":", 1)[1].strip()
        elif s.startswith("Requesting permission for"):
            collecting = True
            command_lines = []
        elif collecting:
            if not s or s.startswith("Run this command?"):
                collecting = False
            else:
                command_lines.append(s)
    header = lines[head].strip() if lines else ""
    command = " ".join(command_lines).strip()
    if not command and header.startswith("Allow ") and header.endswith("?"):
        # The subject of an `Allow …?` prompt is the block between the section's rule line and the
        # question: the MCP tool (`server/tool`) or the file path (captured 2026-11-07, agy2\run6).
        subject: List[str] = []
        for line in reversed(lines[:head]):
            s = line.strip()
            if (s and set(s) <= set("─━-═")) or len(subject) >= 4:
                break
            if s:
                subject.insert(0, s)
        command = " ".join(subject).strip()
    return {
        "header": header,
        "reason": reason,
        "command": command,
        "options": opts,
    }


# A line that ends the `$ <command>` block of an approval prompt (besides a blank line or the first
# numbered option): the prompt's own field labels and key hints.
_PROMPT_FIELD_PREFIXES = (
    "Reason:", "Environment:", "Destination:", "Description:", "cwd:", "Dangerous:",
    "Press enter", "Run this command?", "Would you like",
)


def _dollar_command(lines: List[str]) -> str:
    """The command of the first `$ <command>` line, with its wrapped continuation lines joined.

    A long command wraps on screen (live check 2026-11-07: codex cut `Remove-Item … -LiteralPath`
    from its target on the next line); the continuation runs up to a blank line, the first numbered
    option, or the prompt's next field. The TUIs wrap at word boundaries, so the pieces are joined
    with one space.
    """
    parts: List[str] = []
    for raw in lines:
        s = raw.strip().strip("│┃║").strip()
        if not parts:
            if s.startswith("$ "):
                parts.append(s[2:].strip())
            continue
        if not s or _OPTION_LINE_RE.match(s) or s.startswith(_PROMPT_FIELD_PREFIXES):
            break
        parts.append(s)
    return " ".join(p for p in parts if p).strip()


_CODEX_SHORTCUT_RE = re.compile(r"\(([A-Za-z]+)\)\s*$")


def _codex_option_action(label: str, shortcut: str) -> str:
    """What a codex option does, by its shortcut key read from the screen: y once, p (command
    prompt: permanent allow rule for the command prefix) and a (edit prompt: these files) are the
    prompt's "don't ask again" choice, esc / n deny."""
    key = (shortcut or "").lower()
    if key == "y":
        return "approve_once"
    if key in ("p", "a"):
        return "approve_session"
    if key in ("esc", "n"):
        return "deny"
    return classify_approval_label(label)


def parse_codex_approval_prompt(screen: str) -> Optional[Dict[str, Any]]:
    """codex's approval modal: a command prompt or an edit prompt, with its numbered options.

    Each option carries the shortcut key shown at the end of its label (`(y)`, `(p)`, `(a)`,
    `(esc)`); session_key is the shortcut of the prompt's "don't ask again" option as read from the
    screen (`p` on command prompts, `a` on edit prompts), or "" when the screen shows none.
    """
    text = str(screen or "")
    # MCP approvals use the native selector rather than the command/edit y/n shortcuts.
    mcp_header = re.search(r'Allow the\s+(.+?)\s+MCP server to run tool\s+"([^"]+)"\?', text, re.DOTALL)
    if mcp_header:
        body = text[mcp_header.end():]
        opts = _numbered_options(body.splitlines())
        for option in opts:
            label = option["label"].strip().lower()
            option["action"] = "deny" if label.startswith("cancel") else (
                "approve_once" if label.startswith("allow") else "unknown"
            )
        # Require a complete modal, not an echoed task or a partially drawn title.
        if {o["action"] for o in opts} >= {"approve_once", "deny"} and "enter to submit" in body.lower():
            arguments = re.split(r"(?m)^\s*[›>]?\s*\d+\.\s", body, maxsplit=1)[0].strip()
            return {"prompt_kind": "mcp", "header": " ".join(mcp_header.group(0).split()),
                    "server": " ".join(mcp_header.group(1).split()), "tool": mcp_header.group(2),
                    "arguments": arguments, "options": opts, "session_key": ""}
        return None
    if "Would you like to run the following command?" in text:
        kind, marker = "command", "Would you like to run the following command?"
    elif "Would you like to make the following edits?" in text:
        kind, marker = "edit", "Would you like to make the following edits?"
    else:
        return None
    lines = text.splitlines()
    head = max(i for i, line in enumerate(lines) if marker in line)
    opts = _numbered_options(lines[head + 1:])
    session_key = ""
    for o in opts:
        m = _CODEX_SHORTCUT_RE.search(o["label"])
        o["shortcut"] = m.group(1).lower() if m else ""
        o["action"] = _codex_option_action(o["label"], o["shortcut"])
        if o["action"] == "approve_session" and o["shortcut"] in ("p", "a") and not session_key:
            session_key = o["shortcut"]
    reason_parts: List[str] = []
    destination = ""
    in_reason = False
    for line in lines[head + 1:]:
        s = line.strip()
        if s.startswith("Reason:"):
            reason_parts = [s.split(":", 1)[1].strip()]
            in_reason = True
            continue
        if in_reason:
            # A long reason wraps like a long command does.
            if s and not s.startswith("$ ") and not _OPTION_LINE_RE.match(s) \
                    and not s.startswith(_PROMPT_FIELD_PREFIXES):
                reason_parts.append(s)
                continue
            in_reason = False
        if s.startswith("Destination:"):
            destination = s.split(":", 1)[1].strip()
    reason = " ".join(p for p in reason_parts if p).strip()
    command = _dollar_command(lines[head + 1:])
    return {"prompt_kind": kind, "reason": reason, "command": command,
            "destination": destination, "options": opts, "session_key": session_key}


_TRUST_FOLDER_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|/|\\\\)")


def parse_codex_trust_prompt(screen: str) -> Optional[Dict[str, Any]]:
    """Codex 0.169.0's folder-trust page ("Folder access" / "Trust this folder?") and its options.

    Returns {prompt_kind:"trust", header, folder, options:[{key,label,action}], option_actions,
    footer} or None. `action` is "approve_once" for the trust/continue row ("1. Trust and continue",
    Enter) and "deny" for the back row ("2. Back to Agent Command Center", Esc). The question may be
    wrapped across rows on a narrow terminal; the option block ends at the footer hint.
    """
    text = str(screen or "")
    title = "Folder access" if "Folder access" in text else (
        "Trust this folder?" if TUI_TRUST_FOLDER_RE.search(text) else ""
    )
    if not title:
        return None
    lines = text.splitlines()
    head = next(
        (i for i, line in enumerate(lines)
         if "Folder access" in line or TUI_TRUST_FOLDER_RE.search(line)),
        0,
    )
    body: List[str] = []
    footer = ""
    for raw in lines[head + 1:]:
        stripped = raw.strip()
        low = stripped.lower()
        if "enter continue" in low or ("esc" in low and "back" in low):
            footer = " ".join(stripped.split())
            break
        body.append(raw)
    options: List[Dict[str, Any]] = []
    for opt in _numbered_options(body):
        label = opt["label"].strip()
        low = label.lower()
        if any(word in low for word in ("back", "cancel", "exit", "quit")) or low.startswith("no"):
            action = "deny"
        elif "trust" in low or "continue" in low:
            action = "approve_once"
        else:
            action = "unknown"
        options.append({"key": opt["key"], "label": label, "action": action})
    if not options:
        options = [
            {"key": "1", "label": "Trust and continue", "action": "approve_once"},
            {"key": "2", "label": "Back to Agent Command Center", "action": "deny"},
        ]
    folder = ""
    for raw in body:
        stripped = raw.strip().strip("│┃║").strip()
        if stripped and _TRUST_FOLDER_PATH_RE.match(stripped):
            folder = stripped
            break
    return {
        "prompt_kind": "trust",
        "header": title,
        "folder": folder,
        "options": options,
        "option_actions": [opt["action"] for opt in options],
        "footer": footer,
    }


_CODEX_RECONNECT_STATUS = "Reconnecting..."


def codex_reconnect_detail(screen: str) -> Optional[str]:
    """The detail under codex's "Reconnecting..." status line: None when the line is not drawn.

    Both forms carry the same status line ("Reconnecting... waiting for network (9m 05s ...)" and
    "Reconnecting... 2/5"); the connection detail is the first `└` row under it, not the `└ Tip:`
    row that follows. The line is part of the raw screen text; the sanitized console lines drop it.
    """
    lines = str(screen or "").splitlines()
    index = None
    for i, line in enumerate(lines):
        if _CODEX_RECONNECT_STATUS in line:
            index = i
    if index is None:
        return None
    for line in lines[index + 1:index + 6]:
        stripped = line.strip()
        if "└" not in stripped:
            continue
        detail = stripped.split("└", 1)[1].strip()
        if not detail or detail.lower().startswith("tip:"):
            continue
        return detail
    return ""


def kimi_panel_command(screen: str) -> str:
    """The `$ <command>` of kimi's approval panel, wrapped lines joined (empty when there is none)."""
    return _dollar_command(str(screen or "").splitlines())


_CLAUDE_APPROVAL_HEADERS = (
    "Do you want to proceed?",
    "Do you want to make this edit",
    "Do you want to create",
    "Do you want to overwrite",
    "Do you want to delete",
    "Do you want to run",
    "Do you want to allow",
)
_CLAUDE_SOLID_RULE_CHARS = set("─━-═╭╮╰╯┌┐└┘")
_CLAUDE_DASHED_RULE_CHARS = set("╌╍┄┅┈┉")
_CLAUDE_ALL_RULE_CHARS = _CLAUDE_SOLID_RULE_CHARS | _CLAUDE_DASHED_RULE_CHARS
_CLAUDE_TOOL_TITLES = (
    "powershell command",
    "bash command",
    "command",
    "edit file",
    "create file",
    "tool use",
)
_CLAUDE_REASON_PREFIXES = (
    "permission rule ",
    "command contains ",
    "command invokes ",
    "this command ",
)


def parse_claude_approval_prompt(screen: str) -> Optional[Dict[str, Any]]:
    """Claude Code's permission prompt (`Do you want to proceed?` + numbered options, digits act at once).

    Returns {header, reason, command, options:[{key,label,action,persists?}]} or None.
    """
    lines = str(screen or "").splitlines()
    head = None
    for idx, line in enumerate(lines):
        s = line.strip().strip("│┃║").strip()
        if any(s.startswith(h) for h in _CLAUDE_APPROVAL_HEADERS):
            head = idx
    if head is None:
        return None
    body_after_head: List[str] = []
    for raw in lines[head + 1:]:
        s = raw.strip()
        if (
            s.startswith(("╰", "└", "┗", "Esc to cancel", "esc to cancel"))
            or "Tab to amend" in s
            or (s and set(s) <= _CLAUDE_ALL_RULE_CHARS)
        ):
            break
        body_after_head.append(s.strip("│┃║").strip())
    opts = _numbered_options(body_after_head)
    for o in opts:
        low_lbl = o["label"].lower()
        if "tell claude what to do differently" in low_lbl and not low_lbl.startswith("no"):
            o["action"] = "deny"
        else:
            act = classify_approval_label(o["label"])
            if act == "persist":
                # M4: Claude Code's option 2 (`Yes, and don't ask again for: <cmd>`) is its session/local
                # allow choice (writes to `.claude/settings.local.json`), analogous to codex's `p`.
                o["action"] = "approve_session"
                o["persists"] = True
            else:
                o["action"] = act

    # N1: tolerate partially rendered / clipped option lists when the header is already visible
    # (e.g. a 6-line wrapped option 2 pushes `3. No` onto the footer row on a 36-row terminal, or
    # cursor redraws overwrite `1. Yes` leaving only `2. No`).
    if not opts:
        opts = [
            {"key": "1", "label": "Yes", "action": "approve_once"},
            {"key": "2", "label": "No", "action": "deny"},
        ]
    else:
        if not any(o["action"] == "approve_once" for o in opts):
            has_key_3 = any(str(o.get("key")) == "3" for o in opts)
            has_key_2 = any(str(o.get("key")) == "2" for o in opts)
            if has_key_3 and not has_key_2:
                opts.insert(0, {
                    "key": "2",
                    "label": "Yes, and don't ask again",
                    "action": "approve_session",
                    "persists": True,
                })
            opts.insert(0, {"key": "1", "label": "Yes", "action": "approve_once"})
        if not any(o["action"] in ("deny", "deny_feedback") for o in opts):
            numeric_keys = [int(o["key"]) for o in opts if str(o.get("key", "")).isdigit()]
            next_key = str((max(numeric_keys) if numeric_keys else len(opts)) + 1)
            opts.append({"key": next_key, "label": "No", "action": "deny"})

    header = lines[head].strip().strip("│┃║").strip()
    box_top: Optional[int] = None
    for idx in range(head - 1, -1, -1):
        s = lines[idx].strip()
        if s and set(s) <= _CLAUDE_SOLID_RULE_CHARS:
            box_top = idx
            break

    region = lines[(box_top + 1 if box_top is not None else max(0, head - 22)):head]
    sections: List[List[str]] = [[]]
    for raw in region:
        s_raw = raw.strip()
        if s_raw and set(s_raw) <= _CLAUDE_DASHED_RULE_CHARS:
            sections.append([])
            continue
        s = s_raw.strip("│┃║").strip()
        if not s or s.startswith("/permissions to update rules"):
            continue
        if s.lower() in _CLAUDE_TOOL_TITLES:
            continue
        sections[-1].append(s)

    command = ""
    reason = ""
    non_empty_secs = [sec for sec in sections if sec]
    if len(sections) >= 3:
        cmd_sec = sections[1]
        reason_sec = [ln for sec in sections[2:] for ln in sec]
        command = " ".join(cmd_sec).strip()
        reason = " ".join(reason_sec).strip()
    elif len(sections) == 2 and sections[1]:
        cmd_parts: List[str] = []
        reason_parts: List[str] = []
        in_reason = False
        for ln in sections[1]:
            if not in_reason and ln.lower().startswith(_CLAUDE_REASON_PREFIXES):
                in_reason = True
            if in_reason:
                reason_parts.append(ln)
            else:
                cmd_parts.append(ln)
        command = " ".join(cmd_parts).strip()
        reason = " ".join(reason_parts).strip()
    elif non_empty_secs:
        command = " ".join(non_empty_secs[-1]).strip()

    if not command:
        command = _dollar_command(lines[:head])
    return {
        "header": header,
        "reason": reason,
        "command": command,
        "options": opts,
    }


def _collapsed(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _one_line(text: Optional[str]) -> str:
    """Feedback typed into an approval prompt: a line break there would press Enter too early."""
    return re.sub(r"[\r\n]+", " ", str(text or "")).strip()


def _doubao_text_answer(text: Optional[str]) -> str:
    """One sanitized line for a Doubao card's text row.

    Every C0 byte and DEL becomes a space: `\\x13` would submit the card and `\\x1b` would skip it,
    so neither (nor a newline) may ride along inside the parent's text.
    """
    return re.sub(r"[\x00-\x1f\x7f]", " ", _one_line(text)).strip()


OSC_TERMINAL_REPLY_RE = re.compile(r"\x1b\](?:4;\d+|1[0-9]|52|1[01]\d);[^\x07\x1b]*(?:\x07|\x1b\\)")
NPM_CMD_SHIM_JS_RE = re.compile(r'"%(?:~dp0|dp0%)\\([^"]+?\.m?c?js)"\s+%\*', re.IGNORECASE)


def strip_osc_terminal_replies(text: str) -> str:
    """Removes automatic xterm OSC color/selection replies from browser-forwarded input."""
    if not text or "\x1b]" not in text:
        return text
    return OSC_TERMINAL_REPLY_RE.sub("", text)


def unwrap_windows_cmd_shim(
    command: str,
    args: List[str],
    env: Optional[Dict[str, str]] = None,
) -> List[str]:
    """Unwraps Windows npm .cmd/.bat shims (e.g. codex.cmd) into direct [node.exe, script.js, *args].

    When a .cmd/.bat file is spawned, Windows wraps it in `cmd.exe /c ...`, whose `%*` batch
    expansion truncates multiline arguments at the first `\\n` (losing everything after line 1 of a
    multiline task and its passive Hub session marker). Launching `node.exe` directly
    bypasses `cmd.exe /c` so `CreateProcessW` preserves newlines verbatim. For non-npm .cmd/.bat
    scripts that cannot be unwrapped, newlines in arguments are collapsed to spaces so `cmd.exe`
    never drops trailing lines.
    """
    cmd_str = str(command or "").strip()
    arg_list = [str(a) for a in (args or [])]
    if os.name != "nt" or not cmd_str:
        return [cmd_str] + arg_list

    path_env = (env or os.environ).get("PATH", os.defpath)
    resolved = cmd_str
    if not os.path.isabs(resolved) or not os.path.exists(resolved):
        found = shutil.which(resolved, path=path_env)
        if found:
            resolved = found

    suffix = Path(resolved).suffix.lower()
    if suffix not in (".cmd", ".bat"):
        return [cmd_str] + arg_list

    cmd_path = Path(resolved)
    if cmd_path.is_file():
        try:
            content = cmd_path.read_text(encoding="utf-8", errors="replace")
            m = NPM_CMD_SHIM_JS_RE.search(content)
            if m:
                rel_js = m.group(1).replace("\\", os.sep)
                script_path = (cmd_path.parent / rel_js).resolve()
                local_node = cmd_path.parent / "node.exe"
                node_exe = (
                    str(local_node)
                    if local_node.is_file()
                    else (shutil.which("node.exe", path=path_env) or shutil.which("node", path=path_env))
                )
                if node_exe and script_path.is_file():
                    return [str(node_exe), str(script_path)] + arg_list
        except OSError:
            pass

    safe_args = [re.sub(r"[\r\n]+", " ", a) for a in arg_list]
    return [cmd_str] + safe_args


class TuiWriterClaim:
    """K6 (fix 9c): one writer's place in a session's TuiWriterQueue."""

    def __init__(self, queue: "TuiWriterQueue", ahead: Optional["TuiWriterClaim"], mode: str):
        self.queue = queue
        self.ahead = ahead
        self.behind: Optional["TuiWriterClaim"] = None
        self.mode = mode
        self.released = False
        self.done = asyncio.Event()
        if ahead is not None:
            ahead.behind = self

    @property
    def first(self) -> bool:
        """Nobody ahead of this claim is still typing, so it may type now."""
        return self.ahead is None or self.ahead.done.is_set()

    async def wait_turn(self) -> None:
        while not self.first:
            await self.ahead.done.wait()

    def release(self) -> None:
        """Ends this writer's turn. A claim released before its turn came (its wait was cancelled)
        hands the turn on only once the writers ahead of it are done, so the order always holds."""
        self.released = True
        claim: Optional[TuiWriterClaim] = self
        while claim is not None and claim.released and claim.first and not claim.done.is_set():
            claim.done.set()
            claim.ahead = None
            claim.queue._open.discard(claim)
            claim = claim.behind


class TuiWriterQueue:
    """K6 (fix 9c): one writer at a time types into a session's TUI, in the order they arrived.

    The startup text and every live message with an Enter go through it, so two back-to-back
    messages (or a message sent while the startup text is still waiting for readiness) can never
    interleave their keystrokes. claim() is synchronous, so deliver_parent_message (not a coroutine)
    takes its place in line at once and, when nobody is ahead, may type right away.
    """

    def __init__(self) -> None:
        self._tail: Optional[TuiWriterClaim] = None
        self._open: Set[TuiWriterClaim] = set()

    def claim(self, mode: str) -> TuiWriterClaim:
        ahead = self._tail if self._tail is not None and not self._tail.done.is_set() else None
        claim = TuiWriterClaim(self, ahead, mode)
        self._tail = claim
        self._open.add(claim)
        return claim

    def busy(self, mode: Optional[str] = None) -> bool:
        """A writer (of this mode) holds or waits for the TUI."""
        return any(mode is None or c.mode == mode for c in self._open)


class CoreCallRefused(KeyError):
    """A queued request's worker refused to enter the core: the hub no longer owns the id (r4 #5).

    It is a `KeyError` because that is the core's own answer for an id it does not have, so the
    seam's callers already treat it as "nothing to do"; the hub only logs it at debug level.
    """


class AgentSession:
    """Represents a single managed Sub-Agent session (TUI via ConPTY, Web GUI, or Win32 Desktop GUI)."""

    def __init__(
        self,
        session_id: str,
        profile_id: str,
        profile_name: str,
        kind: str,
        title: str,
        cwd: str,
        command: str,
        args: List[str],
        cols: int = 120,
        rows: int = 36,
        # The hub's one Core (§5.1); tests pass a fake of its calls instead.
        core: Optional[Core] = None,
        # A7: the callback carries the session object, so an exit of an object a resume already
        # replaced can never be mistaken for the live session's own exit.
        on_exit_cb: Optional[Callable[["AgentSession", Optional[int]], None]] = None,
        on_tui_tool_cb: Optional[Callable[[str, str, str], None]] = None,
    ):
        self.session_id = session_id
        self.core = core
        # Parent-facing protocol identity.  It is opaque to callers except as a correlation value.
        self.turn_id = f"turn-{uuid.uuid4().hex[:12]}"
        self.wait_handle: Optional[str] = None
        self.profile_id = profile_id
        self.profile_name = profile_name
        self.kind = kind  # "tui"
        self.title = title
        self.cwd = cwd
        self.command = command
        self.args = args
        self.on_exit_cb = on_exit_cb
        self.on_tui_tool_cb = on_tui_tool_cb

        self.cols = cols
        self.rows = rows
        self.created_at = time.time()
        # Q2: the moment the child process really starts; transcript ownership is measured from here,
        # not from the hub's bookkeeping time of create_session.
        self.spawned_at: Optional[float] = None
        self.last_output_at = time.time()
        self.ended_at: Optional[float] = None
        self.status = "starting"  # starting | running | waiting_parent | completed | exited | terminated
        self.exit_code: Optional[int] = None
        # V-5: set by terminate(); the PTY reader must not report a second lifecycle event for it.
        self.terminated_by_user: bool = False
        # R2: set by a resume's `_end_predecessor`. The death it causes is a hand-over, so an
        # object that already ended keeps that end state and is not announced as crashed.
        self.superseded: bool = False
        # Doubao auto-recovery: the death record already read, so `_finish_read` knows which status
        # (starting / running / waiting_parent) the session really had before it died; the recovery
        # eligibility check reads this, never the end state `_finish_read` writes afterwards.
        self._status_before_death: Optional[str] = None
        # Doubao auto-recovery: this object's turn was handed to a recovered successor, so a late
        # death record must not mutate its status or schedule a second recovery.
        self._recovery_abandoned: bool = False
        # Doubao auto-recovery: the `auth_unavailable` row the watcher read off this session's screen
        # (and when), which the exit path uses as its link-loss evidence.
        self._doubao_link_loss: Optional[Dict[str, Any]] = None
        self._doubao_link_loss_at: Optional[float] = None
        self._doubao_link_loss_killed: bool = False
        # B9: the initial task, never overwritten by follow-up messages or by status text.
        self.last_task: str = ""

        # Rich Telemetry & Lifecycle State
        self.step_count: int = 0
        self.current_activity: str = "Initializing session..."
        self.final_response: Optional[str] = None
        self.final_response_source: Optional[str] = None
        # D2: True while the stored answer belongs to the turn that ended (set by begin_new_turn on
        # a resume and on a follow-up). The next turn's first source overwrites it whatever its rank.
        self.final_response_from_previous_turn: bool = False
        self.files_changed: List[str] = []
        self.pending_question_id: Optional[str] = None
        self.pending_interaction: Optional[Dict[str, Any]] = None
        self._responded_request_ids: Dict[str, Dict[str, Any]] = {}
        self.engine: str = "generic"
        self.transcript_path: Optional[Path] = None
        # K3 (fix 9): user messages the transcript watcher has read from this session's transcript
        # (a counter and the newest text), so a typed submit can be proved by the transcript itself.
        self.transcript_user_seq: int = 0
        self.transcript_user_text: str = ""
        self.effective_model: Optional[str] = None
        self.effective_thinking_level: Optional[str] = None
        self._context_tracker: Optional[ContextWindowTracker] = None

        # Archive spec §3: everything the final record needs in order to view and revive this session.
        self.end_reason: Optional[str] = None
        self.archived_at: Optional[float] = None
        self.last_screen: str = ""
        self.profile_snapshot: Dict[str, Any] = {}
        # Round 2: the Chinese notes of the launch this object ran (resolve_launch / resume).
        self.launch_notes: List[str] = []
        self.conversation_ref: Dict[str, Any] = {}
        self.resume_count: int = 0
        self.last_resumed_at: Optional[float] = None
        self.resumable: Optional[bool] = None
        self.resume_block_reason: Optional[str] = None
        # Resume (§5.3): attach the watcher to the known conversation and tail only what is new.
        self.resume_attach: bool = False
        self.attach_offset: Optional[int] = None
        self.completion_reported: bool = False
        # The ended turn's outcome as the parent sees it: None for an ordinary answer, "error" or
        # "aborted" for a turn that ended without one (from the turn_completed event's data.outcome;
        # begin_new_turn clears it). `last_turn_error` is {kind, retryable, message}.
        self.last_turn_outcome: Optional[str] = None
        self.last_turn_error: Optional[Dict[str, Any]] = None
        # This turn's live messages the worker never read (the wait_inbox undelivered_entry shape),
        # listed in the turn's done result; begin_new_turn clears it. Kept in memory only: the
        # undelivered wake itself is durable in the wait inbox.
        self.undelivered_messages: List[Dict[str, Any]] = []
        # codex: a continuous "Reconnecting..." status line while the turn is running (see
        # _watch_codex_network_stall): {"detail"}. Shown as progress; never interrupted.
        self._codex_reconnect: Optional[Dict[str, Any]] = None
        # A one-shot engine error whose turn end was refused (an interaction awaited the parent):
        # (engine_label, info, extra_data). The record is already consumed, so the screen poll
        # retries it; begin_new_turn and every turn end clear it (see _end_or_hold_engine_error).
        self._pending_engine_error: Optional[
            Tuple[str, Dict[str, Any], Optional[Dict[str, Any]]]
        ] = None
        # omp: the monotonic moment its live screen last showed work while an error row was the
        # file's last record. The tail watcher and the tail sweep BOTH read and update this one
        # mark and hold the error turn open for a full quiet window from it, so neither path can
        # end the turn on an older clock after the other saw omp retrying.
        self._omp_error_busy_at: Optional[float] = None
        # A10: the real outcome of typing a startup/resume text into the TUI (never guessed).
        # K8 (fix 9d): every record set here is also kept in recent_injections (see the property).
        self._recent_injections: List[Dict[str, Any]] = []
        self.last_injection = None
        # Doubao auto-recovery (P0-1): the id of the turn whose own first text was really submitted
        # (its Enter proved). Submission state is per TURN, not read off the latest injection record:
        # a `send_to_subagent` follow-up later turns `last_injection.mode` into "parent_message", and
        # a recovery of that turn must continue it, never replay turn 1's `initial_prompt`.
        self._turn_submitted_for_turn_id: Optional[str] = None
        # K6 (fix 9c): the startup text and the live messages type into the TUI one at a time.
        self.tui_writer = TuiWriterQueue()
        # A failed/unchecked draft must be explicitly cleared before another message is typed.
        self._tui_draft_pending: Optional[Dict[str, Any]] = None
        self._scrollback_written_at: float = 0.0
        self._scrollback_rev_written: int = -1
        self._seen_tui_tool_lines: Set[str] = set()
        self._seen_tui_prompt_signatures: Set[str] = set()
        # Codex folder-trust page: the startup watcher owns auto-answering it only while it is
        # alive (`_startup_watch_active` before `_startup_watch_until`); once it gives up, the flag
        # lets the screen poll register the page as an approval for the parent instead.
        self._startup_watch_active: bool = False
        self._startup_watch_until: float = 0.0
        # The startup task (fresh spawn or resume) has not yet submitted its text. Turn-end
        # watchers hold completion while it is set, so a resumed screen replaying the previous
        # answer or an `--export` row from an earlier turn can never end the new turn.
        self._startup_inject_pending: bool = False
        # doubao: how many `--export` rows are known to predate the current turn. A resumed
        # session seeds it from the cloud view (see `_watch_doubao_session`); every turn that
        # completes from the trajectory or the screen adds one, so a row is only accepted when
        # the export grew past it. `_doubao_export_baseline_known` says the count is real (the
        # seeding call succeeded), not just the default 0 of a session that never exported.
        self._doubao_export_rows: int = 0
        self._doubao_export_baseline_known: bool = False
        # doubao cards: transient observations keyed by request id, never persisted into the
        # interaction's metadata (a stale value there would follow the card into the archive and
        # into a replacement card's dict). `absent_since` is when the card last failed to draw,
        # `replaced_count` counts consecutive different-card observations, `unconfirmed_since` is
        # when an answer was sent without native confirmation (the escape hatch in
        # `_refresh_doubao_prompt_state`).
        self._doubao_absent_since: Dict[str, float] = {}
        self._doubao_replaced_count: Dict[str, int] = {}
        self._doubao_unconfirmed_since: Dict[str, float] = {}
        self.trust_auto_dismiss_exhausted: bool = False
        # D7: the last screen-detected interaction no machine record has adopted yet, and the
        # moment until which the screen detector leaves a just-answered prompt alone.
        self._unadopted_screen_interaction: Optional[Dict[str, Any]] = None
        self._prompt_quiet_until: float = 0.0
        self._inflight_transcript_tool: Optional[Dict[str, Any]] = None
        # agy: every tool call of the current planner response; an approval prompt must fit one.
        self._agy_response_tools: List[Dict[str, Any]] = []
        # omp runs tool calls side by side: every started call without a result yet, by call id.
        self._open_transcript_tools: Dict[str, Dict[str, Any]] = {}
        # Byte offset past the last turn end this session accounted for (the watcher or the
        # turn-end sweep). The sweep only completes a turn whose end row starts after it.
        self._native_turn_end_offset: int = 0
        # omp's approval events: read offset; requests not resolved yet, by call id (in order); set
        # once the log shows the extension loaded; when a box no request covers was first seen.
        self._omp_approval_offset: int = 0
        self._omp_open_approvals: Dict[str, Dict[str, Any]] = {}
        self._omp_approval_events_live: bool = False
        self._omp_uncovered_box_since: float = 0.0
        self._claude_hook_offset: int = 0
        self._kimi_wire_interaction_offset: int = 0

        # The terminal core owns the PTY, the parser, the screen and the raw ring (§5.2). What the
        # hub keeps is the last drain record's counters: liveness, the exit code, when the last byte
        # arrived and the two revisions, so a seam read that only asks "did it change" costs no call.
        self._pid: Optional[int] = None
        self._alive: bool = False
        self._raw_rev: int = 0
        self._screen_rev: int = 0
        # The row count the generic watch was registered with, so a resize can refresh it (F12).
        self._watched_rows: Optional[int] = None
        # The death record's `crashed` (a reader panic): a crash even when no code came with it (F1).
        self._died_crashed: bool = False
        # The archived scrollback the next spawn starts its ring with (A1), consumed once.
        self._seed_history: Optional[str] = None

        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def status(self) -> str:
        return self._status

    @status.setter
    def status(self, value: str) -> None:
        # Measure completed/ended inactivity, never terminal output silence or status polling.
        # Repeated completion observations must not postpone cleanup. A new turn resets it.
        if value in INACTIVE_SESSION_STATUSES:
            if getattr(self, "_status", None) not in INACTIVE_SESSION_STATUSES:
                self._inactive_since = time.monotonic()
        else:
            self._inactive_since = None
        self._status = value

    def emit_virtual_ansi(self, data: str):
        """`feed` (§5.2): hub-written lines into the session's screen and raw ring.

        The bytes bypass the TUI on purpose (a resumed banner, an exit note): a native TUI repaints
        differences against its own screen, so hub text must not depend on what it draws next.
        """
        if not data:
            return
        self._core().feed(self.session_id, data)
        self.last_output_at = time.time()

    def set_final_response(self, text: Optional[str], source: str):
        text = (text or "").strip()
        if not text:
            return
        new_prio = FINAL_SOURCE_PRIORITY.get(source, 1)
        if self.final_response_from_previous_turn:
            # D2: the previous turn's answer is kept only until this turn writes one. The new turn's
            # first source wins whatever its rank, so an old report_complete_mcp can no longer
            # outrank the turn that is running now; the flag clears with that first write.
            self.final_response = text
            self.final_response_source = source
            self.final_response_from_previous_turn = False
        else:
            # Within one turn the source priority stays exactly as the K4 table defines it.
            cur_prio = FINAL_SOURCE_PRIORITY.get(self.final_response_source, 0)
            if new_prio >= cur_prio:
                self.final_response = text
                self.final_response_source = source
        # Spec §1.4: "reported completion" is what separates a clean exit from an abnormal one.
        if str(source) in ("report_complete_mcp", "codex_task_complete"):
            self.completion_reported = True

    def _core(self) -> Core:
        """The hub's one Core (§5.1). A session without one is a bug: there is no PTY fallback."""
        if self.core is None:
            raise RuntimeError(f"session {self.session_id} has no terminal core")
        return self.core

    def _spawn_flags(self) -> Dict[str, Any]:
        """§5.2's `flags`: the strips, the ring's caps and the screen's 3000 history rows.

        W8's ESC[3J strip is on only for a resumed session (omp repaints on start and would erase the
        archived lines the pane is meant to keep); the OSC colour-query strip is always on.
        """
        return {
            "strip_esc3j_on_output": self.resume_count > 0,
            "strip_osc_color_queries": True,
            "history_rows": TERMINAL_HISTORY_ROWS,
            "raw_cap_bytes": RESUME_SCROLLBACK_MAX_BYTES,
            "raw_slack_bytes": HISTORY_TRIM_SLACK_BYTES,
            # The core's job policy: a Doubao CLI keeps supervising a shared service the whole hub
            # uses, so killing it (`kill_tree`) would take that service down with one session; it
            # is killed as a client only. Every other engine kills its whole tree (D: a child
            # `npx` an agent started must not outlive it). The old core ignores this unknown key,
            # so a hub seamed to an older core keeps its previous behaviour.
            "job_policy": "client_only" if (self.engine or "").strip().lower() == "doubao"
            else "kill_tree",
        }

    def _wants_tool_line_scan(self) -> bool:
        """Only a generic terminal has no native transcript watcher (design §4, §5.6)."""
        return (self.engine or "").strip().lower() not in ("claude", "codex", "omp", "kimi", "agy")

    def start_pty(
        self,
        loop: asyncio.AbstractEventLoop,
        env_overrides: Optional[Dict[str, str]] = None,
        ws_prefix: Optional[str] = None,
    ):
        """`spawn` (§5.2): the hub assembles argv and env, the core owns the process from here.

        `seed_history` is the archived scrollback a resume replays before the first byte and
        `ws_prefix` is the resume separator for the sockets already attached to the id; both land
        inside the core's spawn, so neither depends on Python's timing after it.
        """
        self._loop = loop
        env = os.environ.copy()
        # Prevent broken host PYTHONHOME from poisoning child agent shells (e.g. `py -3` inside Codex).
        env.pop("PYTHONHOME", None)
        env["TERM"] = "xterm-256color"
        env["COLORTERM"] = "truecolor"
        if env_overrides:
            env.update(env_overrides)

        # `cmd-shim-stays-python`: argv preparation is the hub's, once per spawn, off the output path.
        cmd_list = unwrap_windows_cmd_shim(self.command, list(self.args), env=env)
        # Q2: immediately before the process is spawned, so a transcript created at (or after) this
        # instant can be this session's and nothing older can.
        self.spawned_at = time.time()
        reply = self._core().spawn(
            self.session_id,
            cmd_list,
            cwd=self.cwd,
            env=env,
            cols=max(20, int(self.cols)),
            rows=max(5, int(self.rows)),
            flags=self._spawn_flags(),
            seed_history=self._seed_history,
            ws_prefix=ws_prefix,
        )
        self._seed_history = None
        self._pid = int(reply.get("pid") or 0) or None
        self._alive = True
        self.status = "running"
        self.current_activity = "Interactive session running"
        self.last_output_at = time.time()
        self._watch_rows()

    def _watch_rows(self, guard: Optional[Callable[[], None]] = None) -> None:
        """§5.6: the generic tool-line scan is a watched snapshot, bounded by its interval.

        The row count is the one the pane shows now, so a resize re-watches with it (F12): rows
        that only became visible after the pane grew are part of the next `screen_text`. `guard` is
        the resize consumer's worker-side check (r4 #5), so a re-watch for an id the hub dropped
        never reaches the core.
        """
        if not self._wants_tool_line_scan():
            self._watched_rows = None
            return
        rows = max(5, int(self.rows))
        try:
            if guard is not None:
                guard()
            self._core().watch_screen(
                self.session_id,
                max_lines=rows,
                interval_ms=TOOL_LINE_SCAN_INTERVAL_MS,
            )
            self._watched_rows = rows
        except Exception:
            # A refused call (r4 #5) and a failed watch are the same thing here: no watched rows.
            self._watched_rows = None

    def _finish_read(self, exit_code: Optional[int], crashed: bool = False) -> None:
        """The exit path, run from the drain handler that saw the death record (§5.3).

        It is `_finish_read`'s body unchanged: the named end reason and the one lifecycle callback.
        The core publishes the death record after the session's last byte, so this runs exactly
        where the reader thread used to run it.

        r3-kimi 4/7: the 80-row snapshot into `final_response` is the callback's now, not this
        method's: a drain record is applied on the loop, and that read is a core call. Nothing here
        blocks, and the callback (`_on_session_exit`) takes the snapshot in a worker before it
        writes the final row, so the row still carries it.

        `exit_code` is kept as the core reported it: a failed `GetExitCodeProcess` leaves `None`,
        and `crashed` marks a reader panic. Neither may become a clean 0 for any engine (F1).
        """
        if self.superseded and self.ended_at is not None:
            # R2: a resume replaced this object and `_end_predecessor` ended the entry it owned. The
            # death record of that kill is a hand-over, not an ending: the end state the object
            # already earned (a user termination) stays, and the parent is not
            # told a session it is resuming crashed.
            return
        if getattr(self, "_recovery_abandoned", False):
            # Doubao auto-recovery: this object's turn already moved to a recovered successor. A
            # death record arriving now (a second drain of the same dead id) must not rewrite the
            # status the successor owns, and must not queue another exit callback.
            return
        # Doubao auto-recovery: what the session really was before this death decides whether the
        # turn may be recovered; the end reason below is written afterwards and can no longer say.
        self._status_before_death = str(getattr(self, "_status", "") or self.status)
        self.ended_at = time.time()
        self.exit_code = exit_code
        self._died_crashed = bool(crashed)

        # Archive spec §1.4/§2: the process's end gets a named reason. A user termination already
        # decided its status in terminate(); the death record must not overwrite it.
        if self.terminated_by_user:
            self.end_reason = "terminated"
        else:
            self.end_reason = self.classify_end_reason(self.exit_code)
            self.status = self.end_reason
        self.current_activity = f"Session {self.status} (exit_code={self.exit_code})"

        if self.on_exit_cb and self._loop and not self.terminated_by_user:
            # V-5: a user termination already has its one lifecycle event; do not queue a second one.
            # A7: carry this object, so the manager can tell it apart from a later resume's object.
            self.on_exit_cb(self, self.exit_code)

    @staticmethod
    def _tidy_screen_text(text: str, engine: str) -> str:
        """The 10 sanitized lines of a raw snapshot, on the caller's thread (r3-kimi 4/7)."""
        clean_lines = sanitize_tui_screen_text(text, max_lines=10, engine=engine)
        return "\n".join(clean_lines) if clean_lines else ""

    async def _snapshot_final_response_async(self) -> None:
        """`final_response` from the terminal's own last lines, 80 rows read in a worker.

        r3-kimi 4/7: a death record is applied on the loop, so the read that fed `final_response`
        blocked the loop for the core's deadline whenever the console was busy. F15: a failed read
        is a diagnostic, not a silence, so the session id goes to the log here.
        """
        try:
            raw = await asyncio.to_thread(self.read_scrollback, 80)
            text = await asyncio.to_thread(self._tidy_screen_text, raw.text, self.engine)
        except Exception:
            logger.exception("terminal core: exit snapshot of %s failed", self.session_id)
            return
        if text and not self.final_response_from_previous_turn:
            self.set_final_response(text, "terminal_turn_snapshot")

    async def _death_snapshot_async(self) -> Dict[str, Any]:
        """The final row's snapshot, every read in a worker (r3-kimi 4/7, r4 #8).

        The final row needs the screen text, the scrollback and the raw ring; all three are core
        calls, and both callers run on the loop: the exit callback (`_on_session_exit`) and the close
        (`_close_session`, which archives before it terminates). `_read_session_snapshot` is the same
        read the stop makes for an id `snapshot_all` missed, so the row keeps exactly the fields it
        wrote before. A failed read leaves `EMPTY_SNAPSHOT`'s empty values, which store nothing: the
        row keeps what an earlier persist wrote.
        """
        try:
            return await asyncio.to_thread(HubSessionManager._read_session_snapshot, self)
        except Exception:
            logger.exception("terminal core: final-row snapshot of %s failed", self.session_id)
            return dict(EMPTY_SNAPSHOT)

    def apply_core_record(self, record: Dict[str, Any]) -> str:
        """Applies one `drain()` record's counters (§5.3); names what the record did.

        "death" is the record that reported this session's death, "late_code" one that carried a
        code the death record lacked (SF3), and "" an ordinary record. The caller uses it to run
        the exit path once and to rewrite the archived row when the code finally arrives.

        Nothing here blocks: the record's text is the core's own, its `screen_text` only arrives for
        a watched session whose screen revision changed.
        """
        self._pid = int(record.get("pid") or 0) or self._pid
        self._raw_rev = int(record.get("raw_rev") or 0)
        self._screen_rev = int(record.get("screen_rev") or 0)
        last_output_at = record.get("last_output_at")
        if last_output_at is not None:
            self.last_output_at = float(last_output_at)
        screen_text = record.get("screen_text")
        if screen_text and self._wants_tool_line_scan():
            self.scan_tool_lines(str(screen_text))
        was_alive = self._alive
        self._alive = bool(record.get("alive"))
        if not self._alive and was_alive:
            self._finish_read(record.get("exit_code"), crashed=bool(record.get("crashed")))
            return "death"
        if not self._alive and record.get("exit_code") is not None and self.exit_code is None:
            # SF3: a code learned after the death record is still the hub's exit-code source. It
            # rewrites the row (the death write already ran) without a second death transition.
            self.exit_code = record.get("exit_code")
            if self.ended_at is not None:
                self.end_reason = self.classify_end_reason(self.exit_code)
                self.status = self.end_reason
                return "late_code"
        return ""

    def scan_tool_lines(self, screen_text: str) -> None:
        """The generic-engine tool-line scan, on the watched snapshot instead of every chunk."""
        detected = []
        for line in screen_text.splitlines():
            clean = line.strip()
            if not clean or clean in self._seen_tui_tool_lines:
                continue
            match = TUI_TOOL_PATTERN.match(clean)
            if match:
                self._seen_tui_tool_lines.add(clean)
                detected.append((match.group(1), (match.group(2) or match.group(3) or "").strip()))
        if not detected or self.on_tui_tool_cb is None:
            return
        for tool_name, tool_arg in detected:
            try:
                self.on_tui_tool_cb(self.session_id, tool_name, tool_arg)
            except Exception:
                logger.exception("tui tool-line callback failed for %s", self.session_id)

    def write_input(self, text: str):
        """`write` (§5.2): the whole text or nothing.

        One attempt. A full queue past the core's deadline raises `TimeoutError` with nothing
        queued; the call is reported as not written and the caller surfaces it (F9). A second
        blocking attempt would hold the loop for another deadline and is as likely to fail.
        """
        if self.has_process and self._alive:
            try:
                self._core().write(self.session_id, text)
                return True
            except TimeoutError:
                logger.warning("write to %s timed out (queue full); input not delivered",
                               self.session_id)
                return False
            except (KeyError, RuntimeError):
                logger.exception("write to %s failed", self.session_id)
                return False
        return False

    def _resize_target(self, cols: int, rows: int) -> Tuple[int, int]:
        """The console's size after the 20/5 clamp, which is hub policy (design §6.4)."""
        return max(20, int(cols)), max(5, int(rows))

    def _has_core_grid(self) -> bool:
        """Whether the core holds a grid for this id (a live process with a console)."""
        return self.core is not None and self.has_process

    def _record_resize(self, cols: int, rows: int) -> bool:
        """Records the size the hub decided; True when the watched snapshot must be re-taken (F12)."""
        with self._lock:
            self.cols = cols
            self.rows = rows
            return self._watched_rows is not None and self._watched_rows != rows

    def _finish_resize(self, cols: int, rows: int) -> Tuple[int, int]:
        """Records the size the hub decided and re-watches the generic tool-line scan (F12)."""
        if self._record_resize(cols, rows):
            # F12: the watched snapshot must cover the rows the pane shows now, or a tool line that
            # only became visible after the pane grew never reaches `_on_tui_tool_detected`.
            self._watch_rows()
        return self.cols, self.rows

    def _resize_core(self, cols: int, rows: int,
                     guard: Optional[Callable[[], None]] = None) -> Tuple[int, int]:
        """The blocking half of `resize`, on a worker thread: the caller's guard, then the core."""
        if guard is not None:
            guard()
        return self.core.resize(self.session_id, cols, rows)

    def resize(self, cols: int, rows: int) -> Tuple[int, int]:
        """`resize`: applies the 20/5 clamp, then the core's PTY and screen; returns the applied size.

        A console that is closing or closed refuses (`ValueError`) and a busy one misses its
        deadline (`TimeoutError`); either way the hub keeps the size it decided, which is the size a
        refit would ask for again.
        """
        target_cols, target_rows = self._resize_target(cols, rows)
        if self._has_core_grid():
            try:
                applied = self.core.resize(self.session_id, target_cols, target_rows)
                target_cols, target_rows = int(applied[0]), int(applied[1])
            except (KeyError, ValueError):
                pass
            except TimeoutError:
                logger.debug("resize of %s missed its deadline", self.session_id)
        return self._finish_resize(target_cols, target_rows)

    async def resize_async(self, cols: int, rows: int,
                           guard: Optional[Callable[[], None]] = None) -> Tuple[int, int]:
        """`resize` with the core calls in workers (r4b #2: the drain consumer never blocks).

        r4 #6: the F12 re-watch is one of those calls (`watch_screen` takes the table's read
        deadline), so it runs in a worker too. r4 #5: `guard` is the consumer's check inside the
        worker, so a call handed to it before the id was closed but entering the core after refuses
        first, instead of reaching an id the hub has already retired.
        """
        target_cols, target_rows = self._resize_target(cols, rows)
        refused = False
        if self._has_core_grid():
            try:
                applied = await asyncio.to_thread(
                    self._resize_core, target_cols, target_rows, guard)
                target_cols, target_rows = int(applied[0]), int(applied[1])
            except CoreCallRefused:
                # r4 #5: the id left the hub while this call waited; nothing of it may reach the
                # core, and a re-watch is a core call too.
                refused = True
            except (KeyError, ValueError):
                pass
            except TimeoutError:
                logger.debug("resize of %s missed its deadline", self.session_id)
        if not refused and self._record_resize(target_cols, target_rows):
            await asyncio.to_thread(self._watch_rows, guard)
        return self.cols, self.rows

    # ---- The terminal seam (design §5.2) ------------------------------------------------
    # Every read and write of terminal state in the hub goes through these. Step 3b swapped what is
    # behind each body for a core call (seam-coverage.md names each one); the names and reply shapes
    # stayed, so no caller changed. A reply the core cannot render inside its deadline is its cached
    # snapshot, never an exception, and a session that has left the core's table (retired after its
    # archive) answers with an empty read rather than raising into a status poll.

    def _empty_read(self) -> Tuple[int, int, int, int]:
        return 0, 0, max(20, int(self.cols)), max(5, int(self.rows))

    def read_screen(self, max_lines: int = 80) -> ScreenRead:
        """`screen`: the visible text, the cursor, the grid size and the revision of this read."""
        if self.core is None:
            cursor_x, cursor_y, cols, rows = self._empty_read()
            return ScreenRead("", cursor_x, cursor_y, cols, rows, self._screen_rev)
        try:
            reply = self.core.screen(self.session_id, max_lines)
        except (KeyError, TimeoutError):
            # F11: a busy core table is a deadline, not an unknown id; the seam never raises into a
            # status poll, whichever of the two the core answers.
            cursor_x, cursor_y, cols, rows = self._empty_read()
            return ScreenRead("", cursor_x, cursor_y, cols, rows, self._screen_rev)
        return ScreenRead(
            str(reply.get("text") or ""),
            int(reply.get("cursor_x") or 0),
            int(reply.get("cursor_y") or 0),
            int(reply.get("cols") or self.cols),
            int(reply.get("rows") or self.rows),
            int(reply.get("rev") or 0),
        )

    def read_scrollback(self, max_lines: int = 300) -> ScrollbackRead:
        """`scrollback`: the visible screen followed by the newest history rows above it."""
        if self.core is None:
            return ScrollbackRead("", self._raw_rev)
        try:
            reply = self.core.scrollback(self.session_id, max_lines)
        except (KeyError, TimeoutError):
            return ScrollbackRead("", self._raw_rev)
        return ScrollbackRead(str(reply.get("text") or ""), int(reply.get("rev") or 0))

    def read_raw(self) -> RawRead:
        """`raw`: the whole raw stream, already trimmed to the archive cap by the core's ring (W9)."""
        if self.core is None:
            return RawRead("", 0, self._raw_rev)
        try:
            reply = self.core.raw(self.session_id)
        except (KeyError, TimeoutError):
            return RawRead("", 0, self._raw_rev)
        return RawRead(str(reply.get("text") or ""), int(reply.get("bytes") or 0),
                       int(reply.get("rev") or 0))

    def read_raw_tail(self, max_chars: int = SUBMIT_DIAGNOSTIC_TAIL_CHARS) -> str:
        """`raw_tail`: the newest max_chars characters, cut on a character boundary."""
        if max_chars <= 0 or self.core is None:
            return ""
        try:
            return self.core.raw_tail(self.session_id, max_chars)
        except (KeyError, TimeoutError):
            return ""

    @property
    def raw_revision(self) -> int:
        """`raw`'s rev without the join: the change gate `_scrollback_blob` runs before reading.

        The number is the ring's revision as the last drain record carried it (`raw_rev`, the same
        number `raw`'s reply has), so the 60 s scrollback write keeps its "changed?" gate for free.
        """
        return self._raw_rev

    def seed_history(self, text: str) -> None:
        """`spawn.seed_history`: hands the archived scrollback to the spawn that follows (A1).

        The core writes it as one ring entry at revision 1 before the first byte and clears the
        ESC[3J carry, which is what the hub wrote by hand before the swap.
        """
        self._seed_history = text

    def last_output_time(self) -> float:
        """`drain`'s last_output_at: unix seconds of the last byte, for idle and quiet waits."""
        return float(self.last_output_at or 0.0)

    @property
    def has_process(self) -> bool:
        """Whether a process is behind this session (the core's pid; `attach_text` reports 0)."""
        return bool(self._pid)

    @property
    def pid(self) -> Optional[int]:
        """`spawn`'s reply pid; a killed session keeps it, as it kept its PTY object before."""
        return self._pid or None

    def kill(self, grace_ms: int = KILL_GRACE_MS) -> Optional[int]:
        """`kill` (§5.2): the core writes the code it read, and the death record carries the rest.

        What "ends" means is the session's `JobPolicy`: the default `KillTree` ends the job object,
        so the whole tree goes. Under `JobPolicy::ClientOnly` (the Doubao CLI) only the client
        process is terminated and detached children are spared -- which is exactly why
        `doubao.exe --type=service` survives a recovery's kill and the shared service stays up.

        The core reads `GetExitCodeProcess` before `TerminateJobObject`, so `cmd /c "exit 3"`
        reports 3; a process that outlived the budget answers None and the death record that
        follows on the drain carries the code. Blocking: callers on the loop go through
        `asyncio.to_thread`.
        """
        if not self.has_process and not self._alive:
            # No process and no live core entry: nothing to end (a text session's entry is alive
            # until its kill, and that kill is what publishes its death record).
            return None
        try:
            return self._core().kill(self.session_id, grace_ms)
        except KeyError:
            return None

    def note_transcript_user_message(self, text: str) -> None:
        """K3 (fix 9): the transcript watcher read a user message; a typed submit may cite it."""
        self.transcript_user_seq += 1
        self.transcript_user_text = str(text or "")

    def classify_end_reason(self, exit_code: Optional[int]) -> str:
        """Spec §1.4/§2: name an abnormal end instead of calling everything "exited".

        A non-zero code is always a crash. Code 0 after the agent reported completion is a clean
        exit; a plain shell's 0 is a clean quit; an agent TUI that dies with 0 before ever reporting
        completion is the "exit before completion" case the spec calls 异常退出.

        A death the core could not give a code for (`None`: a failed `GetExitCodeProcess`) or one
        it reported as a crash (a reader panic) is a crash for every engine, generic and pwsh
        included (F1): only a real 0 is a clean end.
        """
        if self.terminated_by_user:
            return "terminated"
        if self._died_crashed:
            return "crashed"
        if exit_code is None:
            return "crashed" if self.has_process else (self.end_reason or "exited")
        if int(exit_code) != 0:
            return "crashed"
        if self.completion_reported:
            return "exited"
        if (self.engine or "").strip().lower() in ("pwsh", "generic"):
            return "exited"
        return "crashed"

    def is_process_alive(self) -> bool:
        """B9: "live" is what the core saw, never the status string.

        A session with a process reads the drain record's `alive`, which costs no syscall and never
        disagrees with the exit code that follows it; a text session (`attach_text`, no pid) owns a
        core entry too, so its record is the truth; a window-only session (desktop GUI) keeps the
        status check the seam always had.
        """
        if self.has_process or self._alive:
            return bool(self._alive)
        return self.status in ("running", "waiting_parent")

    async def terminate(
        self, before_kill: Optional[Callable[["AgentSession"], Awaitable[Any]]] = None
    ) -> bool:
        """Closes the session. An ended session keeps its own final status (B9); only a live one becomes terminated.

        Returns True when this call really terminated a live process. The core's `kill` blocks its
        caller for its grace (up to `KILL_GRACE_MS`), so it runs off the loop.

        `before_kill` is the last chance to talk to the CLI before its process goes: the Doubao
        engine uses it to cancel the cloud turn the TUI client owns (see `_cancel_doubao_turn`).
        The terminate state is already written when it runs, so a turn watcher cannot finish or
        re-open the turn while its keys are in flight; a failing hook never stops the kill, and
        neither does a cancellation of this very call (see below). Only a session that was alive
        runs it -- an ended session has nothing left to talk to, as the docstring always said.
        """
        was_alive = self.is_process_alive()
        self.ended_at = time.time()
        # r3-kimi 4/7: the same 80-row snapshot as the death path, in a worker: `_close_session`
        # awaits this on the loop, and the read waits on the core like any other. Before
        # `before_kill`, so `final_response` is the turn's text, never the cancel's own screen.
        await self._snapshot_final_response_async()
        if was_alive:
            # R14: a live process always ends as terminated, even when telemetry had already marked it
            # completed. V-5: remember the cause so the death record does not also emit an `exited` event.
            self.terminated_by_user = True
            self.status = "terminated"
            self.end_reason = "terminated"
            self.current_activity = "Terminated by parent/user"
            killed = False

            async def kill_once() -> None:
                """The one kill this terminate owes: off the loop (its grace blocks), never twice."""
                nonlocal killed
                if killed:
                    return
                killed = True
                await asyncio.to_thread(self.kill, KILL_GRACE_MS)

            if before_kill is not None:
                try:
                    await before_kill(self)
                except asyncio.CancelledError:
                    # The caller is gone (a console close cancelled mid-cancel), yet the TUI is
                    # still live and this session is already marked terminated: skipping the kill
                    # would leak a process no death record ever reaps or archives. So the kill runs
                    # anyway -- shielded, so a second cancellation cannot abort it -- and only then
                    # is the cancellation re-raised.
                    try:
                        await asyncio.shield(asyncio.ensure_future(kill_once()))
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        logger.exception(
                            "[%s] the kill after a cancelled pre-kill hook failed", self.session_id
                        )
                    raise
                except Exception:
                    # The cloud turn may survive this; a session that cannot be closed is far worse.
                    logger.exception("[%s] pre-kill hook failed; the kill runs anyway", self.session_id)
            if self.has_process or self._alive:
                # A text session has no pid, but the core still holds its entry: the kill publishes the
                # death record `retire` waits for and ends the ring with the session.
                await kill_once()
            return True
        # The process had already ended: keep its real final status and activity untouched.
        return False

    def mark_superseded(self) -> None:
        """A resume is replacing this object; `_end_predecessor` owns the ending it causes (R2)."""
        self.superseded = True

    @property
    def last_injection(self) -> Optional[Dict[str, Any]]:
        """A10/K6: the latest submit record (startup text, live message), or None before any."""
        return self.__dict__.get("_last_injection")

    @last_injection.setter
    def last_injection(self, record: Optional[Dict[str, Any]]) -> None:
        """K8 (fix 9d): setting the latest record also keeps it in recent_injections."""
        self.__dict__["_last_injection"] = record
        if isinstance(record, dict) and record:
            self._remember_injection(record)

    @property
    def recent_injections(self) -> List[Dict[str, Any]]:
        """K8 (fix 9d): the last TUI_RECENT_INJECTIONS_MAX submit records, in typing order (newest last)."""
        return list(self.__dict__.get("_recent_injections") or [])

    def _remember_injection(self, record: Dict[str, Any]) -> None:
        """K8 (fix 9d): one entry per submit, keyed by its submit_id.

        A record whose submit_id is already kept replaces that entry in place (a live message's
        "submitting" record by its outcome), so one submit never shows twice. A new finished record
        goes in front of the still-pending ones: those wait in the writer queue behind it, so it
        was typed first (the startup text's outcome landing while a live message waits for it).
        A record without a submit_id gets a fresh one.
        """
        history = self.__dict__.setdefault("_recent_injections", [])
        submit_id = record.get("submit_id")
        if not submit_id:
            submit_id = record["submit_id"] = f"inj-{uuid.uuid4().hex[:8]}"
        for idx, kept in enumerate(history):
            if kept.get("submit_id") == submit_id:
                history[idx] = record
                return
        if record.get("pending"):
            history.append(record)
        else:
            first_pending = next((i for i, kept in enumerate(history) if kept.get("pending")), len(history))
            history.insert(first_pending, record)
        del history[:-TUI_RECENT_INJECTIONS_MAX]

    @property
    def high_risk_approval(self) -> Optional[bool]:
        """Round 2: what this launch runs with (see high_risk_approval_state)."""
        snap = self.profile_snapshot if isinstance(self.profile_snapshot, dict) else {}
        return high_risk_approval_state(
            self.engine or snap.get("engine"), snap.get(BYPASS_APPROVALS_KEY) is True
        )

    @property
    def launch_source(self) -> str:
        # Stored with the resolved launch so archive/resume keeps notification ownership.
        # Older sessions have no provenance; preserve their existing notification behavior.
        return str(self.profile_snapshot.get("launch_source") or "user")

    def context_window_snapshot(self) -> Optional[Dict[str, Any]]:
        if self._context_tracker is None:
            return None
        return self._context_tracker.snapshot()

    def to_dict(self) -> Dict[str, Any]:
        alive = self.is_process_alive()
        if not alive and self.has_process and self.status not in (
            "completed", "exited", "crashed", "terminated", "interrupted", RECOVERING_STATUS
        ):
            self.status = "exited"
        return {
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "wait_handle": self.wait_handle,
            "launch_source": self.launch_source,
            "profile_id": self.profile_id,
            "profile_name": self.profile_name,
            "engine": self.engine,
            "kind": self.kind,
            "title": self.title,
            "cwd": self.cwd,
            "status": self.status,
            "process_alive": alive,
            "step_count": self.step_count,
            "current_activity": self.current_activity,
            "pending_question_id": self.pending_question_id,
            "pending_interaction": parent_interaction_view(self.pending_interaction),
            "final_response": self.final_response,
            "final_response_source": self.final_response_source,
            # None for an ordinary answer; "error" / "aborted" for a turn that ended without one.
            "last_turn_outcome": self.last_turn_outcome,
            "last_turn_error": self.last_turn_error,
            # Stored with the row so a closed member's wait state reads this turn's evidence
            # instead of inferring it from an answer that D2 keeps across turns.
            "completion_reported": bool(self.completion_reported),
            # D2: true while the answer above still belongs to the turn before the current one.
            "from_previous_turn": self.final_response_from_previous_turn,
            "files_changed": self.files_changed,
            "pid": self.pid,
            "created_at": self.created_at,
            "ended_at": self.ended_at,
            "exit_code": self.exit_code,
            "last_output_at": self.last_output_time(),
            "idle_seconds": round(time.time() - self.last_output_time(), 1),
            "last_task": self.last_task,
            "cols": self.cols,
            "rows": self.rows,
            "effective_model": self.effective_model,
            "effective_thinking_level": self.effective_thinking_level,
            "context_window": self.context_window_snapshot(),
            # Round 2: true = high-risk approval on, false = the profile's bypass_approvals was on
            # for this launch, null = the engine has no hub approval (pwsh).
            "high_risk_approval": self.high_risk_approval,
            **resolve_session_approval_fields(self.profile_snapshot),
            "transcript_path": str(self.transcript_path) if self.transcript_path else "",
            "end_reason": self.end_reason,
            "archived_at": self.archived_at,
            "resume_count": self.resume_count,
            "last_resumed_at": self.last_resumed_at,
            "resumable": self.resumable,
            "resume_block_reason": self.resume_block_reason,
            # A10: "pending" until the TUI really took the text; the outcome is recorded here.
            "last_injection": self.last_injection,
            # K8 (fix 9d): the recent submit records, newest last (last_injection is one of them).
            "recent_injections": self.recent_injections,
        }


class HubSessionManager:
    """Central manager for Sub-Agent profiles, ConPTY sessions, 4-Layer Telemetry, and SQLite Post-Lifecycle Persistence."""

    def __init__(self, profiles_path: Optional[Path] = None, base_dir: Optional[Path] = None,
                 data_dir: Optional[Path] = None):
        self.base_dir = (base_dir or Path(__file__).parent).resolve()
        data_override = (os.environ.get("HUB_DATA_DIR") or "").strip()
        self.data_dir = (Path(data_dir) if data_dir is not None else
                         Path(data_override) if data_override else self.base_dir).expanduser().resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.profiles_path = (profiles_path or default_profiles_path(self.base_dir)).resolve()
        self.profiles_path.parent.mkdir(parents=True, exist_ok=True)
        self.runtime_configs_dir = self.data_dir / ".runtime_mcp_configs"
        self.runtime_configs_dir.mkdir(exist_ok=True)
        # Scheme B: the Hub itself holds one MCP connection per (session, server) for engines that
        # cannot start native MCP servers (Doubao TUI), and exposes them through its own HTTP API.
        self.mcp_pool_registry = PoolRegistry(self.runtime_configs_dir)
        # The Hub-wide HMAC secret behind every session bridge token; loaded on first use so a
        # test or a Hub that never bridges MCP never writes it.
        self._mcp_bridge_secret: Optional[bytes] = None

        self.db = HubPersistence(self.data_dir / "hub_state.db")
        self.wait_inbox = WaitInbox(self.data_dir / "wait_inbox.db")
        self._loop = None
        # §5.3/§6.6: one Core for the hub's lifetime, created by `start()`.
        self.core: Optional[Core] = None
        # rtc-retire: ids whose session left the live list and whose exit record was not drained
        # yet, mapped to the incarnation the drop belongs to. A resume bumps the id's incarnation
        # and drops the entry, so a retry can never retire the successor (F3, kimi 6).
        self._retire_pending: Dict[str, int] = {}
        self._incarnations: Dict[str, int] = {}
        self._retire_inflight: Set[str] = set()
        # A refused retire has no record to wait for when the id never publishes one again, so it
        # is retried on its own timer; see `_retire_ended_session`.
        self._retire_attempts: Dict[str, int] = {}
        # The monotonic time of an id's next timer attempt: the fast interval until the cap, the slow
        # one after it (r2-kimi 6).
        self._retire_backoff: Dict[str, float] = {}
        self._retry_timer: Optional[asyncio.TimerHandle] = None
        # A closed session's object, kept as its tombstone until `retire` succeeds: a code the core
        # learns after the close still belongs to the row it already wrote (r2-kimi 5).
        self._closed_sessions: Dict[str, AgentSession] = {}
        # The in-flight row rewrite a late exit code needs, by session id, so a retire runs after it
        # and never takes the core's answer away before the row has it (r2-kimi 5).
        self._late_code_writes: Dict[str, asyncio.Task] = {}
        # The scheduled ordinary-exit finalizations, by session id, so the shutdown can wait for
        # the ones a death started before it instead of cancelling them away (kimi 4).
        self._exit_tasks: Dict[str, asyncio.Task] = {}
        # Doubao auto-recovery: the recovery task each session id has in flight (never awaited from
        # `_on_session_exit`, which `_end_predecessor` waits on while holding the resume lock), and
        # the per-session policy state (its budget, its last crash context). `_recovery_frozen` is
        # set by a graceful restart or a stop: nothing may spawn a recovered CLI after that.
        self._recovery_tasks: Dict[str, asyncio.Task] = {}
        self._doubao_recovery: Dict[str, Dict[str, Any]] = {}
        self._recovery_frozen: bool = False
        # The session ids whose pre-kill cloud cancel is running right now: a second close for the
        # same id (a console close racing a parent terminate) must not type a second cancel.
        self._doubao_cancel_inflight: Set[str] = set()
        # One hub-wide gate: N Doubao sessions that lost the shared service at once must not start
        # N CLIs against it; the gate serializes them and lets the followers wait for it.
        self.doubao_service_gate = DoubaoServiceGate.from_env()
        # Injectable for tests: the backoff sleep (None = asyncio.sleep).
        self._recovery_sleep: Optional[Callable[[float], Any]] = None
        # Set for the exit task a death record started before `_shutting_down`; the shutdown drains
        # them first, so a natural exit keeps its native final answer and its one lifecycle event.
        self._pre_shutdown_exits: Set[str] = set()
        self._background_tasks = set()
        self._shutdown_task = None
        # Planned-restart state, set at the very top of `_shutdown()`: True when the stop is a
        # restart (`resume_on_start.json` is waiting to be taken by the next start), and the
        # live sessions as they were *before* the stop killed them, so the archive can restore
        # their real status (`completed` idle vs `running` mid-turn) and keep them out of `crashed`.
        self._planned_restart: bool = False
        self._stop_live_at: Dict[str, Dict[str, str]] = {}
        # Names this start for `RestartResumeRequest.take`: a `.taken.json` this start stamped is
        # never taken twice, while one an earlier, hard-killed start left behind is taken again.
        self._start_token: str = f"{os.getpid()}:{uuid.uuid4().hex}"
        # What GET /api/hub/restart-status reports: the request this hub is stopping for, or the
        # resume pass this hub is carrying out. Counts move while `_resume_on_start` runs, so a
        # desktop shell or the CLI can tell a resume in progress from a stuck one. Never a secret.
        self._restart_phase: str = "idle"
        self._restart_id: Optional[str] = None
        self._restart_mode: Optional[str] = None
        self._restart_requested_at: Optional[float] = None
        self._restart_target_count: int = 0
        self._restart_resumed_count: int = 0
        self._restart_skipped_count: int = 0
        self._restart_failed_count: int = 0
        self._restart_result: Optional[Dict[str, Any]] = None
        self.summarizer_registry = TranscriptSummarizerRegistry()
        self.model_discovery = AgentModelDiscovery()
        self.context_window_catalog = ContextWindowCatalog(discovery=self.model_discovery)
        self._archived_context_cache: Dict[str, Optional[Dict[str, Any]]] = {}
        self.profiles: Dict[str, Dict[str, Any]] = {}
        self.engines_catalog: Dict[str, Any] = {}
        self.engine_policies: Dict[str, Dict[str, Any]] = {}
        self.global_routing_instructions: str = ""
        self.subagent_idle_timeout_minutes = DEFAULT_SUBAGENT_IDLE_TIMEOUT_MINUTES
        self.sessions: Dict[str, AgentSession] = {}
        # One console socket's cumulative loss, by `(session id, handle)` (§5.4). The core numbers
        # handles per session id, so both parts are the key; the count is a diagnostic only and is
        # never added to the ring's `dropped_bytes`.
        self._socket_drops: Dict[Tuple[str, int], int] = {}
        # r4b #2: one ordered consumer per session applies the console's queued resize/input, so the
        # drain tick only queues. Both are touched on the loop only.
        self._terminal_request_queues: Dict[str, "asyncio.Queue"] = {}
        self._terminal_request_consumers: Dict[str, "asyncio.Task"] = {}
        # r4 #5: each consumer turn runs as its own task, so a close or a stop can wait for the core
        # call a cancelled consumer left in a worker thread (cancelling the coroutine does not
        # cancel `to_thread`). Keyed by session id; touched on the loop only.
        self._terminal_request_applies: Dict[str, Set["asyncio.Task"]] = {}
        # r4 #5: true from the stop's core teardown on. A request worker that is still running then
        # refuses at its guard instead of entering a core the hub has already stopped.
        self._core_calls_closed: bool = False
        self.default_cols: int = 120
        self.default_rows: int = 36
        # V2: one transcript file belongs to exactly one hub session. Two watchers must never tail
        # the same conversation, and a file that existed before a session started is not its own.
        self._claimed_transcripts: Dict[str, str] = {}
        self._transcript_lock = threading.RLock()
        # Q3: marker-less conversations are assigned in launch order per engine, so "pick candidate
        # + claim" has to be one step per engine, not one step per watcher.
        self._engine_transcript_locks: Dict[str, asyncio.Lock] = {}
        # Q2: a marker scan of the first TRANSCRIPT_MARKER_SCAN_BYTES, cached until the file grows.
        self._marker_scan_cache: Dict[str, tuple] = {}
        # Q5: profile mutations rebuild the in-memory state from the discovery already in hand. This
        # snapshot is the only discovery they are allowed to use; they never run discovery themselves.
        self._cached_discovery: Dict[str, Any] = {"engines": {}}
        # V-5: ids whose one lifecycle event is the terminated event, even if the PTY reader
        # reported its own exit just before close_session removed the session from the live list.
        self._user_terminated: Set[str] = set()
        # Archive spec §5: only one resume per session at a time; the second call waits for the first
        # and then behaves as "already live".
        self._resume_locks: Dict[str, asyncio.Lock] = {}
        # Closed while a resume-on-start request is being carried out; server.py holds requests on it.
        self.restart_resume_gate = RestartResumeGate()

        # Bidirectional Mailbox & Sequenced Event Bus
        self.global_seq: int = 0
        self.worker_events: List[Dict[str, Any]] = []
        self.parent_messages: Dict[str, List[Dict[str, Any]]] = {}
        # A11: worker→parent messages kept per session, outside the global 2000-event ring, so the
        # archive thread is complete even for a long-running session.
        self._worker_message_logs: Dict[str, List[Dict[str, Any]]] = {}
        # Change marks behind transcript_version: the newest event and the number of stored
        # intermediate messages per session, both counted once the write is readable.
        self._transcript_event_seq: Dict[str, int] = {}
        self._transcript_message_marks: Dict[str, int] = {}
        self._transcript_boot = uuid.uuid4().hex[:8]
        self.pending_questions: Dict[str, Dict[str, Any]] = {}
        self._event_waiters: Set[asyncio.Event] = set()
        self._shutting_down: bool = False
        self.wait_inbox.set_state_provider(self._wait_state_snapshot)
        self.wait_inbox.set_request_check(self._request_awaits_parent)

        # B11: the constructor must never shell out to six CLIs. It loads the profile file at once
        # (using whatever discovery already has) and finishes discovery on a background thread, so
        # the very first /api/sessions poll answers immediately.
        self._discovery_ready = threading.Event()
        self.load_profiles(discovery=self.model_discovery.peek_cache() or {"engines": {}})
        # Archive spec §1.5/§5: rows a stopped hub left live become interrupted + archived, and ended
        # rows get their final record. D1: nothing is pruned here or anywhere else — records are kept
        # forever. Profiles are loaded first, because "still resumable" depends on the profile still
        # existing and being enabled.
        threading.Thread(target=self._initial_discovery, name="hub-initial-discovery", daemon=True).start()

    async def start(self):
        """Open storage off the loop before accepting requests or starting watchers."""
        if self._loop is not None:
            return
        self._loop = asyncio.get_running_loop()
        # A Hub that died while an MCP stdio child was still running leaves that child behind. The
        # sweep kills only leftovers whose command line still matches the recorded one; it never
        # blocks the start, and a failure there must not cost the Hub its own startup.
        try:
            swept = await asyncio.to_thread(self.mcp_pool_registry.sweep_orphan_pids)
            if swept:
                logger.info("MCP pool: reaped %d orphaned stdio server process(es) from a previous run",
                            swept)
        except Exception as exc:
            logger.warning("MCP pool: orphan sweep failed; continuing startup: %s", exc)
        # §5.1: the one Core is built on the first session that needs it, so a hub that never opens
        # a terminal (and every test that injects a fake) never loads the extension (F14).
        try:
            await self.db.start()
            self.global_seq = await self.db.get_max_seq()
            # Owner decision 2026-11-15 (`dsh-purge-at-start`): the dropped engine's old data goes,
            # each half after its own backup, before restart-resume reads a row and before the
            # console is served. Blocking SQLite work stays off the loop (the hub has frozen on
            # that before); a failed backup changes nothing and the start carries on.
            try:
                purged = await asyncio.to_thread(
                    purge_retired_engine_data, self.db.db_path, self.profiles_path,
                    self._write_profiles_file,
                )
                if purged["profiles"]["removed"]:
                    # The constructor already loaded the catalog into memory; serve it without the
                    # removed profile instead of waiting for the next start.
                    self.load_profiles(discovery=self._cached_discovery)
            except Exception as exc:
                logger.warning("Retired-engine purge hook failed; continuing startup: %s", exc)
            request = RestartResumeRequest.take(self.data_dir, owner=self._start_token)
            if request is not None:
                # This start is the second half of a restart: say so before the resume begins, so
                # /api/hub/restart-status answers "resuming" from the first poll on.
                self._restart_id = request.restart_id
                self._restart_mode = request.mode
                self._restart_requested_at = request.requested_at
                self._restart_phase = "resuming"
            live_at_stop = await self._normalize_archive_on_startup()
            await self.db.flush()
            kept = self._peek_kept_at_stop()
            # The sessions this start means to resume: what a hard kill left live (the store still
            # says so), what a graceful stop recorded *before* it archived them (with their real
            # status at the stop), and what the request itself snapshotted when it was written.
            # Later pools never overwrite an earlier one: the closest to the truth wins.
            merged_at_stop: Dict[str, Dict[str, str]] = {}
            for pool in (live_at_stop, kept.get("sessions") or {},
                         (request.sessions if request is not None else {})):
                for sid, info in (pool or {}).items():
                    meta = info if isinstance(info, dict) else {}
                    merged_at_stop.setdefault(str(sid), {
                        "engine": str(meta.get("engine") or "").strip().lower(),
                        "status": str(meta.get("status") or "").strip().lower(),
                    })
            # Briefs of sessions closed, ended or unknown have no reader. A session the stop cut off
            # keeps its brief: resume-on-start, or the parent's resume_subagent right after,
            # continues it and may read the brief again. A forced stop's sessions are still live in
            # the store (`live_at_stop`); a graceful stop recorded the ids it kept before archiving
            # them. Either way the brief goes at the next start, or when the resumed session closes.
            keep_briefs = (set(live_at_stop) | set(kept.get("session_ids") or ())
                           | set(merged_at_stop))
            self._prune_stale_briefs(keep=keep_briefs)
            # Same moment, same rule for the MCP bridge folders: an mcp_<sid>/ tree belongs to a
            # live or resumable session, and everyone else's is a leftover. Every id this start
            # may resume stays, or the resume would find its folder gone.
            try:
                prune_stale_bridge_dirs(self.runtime_configs_dir, keep_session_ids=keep_briefs)
            except Exception as exc:  # a locked folder must not cost the Hub its startup
                logger.warning("MCP bridge: stale folder prune failed; continuing startup: %s", exc)
            if request is None:
                # A plain cold start resumes nothing, so the manifest an earlier stop left behind
                # has no reader here. Leaving it would arm a later restart: a graceful restart
                # accepted while no session is live would merge history's ids and revive sessions
                # nobody asked for. The ids were already honoured above by keeping their briefs.
                self._delete_kept_at_stop()
        except BaseException:
            await self.db.close(timeout=0.5)
            raise
        self._schedule(self._scrollback_flush_loop())
        self._schedule(self._subagent_cleanup_loop())
        self._schedule(self._omp_turn_end_sweep_loop())
        # Idle MCP actors are dropped off the loop by the registry's own reaper, not by a session.
        self.mcp_pool_registry.start_reaper()
        if request is not None:
            # A restart leaves shutdown events in the inbox that a parent would read as failure.
            try:
                repaired = await self.wait_inbox.repair_planned_restart()
            except Exception:
                logger.exception("Resume-on-start: could not repair the wait inbox")
                repaired = 0
            if repaired:
                logger.info("Resume-on-start: cleared %d stale hub_shutdown event(s)", repaired)
            targets = {sid: dict(info) for sid, info in merged_at_stop.items() if request.wants(sid)}
            # Owner decision `live_only_opt_in_crashed`: history's crashed rows are fetched only
            # when the caller named them or asked for them with `resume_crashed`; a plain restart
            # never resurrects a worker that already failed on its own.
            named = set(request.session_ids or ())
            if request.resume_crashed and request.session_ids is None:
                try:
                    rows = await self.db.list_persisted_sessions(limit=1000)
                except Exception as exc:
                    logger.warning("Resume-on-start: could not list crashed sessions: %s", exc)
                    rows = []
                named |= {str(row.get("session_id") or "") for row in rows
                          if str(row.get("status") or "") == "crashed"}
            for sid in sorted(named):
                if not sid or sid in targets or sid in self.sessions:
                    continue
                rec = await self.db.get_session_record(sid)
                if not rec:
                    continue
                status = str(rec.get("status") or "")
                # A row an earlier start already archived as interrupted is resumed even without a
                # live row; a crashed one only when the caller asked for it (by name or flag).
                if status == "interrupted" or (status == "crashed" and request.allows_crashed()):
                    targets[sid] = {
                        "engine": str(rec.get("engine") or "").strip().lower(), "status": status,
                    }
            # DSH was dropped on 2026-11-15. Its rows are purged at start; a start whose purge was
            # skipped (a failed backup) still finds them, and they are never resumed.
            dropped = [sid for sid, info in targets.items()
                       if str(info.get("engine") or "").strip().lower() == "dsh"]
            for sid in dropped:
                targets.pop(sid, None)
            if dropped:
                logger.info("Resume-on-start: skipped %d DSH session(s); DSH is no longer supported",
                            len(dropped))
            # An engine without a revive recipe (pwsh, generic, ...) is left alone on purpose,
            # and says so as a skip instead of failing the whole restart.
            skipped = {}
            for sid, info in list(targets.items()):
                engine = str(info.get("engine") or "").strip().lower()
                if engine not in RESUME_ENGINES:
                    skipped[sid] = (f"引擎「{engine}」不支持自动恢复" if engine
                                    else "未记录引擎，无法自动恢复")
                    targets.pop(sid, None)
            if skipped:
                logger.info("Resume-on-start: skipped %d session(s) whose engine cannot resume: %s",
                            len(skipped), ", ".join(sorted(skipped)))
            logger.info("Resume-on-start request: %d of %d sessions live at the stop", len(targets), len(live_at_stop))
            self._restart_target_count = len(targets) + len(skipped)
            self._restart_skipped_count = len(skipped)
            self._restart_resumed_count = 0
            self._restart_failed_count = 0
            if targets:
                self.restart_resume_gate.close()
                self._schedule(self._resume_on_start(request, targets, skipped))
            else:
                results = {sid: {"ok": True, "skipped": True, "reason": reason, "status_at_stop": None}
                           for sid, reason in skipped.items()}
                request.write_result(results, time.time(), restart_id=request.restart_id,
                                     skipped=skipped)
                self._delete_kept_at_stop()
                self._finish_restart_phase(request, results, skipped, time.time())

    def _resume_secret_values(self, record: Optional[Dict[str, Any]]) -> List[str]:
        """Every credential a resume error for this session could echo, longest values first.

        A resume failure is published three ways: `resume_on_start.result.json`, the token-free
        read-only `GET /api/hub/restart-status` and the `restart_resume_failed` wait event. An
        exception that quotes an upstream MCP `headers` value or an `env` value would therefore
        hand a credential to any caller that can reach the loopback status endpoint.
        """
        secrets: List[str] = []
        try:
            snapshot = (record or {}).get("profile_snapshot")
            if isinstance(snapshot, str):
                # A record read straight from the store keeps the column as text.
                snapshot = json.loads(snapshot or "{}")
            servers = snapshot.get("mcp_servers") if isinstance(snapshot, dict) else None
            if isinstance(servers, dict):
                for spec in servers.values():
                    if isinstance(spec, dict):
                        secrets.extend(spec_secrets(spec))
        except Exception:
            logger.debug("Resume-on-start: could not read the session's MCP spec", exc_info=True)
        hub_values: List[str] = []
        bridge = getattr(self, "_mcp_bridge_secret", None)
        if isinstance(bridge, (bytes, bytearray)):
            hub_values.append(bytes(bridge).decode("utf-8", "replace"))
        elif isinstance(bridge, str):
            hub_values.append(bridge)
        for name in ("shutdown_token", "_hub_shutdown_token"):
            value = getattr(self, name, None)
            if value:
                hub_values.append(str(value))
        secrets.extend(value.strip() for value in hub_values if value and len(str(value).strip()) >= 4)
        return secrets

    async def _scrubbed_resume_error(self, session_id: str, exc: BaseException) -> str:
        """`str(exc)` with this session's upstream credentials and the Hub's own secrets removed."""
        record: Optional[Dict[str, Any]] = None
        try:
            record = await self.db.get_session_record(session_id)
        except Exception:
            logger.debug("Resume-on-start: could not read the record of %s", session_id, exc_info=True)
        return str(scrub_secrets(str(exc), self._resume_secret_values(record)))

    async def _resume_on_start(self, request: RestartResumeRequest, targets: Dict[str, Dict[str, str]],
                               skipped: Optional[Dict[str, str]] = None) -> None:
        """Resume the sessions a deliberate restart interrupted, while requests wait at the gate.

        It starts once the hub's own port is open: a resumed Codex or Claude connects to the hub's
        MCP endpoint as it starts, and that connection now waits at the gate instead of being
        refused.

        The kept-at-stop manifest is only deleted once every target has an answer in the result
        file: a hub that dies mid-resume finds the manifest still there and continues the rest on
        the next start, instead of losing the sessions it had not reached yet.
        """
        started = time.time()
        results: Dict[str, Dict[str, Any]] = {}
        skipped = dict(skipped or {})
        for sid, reason in skipped.items():
            results[sid] = {"ok": True, "skipped": True, "reason": reason, "status_at_stop": None}
        finished = False
        try:
            if not await wait_for_port(hub_port()):
                logger.warning("Resume-on-start: port %s did not open; resuming anyway", hub_port())
            for sid in sorted(targets):
                info = targets[sid]
                status_at_stop = str(info.get("status") or "")
                live = self.sessions.get(sid)
                if live is not None and live.is_process_alive():
                    # Already back (an earlier start resumed it before it died): never spawn a
                    # second process or send the continue text a second time.
                    results[sid] = {"ok": True, "resumed": False, "already_live": True,
                                    "continued": False, "status_at_stop": status_at_stop}
                    self._restart_resumed_count += 1
                    continue
                text = request.text_for(sid, str(info.get("engine") or ""), status_at_stop)
                try:
                    res = await self.resume_subagent(sid, text=text, source="console")
                    results[sid] = {"ok": True, "resumed": bool(res.get("resumed")),
                                    "already_live": bool(res.get("already_live")), "continued": bool(text),
                                    "status_at_stop": status_at_stop}
                except Exception as exc:  # one session's failure must not keep the others down
                    # Never the raw message: it travels to a token-free status endpoint and to a
                    # result file a parent reads, and it can quote an upstream MCP credential.
                    error_text = await self._scrubbed_resume_error(sid, exc)
                    logger.warning("Resume-on-start of %s failed: %s", sid, error_text)
                    results[sid] = {"ok": False, "error": error_text, "status_at_stop": status_at_stop}
                    # The parent's handle must wake now: the worker it waits on will never report.
                    try:
                        await self.wait_inbox.publish_event({
                            "type": "restart_resume_failed",
                            "session_id": sid,
                            "result_id": f"restart-resume-failed:{sid}",
                            "content": f"会话 {sid} 重启后恢复失败：{error_text}",
                            "data": {"reason": error_text, "session_id": sid,
                                     "restart_id": request.restart_id},
                        })
                    except Exception:
                        logger.exception("Resume-on-start: could not wake the parent of %s", sid)
                if results[sid].get("ok"):
                    self._restart_resumed_count += 1
                else:
                    self._restart_failed_count += 1
            finished = True
        finally:
            self.restart_resume_gate.open()
            # `completed` is the stamp `RestartResumeRequest.take` reads next start: a finished
            # pass (even one with nothing to resume) never arms a resume again, while a pass that
            # died mid-way leaves its answer marked as partial.
            request.write_result(results, started, restart_id=request.restart_id, skipped=skipped,
                                 completed=finished)
            self._finish_restart_phase(request, results, skipped, started, finished=finished)
            if finished:
                self._delete_kept_at_stop()
            else:
                # A hub that dies mid-resume must not swallow the sessions it never reached: the
                # request goes back (the next start takes it and continues) and the manifest, which
                # still names them, stays.
                request.restore()
                logger.warning("Resume-on-start did not finish; the request and the kept-at-stop "
                               "manifest stay for the next start (%d of %d answered)",
                               len(results), len(targets) + len(skipped))
            logger.info("Resume-on-start done in %.1fs: %d resumed, %d failed, %d skipped",
                        time.time() - started,
                        sum(1 for r in results.values() if r.get("ok") and not r.get("skipped")),
                        sum(1 for r in results.values() if not r.get("ok")), len(skipped))

    def _finish_restart_phase(self, request: RestartResumeRequest, results: Dict[str, Dict[str, Any]],
                              skipped: Dict[str, str], started: float, *, finished: bool = True) -> None:
        """Settle the counts and the phase `/api/hub/restart-status` reports for this restart.

        `failed` is reserved for a resume that failed a session (or never finished): a restart
        whose sessions all came back is `ready` even when an engine could not be resumed and was
        counted as a skip, so a shell or the CLI can tell an honest partial from a broken one.
        """
        skipped = dict(skipped or {})
        self._restart_target_count = len(results)
        self._restart_skipped_count = len(skipped)
        self._restart_resumed_count = sum(1 for r in results.values()
                                          if r.get("ok") and not r.get("skipped"))
        self._restart_failed_count = sum(1 for r in results.values() if not r.get("ok"))
        self._restart_result = {
            "restart_id": request.restart_id,
            "mode": request.mode,
            "requested_at": request.requested_at,
            "started_at": started,
            "finished_at": time.time(),
            "finished": bool(finished),
            "target_count": self._restart_target_count,
            "resumed_count": self._restart_resumed_count,
            "skipped_count": self._restart_skipped_count,
            "failed_count": self._restart_failed_count,
            "sessions": results,
            "skipped": skipped,
        }
        self._restart_phase = "ready" if finished and self._restart_failed_count == 0 else "failed"

    def _request_awaits_parent(self, session_id: str, request_id: str) -> bool:
        """True while ``request_id`` is a live request that nobody has answered yet.

        A response that is sent but not yet natively confirmed counts as answered:
        respond_to_interaction refuses to answer it again, so the parent must not see it again.
        """
        sess = self.sessions.get(session_id)
        if sess is None or not request_id:
            return False
        inter = sess.pending_interaction
        if inter and request_id in self._interaction_ids(inter):
            return (inter.get("metadata") or {}).get("response_state") not in APPROVAL_ANSWERED_STATES
        entry = self.pending_questions.get(request_id)
        return bool(entry and not entry.get("answered") and sess.pending_question_id == request_id)

    async def _wait_state_snapshot(self, session_ids: List[str]) -> Dict[str, Any]:
        """Compact state provider used by WaitInbox after a restart or a quiet turn."""
        pending = []
        states = []
        for sid in session_ids:
            sess = self.sessions.get(sid)
            if sess is not None:
                inter = sess.pending_interaction
                if inter and self._request_awaits_parent(sid, str(inter.get("request_id") or "")):
                    # No handle existed when the request was published, so there is no ask event to
                    # return: build the entry the event path would have (parent_interaction_view
                    # keeps the engine's cursor out of it, and WaitInbox._ask_entry gives it the
                    # same fields an event has).
                    view = parent_interaction_view(inter) or {}
                    pending.append(WaitInbox._ask_entry({
                        "type": str(view.get("kind") or ""),
                        "session_id": sid,
                        "request_id": view.get("request_id"),
                        "content": view.get("prompt") or "",
                        "interaction": view,
                    }))
                states.append({
                    "session_id": sid,
                    "status": sess.status,
                    "turn_id": sess.turn_id,
                    "final_response": sess.final_response,
                    "completion_reported": bool(sess.completion_reported),
                    **self._session_turn_outcome(sess),
                })
            else:
                rec = await self.db.get_session_record(sid) or {}
                status = rec.get("status", "unknown")
                final_response = rec.get("final_response")
                reported = rec.get("completion_reported")
                if reported is None:
                    # A row written before per-turn state was stored: master's rule, where only a
                    # clean exit with an answer was settled; crashed/terminated/interrupted failed.
                    reported = status in ("completed", "exited") and bool(final_response)
                state = {
                    "session_id": sid,
                    "status": status,
                    "turn_id": rec.get("turn_id"),
                    "final_response": final_response,
                    "completion_reported": bool(reported),
                }
                outcome_fields = parent_turn_outcome_fields(rec)
                state["outcome"] = str(outcome_fields.get("turn_outcome") or "answered")
                if isinstance(outcome_fields.get("turn_error"), dict):
                    state["error"] = outcome_fields["turn_error"]
                states.append(state)
        if pending:
            return {"state": "ask", "requests": pending, "result_id": pending[0].get("request_id")}
        # A turn that already reported completion is settled even if the process was closed after it
        # (collect_and_terminate / terminate_subagent): only a member that ends without reporting its
        # turn failed.
        settled_statuses = ("completed", "exited", "terminated", "interrupted", "crashed")
        if states and all(s.get("completion_reported") and s["status"] in settled_statuses for s in states):
            results = [
                {
                    "session_id": s["session_id"],
                    "turn_id": s.get("turn_id"),
                    "final_response": s.get("final_response") or "",
                    "outcome": s.get("outcome") or "answered",
                    **({"error": s["error"]} if isinstance(s.get("error"), dict) else {}),
                }
                for s in states
            ]
            for result in results:
                live = self.sessions.get(result["session_id"])
                undelivered = self._undelivered_view(live) if live is not None else []
                if undelivered:
                    result["undelivered_messages"] = undelivered
            rid = "group:" + ":".join(f"{r['session_id']}:{r.get('turn_id') or 'current'}" for r in results)
            payload = {
                "state": "done",
                "result_id": rid,
                "final_response": results[0]["final_response"] if len(results) == 1 else None,
                "results": results,
            }
            errors = engine_errors_of(results)
            if errors:
                payload["engine_errors"] = errors
            return payload
        if any(
            s["status"] in ("crashed", "terminated", "interrupted") and not s.get("completion_reported")
            for s in states
        ):
            return {"state": "failed", "error": "one or more sessions failed", "results": states}
        return {"state": "waiting"}

    @staticmethod
    def _session_turn_outcome(session: AgentSession) -> Dict[str, Any]:
        """The live session's ended-turn outcome, for a wait result entry."""
        outcome = str(getattr(session, "last_turn_outcome", None) or "answered")
        if outcome not in ("error", "aborted"):
            return {"outcome": "answered"}
        fields: Dict[str, Any] = {"outcome": outcome}
        if outcome == "error":
            error = getattr(session, "last_turn_error", None)
            fields["error"] = (
                dict(error) if isinstance(error, dict)
                else {"kind": "other", "retryable": False, "message": str(session.final_response or "")}
            )
        return fields

    def _subagent_cleanup_due(self, sess: AgentSession, now: float) -> bool:
        timeout = self.subagent_idle_timeout_minutes
        since = getattr(sess, "_inactive_since", None)
        return bool(
            timeout > 0 and sess.launch_source == "agent"
            and sess.status in INACTIVE_SESSION_STATUSES and since is not None
            and now - since >= timeout * 60
            and not sess.pending_interaction and not sess.pending_question_id
            and not sess.tui_writer.busy()
        )

    async def cleanup_idle_subagents(self) -> int:
        """Archive expired parent-owned sessions through the normal close path."""
        closed = 0
        for sid, sess in list(self.sessions.items()):
            if self._shutting_down:
                break
            if not self._subagent_cleanup_due(sess, time.monotonic()):
                continue
            # A resume may replace the session while we wait for its lock.
            async with self._resume_lock(sid):
                if (self.sessions.get(sid) is not sess or self._shutting_down
                        or not self._subagent_cleanup_due(sess, time.monotonic())):
                    continue
                try:
                    result = await self._close_session(sid, source="auto_cleanup")
                    closed += int(result["found"])
                except Exception:
                    logger.exception("Automatic cleanup failed for %s; will retry", sid)
        return closed

    async def _subagent_cleanup_loop(self):
        while not self._shutting_down:
            await asyncio.sleep(SUBAGENT_CLEANUP_INTERVAL_SEC)
            await self.cleanup_idle_subagents()

    def _schedule(self, coroutine):
        """Track callback/watch tasks so shutdown cannot race their final snapshots."""
        if self._shutting_down:
            coroutine.close()
            return None
        task = asyncio.create_task(self.db.run_internal(coroutine))
        self._background_tasks.add(task)
        def finished(done):
            coroutine.close()  # Also release a coroutine cancelled before run_internal started.
            self._background_tasks.discard(done)
            if not done.cancelled() and done.exception() is not None:
                error = done.exception()
                logger.error("Hub background task failed", exc_info=(type(error), error, error.__traceback__))
        task.add_done_callback(finished)
        return task

    def _exit_callback(self, session, exit_code):
        sid = session.session_id if isinstance(session, AgentSession) else str(session)
        task = self._schedule(self._on_session_exit(session, exit_code))
        if task is None:
            return
        # kimi 4: a shutdown that starts while this finalization runs waits for it instead of
        # cancelling it, so a natural exit keeps its native drain, final row and one event.
        self._exit_tasks[sid] = task

        def finished(_done, key=sid, tracked=task):
            if self._exit_tasks.get(key) is tracked:
                self._exit_tasks.pop(key, None)
        task.add_done_callback(finished)

    def _tool_callback(self, session_id, tool_name, tool_arg):
        self._schedule(self._on_tui_tool_detected(session_id, tool_name, tool_arg))

    def _initial_discovery(self) -> None:
        try:
            self.load_profiles()
        except Exception:
            pass
        finally:
            self._discovery_ready.set()

    def wait_for_discovery(self, timeout: float = 60.0) -> bool:
        """Blocks until the startup discovery thread finished (used by scripts and tests)."""
        return self._discovery_ready.wait(timeout)

    # ---- The terminal core (§5.1, §5.3, §6.6) -------------------------------------------

    def _ensure_core(self) -> Core:
        """The hub's one Core, created on first use and held for the hub's lifetime (§5.1)."""
        if self.core is None:
            self.core = Core(notify=self._notify_core_tick, log=self._log_core_line)
        return self.core

    def _close_terminal_sockets(self, session_id: str) -> int:
        """`close_sockets` (W7): every console socket of the id is asked to close with 1000.

        Blocking (the §5.2 registry deadline), so every caller runs it off the loop. The core's
        `retire` closes them as well; this is what reaches a socket before a retire that the core
        refuses and the hub retries, and what a stop does without retiring anything.

        r4b #3: the socket diagnostics are the loop's (`_note_socket_drops` is called from the tick),
        so this worker does not touch `_socket_drops`; the caller forgets them on the loop.
        """
        core = self.core
        if core is None:
            return 0
        try:
            closed = int(core.close_sockets(session_id))
        except Exception:
            logger.exception("terminal core: closing the sockets of %s failed", session_id)
            return 0
        if closed:
            logger.debug("terminal core: closed %d console socket(s) of %s", closed, session_id)
        return closed

    @staticmethod
    def _log_core_line(line: str) -> None:
        """`log`: spawn, kill and panic lines the core hands over, so hub.log holds their trace."""
        logger.info("%s", line)

    def _notify_core_tick(self) -> None:
        """The core's ticker calls this from its own thread: one loop wake for all sessions (§5.3).

        `call_soon_threadsafe` is the only way to wake a Proactor loop; a closed loop just means the
        hub is going away, and the next tick is dropped with it.
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._on_core_tick)
        except RuntimeError:
            pass

    def _on_core_tick(self) -> int:
        """One `drain()`, applied record by record, then what a record asks the hub to do.

        Each record costs its own session and nothing else (§6.3, master `3874299`): an exception
        while applying one is logged against that session and the next record still applies.
        Returns how many records the drain carried, so the stop can tell a quiet core from one whose
        death record has not gone out yet (r2-kimi 2).
        """
        core = self.core
        if core is None:
            return 0
        records = core.drain()
        for record in records:
            session_id = str(record.get("session_id") or "")
            try:
                sess = self.sessions.get(session_id)
                closed = None if sess is not None else self._closed_sessions.get(session_id)
                outcome = ""
                if sess is not None:
                    outcome = sess.apply_core_record(record)
                    if outcome == "late_code" and not sess.superseded:
                        # F2: the code the death record lacked arrived after the final row was
                        # written; rewrite that row once, with no second lifecycle event. A
                        # superseded predecessor writes its own final row in `_end_predecessor`.
                        self._write_late_exit_code(session_id, sess)
                elif closed is not None:
                    self._apply_closed_record(session_id, closed, record)
                if session_id in self._retire_pending:
                    # Its exit record is in hand now, so `retire` will accept the id.
                    self._schedule(self._retire_ended_session(
                        session_id, self._retire_pending.get(session_id), retry="record"))
                # §6.4: the console's resize is a request the core recorded and never applied; the
                # hub's policy runs it off this loop. A socket's own loss is a diagnostic and stays
                # out of the ring's `dropped_bytes` (§5.4). Queueing cannot fail: the consumer is
                # created here, on the loop.
                requests = record.get("resize_requests") or ()
                if requests:
                    self._queue_terminal_requests(session_id, requests)
                self._note_socket_drops(session_id, record.get("socket_drops") or ())
            except Exception:
                logger.exception("terminal core: drain record for %s failed", session_id)
        return len(records)

    def _apply_closed_record(self, session_id: str, closed: AgentSession,
                             record: Dict[str, Any]) -> None:
        """Applies a drain record to an id the hub already closed and archived (r3-kimi 2, r2-kimi 5).

        The close wrote the row and left the object as the id's tombstone, because the core refuses
        to retire an id whose death record no drain has carried. That record can arrive one drain
        later (contract 5), so it is the tombstone's to apply: the death state now (`_alive`,
        crash flag), never a second lifecycle event or a second end reason, and the exit code it
        carries (`None` included, which leaves a code a late record already wrote alone).

        The row is then rewritten once, and `_await_late_code_write` makes the retire that follows
        wait for it: a retire takes the core's id away, and the code has no other reader. Nothing is
        routed to a successor; a resume drops the tombstone with its incarnation (r2-kimi 5).
        """
        code = record.get("exit_code")
        if record.get("alive") is False and closed._alive:
            # The death the close's kill published, withheld by the core until this drain.
            closed._alive = False
            closed._died_crashed = closed._died_crashed or bool(record.get("crashed"))
            if code is not None:
                closed.exit_code = code
        elif code is not None and closed._alive is False and closed.exit_code is None:
            # r2-kimi 5: the code the death record lacked, learned after the row was written.
            closed.exit_code = code
        else:
            return
        closed.end_reason = closed.end_reason or closed.classify_end_reason(closed.exit_code)
        closed.status = closed.end_reason or closed.status
        self._write_late_exit_code(session_id, closed)

    def _queue_terminal_requests(self, session_id: str, requests: Any) -> bool:
        """Hands one drain record's resize requests to the id's consumer.

        The core records the console's size request and never applies it; `_terminal_request_consumer`
        applies it through `resize_async`, which awaits the blocking core calls in worker threads, so
        this queue (and this tick) never waits on the core (r4b #2).

        A record for an id the hub no longer lists queues nothing (omp 4b F4): the pane is gone and
        its intent must not resize the panes that are still there. `_apply_resize_request` re-checks
        at apply time, for the window between this call and the consumer's turn.
        """
        if self.sessions.get(session_id) is None:
            logger.debug("terminal core: %d resize request(s) for an unlisted id %s dropped",
                         len(requests), session_id)
            return False
        queue = self._terminal_request_queues.get(session_id)
        if queue is None:
            queue = asyncio.Queue()
            self._terminal_request_queues[session_id] = queue
        for request in requests:
            queue.put_nowait(("resize", request))
        existing = self._terminal_request_consumers.get(session_id)
        if existing is None or existing.done():
            # A consumer that ended (its idle exit, or a close's cancel) has its map entry removed by
            # its done callback, which runs a loop turn after the task ends; this check covers the
            # one drain that can arrive inside that window, or its requests would wait for a new one.
            if existing is not None:
                self._terminal_request_consumers.pop(session_id, None)
            task = self._schedule(self._terminal_request_consumer(session_id, queue))
            if task is None:
                # The hub is stopping: the stop has already drained or cancelled consumers and
                # nothing it is about to archive may still reach the core.
                queue.put_nowait(_REQUESTS_CLOSED)
                self._terminal_request_queues.pop(session_id, None)
                return True
            self._terminal_request_consumers[session_id] = task

            def finished(_done, key=session_id, tracked=task):
                if self._terminal_request_consumers.get(key) is tracked:
                    self._terminal_request_consumers.pop(key, None)

            task.add_done_callback(finished)
        return True

    async def _terminal_request_consumer(self, session_id: str, queue: "asyncio.Queue") -> None:
        """Applies one session's queued requests, one at a time, each kind in its own order (r4b #2).

        The consumer exists so a burst of console requests costs the loop nothing: each one's
        blocking core call (`write`'s queue deadline, `feed`, `resize`'s table deadline) runs in a
        worker, and `resize_session_from_client`'s fan-out, the session dict and the virtual line
        callbacks stay on this loop. One request that raises costs that request only (master
        3874299). The consumer ends at the sentinel the close and the stop enqueue, or at cancelling.

        r4 #5: each turn runs as its own task (`_apply_request_tracked`), because cancelling this
        consumer does not cancel the worker call its turn is awaiting; the close and the stop wait
        for that task instead of letting it reach the core afterwards.
        """
        idle = 0
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=REQUEST_CONSUMER_IDLE_SEC)
                idle = 0
            except asyncio.TimeoutError:
                idle += 1
                if idle < REQUEST_CONSUMER_IDLE_TICKS or self._shutting_down:
                    continue
                # Nothing has arrived for a while, and the drain tick creates a consumer on demand,
                # so this one can end and leave no task per quiet session.
                if queue.empty():
                    if (self._terminal_request_queues.get(session_id) is queue
                            and self.sessions.get(session_id) is None):
                        # omp 9: an id that left the hub without a close (a failed resume) keeps
                        # no empty queue behind either; a listed id keeps it, because the next
                        # record enqueues through the same object.
                        self._terminal_request_queues.pop(session_id, None)
                    break
                continue
            if item is _REQUESTS_CLOSED:
                queue.task_done()
                break
            kind, payload = item
            try:
                await self._apply_request_tracked(session_id, kind, payload)
            finally:
                queue.task_done()
        # Apply what was already queued when a close or a stop asked for the end: those requests
        # arrived before the session was dropped, and the core still has the id.
        while not queue.empty():
            item = queue.get_nowait()
            if item is _REQUESTS_CLOSED:
                queue.task_done()
                continue
            kind, payload = item
            try:
                await self._apply_request_tracked(session_id, kind, payload, at_end=True)
            finally:
                queue.task_done()

    async def _apply_request_tracked(self, session_id: str, kind: str, payload: Any,
                                     at_end: bool = False) -> None:
        """Applies one request in its own task and waits for it; a cancelled wait leaves it tracked.

        The task is not a child of this consumer on purpose (r4 #5): when the consumer is cancelled
        at its grace, the core call already running in a worker keeps running, and this manager can
        still await the task through `_terminal_request_applies` before the id leaves the core.
        """
        task = asyncio.create_task(self._apply_one_request(session_id, kind, payload, at_end=at_end))
        tracked = self._terminal_request_applies.setdefault(session_id, set())
        tracked.add(task)

        def finished(_done, key=session_id, done=task, group=tracked):
            group.discard(done)
            if not group and self._terminal_request_applies.get(key) is group:
                self._terminal_request_applies.pop(key, None)

        task.add_done_callback(finished)
        await asyncio.wait([task])

    async def _apply_one_request(self, session_id: str, kind: str, payload: Any,
                                 at_end: bool = False) -> None:
        """One queued request, isolated: a raise costs that request only (master 3874299)."""
        try:
            if kind == "resize":
                await self._apply_resize_request(session_id, payload)
        except Exception:
            logger.exception("terminal core: %s request for %s failed%s", kind, session_id,
                             " at drain" if at_end else "")

    def _core_call_guard(self, session_id: str) -> Callable[[], None]:
        """The worker-side check of r4 #5: a call for an id the hub dropped refuses before the core.

        The close removes the id from `sessions` before it ends the consumer and before
        `close_sockets`/`retire`, and the stop shuts the core down after its own bounded wait; a
        call the consumer handed to a worker before either point refuses here. The check and the
        call are two steps, so a worker already past the check when the bounded wait runs out can
        still enter the core, which answers a killed or retired entry with an error the request
        path logs (DECISIONS `worker-guard-bound`). `CoreCallRefused` is a `KeyError`, what the
        core answers for an id it no longer has, so every seam caller already handles it.
        """
        def check() -> None:
            if self._core_calls_closed or self.sessions.get(session_id) is None:
                raise CoreCallRefused(session_id)
        return check

    async def _apply_resize_request(self, session_id: str, request: Any) -> bool:
        """One console resize, with the console path's defaults (120x36, `propagate` true by default).

        Returns False when the id left the hub's list before the request was applied (r4b F4):
        propagation would otherwise resize every other pane for a session the user cannot see.
        """
        position = (max(20, int(request.get("cols", 120))), max(5, int(request.get("rows", 36))),
                    bool(request.get("propagate", True)))
        if self.sessions.get(session_id) is None:
            logger.debug("terminal core: resize for an unlisted id %s dropped", session_id)
            return False
        await self.resize_session_from_client(
            session_id, position[0], position[1], propagate_background=position[2],
            guard=self._core_call_guard(session_id))
        return True

    async def _await_request_applies(self, session_ids: Any, until: float) -> None:
        """Waits, until `until` (monotonic), for the core calls cancelled consumers left running.

        r4 #5: a `to_thread` call outlives the coroutine that awaited it, so a close or a stop that
        only cancelled the consumer could still have that call reach the core after `retire`,
        `kill_all` or `shutdown`. The wait is bounded by the caller's own deadline.
        """
        pending = [task for session_id in session_ids
                   for task in self._terminal_request_applies.get(session_id, ())
                   if not task.done()]
        if not pending:
            return
        _done, still = await asyncio.wait(pending, timeout=max(0.0, until - time.monotonic()))
        if still:
            logger.warning("terminal core: %d core call(s) of queued requests were still in flight",
                           len(still))

    async def _finish_terminal_requests(self, session_id: str, timeout: float) -> None:
        """Ends this id's consumer and settles what it still holds, bounded by `timeout`.

        The stop calls this while its sessions are still listed, so their queued requests are
        applied before `close_sockets` and `shutdown`. The close path calls it after the id left
        the hub's list, so that queue applies nothing (omp 4b F4): what is finished there is the
        consumer itself, past `timeout` by cancelling it, so no task outlives the close and no
        wedged core call can hold it. The sentinel goes in before the wait, so a consumer that was
        idle exits at once instead of waiting out its idle ticks. r4 #5: the same share then waits
        for the worker call the cancelled consumer may still have in flight, so nothing of the id
        reaches the core after the caller's `close_sockets`/`retire`.
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        queue = self._terminal_request_queues.pop(session_id, None)
        if queue is not None:
            queue.put_nowait(_REQUESTS_CLOSED)
        task = self._terminal_request_consumers.get(session_id)
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task),
                                       timeout=max(0.0, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                # The consumer's own turn did not finish inside the share this close or stop gave
                # it. `shield` kept it from being cancelled by the deadline, so cancel it here: no
                # task may outlive the close, and a wedged core call must not hold it.
                task.cancel()
                logger.warning("terminal core: %s's queued requests did not finish before its close",
                               session_id)
            except Exception:
                logger.exception("terminal core: finishing the requests of %s failed", session_id)
        await self._await_request_applies((session_id,), deadline)

    async def _end_terminal_requests(self, session_id: str) -> None:
        """Ends an id's consumer and its queue the way every path that drops it does (r4 #3).

        The close and a failed resume both take the id out of the hub's hands; each calls this
        before its own core calls, so a request queued for the incarnation that is gone is never
        applied to the next one (and a retry resume never receives a stale request).
        """
        await self._finish_terminal_requests(session_id, REQUEST_CONSUMER_DRAIN_SEC)

    def _note_socket_drops(self, session_id: str, drops: Any) -> None:
        """Keeps one console socket's cumulative loss per `(session id, handle)` (§5.4).

        The key needs both: the core numbers handles per session id, so two ids' handles collide.
        The loss is that socket's own and is never added to the ring's `dropped_bytes`; a socket
        that detached reports its final count once, so the newest number is the truth.
        """
        for handle, dropped in drops:
            key = (session_id, int(handle))
            dropped = int(dropped)
            if dropped <= self._socket_drops.get(key, 0):
                continue
            self._socket_drops[key] = dropped
            logger.warning("terminal socket %s of %s dropped %d bytes (slow client)",
                           handle, session_id, dropped)

    def _forget_socket_drops(self, session_id: str) -> None:
        """Drops the diagnostics of an id that left the core for good (retire, stop)."""
        for key in [key for key in self._socket_drops if key[0] == session_id]:
            self._socket_drops.pop(key, None)

    def _next_incarnation(self, session_id: str) -> int:
        """Bumps and returns an id's incarnation; installing one cancels a pending retire (F3).

        The generation is what a pending drop is about: a resume's new object is a new incarnation,
        so a retire queued for the predecessor must never be retried against it (r2-kimi 6), and a
        closed id's tombstone goes with it; a late code is never routed to the successor (r2-kimi 5).
        """
        generation = self._incarnations.get(session_id, 0) + 1
        self._incarnations[session_id] = generation
        self._clear_retire(session_id)
        self._closed_sessions.pop(session_id, None)
        return generation

    def _clear_retire(self, session_id: str) -> None:
        self._retire_pending.pop(session_id, None)
        self._retire_attempts.pop(session_id, None)
        self._retire_backoff.pop(session_id, None)

    def _drop_stale_retire(self, session_id: str, incarnation: int) -> None:
        """Forgets a drop that belongs to an incarnation a resume has replaced (r2-kimi 7).

        Only an entry that still names that old incarnation is removed, and no timer is armed for
        it: a newer incarnation's own pending drop is none of this call's business.
        """
        if self._retire_pending.get(session_id) == incarnation:
            self._clear_retire(session_id)

    def _resume_in_flight(self, session_id: str) -> bool:
        """Whether a resume currently owns this id, so nothing may drop it from the core (R1)."""
        lock = self._resume_locks.get(session_id)
        return bool(lock is not None and lock.locked())

    def _retire_retry_delay(self, session_id: str) -> float:
        """A refused drop retries every 250 ms, then every 5 s once its fast attempts are spent."""
        attempts = self._retire_attempts.get(session_id, 0)
        return RETIRE_RETRY_SLOW_SEC if attempts > RETIRE_RETRY_MAX_ATTEMPTS else RETIRE_RETRY_INTERVAL_SEC

    def _queue_retire_retry(self, session_id: str, incarnation: int, retry: str) -> None:
        """Keeps a refused drop and decides when it is tried again (r2-kimi 6).

        The entry stays until `retire` succeeds, the core no longer knows the id, or a resume of that
        exact incarnation cancels it. Only the timer's own attempts count towards the cap, and
        passing it just slows the retries down: the ring and screen are still in the core.
        """
        self._retire_pending[session_id] = incarnation
        if retry == "timer":
            attempts = self._retire_attempts.get(session_id, 0) + 1
            self._retire_attempts[session_id] = attempts
            if attempts == RETIRE_RETRY_MAX_ATTEMPTS + 1:
                logger.warning(
                    "terminal core: retire(%s) refused %d times; retrying every %g s until it succeeds",
                    session_id, attempts, RETIRE_RETRY_SLOW_SEC)
        self._retire_backoff[session_id] = time.monotonic() + self._retire_retry_delay(session_id)
        self._arm_retry_timer()

    async def _await_late_code_write(self, session_id: str) -> None:
        """Lets the row write a late code needs finish before `retire` takes the core's answer away."""
        task = self._late_code_writes.get(session_id)
        if task is None or task.done():
            return
        try:
            await asyncio.wait([task], timeout=LATE_CODE_WRITE_WAIT_SEC)
        except Exception:
            logger.exception("terminal core: waiting for the final row write of %s failed", session_id)
        if not task.done():
            logger.warning("terminal core: retire(%s) did not wait for its final row write",
                           session_id)

    async def _retire_ended_session(self, session_id: str, incarnation: Optional[int] = None,
                                    retry: str = "direct") -> None:
        """`retire` (rtc-retire): an ended session leaves the core's table for good.

        Called where the hub drops a session (`_close_session`, the failed resume). The core refuses
        an id whose exit record no drain has carried yet (`ValueError`), one whose spawn, attach or
        retire is in flight (`ValueError` "… in flight; retry"), or a table that is busy
        (`TimeoutError`); the id stays pending, bound to the incarnation it was dropped for, and its
        arrival or the retry timer tries again.

        `retry` says who asks: "direct" is the caller that owns the operation (it may hold the
        resume lock, and its own cleanup must go through), "record" is the drain that saw the id's
        exit record, "timer" is the background retry. Both deferred kinds wait a resume out: a drop
        that lands mid-resume closes the fan-out the successor is about to take over (A1, Q11). Only
        the timer's refusals count towards RETIRE_RETRY_MAX_ATTEMPTS.

        Every awaited result is checked against the id's incarnation before pending state is
        touched: a resume that ran while the core call waited owns the id now (r2-kimi 7).
        """
        if incarnation is not None and self._incarnations.get(session_id) not in (None, incarnation):
            # A resume installed a successor while this retry waited: the drop is history.
            self._drop_stale_retire(session_id, incarnation)
            return
        if incarnation is None:
            incarnation = self._incarnations.get(session_id, 0)
        if retry != "direct" and self._resume_in_flight(session_id):
            # The resume's own spawn/attach_text replaces the entry and takes the fan-out over, so
            # dropping the id now would close the sockets it is handing to its successor (R1).
            if self._retire_pending.get(session_id) == incarnation:
                self._arm_retry_timer()
            return
        if session_id in self._retire_inflight:
            return
        core = self.core
        if core is None:
            self._clear_retire(session_id)
            return
        held: Optional["asyncio.Lock"] = None
        if retry != "direct":
            # r3-kimi 3: the guard above reads the lock once, so a resume could install its
            # successor while this retire was already past it, and the retire would then close the
            # fan-out and socket set the successor had just taken over. Holding the resume lock
            # across the core call closes that window from this side: no resume can start inside
            # it. A locked resume defers instead (the check above), so this never waits on one.
            lock = self._resume_lock(session_id)
            if lock.locked():
                if self._retire_pending.get(session_id) == incarnation:
                    self._arm_retry_timer()
                return
            # `Lock.acquire` sets the flag before its first suspension point, so this cannot
            # interleave with a resume's own acquisition.
            await lock.acquire()
            held = lock
        self._retire_inflight.add(session_id)
        try:
            await self._await_late_code_write(session_id)
            retired = await asyncio.to_thread(core.retire, session_id)
        except (ValueError, TimeoutError):
            if self._incarnations.get(session_id) not in (None, incarnation):
                # The id was resumed while the core call waited: this refusal belongs to the
                # incarnation that is gone, so nothing is queued and no timer is armed for it.
                self._drop_stale_retire(session_id, incarnation)
                return
            self._queue_retire_retry(session_id, incarnation, retry)
            return
        except Exception:
            logger.exception("terminal core: retire(%s) failed; dropping its tombstone", session_id)
            if self._incarnations.get(session_id) in (None, incarnation):
                # r4 #4: a retry cannot fix this (the core's `guarded` panic wrapper raises
                # `RuntimeError`, a seam type error raises `TypeError`), so nothing may keep the id
                # and its object for the hub's life: the tombstone goes with the pending drop, and
                # one ERROR line names the id the core still holds.
                self._clear_retire(session_id)
                self._closed_sessions.pop(session_id, None)
                self._forget_socket_drops(session_id)
            return
        finally:
            self._retire_inflight.discard(session_id)
            if held is not None:
                held.release()
        if self._incarnations.get(session_id) not in (None, incarnation):
            self._drop_stale_retire(session_id, incarnation)
            return
        self._clear_retire(session_id)
        # The core no longer holds the id (removed, or never had it): its tombstone has no reader.
        self._closed_sessions.pop(session_id, None)
        self._forget_socket_drops(session_id)
        if retired:
            logger.debug("terminal core: retired %s", session_id)

    def _arm_retry_timer(self) -> None:
        """Arms the one background retry timer for a refused retire.

        A refused retire waits on a core call that missed its deadline, not on a new drain record: a
        quiet id publishes none. A backed-off drop is only due at its own time, so the timer takes
        the earliest one (r2-kimi 6).
        """
        loop = self._loop
        if loop is None or loop.is_closed() or self._shutting_down or self._retry_timer is not None:
            return
        now = time.monotonic()
        delays = [max(0.0, self._retire_backoff.get(session_id, now) - now)
                  for session_id in self._retire_pending]
        delay = min(delays) if delays else RETIRE_RETRY_INTERVAL_SEC
        self._retry_timer = loop.call_later(delay, self._retry_timer_fire)

    def _retry_timer_fire(self) -> None:
        self._retry_timer = None
        now = time.monotonic()
        due = [(session_id, incarnation) for session_id, incarnation in self._retire_pending.items()
               if self._retire_backoff.get(session_id, 0.0) <= now]
        for session_id, incarnation in due:
            # A retry in flight must not be scheduled twice, and the floor keeps the timer out of a
            # fire-now loop while it runs; a refusal refines the time in `_queue_retire_retry`.
            self._retire_backoff[session_id] = now + self._retire_retry_delay(session_id)
            self._schedule(self._retire_ended_session(session_id, incarnation, retry="timer"))
        if self._retire_pending:
            self._arm_retry_timer()

    def _write_late_exit_code(self, session_id: str, session: AgentSession) -> None:
        """Schedules the one row rewrite a late code needs, remembered so a retire waits for it."""
        task = self._schedule(self._rewrite_late_exit_code(session))
        if task is None:
            return
        self._late_code_writes[session_id] = task

        def finished(_done, key=session_id, tracked=task):
            if self._late_code_writes.get(key) is tracked:
                self._late_code_writes.pop(key, None)

        task.add_done_callback(finished)

    async def _rewrite_late_exit_code(self, session: AgentSession) -> None:
        """SF3/F2: the code the death record lacked arrived after the final row was written.

        The row is rewritten from the object (the late record already updated its code and end
        reason) and no second lifecycle event is emitted: the death path already emitted that one.
        A closed id's object is its tombstone until `retire` succeeds, so its archived row is
        repaired too; an object a resume replaced never writes, the successor owns the row now
        (r2-kimi 4/5).

        r4 #2: the identity is checked again after the only await on this path, immediately before
        the row is built and written. The screen read is a worker round trip now, so a resume can
        replace the id inside it; without the recheck the old object wrote its archived state after
        a live successor's row and left that successor archived as crashed. The row write itself
        is not inside the id's resume lock: a deferred retire holds that lock across its core call
        and waits here for the row write (`_await_late_code_write`), so taking it would turn that
        wait into a one-second stall (`LATE_CODE_WRITE_WAIT_SEC`) and drop the code it protects.
        """
        session_id = session.session_id

        def owns_the_id() -> bool:
            return (self.sessions.get(session_id) is session
                    or self._closed_sessions.get(session_id) is session)

        if not owns_the_id():
            return
        # r3-kimi 4/7: `_last_screen_text` would read the core here, on the loop; the 80-row read
        # runs in a worker, and the rest of the row is not this rewrite's business: empty text
        # stores nothing, so the scrollback and the raw ring keep what the row already holds.
        snapshot: Dict[str, Any] = dict(EMPTY_SNAPSHOT)
        try:
            snapshot["screen_text"] = (await asyncio.to_thread(session.read_screen, 80)).text
        except Exception:
            logger.exception("terminal core: screen of %s for its late code failed", session_id)
        if not owns_the_id():
            logger.debug("terminal core: %s was resumed during its late code's read; row left to it",
                         session_id)
            return
        self._finalize_session(session, snapshot=snapshot)
        await self.persist_session(session, final=True, snapshot=snapshot)

    async def _end_predecessor(self, session_id: str, old: Optional[AgentSession]) -> None:
        """kimi 5: an incarnation a resume is about to replace gets its own ending, once.

        The core's table insert drops a death record that was never drained, so the predecessor's
        records are drained while `sessions[id]` still maps to the old object; its exit path then
        writes the old final row and its one lifecycle event, and the successor starts clean.

        The core may withhold that record for one tick (contract 5), and the kill's own record is
        published when the process is gone, so the drain repeats until the predecessor's death has
        been applied: the successor's spawn is what would otherwise swallow it (R6). The kill is a
        supersede, not a death: the object is marked so its own end state survives it (R2).

        A code the core learned only now, for a predecessor whose final row was already written,
        gets that row rewritten here: once the successor is installed the identity guard correctly
        refuses it, and the code would never reach the archive (r2-kimi 4).
        """
        if old is None or self.core is None:
            return
        old.mark_superseded()
        code_before = old.exit_code
        ended_before = old.ended_at is not None
        try:
            if old.is_process_alive():
                # A process that already died is left to the drain, which still has its death
                # record queued.
                await asyncio.to_thread(old.kill, KILL_GRACE_MS)
        except Exception:
            logger.debug("terminal core: ending the predecessor of %s failed", session_id, exc_info=True)
        deadline = time.monotonic() + PREDECESSOR_DEATH_WAIT_SEC
        while True:
            try:
                self._on_core_tick()
            except Exception:
                logger.exception("terminal core: drain of %s's predecessor failed", session_id)
                break
            if not old._alive or time.monotonic() >= deadline:
                break
            await asyncio.sleep(PREDECESSOR_DEATH_POLL_SEC)
        if ended_before and old.exit_code != code_before:
            try:
                await self._rewrite_late_exit_code(old)
            except Exception:
                logger.exception("terminal core: the late code of %s did not reach its final row",
                                 session_id)
        task = self._exit_tasks.get(session_id)
        if task is not None and not task.done():
            try:
                await asyncio.wait([task], timeout=NATIVE_TRANSCRIPT_DRAIN_SEC + 0.5)
            except Exception:
                pass

    async def resize_session_from_client(
        self,
        session_id: str,
        cols: int,
        rows: int,
        propagate_background: bool = True,
        guard: Optional[Callable[[], None]] = None,
    ) -> None:
        """Resizes the target session and tracks the console's viewport dimensions.

        When the console is in single-window mode (`propagate_background=True`), all live TUI
        sessions share the same single-pane viewport dimensions so background sessions stay sized
        to the main window instead of remaining at the initial 120x36 default.

        Async since r4b #2: every core `resize` it makes can wait on the core's table/console
        deadline, so each one runs in a worker while the session dict stays on the loop. The
        target's request is applied before the propagation's, which is the arrival order the pane
        sees. `guard` is the drain consumer's worker-side check for the target (r4 #5); the
        background panes are the hub's own list, taken here on the loop.
        """
        c = max(20, int(cols or 120))
        r = max(5, int(rows or 36))
        self.default_cols = c
        self.default_rows = r
        target = self.sessions.get(session_id)
        if target is not None:
            await target.resize_async(c, r, guard=guard)
        if propagate_background:
            for sid, sess in list(self.sessions.items()):
                if sid == session_id or sess is None:
                    continue
                if sess.kind == "tui" and (
                    sess.is_process_alive() or sess.status in ("starting", "running", "waiting_parent")
                ):
                    await sess.resize_async(c, r)

    # ---- V2: transcript ownership ---------------------------------------------------------

    @staticmethod
    def _session_spawn_anchor(session: AgentSession) -> float:
        """Q2: when the child process really started (falls back to the session's bookkeeping time)."""
        return float(getattr(session, "spawned_at", None) or session.created_at)

    @staticmethod
    def _conversation_creation_time(path: Path, levels_up: int = 0) -> tuple:
        """(creation timestamp, is_a_real_birth_time) of the conversation a transcript belongs to.

        Windows has a real creation time: `st_birthtime` on Python 3.12+. `levels_up` walks from the
        transcript file to its conversation directory.
        """
        target = Path(path)
        for _ in range(max(0, int(levels_up))):
            target = target.parent
        try:
            st = target.stat()
        except OSError:
            return None, False
        birth = getattr(st, "st_birthtime", None)
        if birth is not None:
            return float(birth), True
        return float(st.st_ctime), False

    @classmethod
    def _conversation_created_after(cls, path: Path, session: AgentSession, levels_up: int = 0) -> bool:
        """True when the conversation this file belongs to was created after the process started.

        A transcript that already existed before the launch belongs to another conversation; attaching
        to it is the V2 bug (a second session reporting the first session's thoughts). Q2: with a real
        creation time there is no negative slack; the 1 s slack only covers the fallback where
        `st_ctime` is metadata-change time rather than creation time.
        """
        created, exact = cls._conversation_creation_time(path, levels_up)
        if created is None:
            return False
        anchor = cls._session_spawn_anchor(session)
        if exact:
            return created >= anchor
        return created >= (anchor - 1.0)

    @staticmethod
    def _transcript_key(path: Path) -> str:
        return os.path.normcase(os.path.abspath(str(path)))

    def _transcript_claimed_by_other(self, path: Path, session: AgentSession) -> bool:
        key = self._transcript_key(path)
        with self._transcript_lock:
            owner = self._claimed_transcripts.get(key)
        return bool(owner) and owner != session.session_id

    def _transcript_marker_ids(self, path: Path) -> Set[str]:
        """Q2: hub session ids named in the transcript's first chunk (the task carries session_id=<id>).

        Only the head of the file is read, because the session marker travels with the initial task; the
        answer is cached until the file grows, so a steady-state scan costs one stat.  A record only
        grows at its end, so once the cached read covered the whole head it stays valid.
        """
        try:
            size = Path(path).stat().st_size
        except OSError:
            return set()
        key = self._transcript_key(path)
        cached = self._marker_scan_cache.get(key)
        if cached and (cached[0] == size or TRANSCRIPT_MARKER_SCAN_BYTES <= cached[0] <= size):
            return set(cached[1])
        try:
            with open(path, "rb") as fh:
                chunk = fh.read(TRANSCRIPT_MARKER_SCAN_BYTES)
        except OSError:
            return set()
        ids = set(TRANSCRIPT_MARKER_RE.findall(chunk.decode("utf-8", "replace")))
        self._marker_scan_cache[key] = (size, frozenset(ids))
        return ids

    def _engine_transcript_lock(self, engine: str) -> asyncio.Lock:
        eng = (engine or "").strip().lower()
        with self._transcript_lock:
            lock = self._engine_transcript_locks.get(eng)
            if lock is None:
                lock = asyncio.Lock()
                self._engine_transcript_locks[eng] = lock
            return lock

    def _session_has_transcript(self, session: AgentSession) -> bool:
        if session.transcript_path:
            return True
        with self._transcript_lock:
            return session.session_id in self._claimed_transcripts.values()

    _CODEX_ROLLOUT_UUID_RE = re.compile(
        r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", re.IGNORECASE
    )

    @classmethod
    def _codex_session_meta(cls, path: Path) -> Dict[str, Any]:
        """The payload of a codex rollout's first `session_meta` record ({} when unknown yet).

        A rollout is created empty and its first record is written a moment later, and a half-written
        record is not JSON: both are ordinary states of a live file, never an error to raise into the
        watcher. Only the first few records are read because `session_meta` is the first one.
        """
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for _ in range(20):
                    line = fh.readline()
                    if not line:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(obj, dict) and obj.get("type") == "session_meta":
                        payload = obj.get("payload")
                        return dict(payload) if isinstance(payload, dict) else {}
        except OSError:
            return {}
        return {}

    @classmethod
    def _codex_session_id_from_rollout(cls, path: Path) -> Optional[str]:
        """The uuid of a codex rollout: filename tail, else session_meta.payload.id (research report)."""
        match = cls._CODEX_ROLLOUT_UUID_RE.search(Path(path).name)
        if match:
            return match.group(1)
        meta = cls._codex_session_meta(Path(path))
        value = meta.get("id") or meta.get("session_id")
        return str(value) if value else None

    @staticmethod
    def _normalize_compare_path(path: str) -> str:
        """A path comparable across case and separators (Windows: casefold + backslashes)."""
        expanded = os.path.expanduser(os.path.expandvars(str(path or "").strip()))
        return os.path.normcase(os.path.normpath(os.path.abspath(expanded)))

    def _codex_session_id_claimed_by_another(self, rollout_id: str, session: AgentSession) -> bool:
        """True when another live session's conversation_ref already names this codex session id."""
        if not rollout_id:
            return False
        for other in list(self.sessions.values()):
            if other is session or other.session_id == session.session_id:
                continue
            ref = getattr(other, "conversation_ref", None) or {}
            if str(ref.get("session_id") or "") == rollout_id:
                return True
        return False

    def _codex_rollout_ownership_problem(
        self, session: AgentSession, path: Path, check_cwd: bool = True
    ) -> str:
        """Why this rollout cannot be `session`'s own conversation ("" when nothing objects).

        A rollout belongs to this session only when its `session_meta` says so: not a guardian review
        or another session's subagent (thread_source / parent_thread_id / source.subagent), not a
        different working folder, and not a session id another live session already owns. The task's
        own rollout on disk at claim time may still be empty (meta not flushed): that is "unknown",
        not a reason to reject it, so an empty payload passes.

        `check_cwd=False` is for a rollout that already carries this session's own task marker: the
        marker is direct evidence, while the folder is a heuristic (a junction or a different drive
        spelling must not hide the session's own conversation).
        """
        meta = self._codex_session_meta(Path(path))
        if not meta:
            return ""
        if str(meta.get("thread_source") or "").strip().lower() == "guardian_review":
            return "guardian_review"
        if str(meta.get("parent_thread_id") or "").strip():
            return "parent_thread_id"
        source = meta.get("source")
        if isinstance(source, dict) and source.get("subagent"):
            return "subagent_source"
        cwd = str(meta.get("cwd") or "").strip()
        session_cwd = str(getattr(session, "cwd", "") or "").strip()
        if (check_cwd and cwd and session_cwd
                and self._normalize_compare_path(cwd) != self._normalize_compare_path(session_cwd)):
            return "cwd_mismatch"
        rollout_id = str(meta.get("id") or meta.get("session_id") or "").strip()
        if rollout_id and self._codex_session_id_claimed_by_another(rollout_id, session):
            return "session_id_taken"
        return ""

    @classmethod
    def _conversation_ref_for(cls, engine: str, path: Path) -> Dict[str, Any]:
        """The engine conversation reference the watcher just claimed (spec §4), or {} when unknown."""
        eng = (engine or "").strip().lower()
        p = Path(path)
        try:
            if eng == "omp":
                # The hub-private omp_sess_<session> dir and its <ts>_<uuid>.jsonl.
                return {"session_dir": str(p.parent), "session_file": str(p)}
            if eng == "kimi":
                # .../sessions/wd_*/session_<uuid>/agents/main/wire.jsonl
                session_dir = p.parent.parent.parent
                return {"session_id": session_dir.name, "session_dir": str(session_dir)}
            if eng == "agy":
                # .../brain/<uuid>/.system_generated/logs/transcript.jsonl
                brain_dir = p.parent.parent.parent
                return {"conversation_id": brain_dir.name, "brain_dir": str(brain_dir)}
            if eng == "codex":
                sid = cls._codex_session_id_from_rollout(p)
                return {"session_id": sid or "", "rollout_path": str(p)}
            if eng == "claude":
                return {"session_id": p.stem, "transcript_path": str(p)}
            if eng == "doubao":
                # .../.sessions/<conversation_id>/agents/<agent_id>/system/trajectory.jsonl
                conversation = p.parents[3]
                return {"session_id": conversation.name, "transcript_path": str(p)}
        except Exception:
            return {}
        return {}

    async def _claim_transcript(self, session: AgentSession, path: Path) -> bool:
        """Claims one transcript file for this session; False when another live session owns it."""
        key = self._transcript_key(path)
        with self._transcript_lock:
            owner = self._claimed_transcripts.get(key)
            if owner and owner != session.session_id:
                return False
            self._claimed_transcripts[key] = session.session_id
        session.transcript_path = Path(path)
        ref = self._conversation_ref_for(session.engine, Path(path))
        if ref:
            # Spec §3: filled as soon as the watcher claims a conversation. Merge, never replace:
            # keys another path already established (`export_rows`, `cwd`, …) must survive a claim.
            merged = dict(session.conversation_ref) if isinstance(session.conversation_ref, dict) else {}
            merged.update(ref)
            session.conversation_ref = merged
        await self.persist_session(session)
        return True

    def _release_transcripts(self, session_id: str) -> None:
        with self._transcript_lock:
            for key, owner in list(self._claimed_transcripts.items()):
                if owner == session_id:
                    del self._claimed_transcripts[key]

    async def _claim_conversation(self, session: AgentSession, candidates: List[Path], levels_up: int = 0) -> Optional[Path]:
        """Q2/Q3: marker first, then FIFO in launch order, all under one lock per engine.

        A transcript that names a hub session id belongs to that session, and no other session may
        claim it. Without a marker the earliest-spawned session of the engine that has no transcript
        yet takes the earliest-created unclaimed conversation; a later session waits its turn instead
        of grabbing the newest file.
        """
        paths = [Path(p) for p in candidates]
        if not paths:
            return None
        engine = (session.engine or "").strip().lower()
        is_codex = engine == "codex"

        def owns(path: Path, check_cwd: bool = True) -> bool:
            """P0: a codex rollout must say it is this session's conversation to be claimable."""
            if not is_codex:
                return True
            problem = self._codex_rollout_ownership_problem(session, path, check_cwd=check_cwd)
            if problem:
                logger.debug("[%s] not claiming %s: %s", session.session_id, path, problem)
                return False
            return True

        marked_for_me: List[Path] = []
        unmarked: List[Path] = []
        for path in paths:
            ids = self._transcript_marker_ids(path)
            if session.session_id in ids:
                marked_for_me.append(path)
            elif ids:
                # It names another hub session: never claim it, whatever its timestamps say.
                continue
            else:
                unmarked.append(path)

        if marked_for_me:
            for path in sorted(
                marked_for_me,
                key=lambda p: ((self._conversation_creation_time(p, levels_up)[0] or 0.0), str(p)),
            ):
                if not owns(path, check_cwd=False) or self._transcript_claimed_by_other(path, session):
                    continue
                if await self._claim_transcript(session, path):
                    return path

        async with self._engine_transcript_lock(engine):
            live = [
                s for s in list(self.sessions.values())
                if (s.engine or "").strip().lower() == engine and s.is_process_alive()
            ]
            live.sort(key=lambda s: (self._session_spawn_anchor(s), s.session_id))
            waiting = [s for s in live if not self._session_has_transcript(s)]
            if not waiting or waiting[0].session_id != session.session_id:
                # A session launched earlier has no conversation yet: this one waits its turn.
                return None
            # P0: without this session's marker a rollout is only looked for right after the spawn;
            # hours later the unmarked files belong to other conversations (a guardian review).
            unmarked_open = (
                not is_codex
                or (time.time() - self._session_spawn_anchor(session)) <= CODEX_UNMARKED_CLAIM_WINDOW_SEC
            )
            ordered = [
                p for p in unmarked
                if unmarked_open and owns(p) and self._conversation_created_after(p, session, levels_up)
            ]
            ordered.sort(
                key=lambda p: ((self._conversation_creation_time(p, levels_up)[0] or 0.0), str(p))
            )
            for path in ordered:
                if self._transcript_claimed_by_other(path, session):
                    continue
                if await self._claim_transcript(session, path):
                    return path
        return None

    @staticmethod
    def _transcript_scan_interval(elapsed: float) -> float:
        """Q8: look every second for the first minute, then every 5 s, for as long as the session lives."""
        if elapsed < TRANSCRIPT_SCAN_FAST_WINDOW_SEC:
            return TRANSCRIPT_SCAN_FAST_INTERVAL_SEC
        return TRANSCRIPT_SCAN_SLOW_INTERVAL_SEC

    def _infer_engine(self, profile_id: str, prof: Dict[str, Any]) -> str:
        if prof.get("engine"):
            return str(prof["engine"]).lower()
        pid = profile_id.lower()
        for prefix in ("omp", "kimi", "agy", "codex", "claude", "doubao", "pwsh"):
            if pid.startswith(prefix):
                return prefix
        return "generic"

    def _build_engine_model_options(
        self,
        eng: str,
        engine_info: Dict[str, Any],
        all_models: List[str],
        disabled_models: List[str],
        model_notes: Dict[str, str],
        details: List[Dict[str, Any]],
        disabled_model_groups: Optional[List[str]] = None,
        enabled_models: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """B3: the normalised `models` list the console and the routing guide use instead of raw CLI ids.

        `disabled_model_groups` / `enabled_models` are optional (older callers keep working): a
        disabled group disables every model whose id carries that aggregator prefix, except the
        models the user explicitly re-enabled. `group` is reported on every option so the console
        never has to re-derive it.
        """
        engine_levels = [str(x) for x in (engine_info.get("available_thinking_levels") or [])]
        detail_by_id: Dict[str, Dict[str, Any]] = {}
        for d in details:
            mid = str(d.get("id") or "")
            if mid and mid not in detail_by_id:
                detail_by_id[mid] = d
        disabled = set(effective_disabled_models(
            all_models, disabled_models, disabled_model_groups, enabled_models))
        notes = model_notes or {}

        def _levels_for(mid: str) -> List[str]:
            d = detail_by_id.get(mid) or {}
            supported = d.get("supported_thinking_levels")
            if isinstance(supported, list):
                return [str(x) for x in supported if x]
            if eng == "omp":
                omp_levels = d.get("omp_cli_thinking_levels")
                if isinstance(omp_levels, list):
                    return [str(x) for x in omp_levels if x]
            return list(engine_levels)

        result: List[Dict[str, Any]] = []
        if eng == "agy":
            # agy carries its thinking level in the model name suffix: group the raw ids by base.
            order: List[str] = []
            groups: Dict[str, Dict[str, Any]] = {}
            for mid in all_models:
                base, suffix = split_agy_model_id(mid)
                if base not in groups:
                    groups[base] = {"ids": [], "levels": [], "first": mid, "enabled": False}
                    order.append(base)
                grp = groups[base]
                grp["ids"].append(mid)
                if suffix and suffix not in grp["levels"]:
                    grp["levels"].append(suffix)
                if mid not in disabled:
                    grp["enabled"] = True
            for base in order:
                grp = groups[base]
                # Keep the engine's own order (low, medium, high, xhigh), then anything unexpected.
                levels = [l for l in AGY_THINKING_LEVELS if l in grp["levels"]]
                levels += [l for l in grp["levels"] if l not in AGY_THINKING_LEVELS]
                first_detail = detail_by_id.get(grp["first"]) or {}
                label = str(first_detail.get("display_name") or base)
                label = re.sub(r"\s*\((low|medium|high|xhigh)\)\s*$", "", label, flags=re.IGNORECASE).strip() or base
                _first_base, first_suffix = split_agy_model_id(grp["first"])
                result.append(
                    {
                        "id": base,
                        "label": label,
                        "thinking_levels": levels,
                        "default_thinking_level": first_suffix if first_suffix in levels else None,
                        "enabled": grp["enabled"],
                        "note": str(notes.get(base) or ""),
                        "group": extract_model_group(base),
                    }
                )
        else:
            for mid in all_models:
                d = detail_by_id.get(mid) or {}
                levels = _levels_for(mid)
                default_level = d.get("default_thinking_level")
                if default_level not in levels:
                    default_level = None
                label = str(d.get("display_name") or mid)
                result.append(
                    {
                        "id": mid,
                        "label": label or mid,
                        "thinking_levels": levels,
                        "default_thinking_level": default_level,
                        "enabled": mid not in disabled,
                        "note": str(notes.get(mid) or ""),
                        "group": extract_model_group(mid),
                    }
                )

        # Enabled first, discovery order preserved inside each group.
        return [m for m in result if m["enabled"]] + [m for m in result if not m["enabled"]]

    def _summarise_model_groups(
        self,
        eng: str,
        options: List[Dict[str, Any]],
        all_models: List[str],
        disabled_groups: List[str],
    ) -> List[Dict[str, Any]]:
        """Per-group totals for the console's group headers, in the console's rendering order.

        Groups that still have an enabled model come first, then fully-disabled ones (an aggregator
        with 60 folded groups reads as one line per group), first-seen discovery order inside each
        half. No group is reported for an engine whose ids carry no aggregator prefix.
        """
        disabled_set = set(str(g) for g in (disabled_groups or []))
        discovery_index: Dict[str, int] = {}
        for index, model in enumerate(all_models or []):
            discovery_index.setdefault(str(model), index)

        def _discovery_position(option_id: str) -> int:
            if option_id in discovery_index:
                return discovery_index[option_id]
            if eng == "agy":
                variants = [
                    discovery_index[str(model)]
                    for model in (all_models or [])
                    if str(model) in discovery_index and split_agy_model_id(str(model))[0] == option_id
                ]
                if variants:
                    return min(variants)
            return len(discovery_index) + 1

        stats: Dict[str, Dict[str, Any]] = {}
        for option in options or []:
            option_id = str(option.get("id") or "")
            group = str(option.get("group") or extract_model_group(option_id))
            if not group:
                continue
            if group not in stats:
                stats[group] = {
                    "name": group,
                    "first": _discovery_position(option_id),
                    "total": 0,
                    "enabled_count": 0,
                }
            stats[group]["total"] += 1
            if option.get("enabled"):
                stats[group]["enabled_count"] += 1

        summaries: Dict[str, Dict[str, Any]] = {}
        for group, entry in stats.items():
            total = int(entry["total"])
            enabled_count = int(entry["enabled_count"])
            summaries[group] = {
                "name": group,
                "total": total,
                "enabled_count": enabled_count,
                "disabled_count": total - enabled_count,
                "enabled": enabled_count == total and total > 0,
                "partial": 0 < enabled_count < total,
                "group_disabled": group in disabled_set,
            }
        ordered = sorted(stats, key=lambda g: stats[g]["first"])
        with_enabled = [summaries[g] for g in ordered if summaries[g]["enabled_count"] > 0]
        without_enabled = [summaries[g] for g in ordered if summaries[g]["enabled_count"] == 0]
        return with_enabled + without_enabled

    def load_profiles(self, refresh_discovery: bool = False, discovery: Optional[Dict[str, Any]] = None):
        """Rebuilds profiles from disk + discovery. Only the explicit refresh paths may discover here.

        Q5: profile-mutating methods never call this without a discovery snapshot, so they never run
        a CLI on the event loop; `_reload_after_write` is their entry point.
        """
        if discovery is None:
            discovery = self.model_discovery.discover_all(force_refresh=refresh_discovery)
        self._cached_discovery = discovery or {"engines": {}}
        data = self._read_profiles_for_load()
        if data is None:
            # Q6: the file is held by another program; keep the profiles already in memory instead of
            # replacing them with {} (the console must never show an empty list because of a lock).
            return
        self._apply_profile_data(data, self._cached_discovery)

    def _read_profiles_for_load(self) -> Optional[Dict[str, Any]]:
        """Reads the profile file for the console; None means "locked, keep what is in memory"."""
        if not self.profiles_path.exists():
            return {"profiles": {}}
        try:
            text = self._read_text_with_retries(self.profiles_path)
        except ValueError:
            return None
        except OSError:
            return {}
        try:
            data = json.loads(text)
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _default_engine_binary(engine: str) -> str:
        home = Path(os.path.expanduser("~"))
        if engine == "omp":
            return shutil.which("omp") or str(home / "AppData" / "Local" / "omp" / "omp.exe")
        if engine == "kimi":
            return shutil.which("kimi") or str(home / ".kimi-code" / "bin" / "kimi.exe")
        if engine == "agy":
            return shutil.which("agy") or str(home / "AppData" / "Local" / "agy" / "bin" / "agy.EXE")
        if engine == "codex":
            return (
                shutil.which("codex.cmd")
                or shutil.which("codex")
                or str(home / "AppData" / "Roaming" / "npm" / "codex.cmd")
            )
        if engine == "claude":
            return (
                shutil.which("claude.exe")
                or shutil.which("claude")
                or shutil.which("claude.cmd")
                or str(home / ".local" / "bin" / "claude.exe")
            )
        if engine == "doubao":
            return resolve_doubao_binary()
        return "pwsh.exe"

    def _builtin_profiles(self) -> Dict[str, Dict[str, Any]]:
        return {
            "omp": {
                "id": "omp",
                "name": "OMP（Oh-My-Pi）",
                "engine": "omp",
                "kind": "tui",
                "command": self._default_engine_binary("omp"),
                "args": [],
                "task_mode": "omp_positional",
                "startup_delay_sec": 2.0,
                "submit_key": "\r",
                "enabled": True,
                "description": "Oh-My-Pi 终端 Agent，模型与思考等级在启动时传入（--model / --thinking）。",
            },
            "kimi": {
                "id": "kimi",
                "name": "Kimi Code",
                "engine": "kimi",
                "kind": "tui",
                "command": self._default_engine_binary("kimi"),
                "args": [],
                "task_mode": "pty_input",
                "startup_delay_sec": 3.5,
                "submit_key": "\r",
                "enabled": True,
                "description": "Kimi Code CLI。模型用 -m 传入；思考等级通过环境变量 KIMI_MODEL_THINKING_EFFORT 只作用于本会话（Kimi 状态栏显示的仍是全局设置，实际请求按本会话等级）。",
            },
            "agy": {
                "id": "agy",
                "name": "Antigravity（AGY）",
                "engine": "agy",
                "kind": "tui",
                "command": self._default_engine_binary("agy"),
                "args": [],
                "task_mode": "agy_interactive_flag",
                "startup_delay_sec": 2.5,
                "submit_key": "\r",
                "enabled": True,
                "description": "Antigravity CLI。思考等级是模型名后缀（如 gemini-4-argon-high），由 Hub 按所选等级拼接。",
            },
            "codex": {
                "id": "codex",
                "name": "Codex",
                "engine": "codex",
                "kind": "tui",
                "command": self._default_engine_binary("codex"),
                "args": ["-c", "check_for_update_on_startup=false"],
                "task_mode": "codex_positional",
                "startup_delay_sec": 2.5,
                "submit_key": "\r",
                "enabled": True,
                "description": "OpenAI Codex CLI。模型用 -m 传入，思考等级用 -c model_reasoning_effort 传入。",
            },
            "claude": {
                "id": "claude",
                "name": "Claude Code",
                "engine": "claude",
                "kind": "tui",
                "command": self._default_engine_binary("claude"),
                "args": [],
                "task_mode": "claude_positional",
                "startup_delay_sec": 2.0,
                "submit_key": "\r",
                "enabled": True,
                "description": "Anthropic Claude Code CLI。模型与思考等级在启动时传入（--model / --effort），默认以 Claude 自带的 auto 模式运行（由分类器逐次批准或拦截工具调用）。",
            },
            "doubao": {
                "id": "doubao",
                "name": "豆包 CLI",
                "engine": "doubao",
                "kind": "tui",
                "command": self._default_engine_binary("doubao"),
                "args": [],
                "task_mode": "pty_input",
                "startup_delay_sec": 3.0,
                "submit_key": "\r",
                "enabled": True,
                "description": "豆包 CLI（doubao）。模型用 --model 传入，思考强度用 --effort 传入；-C 指定工作目录。",
            },
            "pwsh": {
                "id": "pwsh",
                "name": "PowerShell 7",
                "engine": "pwsh",
                "kind": "tui",
                "command": "pwsh.exe",
                "args": ["-NoLogo"],
                "startup_delay_sec": 1.0,
                "submit_key": "\r",
                "enabled": True,
                "description": "交互式 PowerShell 7 终端。",
            },
        }

    def _apply_profile_data(self, data: Dict[str, Any], discovery: Dict[str, Any]):
        """Rebuilds the in-memory catalog and profiles from one file document and one discovery snapshot."""
        raw_engines = dict((discovery or {}).get("engines", {}) or {})
        file_profiles = data.get("profiles") if isinstance(data.get("profiles"), dict) else {}
        named_claude = file_profiles.get("claude") if isinstance(file_profiles.get("claude"), dict) else None
        claude_entries = [
            p_entry
            for p_entry in file_profiles.values()
            if isinstance(p_entry, dict) and str(p_entry.get("engine") or "").strip().lower() == "claude"
        ]
        if named_claude is not None and named_claude.get("enabled", True) is not False:
            claude_prof = named_claude
        else:
            claude_prof = next(
                (p_entry for p_entry in claude_entries if p_entry.get("enabled", True) is not False),
                named_claude or (claude_entries[0] if claude_entries else None),
            )
        if isinstance(claude_prof, dict) and "claude" in raw_engines:
            claude_env = claude_prof.get("env") if isinstance(claude_prof.get("env"), dict) else {}
            claude_cfg_override = str(
                claude_prof.get("config_dir") or claude_env.get("CLAUDE_CONFIG_DIR") or ""
            ).strip() or None
            claude_bin_override = str(claude_prof.get("command") or "").strip() or None
            if claude_bin_override or claude_cfg_override:
                try:
                    raw_engines["claude"] = self.model_discovery._discover_claude(
                        binary_override=claude_bin_override,
                        config_dir_override=claude_cfg_override,
                    )
                except Exception:
                    pass

        self.engine_policies = data.get("engine_policies") or {}
        self.global_routing_instructions = str(data.get("global_routing_instructions") or "").strip()
        try:
            self.subagent_idle_timeout_minutes = normalize_subagent_idle_timeout(
                data.get("subagent_idle_timeout_minutes", DEFAULT_SUBAGENT_IDLE_TIMEOUT_MINUTES))
        except ValueError:
            logger.warning("Invalid subagent_idle_timeout_minutes; keeping the current timeout")

        # Apply per-engine model enable/disable policies
        processed_engines: Dict[str, Any] = {}
        for eng, eng_info in raw_engines.items():
            e_copy = dict(eng_info)
            all_mods = list(e_copy.get("all_discovered_models") or e_copy.get("available_models", []))
            pol_raw = self.engine_policies.get(eng) if isinstance(self.engine_policies, dict) else None
            pol = pol_raw if isinstance(pol_raw, dict) else {}
            disabled_mods = _clean_string_list(pol.get("disabled_models"))
            notes_raw = pol.get("model_notes")
            mod_notes = dict(notes_raw) if isinstance(notes_raw, dict) else {}
            disabled_groups = _clean_string_list(pol.get("disabled_model_groups"))
            allow_models = _clean_string_list(pol.get("enabled_models"))
            # One source of truth: group policy + allow-list overrides fold into the per-model list,
            # so available_models, resolve_launch, the MCP catalog and the routing guide all agree.
            effective_disabled = effective_disabled_models(
                all_mods, disabled_mods, disabled_groups, allow_models)
            enabled_mods = [m for m in all_mods if m not in effective_disabled]

            e_copy["enabled"] = pol.get("enabled", True) is not False
            e_copy["all_discovered_models"] = all_mods
            e_copy["disabled_models"] = effective_disabled
            e_copy["model_notes"] = mod_notes
            e_copy["available_models"] = enabled_mods
            e_copy["disabled_model_groups"] = disabled_groups

            details = []
            for md in (e_copy.get("model_details") or []):
                md_copy = dict(md)
                mid = md_copy.get("id", "")
                md_copy["enabled"] = mid not in effective_disabled
                if mid in mod_notes:
                    md_copy["note"] = mod_notes[mid]
                details.append(md_copy)
            e_copy["model_details"] = details
            e_copy["models"] = self._build_engine_model_options(
                eng=eng,
                engine_info=e_copy,
                all_models=all_mods,
                disabled_models=disabled_mods,
                model_notes=mod_notes,
                details=details,
                disabled_model_groups=disabled_groups,
                enabled_models=allow_models,
            )
            e_copy["model_groups"] = self._summarise_model_groups(eng, e_copy["models"], all_mods, disabled_groups)
            e_copy["available_models"] = [
                str(m.get("id")) for m in e_copy["models"] if m.get("enabled") and m.get("id")
            ]
            if e_copy["available_models"] and e_copy.get("default_model") not in e_copy["available_models"]:
                first_enabled = next((m for m in e_copy["models"] if m.get("enabled")), None)
                if first_enabled:
                    e_copy["default_model"] = first_enabled.get("id")
                    if first_enabled.get("default_thinking_level"):
                        e_copy["default_thinking_level"] = first_enabled["default_thinking_level"]
            enabled_level_union: List[str] = []
            for m_opt in e_copy["models"]:
                if not m_opt.get("enabled"):
                    continue
                for lvl in (m_opt.get("thinking_levels") or []):
                    if lvl and str(lvl) not in enabled_level_union:
                        enabled_level_union.append(str(lvl))
            if enabled_level_union:
                e_copy["available_thinking_levels"] = self._sorted_levels_by_engine_order(
                    eng, enabled_level_union
                )
            processed_engines[eng] = e_copy

        self.engines_catalog = processed_engines

        file_profiles = data.get("profiles") if isinstance(data.get("profiles"), dict) else {}
        deleted_ids = {str(x) for x in (data.get("deleted_profiles") or [])}
        builtins = self._builtin_profiles()
        raw_profiles: Dict[str, Dict[str, Any]] = {}
        for pid, base_prof in builtins.items():
            if pid in deleted_ids and pid not in file_profiles:
                continue
            merged_prof = dict(base_prof)
            if isinstance(file_profiles.get(pid), dict):
                merged_prof.update(file_profiles[pid])
            raw_profiles[pid] = merged_prof
        for pid, custom_prof in file_profiles.items():
            if pid not in raw_profiles and isinstance(custom_prof, dict):
                raw_profiles[pid] = dict(custom_prof)

        enriched: Dict[str, Dict[str, Any]] = {}
        skipped_dsh_profiles = 0
        for pid, p in raw_profiles.items():
            prof = dict(p)
            eng = self._infer_engine(pid, prof)
            if eng == "dsh":
                # DSH was dropped on 2026-11-15 and its saved profile is purged at start; a start
                # whose purge was skipped (a failed backup) still finds it, and only the catalog
                # leaves it out here, never the file.
                skipped_dsh_profiles += 1
                continue
            prof["engine"] = eng
            prof["enabled"] = bool(prof.get("enabled", True))
            # The global routing guide is authoritative; when_to_use remains a supplemental
            # hint for new or not-yet-benchmarked route cases.
            prof["when_to_use"] = prof.get("when_to_use") or ""
            try:
                prof["env"] = normalize_env_map(prof.get("env"))
            except ValueError:
                prof["env"] = {}
            # Round 2: the console and the launch read a plain bool (a hand-edited non-bool is off).
            prof[BYPASS_APPROVALS_KEY] = profile_bypasses_approvals(prof)
            eng_info = self.engines_catalog.get(eng) or {}
            file_entry = file_profiles.get(pid) if isinstance(file_profiles.get(pid), dict) else {}
            if not file_entry.get("command") and eng in ("omp", "kimi", "agy", "codex", "claude") and eng_info.get("binary"):
                prof["command"] = eng_info["binary"]
            # B4: remember whether the default came from the profile file or from the engine.
            explicit_model = str(prof.get("default_model") or "").strip()
            explicit_thinking = str(prof.get("default_thinking_level") or "").strip()
            if eng == "agy" and explicit_model:
                # agy ids carry a thinking suffix: store the base, keep the suffix as the thinking level.
                base_model, suffix_level = split_agy_model_id(explicit_model)
                explicit_model = base_model
                if not explicit_thinking and suffix_level:
                    explicit_thinking = suffix_level
            if explicit_model:
                prof["default_model"] = explicit_model
            elif eng_info.get("default_model"):
                prof["default_model"] = eng_info["default_model"]
            if explicit_thinking:
                prof["default_thinking_level"] = explicit_thinking
            elif eng_info.get("default_thinking_level"):
                prof["default_thinking_level"] = eng_info["default_thinking_level"]
            prof["default_model_source"] = "profile" if explicit_model else "engine"
            prof["default_thinking_source"] = "profile" if explicit_thinking else "engine"

            all_mods = eng_info.get("all_discovered_models", [])
            prof_extra_disabled = set(prof.get("disabled_models") or [])
            prof_disabled = list(
                dict.fromkeys(list(eng_info.get("disabled_models", [])) + list(prof.get("disabled_models") or []))
            )
            prof["all_discovered_models"] = all_mods
            prof["disabled_models"] = prof_disabled
            prof["available_models"] = [
                str(m.get("id"))
                for m in (eng_info.get("models") or [])
                if m.get("enabled") and m.get("id") and str(m.get("id")) not in prof_extra_disabled
            ]
            prof["available_thinking_levels"] = eng_info.get("available_thinking_levels") or prof.get(
                "available_thinking_levels", []
            )
            prof["model_details"] = eng_info.get("model_details", [])
            enriched[pid] = prof

        # Keep engines_catalog defaults aligned with each engine's canonical profile so MCP callers
        # and the console's engine cards never see conflicting default_model / default_thinking_level.
        for eng, e_copy in processed_engines.items():
            canonical = enriched.get(eng)
            if not canonical:
                continue
            available = [str(m) for m in (e_copy.get("available_models") or [])]
            canonical_default = str(canonical.get("default_model") or "").strip()
            # A canonical default that the user disabled must not be written back over the enabled
            # model the engine already fell back to; align only when it is actually usable.
            if canonical_default and (not available or canonical_default in available):
                e_copy["default_model"] = canonical_default
                if canonical.get("default_thinking_level"):
                    e_copy["default_thinking_level"] = canonical["default_thinking_level"]

        # B2: discovery may still report ~/.codex [profiles.*] and recent configurations in the
        # catalog, but they no longer synthesise profiles. A Profile is a launch recipe, not a combo.

        if skipped_dsh_profiles:
            logger.info("Profiles: skipped %d DSH profile(s); DSH is no longer supported",
                        skipped_dsh_profiles)
        self.profiles = enriched

    def _reload_after_write(self, data: Dict[str, Any]) -> None:
        """Q5: the mutation already holds the document it just wrote — apply it with the cached discovery.

        No discovery run, no disk re-read: the console stays responsive while a profile is saved, and
        the catalog-dependent validation reports 「模型列表尚未就绪，请稍后再试」 when nothing is cached.
        """
        self._apply_profile_data(data, self._cached_discovery)

    def engine_enabled(self, engine: Any) -> bool:
        """`engine_policies.<engine>.enabled`, default true; a hand-edited non-bool means on."""
        eng = str(engine or "").strip().lower()
        policies = self.engine_policies if isinstance(self.engine_policies, dict) else {}
        policy = policies.get(eng) if isinstance(policies.get(eng), dict) else {}
        return policy.get("enabled", True) is not False

    def get_enabled_profiles(self) -> Dict[str, Dict[str, Any]]:
        """Enabled profiles on enabled engines; a disabled engine accepts no new or resumed spawn."""
        result: Dict[str, Dict[str, Any]] = {}
        for pid, p in self.profiles.items():
            if not p.get("enabled", True) or not self.engine_enabled(p.get("engine")):
                continue
            result[pid] = p
        return result

    def _active_engine_ids(self) -> set[str]:
        """Returns the set of engine IDs that have at least one enabled profile."""
        return {
            str(p.get("engine") or "").strip()
            for p in self.get_enabled_profiles().values()
            if p.get("engine")
        }

    def get_mcp_engines_catalog(self) -> Dict[str, Dict[str, Any]]:
        """Returns a compact, enabled-only view of engines_catalog for MCP callers (only engines with an enabled profile)."""
        active_engines = self._active_engine_ids()
        result: Dict[str, Dict[str, Any]] = {}
        for eng, info in self.engines_catalog.items():
            if eng not in active_engines:
                continue
            enabled_models: List[Dict[str, Any]] = []
            for m in (info.get("models") or []):
                if not m.get("enabled"):
                    continue
                m_item: Dict[str, Any] = {
                    "id": m.get("id"),
                    "thinking_levels": list(m.get("thinking_levels") or []),
                }
                if m.get("default_thinking_level"):
                    m_item["default_thinking_level"] = m["default_thinking_level"]
                note = (m.get("note") or "").strip()
                if note:
                    m_item["note"] = note
                enabled_models.append(m_item)
            result[eng] = {
                "engine": info.get("engine") or eng,
                "name": info.get("name") or eng,
                "installed": bool(info.get("installed", True)),
                "default_model": info.get("default_model"),
                "default_thinking_level": info.get("default_thinking_level"),
                "available_models": list(info.get("available_models") or []),
                "available_thinking_levels": list(info.get("available_thinking_levels") or []),
                "models": enabled_models,
            }
        return result

    def get_mcp_enabled_profiles(self) -> Dict[str, Dict[str, Any]]:
        """Returns a compact, enabled-only view of profiles for MCP callers (no disabled models or internal launch details)."""
        result: Dict[str, Dict[str, Any]] = {}
        builtins = self._builtin_profiles()
        for pid, p in self.get_enabled_profiles().items():
            description = p.get("description") or ""
            if pid in builtins and description == builtins[pid].get("description"):
                description = PROFILE_DESCRIPTIONS[pid]
            prof_item: Dict[str, Any] = {
                "id": p.get("id") or pid,
                "name": p.get("name") or pid,
                "engine": p.get("engine"),
                "kind": p.get("kind") or "agent",
                "default_model": p.get("default_model"),
                "default_thinking_level": p.get("default_thinking_level"),
                "available_models": list(p.get("available_models") or []),
                "available_thinking_levels": list(p.get("available_thinking_levels") or []),
                "when_to_use": p.get("when_to_use") or "",
                "description": description,
                "env": dict(p.get("env") or {}),
                BYPASS_APPROVALS_KEY: bool(p.get(BYPASS_APPROVALS_KEY, False)),
            }
            result[pid] = prof_item
        return result

    def build_routing_guide_markdown(self) -> str:
        """B12: the guide parent agents read. Only enabled profiles and their engines' enabled models appear."""
        active_engines = self._active_engine_ids()
        lines: List[str] = ["# Subagent routing guide"]
        instructions = (self.global_routing_instructions or "").strip()
        if instructions:
            lines.append(instructions)
        lines.append("")
        lines.append("## Dispatch and waiting")
        lines.extend(f"- {rule}" for rule in ROUTING_RULES)
        timeout = self.subagent_idle_timeout_minutes
        lines.append(
            f"- Hub automatically closes agent-started sessions after {timeout} minutes "
            "of completed/ended inactivity (checked every 30 seconds). Running sessions and "
            "pending questions/approvals are excluded. A new turn resets the timer. "
            "Console-started sessions are excluded."
            if timeout else "- Automatic subagent cleanup is disabled; close unused sessions yourself."
        )
        lines.append("")
        lines.append("## Profiles (agent_type)")
        for pid, p in self.profiles.items():
            if not p.get("enabled", True) or not self.engine_enabled(p.get("engine")):
                continue
            name = p.get("name") or pid
            def_mod = p.get("default_model") or "none"
            def_thk = p.get("default_thinking_level") or "none"
            lines.append(f"- `{pid}` — {name} | defaults: {def_mod} / {def_thk}")
            when_lines = [ln.strip() for ln in (p.get("when_to_use") or "").splitlines() if ln.strip()]
            if when_lines:
                lines.append("  When to use (supplemental): " + "\n  ".join(when_lines))
        lines.append("")
        lines.append("## Available models and thinking levels (model / thinking_level)")
        for eng, info in self.engines_catalog.items():
            if eng not in active_engines:
                continue
            models = [m for m in (info.get("models") or []) if m.get("enabled")]
            if not models:
                continue
            header = f"### {eng}"
            if eng == "agy":
                header += ' (thinking level is a model-name suffix; pass model="gemini-4-argon", thinking_level="high" or model="gemini-4-argon-high")'
            lines.append(header)
            for m in models:
                levels = ", ".join(m.get("thinking_levels") or []) or "none"
                note = (m.get("note") or "").strip()
                model_line = f"- `{(m.get('id') or '')}`"
                if note:
                    model_line += f" — {note}"
                model_line += f" | thinking levels: {levels}"
                lines.append(model_line)
        return "\n".join(lines)

    def build_routing_only_markdown(self) -> str:
        """The routing rules and fallbacks alone, for a parent re-reading them after a compaction.

        The dispatch and waiting rules also reach every parent in the MCP server instructions, and
        the model catalog is only needed to check a model name, so both stay in the compact view.
        """
        lines: List[str] = ["# Subagent routing guide (routing only)"]
        instructions = (self.global_routing_instructions or "").strip()
        if instructions:
            lines.append(instructions)
        profiles = [
            f"`{pid}` ({p.get('default_model') or 'none'} / {p.get('default_thinking_level') or 'none'})"
            for pid, p in self.profiles.items()
            if p.get("enabled", True) and self.engine_enabled(p.get("engine"))
        ]
        lines.append("")
        lines.append("Profiles (agent_type, defaults): " + ", ".join(profiles))
        lines.append(
            'Dispatch, waiting and approval rules, profile notes and the model list: '
            'list_agent_profiles(view="compact").'
        )
        return "\n".join(lines)

    # ---- B13: model enable/disable + per-model notes -------------------------------------

    PROFILE_PERSIST_KEYS = (
        "id",
        "name",
        "engine",
        "kind",
        "command",
        "config_dir",
        "args",
        "env",
        "default_model",
        "default_thinking_level",
        "task_mode",
        "startup_delay_sec",
        "submit_key",
        "enabled",
        "when_to_use",
        "description",
        "disabled_models",
        # Round 2: the per-profile approval off switch (bool; missing = false).
        "bypass_approvals",
    )

    # B5 / R11: every persistable key except these three can be cleared with null or "". The stored
    # key is deleted, so `startup_delay_sec` falls back to 2.5 and `task_mode` to pty_input.
    PROFILE_REQUIRED_KEYS = ("name", "engine", "command")

    def _read_text_with_retries(self, path: Path) -> str:
        """Q6: a read retries a Windows file lock the same way a write does (30 ms, 10 attempts)."""
        last: Optional[BaseException] = None
        for _attempt in range(PROFILE_FILE_RETRY_ATTEMPTS):
            try:
                return path.read_text(encoding="utf-8")
            except OSError as exc:
                if not _is_file_lock_error(exc):
                    raise
                last = exc
                time.sleep(PROFILE_FILE_RETRY_DELAY_SEC)
        raise ValueError(PROFILE_FILE_LOCKED_MESSAGE) from last

    def _read_profiles_file(self) -> Dict[str, Any]:
        """Reads the profile file for a caller that is about to write it back.

        R16: a parse error raises instead of returning an empty document. Q6: a file another program
        holds open raises 「配置文件被其他程序占用，请稍后重试」 after the retry loop, never the
        parse-error message and never a bare 500.
        """
        if not self.profiles_path.exists():
            return {"profiles": {}}
        text = self._read_text_with_retries(self.profiles_path)
        try:
            data = json.loads(text)
        except Exception as exc:
            raise ValueError(f"agent_profiles.json 解析失败，本次修改未写入：{exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("agent_profiles.json 顶层不是 JSON 对象，本次修改未写入。")
        return data

    def _write_profiles_file(self, raw_data: Dict[str, Any]) -> None:
        """R16: write a temp file in the same folder and replace, so a crash never leaves a half file.

        LF line endings, UTF-8, Chinese kept readable (`ensure_ascii=False`), indent 2. Q6: the temp
        open and the replace both retry a Windows lock (10 × 30 ms) before the save reports the
        「配置文件被其他程序占用」 ValueError.
        """
        text = json.dumps(raw_data, ensure_ascii=False, indent=2) + "\n"
        target = self.profiles_path
        last: Optional[BaseException] = None
        for _attempt in range(PROFILE_FILE_RETRY_ATTEMPTS):
            fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(text)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, target)
                return
            except OSError as exc:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                if not _is_file_lock_error(exc):
                    raise
                last = exc
                time.sleep(PROFILE_FILE_RETRY_DELAY_SEC)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        raise ValueError(PROFILE_FILE_LOCKED_MESSAGE) from last

    def engine_model_options(self, engine: str) -> List[Dict[str, Any]]:
        info = self.engines_catalog.get((engine or "").strip().lower()) or {}
        return list(info.get("models") or [])

    def engine_model_option(self, engine: str, model_id: str) -> Optional[Dict[str, Any]]:
        mid = (model_id or "").strip()
        for m in self.engine_model_options(engine):
            if m.get("id") == mid:
                return m
        return None

    def _sorted_levels_by_engine_order(self, engine: str, levels: List[str]) -> List[str]:
        info = self.engines_catalog.get(engine) or {}
        order = [str(x) for x in (info.get("available_thinking_levels") or [])]
        seen = [l for l in order if l in levels]
        return seen + [l for l in levels if l not in seen]

    def set_engine_enabled(self, engine: str, enabled: bool) -> Dict[str, Any]:
        """Persists `engine_policies.<engine>.enabled`; model policy (disabled_models, notes) is untouched.

        Disabling an engine only refuses new launches and resumes: live sessions keep running.
        """
        eng = (engine or "").strip().lower()
        if not eng:
            raise ValueError("缺少引擎标识。")
        if eng not in KNOWN_ENGINES and eng not in (self.engines_catalog or {}):
            raise ValueError(f"未知引擎「{eng}」。可用：{', '.join(KNOWN_ENGINES)}")
        if type(enabled) is not bool:
            raise ValueError("enabled 必须是布尔值 true 或 false。")

        raw_data = self._read_profiles_file()
        policies = raw_data.get("engine_policies")
        if not isinstance(policies, dict):
            policies = raw_data["engine_policies"] = {}
        eng_pol = policies.get(eng)
        if not isinstance(eng_pol, dict):
            eng_pol = policies[eng] = {}
        eng_pol["enabled"] = enabled

        self._write_profiles_file(raw_data)
        self._reload_after_write(raw_data)
        info = dict(self.engines_catalog.get(eng) or {"engine": eng})
        info["enabled"] = self.engine_enabled(eng)
        return info

    def _engine_policy_block(self, raw_data: Dict[str, Any], eng: str) -> Dict[str, Any]:
        """The mutable `engine_policies.<engine>` dict, resetting a hand-edited malformed value.

        A legacy `"omp": "bad"` (or a non-dict `engine_policies`) would raise AttributeError halfway
        through a toggle and turn into an HTTP 500, so a malformed slot is replaced by a clean block.
        """
        policies = raw_data.get("engine_policies")
        if not isinstance(policies, dict):
            policies = {}
            raw_data["engine_policies"] = policies
        eng_pol = policies.get(eng)
        if not isinstance(eng_pol, dict):
            eng_pol = {}
            policies[eng] = eng_pol
        return eng_pol

    def toggle_engine_model(
        self,
        engine: str,
        model_id: str,
        enabled: Optional[bool] = None,
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """B13: enable/disable one model (agy: a base id toggles every suffixed id of that base) and edit its note.

        R6: `enabled=None` means a note-only update; the model's enable/disable state is left exactly as
        it is. An empty note deletes it.
        """
        if enabled is None and note is None:
            raise ValueError("缺少 enabled 或 note，无法更新模型。")
        eng = (engine or "").strip().lower()
        mid = (model_id or "").strip()
        if not eng or not mid:
            raise ValueError("缺少引擎或模型标识。")
        if eng not in KNOWN_ENGINES:
            raise ValueError(f"未知引擎「{eng}」。可用：{', '.join(KNOWN_ENGINES)}")

        # Accept either a raw discovered id or a B3 base id (agy groups its suffix variants).
        catalog_ids = set(str(x) for x in (self.engines_catalog.get(eng, {}).get("all_discovered_models") or []))
        base_ids = set(str(m.get("id")) for m in self.engine_model_options(eng) if m.get("id"))
        base, _suffix = split_agy_model_id(mid) if eng == "agy" else (mid, None)
        if catalog_ids and mid not in catalog_ids and mid not in base_ids and base not in base_ids:
            raise ValueError(f"引擎「{eng}」里没有模型「{mid}」。")

        # Every raw id this call must write policy for (agy: all suffixes of the base).
        if eng == "agy":
            targets = sorted(m for m in catalog_ids if split_agy_model_id(m)[0] == base)
            if not targets:
                # Policy may key a base id directly when discovery reported no suffix variants.
                targets = [base]
        else:
            targets = [mid]

        raw_data = self._read_profiles_file()
        eng_pol = self._engine_policy_block(raw_data, eng)
        disabled_list: List[str] = _clean_string_list(eng_pol.get("disabled_models"))
        disabled_groups = _clean_string_list(eng_pol.get("disabled_model_groups"))
        allow_list = _clean_string_list(eng_pol.get("enabled_models"))

        if enabled is not None:
            group = extract_model_group(base if eng == "agy" else mid)
            if group and group in disabled_groups:
                # Inside a disabled group an enable is a cherry-pick: the allow-list carries it,
                # the rest of the group (including models discovered later) stays off.
                for target in targets:
                    if enabled:
                        if target not in allow_list:
                            allow_list.append(target)
                        disabled_list = [m for m in disabled_list if m != target]
                    else:
                        allow_list = [m for m in allow_list if m != target]
                        disabled_list = [m for m in disabled_list if m != target]
            else:
                for target in targets:
                    allow_list = [m for m in allow_list if m != target]
                    if enabled:
                        disabled_list = [m for m in disabled_list if m != target]
                    elif target not in disabled_list:
                        disabled_list.append(target)
            eng_pol["disabled_models"] = disabled_list
            _store_optional_policy_list(eng_pol, "enabled_models", allow_list)
            _store_optional_policy_list(eng_pol, "disabled_model_groups", disabled_groups)

        note_engine_key = base if eng == "agy" else mid
        if note is not None:
            notes_map = eng_pol.get("model_notes")
            if not isinstance(notes_map, dict):
                notes_map = {}
                eng_pol["model_notes"] = notes_map
            cleaned = str(note).strip()
            if cleaned:
                notes_map[note_engine_key] = cleaned
            else:
                notes_map.pop(note_engine_key, None)

        self._write_profiles_file(raw_data)
        self._reload_after_write(raw_data)
        return self.engines_catalog.get(eng, {})

    def _group_targets(self, eng: str, group: str) -> tuple:
        """(option ids, ids to write policy for) of every discovered model in one aggregator group."""
        options: List[Dict[str, Any]] = []
        for option in self.engine_model_options(eng):
            option_id = str(option.get("id") or "")
            base, _suffix = split_agy_model_id(option_id) if eng == "agy" else (option_id, None)
            if extract_model_group(base) == group:
                options.append(option)
        option_ids = [str(option.get("id")) for option in options if option.get("id")]
        all_ids = set(
            str(x) for x in (self.engines_catalog.get(eng, {}).get("all_discovered_models") or [])
        )
        if eng == "agy":
            write_targets: List[str] = []
            for option_id in option_ids:
                variants = sorted(m for m in all_ids if split_agy_model_id(m)[0] == option_id)
                write_targets.extend(variants or [option_id])
        else:
            write_targets = list(option_ids)
        write_targets = list(dict.fromkeys(write_targets))
        return options, write_targets

    def toggle_engine_model_group(self, engine: str, group: str, enabled: bool) -> Dict[str, Any]:
        """Enable or disable a whole aggregator group (`google`, `ollama-cloud`, ...) in one write.

        Disabling writes ONLY the group name: the group's per-model ids are stripped from
        `disabled_models` / `enabled_models` so a 1,000-model aggregator keeps `agent_profiles.json`
        compact, and a model discovered later is disabled by the group policy alone. Enabling clears
        the group and every leftover per-model entry of its models.
        """
        eng = (engine or "").strip().lower()
        if not eng:
            raise ValueError("缺少引擎标识。")
        if eng not in KNOWN_ENGINES and eng not in (self.engines_catalog or {}):
            raise ValueError(f"未知引擎「{eng}」。可用：{', '.join(KNOWN_ENGINES)}")
        grp = (group or "").strip() if isinstance(group, str) else ""
        if not grp:
            raise ValueError("缺少模型分组名。")
        if type(enabled) is not bool:
            raise ValueError("enabled 必须是布尔值 true 或 false。")

        matched_options, write_targets = self._group_targets(eng, grp)

        raw_data = self._read_profiles_file()
        eng_pol = self._engine_policy_block(raw_data, eng)
        disabled_list: List[str] = _clean_string_list(eng_pol.get("disabled_models"))
        disabled_groups = _clean_string_list(eng_pol.get("disabled_model_groups"))
        allow_list = _clean_string_list(eng_pol.get("enabled_models"))

        if not matched_options and not (enabled and grp in disabled_groups):
            raise ValueError(f"引擎「{eng}」里没有模型分组「{grp}」。")

        if enabled:
            disabled_groups = [g for g in disabled_groups if g != grp]
        elif grp not in disabled_groups:
            disabled_groups.append(grp)
        # The group policy now carries every model of the group: keep the per-model lists compact.
        # Matching on the group prefix (not only the currently discovered ids) also drops a
        # cherry-picked model that vanished from discovery for a while — otherwise it would come
        # back enabled once rediscovered, even though the whole group is off.
        disabled_list = [
            m for m in disabled_list if m not in write_targets and extract_model_group(m) != grp
        ]
        allow_list = [
            m for m in allow_list if m not in write_targets and extract_model_group(m) != grp
        ]

        eng_pol["disabled_models"] = disabled_list
        _store_optional_policy_list(eng_pol, "disabled_model_groups", disabled_groups)
        _store_optional_policy_list(eng_pol, "enabled_models", allow_list)

        self._write_profiles_file(raw_data)
        self._reload_after_write(raw_data)
        return {
            "ok": True,
            "engine": eng,
            "group": grp,
            "enabled": enabled,
            "affected_count": len(matched_options),
            "engine_info": self.engines_catalog.get(eng),
        }

    def toggle_engine_models_batch(self, engine: str, models: List[str], enabled: bool) -> Dict[str, Any]:
        """Enable or disable several models with ONE read + ONE write + ONE reload.

        Applies the same group-aware rule as a single toggle: inside a disabled group an enable is a
        cherry-pick into `enabled_models`; a disable drops the per-model entry because the group
        policy already covers it. Whole-group enabling through the batch (「全部启用」) clears the
        disabled group once every discovered model of it is on.
        """
        eng = (engine or "").strip().lower()
        if not eng:
            raise ValueError("缺少引擎标识。")
        if eng not in KNOWN_ENGINES and eng not in (self.engines_catalog or {}):
            raise ValueError(f"未知引擎「{eng}」。可用：{', '.join(KNOWN_ENGINES)}")
        if not isinstance(models, list):
            raise ValueError("models 必须是模型标识的数组。")
        if type(enabled) is not bool:
            raise ValueError("enabled 必须是布尔值 true 或 false。")
        requested = [_clean_id(m) for m in models]
        requested = [m for m in requested if m]
        if not requested:
            raise ValueError("缺少模型标识。")
        requested = list(dict.fromkeys(requested))

        catalog_ids = set(
            str(x) for x in (self.engines_catalog.get(eng, {}).get("all_discovered_models") or [])
        )
        base_ids = set(str(m.get("id")) for m in self.engine_model_options(eng) if m.get("id"))
        for model in requested:
            base, _suffix = split_agy_model_id(model) if eng == "agy" else (model, None)
            if catalog_ids and model not in catalog_ids and model not in base_ids and base not in base_ids:
                raise ValueError(f"引擎「{eng}」里没有模型「{model}」。")

        # Raw ids each requested model writes policy for (agy: every suffix of the base).
        targets_by_model: Dict[str, List[str]] = {}
        for model in requested:
            if eng == "agy":
                base = split_agy_model_id(model)[0]
                targets = sorted(m for m in catalog_ids if split_agy_model_id(m)[0] == base) or [base]
            else:
                targets = [model]
            targets_by_model[model] = targets

        raw_data = self._read_profiles_file()
        eng_pol = self._engine_policy_block(raw_data, eng)
        disabled_list: List[str] = _clean_string_list(eng_pol.get("disabled_models"))
        disabled_groups = _clean_string_list(eng_pol.get("disabled_model_groups"))
        allow_list = _clean_string_list(eng_pol.get("enabled_models"))

        for model in requested:
            targets = targets_by_model[model]
            group = extract_model_group(split_agy_model_id(model)[0] if eng == "agy" else model)
            if group and group in disabled_groups:
                for target in targets:
                    if enabled:
                        if target not in allow_list:
                            allow_list.append(target)
                        disabled_list = [m for m in disabled_list if m != target]
                    else:
                        allow_list = [m for m in allow_list if m != target]
                        disabled_list = [m for m in disabled_list if m != target]
            else:
                for target in targets:
                    allow_list = [m for m in allow_list if m != target]
                    if enabled:
                        disabled_list = [m for m in disabled_list if m != target]
                    elif target not in disabled_list:
                        disabled_list.append(target)

        if enabled:
            # 「全部启用」 (or any batch that turns a whole group on) also clears the group policy.
            option_targets: Dict[str, List[str]] = {}
            option_groups: Dict[str, List[str]] = {}
            for option in self.engine_model_options(eng):
                option_id = str(option.get("id") or "")
                if not option_id:
                    continue
                if eng == "agy":
                    # The option id is the base id while policy keys the raw suffixed ids.
                    raw_targets = sorted(
                        m for m in catalog_ids if split_agy_model_id(m)[0] == option_id) or [option_id]
                else:
                    raw_targets = [option_id]
                option_targets[option_id] = raw_targets
                group = extract_model_group(option_id)
                if group:
                    option_groups.setdefault(group, []).append(option_id)
            batch_targets = set(t for ts in targets_by_model.values() for t in ts)
            covers_all_options = bool(option_targets) and all(
                set(raw) <= batch_targets for raw in option_targets.values())
            granted = set(allow_list)
            for group in list(disabled_groups):
                members = option_groups.get(group) or []
                group_raw = [t for m in members for t in option_targets[m]]
                if members and all(t in granted for t in group_raw):
                    disabled_groups = [g for g in disabled_groups if g != group]
                    allow_list = [m for m in allow_list
                                  if m not in group_raw and extract_model_group(m) != group]
                elif not members and covers_all_options:
                    # A group with no discovered model left is stale: turning every discovered model
                    # of the engine on retires it instead of leaving it off for whatever shows up next.
                    disabled_groups = [g for g in disabled_groups if g != group]
                    allow_list = [m for m in allow_list if extract_model_group(m) != group]

        eng_pol["disabled_models"] = disabled_list
        _store_optional_policy_list(eng_pol, "disabled_model_groups", disabled_groups)
        _store_optional_policy_list(eng_pol, "enabled_models", allow_list)

        self._write_profiles_file(raw_data)
        self._reload_after_write(raw_data)
        return {
            "ok": True,
            "engine": eng,
            "enabled": enabled,
            "count": len(requested),
            "engine_info": self.engines_catalog.get(eng),
        }

    def save_global_routing_instructions(self, instructions: str, **settings) -> str:
        """Persists global routing instructions for Parent Agents into agent_profiles.json."""
        raw_data = self._read_profiles_file()
        if "subagent_idle_timeout_minutes" in settings:
            raw_data["subagent_idle_timeout_minutes"] = normalize_subagent_idle_timeout(
                settings["subagent_idle_timeout_minutes"])
        raw_data["global_routing_instructions"] = instructions.strip()
        self._write_profiles_file(raw_data)
        self._reload_after_write(raw_data)
        return self.global_routing_instructions

    # ---- B5: saving and deleting profiles ------------------------------------------------

    def _validate_profile_input(
        self,
        eng: str,
        args: List[str],
        kind: str,
        default_model: Optional[str],
        default_thinking: Optional[str],
    ) -> None:
        bad = injected_flags_in_args(eng, args)
        if bad:
            raise ValueError(
                f"参数里不要写模型或思考等级（{bad[0]}）：Hub 会按启动时的选择自动注入。"
            )
        if kind != "tui":
            raise ValueError(f"会话形式「{kind}」无效，只能是 tui。")

        options = self.engine_model_options(eng)
        if not options:
            if eng in ("pwsh", "generic") or self.engines_catalog.get(eng) is not None:
                # pwsh really has no model choice; a discovered engine with zero models is a discovery
                # gap (R4), and its profile defaults are accepted unvalidated.
                return
            if default_model or default_thinking:
                # Q5: the catalog is not cached yet (startup discovery is still running). Say so
                # instead of blocking the event loop on a discovery run just to validate this save.
                raise ValueError("模型列表尚未就绪，请稍后再试")
            return
        ids = [str(m.get("id")) for m in options]
        enabled_ids = [str(m.get("id")) for m in options if m.get("enabled")]
        chosen = self.engine_model_option(eng, default_model) if default_model else None
        if default_model and not chosen:
            if eng == "agy":
                base, _suffix = split_agy_model_id(str(default_model))
                chosen = self.engine_model_option(eng, base)
            if chosen is None:
                raise ValueError(f"模型「{default_model}」不在引擎「{eng}」的可用模型里。可用：{', '.join(enabled_ids) or '无'}")
        if chosen is not None and not chosen.get("enabled"):
            raise ValueError(f"模型「{chosen.get('id')}」已被停用，不能设为默认模型。")
        if default_thinking and chosen is not None:
            levels = [str(x) for x in (chosen.get("thinking_levels") or [])]
            if str(default_thinking) not in levels:
                raise ValueError(
                    f"{chosen.get('id')} 支持的思考等级：{', '.join(levels) or '无'}"
                )
        if default_model and str(default_model) not in ids and not chosen:
            raise ValueError(f"模型「{default_model}」不在引擎「{eng}」的可用模型里。")

    def save_or_update_profile(self, profile_data: Dict[str, Any]) -> Dict[str, Any]:
        """B5: persists one Profile as a launch recipe, dropping every enrichment key."""
        pid = str(profile_data.get("id") or "").strip()
        if not pid:
            raise ValueError("Profile 的 id 不能为空。")

        raw_data = self._read_profiles_file()
        profiles_map = raw_data.setdefault("profiles", {})
        builtins = self._builtin_profiles()
        existing = dict(builtins.get(pid) or {})
        if isinstance(profiles_map.get(pid), dict):
            existing.update(profiles_map[pid])
        deleted_list = [str(x) for x in (raw_data.get("deleted_profiles") or []) if str(x) != pid]
        if deleted_list:
            raw_data["deleted_profiles"] = deleted_list
        else:
            raw_data.pop("deleted_profiles", None)

        incoming = dict(profile_data)
        if BYPASS_APPROVALS_KEY in incoming and incoming[BYPASS_APPROVALS_KEY] is not None \
                and not isinstance(incoming[BYPASS_APPROVALS_KEY], bool):
            raise ValueError(
                f"bypass_approvals 只能是 true 或 false（布尔值），收到的是 "
                f"{json.dumps(incoming[BYPASS_APPROVALS_KEY], ensure_ascii=False)}。"
            )
        merged = dict(existing)
        for key in self.PROFILE_PERSIST_KEYS:
            if key not in incoming:
                continue
            value = incoming[key]
            if key not in self.PROFILE_REQUIRED_KEYS and (
                value is None
                or (isinstance(value, str) and not value.strip())
                or (key == "env" and value == {})
            ):
                merged.pop(key, None)
                continue
            merged[key] = value

        for required in ("name", "engine", "command"):
            value = merged.get(required)
            if value is None or (isinstance(value, str) and not value.strip()):
                raise ValueError(f"Profile 的 {required} 不能清空。")

        eng = self._infer_engine(pid, merged)
        merged["engine"] = eng
        merged["id"] = pid

        raw_args = merged.get("args")
        if raw_args is None:
            # R11: a cleared args key means "no arguments", not a validation failure.
            raw_args = []
        if not isinstance(raw_args, list) or any(not isinstance(a, str) for a in raw_args):
            raise ValueError("参数（args）必须是字符串列表，每行一个参数。")
        args = [a for a in raw_args]
        if len(args) > MAX_LAUNCH_ARGS:
            raise ValueError("参数（args）过多。")

        env_map = normalize_env_map(merged.get("env"), field_label="环境变量（env）")
        if env_map:
            merged["env"] = env_map
        else:
            merged.pop("env", None)

        kind = str(merged.get("kind") or "tui")
        default_model = merged.get("default_model")
        default_model = str(default_model).strip() if default_model else None
        if not default_model:
            default_model = None
        default_thinking = merged.get("default_thinking_level")
        default_thinking = str(default_thinking).strip() if default_thinking else None
        if not default_thinking:
            default_thinking = None

        self._validate_profile_input(eng, args, kind, default_model, default_thinking)

        if eng == "agy" and default_model:
            default_model, suffix_level = split_agy_model_id(default_model)
            merged["default_model"] = default_model
            # R8: a suffixed model id only supplies the level when the caller did not supply one.
            if suffix_level and not default_thinking:
                merged["default_thinking_level"] = suffix_level

        clean_entry: Dict[str, Any] = {}
        for key in self.PROFILE_PERSIST_KEYS:
            if key in merged:
                clean_entry[key] = merged[key]
        clean_entry["id"] = pid
        clean_entry["engine"] = eng
        clean_entry["args"] = args
        if not clean_entry.get("env"):
            clean_entry.pop("env", None)
        # R11: a key the caller cleared is not written back. The readers below default what is missing:
        # load_profiles fills enabled / when_to_use, resolve_launch defaults kind, create_session `\r`
        # for submit_key and 2.5 for a missing startup_delay_sec.
        if not clean_entry.get("name"):
            clean_entry["name"] = pid
        if clean_entry.get("default_model") in (None, ""):
            clean_entry.pop("default_model", None)
        if clean_entry.get("default_thinking_level") in (None, ""):
            clean_entry.pop("default_thinking_level", None)
        # Round 2: only a true switch is written (missing = false), so saving a profile with the
        # switch off leaves the file exactly as before this key existed.
        if clean_entry.get(BYPASS_APPROVALS_KEY) is not True:
            clean_entry.pop(BYPASS_APPROVALS_KEY, None)

        profiles_map[pid] = clean_entry
        self._write_profiles_file(raw_data)
        self._reload_after_write(raw_data)
        return self.profiles.get(pid, {})

    def delete_profile(self, profile_id: str) -> bool:
        """B5: deletes one Profile; an unknown id raises a Chinese ValueError."""
        pid = (profile_id or "").strip()
        raw_data = self._read_profiles_file()
        profiles_map = raw_data.get("profiles") or {}
        builtins = self._builtin_profiles()
        deleted_list = [str(x) for x in (raw_data.get("deleted_profiles") or [])]
        in_file = pid in profiles_map
        in_builtin = pid in builtins and pid not in deleted_list
        if not in_file and not in_builtin:
            raise ValueError(f"找不到 Profile「{pid}」。")
        if in_file:
            del profiles_map[pid]
        if pid in builtins and pid not in deleted_list:
            deleted_list.append(pid)
            raw_data["deleted_profiles"] = deleted_list
        self._write_profiles_file(raw_data)
        self._reload_after_write(raw_data)
        return True


    def _notify_waiters(self):
        for ev in list(self._event_waiters):
            ev.set()

    @logical_write
    async def persist_session(
        self, session: AgentSession, force_scrollback: bool = False, final: bool = False,
        snapshot: Optional[Dict[str, Any]] = None,
    ):
        """Writes the row. `final` marks the exit/archive write, the only one that rebuilds the
        mailbox thread (A11) instead of leaving the stored one alone. `snapshot` is `snapshot_all`'s
        reply for a session the shutdown archives after its process ended (§6.6).

        r3-kimi 1/4: the 250-row read behind `scrollback_text` is a core call, so a final write (the
        death/archive row) reads it in a worker before the write is queued: that row is where a slow
        read would stall the stop, and the stop passes a snapshot anyway. An ordinary persist keeps
        the read on its caller's thread, exactly as before: it runs inside a telemetry or question
        write, whose ordering the hub already relies on, and the core bounds the read at its 50 ms
        deadline.
        """
        scrollback = None if snapshot is None else str(snapshot.get("scrollback_text") or "")
        if scrollback is None:
            if final or not session.is_process_alive():
                # A dead session's ring cannot change any more, and its 250-row read now happens
                # while an exit callback runs on the loop: send it to a worker there too.
                scrollback = (await asyncio.to_thread(session.read_scrollback, 250)).text
            else:
                scrollback = session.read_scrollback(250).text
        record = self._record_from_session(session)
        await self.db.upsert_session(
            record,
            scrollback_text=scrollback,
            archive=self._archive_payload(session, force_scrollback=force_scrollback, final=final,
                                          snapshot=snapshot),
        )

    # ---- Archive & resume (spec archive-spec.md §2-§5) --------------------------------------

    @classmethod
    def _last_screen_text(cls, session: AgentSession,
                          snapshot: Optional[Dict[str, Any]] = None) -> str:
        """The last 20 non-empty screen lines, as the final record keeps them (spec §3)."""
        try:
            text = None if snapshot is None else snapshot.get("screen_text")
            if text is None:
                text = session.read_screen(max_lines=80).text
            lines = [ln for ln in str(text).splitlines() if ln.strip()]
        except Exception:
            lines = []
        return "\n".join(lines[-20:])

    @staticmethod
    def _first_line_text(text: Any) -> str:
        for line in str(text or "").splitlines():
            if line.strip():
                return line.strip()
        return ""

    def _mailbox_thread(self, session_id: str) -> List[Dict[str, Any]]:
        """The mailbox thread in both directions, as the archive record stores it (spec §3, A11)."""
        thread: List[Dict[str, Any]] = []
        for msg in self.parent_messages.get(session_id, []):
            thread.append({
                "direction": "parent",
                "timestamp": msg.get("timestamp"),
                "content": msg.get("content", ""),
                "message_id": msg.get("id"),
                "resolved_question_id": msg.get("resolved_question_id"),
                "source": msg.get("source") or "parent",
            })
        # A11: the worker side comes from the per-session log, not from the bounded event ring.
        for ev in getattr(self, "_worker_message_logs", {}).get(session_id, []):
            thread.append({
                "direction": "worker",
                "timestamp": ev.get("timestamp"),
                "content": ev.get("content", ""),
                "type": ev.get("type"),
                "seq": ev.get("seq"),
            })
        thread.sort(key=lambda item: float(item.get("timestamp") or 0))
        return thread

    def _remember_worker_message(self, session_id: str, record: Dict[str, Any]) -> None:
        """A11: keeps the worker→parent side of the archive thread outside the 2000-event ring."""
        if record.get("type") not in MAILBOX_EVENT_TYPES:
            return
        logs = getattr(self, "_worker_message_logs", None)
        if logs is None:
            logs = {}
            self._worker_message_logs = logs
        entries = logs.setdefault(session_id, [])
        entries.append({
            "direction": "worker",
            "timestamp": record.get("timestamp"),
            "content": record.get("content", ""),
            "type": record.get("type"),
            "seq": record.get("seq"),
        })
        if len(entries) > WORKER_MESSAGE_LOG_CAP:
            del entries[: len(entries) - WORKER_MESSAGE_LOG_CAP]

    def _scrollback_blob(self, session: AgentSession, force: bool = False,
                         snapshot: Optional[Dict[str, Any]] = None) -> Optional[bytes]:
        """zlib-compressed newest ≤512 KB of the raw terminal stream (spec §1.6/§3).

        While the session is live it is written at most once every 60 s and only when the stream
        changed; the final record always writes it. `snapshot` (`snapshot_all`, §6.6) is the text
        the shutdown captured before it killed the processes.
        """
        now = time.time()
        if not force and snapshot is None:
            if now - session._scrollback_written_at < RESUME_SCROLLBACK_INTERVAL_SEC:
                return None
            if session.raw_revision == session._scrollback_rev_written:
                return None
            if session.raw_revision == getattr(session, "_scrollback_pending_rev", -1):
                return None
        # W9: the core's ring is already cut at a line break, inside the cap, with the newest resume
        # banner kept whole, so the blob stores that text as it stands (design §4, §8 W9).
        if snapshot is not None:
            text = str(snapshot.get("raw_text") or "")
            revision = int(snapshot.get("raw_rev") or 0)
            if not text:
                # r3-kimi 1: an empty snapshot (the stop's reads missed this id) stores nothing,
                # so the column keeps the text an earlier persist wrote (NULL is kept too).
                return None
        else:
            raw_read = session.read_raw()
            text = raw_read.text
            revision = raw_read.rev
        raw = text.encode("utf-8", "replace")
        self.db.on_accept(lambda: setattr(session, "_scrollback_pending_rev", revision))
        def committed():
            session._scrollback_written_at = time.time()
            session._scrollback_rev_written = revision
            if getattr(session, "_scrollback_pending_rev", -1) == revision:
                session._scrollback_pending_rev = -1
        self.db.on_commit(committed)
        return zlib.compress(raw, 6)

    def _archive_payload(
        self, session: AgentSession, force_scrollback: bool = False, final: bool = False,
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        # A11: the thread is built on the exit/archive write only; every other persist passes "" and
        # the COALESCE upsert keeps what the final record already stored.
        thread = self._mailbox_thread(session.session_id) if final else []
        cw = session.context_window_snapshot()
        return {
            "end_reason": session.end_reason,
            "archived_at": session.archived_at,
            "spawned_at": session.spawned_at,
            "profile_snapshot": (
                json.dumps(session.profile_snapshot, ensure_ascii=False) if session.profile_snapshot else ""
            ),
            "conversation_ref": (
                json.dumps(session.conversation_ref, ensure_ascii=False) if session.conversation_ref else ""
            ),
            "scrollback": self._scrollback_blob(session, force=force_scrollback, snapshot=snapshot),
            "last_screen": session.last_screen or "",
            "parent_messages": json.dumps(thread, ensure_ascii=False) if thread else "",
            "resume_count": session.resume_count,
            "last_resumed_at": session.last_resumed_at,
            "resumable": None if session.resumable is None else (1 if session.resumable else 0),
            "resume_block_reason": session.resume_block_reason,
            "context_window_json": json.dumps(cw, ensure_ascii=False) if cw else "",
        }

    @staticmethod
    def _record_from_session(session: AgentSession) -> Dict[str, Any]:
        rec = session.to_dict()
        rec["profile_snapshot"] = session.profile_snapshot
        rec["conversation_ref"] = session.conversation_ref
        return rec

    @staticmethod
    def _sticky_resume_block(record: Dict[str, Any]) -> str:
        """A4: a stored failure that re-checking must never turn back into "resumable".

        agy opened a different conversation (the archived one is not attached) and codex archived
        the conversation (only `codex unarchive` fixes that). Both are facts about the engine's own
        store, not about a file that may reappear.
        """
        reason = str(record.get("resume_block_reason") or "")
        if not reason:
            return ""
        if reason in STICKY_RESUME_BLOCK_REASONS:
            return reason
        for prefix in STICKY_RESUME_BLOCK_PREFIXES:
            if reason.startswith(prefix):
                return reason
        return ""

    def _finalize_session(self, session: AgentSession, end_reason: Optional[str] = None,
                          snapshot: Optional[Dict[str, Any]] = None) -> AgentSession:
        """Writes the parts of the final record that only exist once the session has stopped."""
        if end_reason:
            session.end_reason = end_reason
        if session.ended_at is None:
            session.ended_at = time.time()
        if not session.end_reason:
            session.end_reason = session.classify_end_reason(session.exit_code)
        session.last_screen = self._last_screen_text(session, snapshot)
        sticky = self._sticky_resume_block(self._record_from_session(session))
        if sticky:
            # A4: never recompute a sticky failure into "resumable".
            session.resumable = False
            session.resume_block_reason = sticky
            return session
        ok, reason = self.compute_resumable(self._record_from_session(session))
        session.resumable = ok
        session.resume_block_reason = None if ok else reason
        return session

    def _prepare_final_row(self, session: AgentSession, end_reason: Optional[str] = None,
                           snapshot: Optional[Dict[str, Any]] = None) -> None:
        """The final record's fields, set before the store sees it; no await, no queue.

        Shared by the archive and by the stop's last-resort write, which must not re-run the archive
        body that stalled in the first place (r2-kimi 1).
        """
        session.archived_at = time.time()
        self._finalize_session(session, end_reason=end_reason, snapshot=snapshot)
        # V5: an archived record must never report a live status; its end state is the truth.
        if session.end_reason:
            session.status = session.end_reason

    @logical_write
    async def _archive_session(self, session: AgentSession, end_reason: Optional[str] = None,
                               snapshot: Optional[Dict[str, Any]] = None,
                               keep_brief: bool = False) -> AgentSession:
        """The final record, written when a session leaves the live list or at hub shutdown/start.

        `keep_brief` is for a session the hub's own graceful stop interrupts: its brief stays so a
        resume right after the restart can read it again (the start that follows keeps it once
        more, then lets it go) and the stop records the id for that start.
        """
        self._prepare_final_row(session, end_reason=end_reason, snapshot=snapshot)
        await self.persist_session(session, force_scrollback=True, final=True, snapshot=snapshot)
        # A closed session (terminated, auto-cleaned or archived) no longer needs its brief file;
        # a live one keeps it, including across a hub restart.
        if not keep_brief:
            self._delete_session_brief(session.session_id)
        return session

    @staticmethod
    def _read_session_snapshot(session: AgentSession) -> Dict[str, Any]:
        """The core reads the archive makes for an id `snapshot_all` did not cover (§6.6).

        The same fields `snapshot_all` returns, read through the seam so the archive writes the
        rows it would have written: the screen and scrollback text and the raw ring with its
        revision (which `_scrollback_blob` stores). Called through `asyncio.to_thread` by the stop:
        on the loop these reads are what F5's "every blocking core call runs in a worker thread"
        forbids.
        """
        raw = session.read_raw()
        return {
            "screen_text": session.read_screen(max_lines=80).text,
            "scrollback_text": session.read_scrollback(max_lines=250).text,
            "raw_text": raw.text,
            "raw_rev": raw.rev,
        }

    def _resume_check_context(self):
        """Value snapshot for filesystem probes; worker threads never inspect live sessions."""
        with self._transcript_lock:
            claimed = dict(self._claimed_transcripts)
        return {
            "profiles": {key: {"enabled": value.get("enabled", True)} for key, value in self.profiles.items()},
            "claimed": claimed,
            "live_ids": {sid for sid, sess in self.sessions.items() if sess.is_process_alive()},
        }

    def compute_resumable(self, record: Dict[str, Any], *, context=None) -> tuple:
        """(can_resume, Chinese reason) for one hub record — the §4 pre-checks, re-checked on demand."""
        sticky = self._sticky_resume_block(record)
        if sticky:
            # A4/A5: a sticky failure stays a failure however often this is re-checked.
            return False, sticky
        engine = str(record.get("engine") or "").strip().lower()
        snapshot = record.get("profile_snapshot") or {}
        ref = record.get("conversation_ref") or {}
        session_id = str(record.get("session_id") or "")
        # An engine without a revive recipe answers its own reason first, so an old row of a dropped
        # engine (dsh) says why even when its launch record is incomplete.
        if engine not in RESUME_ENGINES:
            return False, ENGINE_RESUME_BLOCK_REASONS.get(engine, DEFAULT_RESUME_BLOCK_REASON)
        if not isinstance(snapshot, dict) or not snapshot:
            return False, "未记录启动参数，无法恢复"
        cwd = str(snapshot.get("cwd") or record.get("cwd") or "")
        if not cwd or not os.path.isdir(cwd):
            return False, f"工作目录已不存在：{cwd}"
        if not self.engine_enabled(engine):
            return False, f"引擎「{engine}」已停用，无法恢复会话"
        profile_id = str(snapshot.get("profile_id") or record.get("profile_id") or "")
        prof = (self.profiles if context is None else context["profiles"]).get(profile_id)
        if not prof or not prof.get("enabled", True):
            return False, f"Profile「{profile_id}」不存在或已停用"
        if not isinstance(ref, dict) or not ref:
            return False, "未记录到该会话的对话位置，无法恢复"
        if engine == "omp":
            path = str(ref.get("session_file") or "")
            if not path or not os.path.isfile(path):
                return False, f"omp 会话文件已不存在：{path}"
            if context is None:
                with self._transcript_lock:
                    owner = self._claimed_transcripts.get(self._transcript_key(Path(path)))
            else:
                owner = context["claimed"].get(self._transcript_key(Path(path)))
            if owner and owner != session_id:
                alive = owner in context["live_ids"] if context is not None else (
                    owner in self.sessions and self.sessions[owner].is_process_alive()
                )
                if alive:
                    return False, "该 omp 会话正被另一个运行中的会话使用"
        elif engine == "kimi":
            sid = str(ref.get("session_id") or "")
            sdir = str(ref.get("session_dir") or "")
            if not sid or not sdir or not os.path.isdir(sdir):
                return False, f"Kimi 会话目录已不存在：{sdir or sid}"
            lock_path = kimi_store_root() / "locks" / "sessions" / f"{sid}.lock"
            if lock_path.exists():
                holder = 0
                try:
                    holder = int((lock_path.read_text(encoding="utf-8", errors="replace").split(":", 1)[0] or "0").strip())
                except Exception:
                    holder = 0
                if holder and holder != os.getpid() and _pid_alive(holder):
                    return False, KIMI_LOCKED_MESSAGE
        elif engine == "agy":
            # V3/A3: the durable store is conversations/<uuid>.db or the brain dir itself. Keying the
            # check on transcript.jsonl was wrong: the real store has brain dirs without one.
            # The conversations store is a SIBLING of the brain dir: <root>/conversations/<uuid>.db
            # beside <root>/brain/<uuid> (confirmed against the real antigravity-cli layout).
            brain = str(ref.get("brain_dir") or "")
            conv_id = str(ref.get("conversation_id") or (Path(brain).name if brain else ""))
            durable_db = Path(brain).parent.parent / "conversations" / f"{conv_id}.db" if brain else None
            brain_ok = bool(brain) and os.path.isdir(brain)
            if not brain_ok and not (durable_db is not None and durable_db.is_file()):
                return False, f"AGY 会话目录已不存在：{brain}"
        elif engine == "codex":
            sid = str(ref.get("session_id") or "")
            path = str(ref.get("rollout_path") or "")
            if not sid:
                return False, "未记录到 codex 会话 ID，无法恢复"
            if not path or not os.path.isfile(path):
                return False, f"codex 会话记录已不存在：{path}"
        elif engine == "claude":
            sid = str(ref.get("session_id") or "")
            path = str(ref.get("transcript_path") or "")
            if not sid:
                return False, "未记录到 claude 会话 ID，无法恢复"
            if not path or not os.path.isfile(path):
                return False, f"claude 会话文件已不存在：{path}"
            if context is None:
                with self._transcript_lock:
                    owner = self._claimed_transcripts.get(self._transcript_key(Path(path)))
            else:
                owner = context["claimed"].get(self._transcript_key(Path(path)))
            if owner and owner != session_id:
                alive = owner in context["live_ids"] if context is not None else (
                    owner in self.sessions and self.sessions[owner].is_process_alive()
                )
                if alive:
                    return False, "该 claude 会话正被另一个运行中的会话使用"
        elif engine == "doubao":
            # The CLI resumes by conversation id inside `-C <cwd>`; the local trajectory file is
            # optional (a pure-text turn may never have written one).
            if not str(ref.get("session_id") or "").strip():
                return False, "未记录到豆包会话 ID，无法恢复"
        return True, ""

    def build_resume_launch(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """The revive command for one record (spec §4), built from profile_snapshot + conversation_ref.

        Pure: it never spawns anything and never touches the engine's store beyond what the caller
        already checked. The message is appended later by resume_subagent, per the engine's task mode.
        """
        engine = str(record.get("engine") or "").strip().lower()
        if not self.engine_enabled(engine):
            raise ValueError(f"引擎「{engine}」已停用，无法恢复会话")
        snapshot = record.get("profile_snapshot") or {}
        ref = record.get("conversation_ref") or {}
        cwd = str(snapshot.get("cwd") or record.get("cwd") or "")
        command = str(snapshot.get("command") or "")
        base_args = strip_legacy_worker_bridge_args([str(a) for a in (snapshot.get("args") or [])], self.runtime_configs_dir)
        structured_claude = engine == "claude" and "mcp_settings_base" in snapshot
        if structured_claude:
            # The saved argv has the old merged approval overlay. Rebuild settings from the
            # saved user/MCP settings before the current approval policy is applied.
            base_args = replace_claude_settings(base_args, snapshot["mcp_settings_base"])
        profile_id = str(snapshot.get("profile_id") or record.get("profile_id") or "")
        prof_cur = self.profiles.get(profile_id) or {}
        env = normalize_env_map(prof_cur.get("env"))
        env.update({str(k): str(v) for k, v in (snapshot.get("env") or {}).items()})
        built: Dict[str, Any] = {
            "command": command, "args": [], "env": env, "cwd": cwd,
            "message_mode": "none", "attach_offset": 0,
        }
        # D9 (2026-11-07): the snapshot goes through the same strip+inject as a fresh launch, so a
        # session archived before approval-by-default (with --auto-approve, --auto, ...) resumes in
        # the safe mode too. omp's in-memory "approve for this session" is gone after a resume anyway.
        # Explicit session overrides survive; legacy/inherited sessions follow the current profile
        # (and, since D13, the auto default).
        policy = resolve_session_approval(engine, prof_cur, snapshot.get("bypass_approvals_override"),
                                          snapshot.get("approval_mode_override"))
        built.update(policy)
        mode = policy["approval_mode"]
        built["notes"] = []
        if engine in APPROVAL_ENGINES:
            base_args = apply_approval_flags(engine, base_args, mode=mode)
            built["notes"].extend(approval_mode_notes(engine, policy))
        if structured_claude:
            base_args, _ = merge_claude_settings(base_args, cwd, approval_path=claude_overlay_path(mode))
        if engine == "omp":
            built["args"] = [
                f"--session-dir={ref.get('session_dir')}",
                f"--resume={ref.get('session_file')}",
            ] + base_args
            built["message_mode"] = "positional"
        elif engine == "kimi":
            # Research: --agent / --agent-file / --environment are rejected together with -S.
            cleaned = [a for a in base_args if a not in ("--agent", "--agent-file", "--environment")]
            built["args"] = ["-S", str(ref.get("session_id"))] + cleaned
            built["message_mode"] = "pty_input"
        elif engine == "agy":
            built["args"] = [f"--conversation={ref.get('conversation_id')}"] + base_args
            built["message_mode"] = "agy_interactive_flag"
        elif engine == "codex":
            built["args"] = ["resume", str(ref.get("session_id")), "-C", cwd] + base_args
            built["message_mode"] = "positional"
        elif engine == "claude":
            prof_cur = self.profiles.get(profile_id) or {}
            if prof_cur.get("command"):
                built["command"] = os.path.expandvars(os.path.expanduser(str(prof_cur["command"]).strip()))
            cfg_dir = str(prof_cur.get("config_dir") or snapshot.get("config_dir") or "").strip()
            if cfg_dir:
                built["env"]["CLAUDE_CONFIG_DIR"] = os.path.abspath(
                    os.path.expandvars(os.path.expanduser(cfg_dir))
                )
            built["args"] = ["--resume", str(ref.get("session_id"))] + base_args
            built["message_mode"] = "positional"
        elif engine == "doubao":
            # `-C <cwd>` leads, exactly as a fresh launch; the saved args already hold the model,
            # effort and approval flags resolve_launch injected (and apply_approval_flags renewed).
            built["env"].setdefault("DOUBAO_CLI_NO_UPDATE_CHECK", "1")
            built["args"] = doubao_launch_args(
                engine, ["--resume", str(ref.get("session_id"))] + base_args, cwd
            )
            built["message_mode"] = "pty_input"
        else:
            raise ValueError(ENGINE_RESUME_BLOCK_REASONS.get(engine, DEFAULT_RESUME_BLOCK_REASON))
        return built

    @staticmethod
    def _resume_attach_offset(engine: str, ref: Dict[str, Any]) -> int:
        """Byte offset the resumed watcher starts at, so the old turns are not re-read (spec §4)."""
        path = ""
        if engine == "omp":
            path = str(ref.get("session_file") or "")
        elif engine == "kimi":
            sdir = str(ref.get("session_dir") or "")
            path = os.path.join(sdir, "agents", "main", "wire.jsonl") if sdir else ""
        elif engine == "agy":
            brain = str(ref.get("brain_dir") or "")
            path = os.path.join(brain, ".system_generated", "logs", "transcript.jsonl") if brain else ""
        elif engine == "codex":
            path = str(ref.get("rollout_path") or "")
        elif engine == "claude":
            path = str(ref.get("transcript_path") or "")
        elif engine == "doubao":
            path = str(ref.get("transcript_path") or "")
        try:
            return os.path.getsize(path) if path else 0
        except OSError:
            return 0

    async def _load_scrollback_text(self, session_id: str) -> str:
        blob = await self.db.get_scrollback_blob(session_id)
        if blob:
            try:
                return zlib.decompress(blob).decode("utf-8", "replace")
            except Exception:
                pass
        # A row written before this feature has only the plain text tail; better than an empty pane.
        rec = await self.db.get_session_record(session_id) or {}
        return str(rec.get("scrollback_text") or "")

    async def _load_record_for_resume(self, session_id: str) -> Optional[Dict[str, Any]]:
        rec = await self.db.get_session_record(session_id)
        sess = self.sessions.get(session_id)
        if sess is None:
            return rec
        live_rec = self._record_from_session(sess)
        if not rec:
            return live_rec
        for key in ("profile_snapshot", "conversation_ref", "last_task", "title", "kind", "cwd", "engine"):
            if not rec.get(key) and live_rec.get(key):
                rec[key] = live_rec[key]
        return rec

    async def _mark_resumable(self, session_id: str, ok: bool, reason: str = "") -> None:
        sess = self.sessions.get(session_id)
        if sess is not None:
            sess.resumable = ok
            sess.resume_block_reason = None if ok else reason
        await self.db.update_archive_fields(
            session_id,
            resumable=1 if ok else 0,
            resume_block_reason=None if ok else reason,
        )

    def _resume_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._resume_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._resume_locks[session_id] = lock
        return lock

    @staticmethod
    def _is_lifecycle_claim_refusal(error: BaseException) -> bool:
        """Core contract 1's transient refusal: another lifecycle call of the id holds the claim."""
        return isinstance(error, ValueError) and "in flight; retry" in str(error)

    async def _start_with_claim_retry(self, start, *args, **kwargs) -> None:
        """`spawn`/`attach_text` for a resume, waiting out a lifecycle claim the hub itself caused.

        The hub's own retried `retire` can hold an id's claim exactly when a resume reaches its
        spawn or attach (R4). The refusal's message is the only discriminator the contract offers,
        and it says "retry": two more attempts, awaited (never blocking the loop), then the resume
        fails as it did before. Nothing was created by a refused call, so a retry is safe.
        """
        last: Optional[BaseException] = None
        for delay in (0.0, *LIFECYCLE_CLAIM_RETRY_DELAYS_SEC):
            if delay:
                await asyncio.sleep(delay)
            try:
                start(*args, **kwargs)
                return
            except ValueError as error:
                if not self._is_lifecycle_claim_refusal(error):
                    raise
                last = error
        assert last is not None
        raise last

    async def _make_resumed_session(
        self,
        session_id: str,
        record: Dict[str, Any],
        snapshot: Dict[str, Any],
        ref: Dict[str, Any],
        built: Dict[str, Any],
    ) -> AgentSession:
        engine = str(snapshot.get("engine") or record.get("engine") or "").strip().lower()
        profile_id = str(snapshot.get("profile_id") or record.get("profile_id") or "")
        prof = self.profiles.get(profile_id) or {}
        count = int(record.get("resume_count") or 0) + 1
        prof_name = str(record.get("profile_name") or prof.get("name") or profile_id)
        sess = AgentSession(
            session_id=session_id,
            profile_id=profile_id,
            profile_name=prof_name,
            kind=str(snapshot.get("kind") or record.get("kind") or "tui"),
            title=derive_readable_session_title(
                record.get("title"), record.get("last_task"), prof_name, session_id
            ),
            cwd=str(built.get("cwd") or snapshot.get("cwd") or record.get("cwd") or self.hub_default_cwd()),
            command=str(built.get("command") or snapshot.get("command") or ""),
            args=list(built.get("args") or []),
            cols=self.default_cols,
            rows=self.default_rows,
            core=self._ensure_core(),
            on_exit_cb=self._exit_callback,
            on_tui_tool_cb=self._tool_callback,
        )
        sess.engine = engine
        sess.turn_id = str(record.get("turn_id") or sess.turn_id)
        sess.wait_handle = record.get("wait_handle")
        sess.effective_model = snapshot.get("model") or record.get("effective_model")
        sess.effective_thinking_level = snapshot.get("thinking_level") or record.get("effective_thinking_level")
        sess.last_task = str(record.get("last_task") or "")
        sess.step_count = int(record.get("step_count") or 0)
        sess.created_at = float(record.get("created_at") or time.time())
        sess.profile_snapshot = dict(snapshot)
        sess.profile_snapshot["args"] = strip_legacy_worker_bridge_args(
            list(snapshot.get("args") or []), self.runtime_configs_dir
        )
        # Round 2: the resume ran with the profile's current switch; record that, not the old one.
        sess.profile_snapshot[BYPASS_APPROVALS_KEY] = bool(built.get("bypass_approvals"))
        sess.profile_snapshot.update(resolve_session_approval_fields(built))
        sess.launch_notes = list(built.get("notes") or [])
        sess.conversation_ref = dict(ref)
        if engine == "doubao":
            try:
                sess._doubao_export_rows = int(ref.get("export_rows") or 0)
            except (TypeError, ValueError):
                sess._doubao_export_rows = 0
        known_tp = (
            ref.get("transcript_path")
            or ref.get("session_file")
            or ref.get("rollout_path")
            or record.get("transcript_path")
        )
        if known_tp and os.path.isfile(str(known_tp)):
            sess.transcript_path = Path(str(known_tp))
        sess.resume_attach = True
        sess.attach_offset = int(built.get("attach_offset") or 0)
        sess.resume_count = count
        sess.last_resumed_at = time.time()
        old_live = self.sessions.get(session_id)
        if old_live is not None:
            if old_live.recent_injections:
                sess._recent_injections = list(old_live.recent_injections)
            if old_live.last_injection:
                sess.__dict__["_last_injection"] = dict(old_live.last_injection)
        # D2: the ended turn's answer comes back with the revived object, and begin_new_turn marks it
        # as from_previous_turn at the resume call site. It is kept only until the revived turn
        # writes its own; set_final_response lets that first source win whatever its rank. The
        # archived pane still replays the scrollback, so the old answer is visible there too.
        sess.final_response = record.get("final_response") or None
        sess.final_response_source = record.get("final_response_source") or None
        # Spec §5.3: the pane starts with the archived output, then the resume separator.
        archived = await self._load_scrollback_text(session_id)
        seed = f"{archived}{resume_banner(count)}" if archived else resume_banner(count)
        sess.seed_history(seed)
        self._ensure_session_context_tracker(
            sess,
            initial_snapshot=record.get("context_window") if isinstance(record.get("context_window"), dict) else None,
        )
        self._restore_parent_mailbox(session_id, record)
        return sess

    def _restore_parent_mailbox(self, session_id: str, record: Dict[str, Any]) -> None:
        """A11: both directions come back, or a second archive of the same record loses one side."""
        if session_id in self.parent_messages:
            return
        thread = record.get("parent_messages") or []
        restored = []
        worker_entries: List[Dict[str, Any]] = []
        for item in thread:
            if not isinstance(item, dict):
                continue
            if item.get("direction") == "parent":
                restored.append({
                    "id": item.get("message_id") or f"pmsg-{uuid.uuid4().hex[:8]}",
                    "session_id": session_id,
                    "timestamp": item.get("timestamp"),
                    "content": item.get("content", ""),
                    "resolved_question_id": item.get("resolved_question_id"),
                    "read_by_worker": True,
                    "source": item.get("source") or "parent",
                })
            elif item.get("direction") == "worker":
                worker_entries.append({
                    "direction": "worker",
                    "timestamp": item.get("timestamp"),
                    "content": item.get("content", ""),
                    "type": item.get("type"),
                    "seq": item.get("seq"),
                })
        if restored:
            self.parent_messages[session_id] = restored
        if worker_entries:
            logs = getattr(self, "_worker_message_logs", None)
            if logs is None:
                logs = {}
                self._worker_message_logs = logs
            logs.setdefault(session_id, []).extend(worker_entries)

    async def resume_subagent(
        self,
        session_id: str,
        text: Optional[str] = None,
        auto_approval_rules: Any = None,
        source: str = "parent",
    ) -> Dict[str, Any]:
        """Revive an ended session under the same id (spec §5).

        Returns {"session", "resumed", "already_live", "delivered", "delivery", "injection"}:
        A2 needs the honest answer to "did this call really resume it, and did the text arrive",
        because a caller that lost the resume race must have its text delivered to the now-live
        session instead of being handed a canned `delivered: true`.
        Raises ValueError with the Chinese `resume_block_reason` when the record cannot be revived.
        """
        sid = (session_id or "").strip()
        if not sid:
            raise ValueError("找不到会话 ")
        normalized_rules = None if auto_approval_rules is None else normalize_auto_approval_rules(auto_approval_rules)
        # Doubao auto-recovery: a manual resume overrides it, so the recovery task is cancelled
        # BEFORE this takes the resume lock -- a recovery holding that lock (or waiting for the
        # service gate) would otherwise deadlock the caller against itself.
        await self._cancel_doubao_recovery(sid, wait=True)
        lock = self._resume_lock(sid)
        async with lock:
            existing = self.sessions.get(sid)
            if existing is not None and str(existing.status or "") == RECOVERING_STATUS:
                # The cancelled recovery left the object abandoned mid-turn with no process: this
                # resume revives it now, so the abandoned predecessor must finalize like any ended
                # session instead of holding the row at `recovering` forever.
                existing.status = "interrupted"
                existing.end_reason = existing.end_reason or "interrupted"
                existing.ended_at = existing.ended_at or time.time()
            try:
                result = await self._resume_locked(sid, text, normalized_rules, source)
                if result.get("resumed") and text and str(text).strip():
                    # The resume hands the text over at startup, so it never passes
                    # deliver_parent_message; record who sent it for the transcript.
                    self.parent_messages.setdefault(sid, []).append({
                        "id": f"pmsg-{uuid.uuid4().hex[:8]}", "session_id": sid,
                        "timestamp": round(time.time(), 3), "content": str(text),
                        "resolved_question_id": None, "read_by_worker": True, "source": source,
                    })
                return result
            except ValueError:
                raise
            except PersistenceUnavailable:
                raise
            except Exception as e:
                # A9: a spawn OSError or a DB error is a resume failure with a Chinese 400 detail,
                # never a 500.
                raise ValueError(f"{RESUME_FAILED_PREFIX}{e}") from e

    async def _resume_locked(
        self,
        sid: str,
        text: Optional[str],
        auto_approval_rules: Optional[List[Dict[str, Any]]] = None,
        source: str = "parent",
    ) -> Dict[str, Any]:
        existing = self.sessions.get(sid)
        if existing is not None and existing.is_process_alive():
            if auto_approval_rules is not None:
                existing.profile_snapshot["auto_approval_rules"] = auto_approval_rules
                await self.persist_session(existing, final=True)
            # A2: another resume (or the session itself) won the race. The text still has to be
            # delivered — through the ordinary parent→child path, not the resume injection.
            delivery = None
            if text and str(text).strip():
                delivery = await self.deliver_parent_message(sid, str(text), also_write_pty=True, source=source)
            return {
                "session": existing,
                "resumed": False,
                "already_live": True,
                "delivered": bool(delivery and delivery.get("delivered")),
                "delivery": delivery,
                "injection": (delivery or {}).get("injection") or "none",
            }
        record = await self._load_record_for_resume(sid)
        if record is None:
            raise ValueError(f"找不到会话 {sid}")
        engine = str(record.get("engine") or "").strip().lower()
        ok, reason = self.compute_resumable(record)
        if not ok:
            await self._mark_resumable(sid, False, reason)
            raise ValueError(reason)
        if auto_approval_rules is not None:
            record["profile_snapshot"] = dict(record.get("profile_snapshot") or {})
            record["profile_snapshot"]["auto_approval_rules"] = auto_approval_rules
        return await self._resume_process_session(sid, record, text)

    @staticmethod
    def _task_with_session_marker(session_id: str, task: str) -> str:
        return f"{task}\n\n[Hub Session: session_id={session_id}]"

    def _brief_path(self, session_id: str) -> Optional[Path]:
        """`<hub data dir>/briefs/<session_id>.md`, or None for an id that cannot name a file."""
        sid = str(session_id or "")
        if not re.match(r"^[A-Za-z0-9_.\-]+$", sid):
            return None
        return self.data_dir / "briefs" / f"{sid}.md"

    def _write_session_brief(self, session_id: str, text: str) -> Path:
        """Writes a spawn's brief outside the worktree; the task only carries the pointer line."""
        path = self._brief_path(session_id)
        if path is None:
            raise ValueError("brief_markdown 的会话 id 无法用作文件名")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        except OSError as error:
            raise ValueError(f"无法写入 brief 文件 {path}：{error}") from error
        return path

    def _delete_session_brief(self, session_id: str) -> None:
        """A closed or archived session's brief is deleted; a live one keeps it across a restart."""
        path = self._brief_path(session_id)
        if path is None:
            return
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("[%s] could not delete its brief file %s", session_id, path)

    def _kept_briefs_path(self) -> Path:
        return self.data_dir / "briefs" / BRIEFS_KEPT_AT_STOP_FILE

    def _remember_briefs_kept_at_stop(self, session_ids: Iterable[str],
                                      sessions_meta: Optional[Dict[str, Dict[str, str]]] = None) -> None:
        """Records the ids whose briefs the stop kept, and how they looked just before it.

        `session_ids` stays the plain list the older readers expect; `sessions` adds the status
        each session really had at the stop (`completed` idle vs `running` mid-turn), which the
        archived row no longer carries once the stop calls every survivor `interrupted`.
        """
        ids = sorted({str(sid) for sid in session_ids if str(sid or "")})
        if not ids:
            return
        meta: Dict[str, Dict[str, str]] = {}
        for sid, info in (sessions_meta or {}).items():
            key = str(sid or "")
            if not key or key not in ids:
                continue
            value = info if isinstance(info, dict) else {}
            meta[key] = {
                "engine": str(value.get("engine") or "").strip().lower(),
                "status": str(value.get("status") or "").strip().lower(),
            }
        path = self._kept_briefs_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            body: Dict[str, Any] = {"session_ids": ids}
            if meta:
                body["sessions"] = meta
            path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
        except OSError:
            logger.warning("could not record the briefs kept at stop (%s)", path)

    def _peek_kept_at_stop(self) -> Dict[str, Any]:
        """The last stop's manifest without deleting it: {"session_ids": set, "sessions": {...}}.

        The start reads it to plan the resume and only deletes it once the resume wrote its
        result, so a hub that dies mid-resume can continue the remaining sessions next time.
        """
        path = self._kept_briefs_path()
        result: Dict[str, Any] = {"session_ids": set(), "sessions": {}}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return result
        except (OSError, ValueError):
            logger.warning("could not read the briefs kept at stop (%s); none are kept", path)
            return result
        if not isinstance(raw, dict):
            # An older manifest was the bare list of ids.
            if isinstance(raw, list):
                result["session_ids"] = {str(v) for v in raw if isinstance(v, str) and v}
            return result
        values = raw.get("session_ids")
        if isinstance(values, list):
            result["session_ids"] = {str(v) for v in values if isinstance(v, str) and v}
        sessions = raw.get("sessions")
        if isinstance(sessions, dict):
            for sid, info in sessions.items():
                key = str(sid or "")
                if not key:
                    continue
                meta = info if isinstance(info, dict) else {}
                result["sessions"][key] = {
                    "engine": str(meta.get("engine") or "").strip().lower(),
                    "status": str(meta.get("status") or "").strip().lower(),
                }
                result["session_ids"].add(key)
        return result

    def _delete_kept_at_stop(self) -> None:
        """Drops the manifest once it has been honoured (a missing file is not an error)."""
        try:
            self._kept_briefs_path().unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("could not delete the briefs-kept-at-stop record (%s)",
                           self._kept_briefs_path())

    def _take_briefs_kept_at_stop(self) -> Set[str]:
        """The ids the last stop kept briefs for, then deletes the record (missing/unreadable = none)."""
        ids = set(self._peek_kept_at_stop()["session_ids"])
        self._delete_kept_at_stop()
        return ids

    def _prune_stale_briefs(self, keep: Iterable[str] = ()) -> int:
        """Delete brief files that neither a live session nor a session in `keep` owns.

        A brief whose session is archived, ended while the hub was down, or unknown has no reader
        any more. Returns how many were deleted.
        """
        directory = self.data_dir / "briefs"
        if not directory.is_dir():
            return 0
        live = {str(session_id) for session_id in self.sessions} | {str(sid) for sid in keep}
        removed = 0
        for path in directory.glob("*.md"):
            if path.stem in live:
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                logger.warning("could not delete stale brief file %s", path)
                continue
            removed += 1
        return removed

    # -- session MCP bridge (Scheme B) --------------------------------------
    #
    # Doubao CLI starts PowerShell through one shared background service, so a per-session env
    # override never reaches the shell that would start a native MCP server (probe, 2026-11-24).
    # The Hub therefore holds the connections itself, writes `mcp_<sid>/bridge.json` naming only the
    # Hub, the session id and an HMAC token, and the worker calls tools/hub_mcp_cli.py.

    def _get_mcp_bridge_secret(self) -> bytes:
        """The Hub-wide token secret, created on first use so a Hub that never bridges keeps no file."""
        if self._mcp_bridge_secret is None:
            self._mcp_bridge_secret = load_or_create_bridge_secret(self.data_dir)
        return self._mcp_bridge_secret

    def _mcp_call_reporter(self, session_id: str) -> Callable[[Dict[str, Any]], None]:
        """The pool's per-call hook: one compact progress event, never an argument or a secret."""

        def report(event: Dict[str, Any]) -> None:
            if not isinstance(event, dict):
                return
            server = str(event.get("server") or "")
            tool = str(event.get("tool") or "")
            ok = bool(event.get("ok"))
            duration = event.get("durationMs")
            payload = {
                "type": "mcp_bridge_call",
                "category": "progress",
                "status": "info" if ok else "warning",
                "content": f"MCP {server}.{tool} {'完成' if ok else '失败'}",
                "data": {
                    "server": server,
                    "tool": tool,
                    "ok": ok,
                    "isError": bool(event.get("isError")),
                    "durationMs": duration if isinstance(duration, int) else None,
                    "kind": event.get("kind"),
                    "status": event.get("status"),
                    "job": event.get("job"),
                },
            }
            coro = None
            try:
                coro = self.record_worker_event(session_id, payload)
                self._schedule(coro)
                coro = None
            except Exception:
                logger.debug("[%s] could not queue an MCP bridge call event", session_id)
                if coro is not None:
                    coro.close()

        return report

    async def _setup_mcp_bridge(
        self,
        session_id: str,
        engine: str,
        kind: str,
        mcp_config: Dict[str, Any],
        cwd: str,
        env_overrides: Dict[str, str],
        compact: bool = False,
    ) -> str:
        """Mount the session's MCP servers in the Hub and return the first-turn note ("" if unused)."""
        if not uses_mcp_bridge(engine, kind, mcp_config):
            return ""
        servers = dict(mcp_config.get("mcp_servers") or {})
        if not servers:
            return ""
        token = derive_mcp_bridge_token(self._get_mcp_bridge_secret(), session_id)
        bridge_file = write_session_bridge_file(
            self.runtime_configs_dir, session_id, hub_api_base_url(), token)
        pool = self.mcp_pool_registry.register_session(
            session_id,
            servers,
            cwd=cwd,
            output_dir=session_bridge_output_dir(self.runtime_configs_dir, session_id),
            jobs_dir=session_bridge_jobs_dir(self.runtime_configs_dir, session_id),
            on_call_event=self._mcp_call_reporter(session_id),
        )
        # Best effort: a slow npx cold start must never fail the session's spawn. A call that
        # arrives later dials the actor itself.
        counts: Dict[str, Optional[int]] = {}
        try:
            counts = await pool.prefetch(budget_sec=2.0, start_connections=True)
        except Exception as exc:  # pragma: no cover - prefetch never raises by contract
            logger.warning("[%s] MCP prefetch failed; the pool connects on demand: %s", session_id, exc)
        shared_urls: Set[str] = set()
        try:
            shared_urls = set(self.mcp_pool_registry.shared_http_urls())
        except Exception:  # pragma: no cover - defensive
            shared_urls = set()
        shared_servers = {
            name for name, spec in servers.items()
            if isinstance(spec, dict) and str(spec.get("url") or "") in shared_urls
        }
        if isinstance(env_overrides, dict):
            # Harmless for Doubao (its env never reaches the shell) and the hook a later engine needs.
            env_overrides.setdefault("HUB_MCP_BRIDGE", str(bridge_file))
        return build_mcp_bridge_note(
            session_id, servers, bridge_file, mcp_cli_script_path(self.base_dir),
            _console_python_executable(),
            server_tool_counts=counts, shared_servers=shared_servers, compact=compact,
        )

    async def _release_mcp_bridge(self, session_id: str) -> None:
        """Drop the session's pool and its folder; each step is guarded so the other still runs."""
        try:
            await self.mcp_pool_registry.close_session(session_id)
        except Exception:
            logger.exception("[%s] MCP pool: closing the session pool failed", session_id)
        try:
            remove_session_bridge_dir(self.runtime_configs_dir, session_id)
        except Exception:
            logger.exception("[%s] MCP bridge: removing the bridge folder failed", session_id)

    async def handle_session_mcp_action(
        self, session_id: str, token: Optional[str], payload: Any
    ) -> Tuple[int, Dict[str, Any]]:
        """Serve ``POST /api/sessions/<sid>/mcp``: token first, then the live pool."""
        if not verify_mcp_bridge_token(self._get_mcp_bridge_secret(), session_id, token):
            return 401, error_result("auth", "MCP 桥鉴权失败：无效的会话令牌")
        if not isinstance(payload, dict):
            return 400, error_result("bad_request", "请求体必须是 JSON 对象")
        pool = self.mcp_pool_registry.get(session_id)
        if pool is None:
            return 404, error_result("session_closed", f"会话 {session_id} 未启用或已关闭 MCP 桥")
        return 200, await pool.handle_action(
            payload, shared_urls=self.mcp_pool_registry.shared_http_urls())

    async def handle_session_mcp_job(
        self, session_id: str, token: Optional[str], job_id: str, wait_ms: int = 0
    ) -> Tuple[int, Dict[str, Any]]:
        """Serve ``GET /api/sessions/<sid>/mcp/jobs/<job>``: an async call's result."""
        if not verify_mcp_bridge_token(self._get_mcp_bridge_secret(), session_id, token):
            return 401, error_result("auth", "MCP 桥鉴权失败：无效的会话令牌")
        pool = self.mcp_pool_registry.get(session_id)
        if pool is None:
            return 404, error_result("session_closed", f"会话 {session_id} 未启用或已关闭 MCP 桥")
        return 200, await pool.get_job(job_id, wait_ms=wait_ms)

    def _resume_task_text(self, session_id: str, text: str, engine: str) -> str:
        clean = str(text).replace("\r", " ").strip()
        return self._task_with_session_marker(session_id, clean)

    async def _resume_process_session(
        self,
        session_id: str,
        record: Dict[str, Any],
        text: Optional[str],
        *,
        same_turn: bool = False,
        source: str = "parent",
        reuse_bridge: bool = False,
        raw_text: bool = False,
    ) -> AgentSession:
        """Spawn the revived process for `session_id` and install it as the live session.

        `same_turn` is the Doubao auto-recovery path: the turn is *continued*, not restarted, so the
        `turn_id`, the `wait_handle` and the parent's awaited completion survive the respawn.
        `source` only labels the lifecycle event (a recovery is not a user resume). `reuse_bridge`
        keeps the session's existing MCP pool and bridge file instead of rebuilding them (the pool
        belongs to this hub process and the crashed CLI never released it). `raw_text` says the
        message already carries its `[Hub Session: ...]` marker (a replayed `initial_prompt`), so no
        second marker is appended.
        """
        loop = asyncio.get_running_loop()
        snapshot = record.get("profile_snapshot") or {}
        ref = record.get("conversation_ref") or {}
        engine = str(snapshot.get("engine") or record.get("engine") or "").strip().lower()
        built = self.build_resume_launch(record)
        built["attach_offset"] = self._resume_attach_offset(engine, ref)
        message = str(text) if text is not None and str(text).strip() else None

        def marked(value: str) -> str:
            return str(value) if raw_text else self._resume_task_text(session_id, str(value), engine)

        prompt_for_tui: Optional[str] = None
        first_text: Optional[str] = None
        # A10: how the text really travels. "argv" is handed over at spawn, "pending" is typed after
        # the TUI is ready and only then has an outcome (last_injection); pty_written is never faked.
        injection = "none"
        if message:
            if built["message_mode"] == "positional":
                first_text = marked(message)
                built["args"].append(first_text)
                injection = "argv"
            elif built["message_mode"] == "agy_interactive_flag":
                first_text = marked(message)
                built["args"].extend(["-i", first_text])
                injection = "argv"
            elif built["message_mode"] == "pty_input":
                first_text = marked(message)
                prompt_for_tui = first_text
                injection = "pending"

        # Scheme B: a resumed bridged session re-writes bridge.json against the Hub's current URL
        # and rebuilds its pool before the PTY starts; the note rides in front of the startup text
        # (parent_messages keeps the caller's own words, see resume_subagent).
        session_kind = str(snapshot.get("kind") or record.get("kind") or "tui")
        mcp_config = normalize_mcp_config(
            snapshot.get("mcp_servers") or {},
            snapshot.get("disabled_mcp_servers") or [],
            bool(snapshot.get("strict_mcp_config")),
        )
        mcp_note = ""
        sess: Optional[AgentSession] = None
        old: Optional[AgentSession] = None
        bridge_created = False
        # A recovery reuses the pool the crashed CLI was already wired to: rebuilding it would close
        # the connections a concurrent bridge call may be using, and its bridge.json is still valid.
        reuse_existing_bridge = bool(reuse_bridge and self.mcp_pool_registry.get(session_id) is not None)
        # r4 #3: the bump below drops the closed id's tombstone, which is where a code the core still
        # owes would be rewritten; a resume that fails puts both back for the old generation.
        previous_incarnation = self._incarnations.get(session_id, 0)
        previous_tombstone = self._closed_sessions.get(session_id)
        try:
            # Scheme B: the bridge is built first so its settings ride in the startup text; from
            # here to the end of the spawn anything may fail, and a failure must not leave the pool,
            # its bridge folder or a spawned child behind.
            if uses_mcp_bridge(engine, session_kind, mcp_config) and not reuse_existing_bridge:
                bridge_created = True
                # A resumed session already carries a continue message into the same composer, so
                # its note is the compact one: both texts must still fit one prompt.
                mcp_note = await self._setup_mcp_bridge(
                    session_id, engine, session_kind, mcp_config,
                    str(built.get("cwd") or ""), built.setdefault("env", {}),
                    compact=bool(prompt_for_tui and message))
                if prompt_for_tui:
                    prompt_for_tui = with_mcp_bridge_note(prompt_for_tui, mcp_note)

            # A DB/scrollback read with its own awaits: a slow or broken store fails here, and the
            # bridge above must already be undoable.
            sess = await self._make_resumed_session(session_id, record, snapshot, ref, built)
            if first_text:
                # Doubao auto-recovery reads this to replay the text a crash happened before; it is
                # therefore THIS incarnation's first text (the note included), never the archived
                # spawn's, so a second crash before submission cannot type the old task twice.
                sess.profile_snapshot = dict(sess.profile_snapshot)
                sess.profile_snapshot["initial_prompt"] = prompt_for_tui or first_text
            if mcp_note and not prompt_for_tui:
                sess._pending_mcp_bridge_note = mcp_note
            if message and injection == "argv":
                sess.last_injection = {
                    "at": round(time.time(), 3),
                    "ok": True,
                    "reason": "argv_positional",
                    "attempts": 1,
                    "mode": "resume_task",
                    "label": "成功",
                }
            startup_delay = 2.5
            try:
                startup_delay = float(snapshot.get("startup_delay_sec") or 2.5)
            except (TypeError, ValueError):
                startup_delay = 2.5
            submit_key = str(snapshot.get("submit_key") or "\r")

            old = self.sessions.get(session_id)
            # A1: browser sockets opened on the old object keep streaming without any Python step: the
            # handle belongs to the session id and the core's spawn carries the sink fan-out over, so
            # `ws_prefix` reaches them after the predecessor's last bytes.
            # R1: the incarnation is bumped first, which drops a retire still pending for the
            # predecessor, so the drain below cannot schedule the drop that would close the fan-out the
            # spawn is about to take over. The predecessor keeps its own ending because `sessions[id]`
            # still maps to it until the spawn replaces the entry (kimi 5).
            self._next_incarnation(session_id)
            await self._end_predecessor(session_id, old)
            if self.sessions.get(session_id) is not old and old is not None:
                # The predecessor's exit path ran and dropped the object; nothing else owns the id.
                old = None
            # A7: install the new object before the spawn. A resume that dies immediately then reports
            # its own exit (the callback carries the object), never the old dead object's.
            self.sessions[session_id] = sess
            resume_env = dict(built.get("env") or {})
            if engine == "claude":
                hook_log = self._claude_hook_log_path(sess)
                if hook_log is not None:
                    resume_env.setdefault("HUB_CLAUDE_HOOK_LOG", str(hook_log))
                    try:
                        sess._claude_hook_offset = hook_log.stat().st_size if hook_log.is_file() else 0
                    except OSError:
                        sess._claude_hook_offset = 0
            elif engine == "omp":
                self._prime_omp_approval_log(sess, resume_env)
            # A9: a failed spawn (bad command, missing binary) must leave the archived record exactly
            # as it was — no zombie row, and the old ended object back in the live list.
            await self._start_with_claim_retry(
                sess.start_pty,
                loop,
                env_overrides=resume_env or None,
                ws_prefix=resume_banner(sess.resume_count) if old is not None else None,
            )
        except BaseException as e:
            # Scheme B: the pool and bridge folder a failed resume just created are not leftovers.
            if bridge_created:
                await self._release_mcp_bridge(session_id)
            # r5 #2: the id's entry goes back before this path awaits anything. What the queue
            # still holds is applied by the consumer (its at-end drain) through the object the id
            # lists, and the worker guard accepts any of them: left as the failed object, a request
            # queued while the spawn was in flight would land on an incarnation that never
            # started. Restored, it reaches the incarnation that owns the id again, or, with no
            # predecessor left, nothing at all.
            if old is not None:
                self.sessions[session_id] = old
            elif self.sessions.get(session_id) is sess:
                self.sessions.pop(session_id, None)
            # R9: a spawn that raised after the PTY had already started must not leave that process
            # behind while the old (archived) object is put back in the live list. The core's kill
            # blocks its caller for its grace, so it runs off the loop; the id then leaves the core.
            if sess is not None and sess.has_process:
                await asyncio.to_thread(sess.kill, KILL_GRACE_MS)
            # r4 #3: what the pane asked for before the failure is the old incarnation's; end the
            # queue and its consumer the way the close does, so a retry resume never applies it.
            await self._end_terminal_requests(session_id)
            # r4 #3: the tombstone and its pending drop go back, bound to the generation that
            # owned them: a code the core still owes reaches the row it belongs to, and the drop is
            # never retried against the incarnation that never installed.
            if previous_tombstone is not None:
                self._incarnations[session_id] = previous_incarnation
                self._closed_sessions[session_id] = previous_tombstone
            # The predecessor's dead entry is still the id's; `retire` refuses a live one, so a
            # spawn that never got that far leaves only a pending drop behind.
            await self._retire_ended_session(
                session_id, previous_incarnation if previous_tombstone is not None else None)
            if isinstance(e, Exception):
                raise ValueError(f"{RESUME_FAILED_PREFIX}{e}") from e
            # A cancelled resume (shutdown, a timeout) gets the same cleanup, then stays cancelled.
            raise
        if old is not None:
            self._release_transcripts(session_id)
        await self.db.reset_session_after_resume(session_id)
        if same_turn:
            # Doubao auto-recovery: the SAME turn continues in the revived process. `begin_new_turn`
            # would mint a new turn id and re-arm the parent's wait handles, which would settle the
            # awaited turn as a stale one; only the per-turn flags are reset here.
            if old is not None:
                sess.turn_id = old.turn_id or sess.turn_id
                sess.wait_handle = old.wait_handle
                sess.created_at = old.created_at or sess.created_at
                sess.step_count = max(int(sess.step_count or 0), int(old.step_count or 0))
                # P0-1: this turn's own text already landed before the crash, so the successor
                # carries that per-turn fact too: a second crash continues, never replays turn 1.
                sess._turn_submitted_for_turn_id = getattr(old, "_turn_submitted_for_turn_id", None)
            self._begin_recovered_turn(sess)
        else:
            # D2: the same shared helper the live follow-up uses marks the archived answer as the
            # previous turn's; it stays readable until the resumed turn writes its own.
            self.begin_new_turn(sess)
        await self.persist_session(sess)

        if engine == "codex":
            self._schedule(self._watch_codex_rollout(sess))
        elif engine == "omp":
            session_dir = Path(str(ref.get("session_dir") or self.runtime_configs_dir / f"omp_sess_{session_id}"))
            self._schedule(self._watch_omp_session(sess, session_dir))
        elif engine == "kimi":
            self._schedule(self._watch_kimi_session(sess))
        elif engine == "agy":
            self._schedule(self._watch_agy_transcript(sess))
        elif engine == "claude":
            self._schedule(self._watch_claude_session(sess))
        elif engine == "doubao":
            self._schedule(self._watch_doubao_session(sess))

        if sess.kind == "tui":
            self._schedule(self._watch_tui_interactive_prompts(sess))
            sess._startup_watch_active = True
            sess._startup_watch_until = time.time() + TUI_STARTUP_WINDOW_SEC
            sess._startup_inject_pending = True
            self._schedule(
                self._auto_handle_tui_startup_and_trust(
                    sess,
                    task_to_inject=prompt_for_tui,
                    startup_delay=startup_delay,
                    submit_key=submit_key,
                )
            )

        await self.record_worker_event(
            session_id,
            {
                "type": "resumed",
                "category": "lifecycle",
                "status": "resumed",
                "content": (
                    f"会话已恢复（第 {sess.resume_count} 次）" if source == "parent"
                    else f"会话已自动恢复（第 {sess.resume_count} 次续接）"
                ),
                **({"data": {"source": source}} if source != "parent" else {}),
            },
        )
        delivery = {
            "delivered": bool(message),
            "session_id": session_id,
            "resumed": True,
            "resume_count": sess.resume_count,
            "pty_written": False,
            "injection": injection,
            "note": "文本将在 TUI 就绪后输入，结果见 last_injection" if injection == "pending" else "",
        }
        return {
            "session": sess,
            "resumed": True,
            "already_live": False,
            "delivered": bool(message),
            "delivery": delivery,
            "injection": injection,
        }

    async def list_archive(self, limit: int = 50, offset: int = 0, query: str = "") -> Dict[str, Any]:
        """The console's and the parent agent's archive view (spec §6).

        W1/R8: the page is refreshed from the same complete rows the single-record path uses, and
        all changed rows are written in one transaction instead of one commit per row.
        """
        rows = await self.db.list_archived(limit=limit, offset=offset, query=query)
        context = self._resume_check_context()
        def recheck():
            changed = []
            for rec in rows:
                if self._recheck_resumable(rec, context=context):
                    changed.append((str(rec.get("session_id") or ""), {
                        "resumable": 1 if rec.get("resumable") else 0,
                        "resume_block_reason": rec.get("resume_block_reason") or None,
                    }))
            return changed
        changed = await asyncio.to_thread(recheck)
        try:
            await self.db.update_archive_fields_bulk(changed)
        except PersistenceUnavailable:
            raise
        except Exception:
            # A failed refresh write must not take the archive page down; the next read retries.
            pass
        return {
            "sessions": [self._archive_summary(rec) for rec in rows],
            "total": await self.db.count_archived(query),
            "limit": max(1, min(int(limit or 50), 200)),
            "offset": max(0, int(offset or 0)),
        }

    def _recheck_resumable(self, rec: Dict[str, Any], *, context=None) -> bool:
        """A5/W1: re-checks the cheap filesystem facts and updates the record in place.

        Returns True when the stored verdict must be written. A record that never selected the
        snapshot and the conversation reference (a partial list row, or an older caller) is left
        exactly as stored: a "not resumable" verdict computed from missing columns is a lie that
        W1 showed will be persisted for every row.
        """
        if "profile_snapshot" not in rec or "conversation_ref" not in rec:
            return False
        end_reason = str(rec.get("end_reason") or "")
        if not rec.get("archived_at") and not end_reason:
            return False
        ok, reason = self.compute_resumable(rec, context=context)
        stored_ok = bool(rec.get("resumable"))
        stored_reason = str(rec.get("resume_block_reason") or "")
        rec["resumable"] = ok
        rec["resume_block_reason"] = None if ok else reason
        return stored_ok != ok or stored_reason != ("" if ok else reason)

    async def _refresh_resumable(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        """A5: the single-record archive endpoint re-checks and persists a change."""
        session_id = str(rec.get("session_id") or "")
        if self._recheck_resumable(rec):
            try:
                await self.db.update_archive_fields(
                    session_id,
                    resumable=1 if rec.get("resumable") else 0,
                    resume_block_reason=rec.get("resume_block_reason") or None,
                )
            except PersistenceUnavailable:
                raise
            except Exception:
                pass
        return rec

    @staticmethod
    def _decoded_conversation_ref(rec: Dict[str, Any]) -> Dict[str, Any]:
        """V5: the archive API returns the engine conversation reference the record really holds."""
        ref = rec.get("conversation_ref")
        if isinstance(ref, str):
            try:
                ref = json.loads(ref) if ref else None
            except Exception:
                ref = None
        return ref if isinstance(ref, dict) else {}

    def _archive_summary(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        model = " · ".join([x for x in (rec.get("effective_model"), rec.get("effective_thinking_level")) if x])
        status = rec.get("status")
        end_reason = rec.get("end_reason")
        # V5: an archived record must never report a live status; its end state is what happened.
        if (rec.get("archived_at") or end_reason) and (
                str(status or "") in LIVE_STATUSES or str(status or "") == RECOVERING_STATUS):
            status = end_reason or status
        return {
            "session_id": rec.get("session_id"),
            "profile_id": rec.get("profile_id"),
            "profile_name": rec.get("profile_name"),
            "engine": rec.get("engine"),
            "kind": rec.get("kind"),
            "title": rec.get("title"),
            "cwd": rec.get("cwd"),
            "last_task": rec.get("last_task") or "",
            "task_first_line": self._first_line_text(rec.get("last_task")),
            "effective_model": rec.get("effective_model"),
            "effective_thinking_level": rec.get("effective_thinking_level"),
            "model_line": model,
            "status": status,
            "end_reason": end_reason,
            "end_reason_label": END_REASON_LABELS.get(str(end_reason or ""), ""),
            "ended_at": rec.get("ended_at"),
            "archived_at": rec.get("archived_at"),
            "created_at": rec.get("created_at"),
            "exit_code": rec.get("exit_code"),
            "step_count": rec.get("step_count") or 0,
            "resume_count": rec.get("resume_count") or 0,
            "last_resumed_at": rec.get("last_resumed_at"),
            "conversation_ref": self._decoded_conversation_ref(rec),
            "resumable": bool(rec.get("resumable")),
            "resume_block_reason": rec.get("resume_block_reason") or "",
            "archived": bool(rec.get("archived_at")),
            "has_final_response": bool(rec.get("has_final_response") or rec.get("final_response")),
        }

    async def get_archive_record(self, session_id: str) -> Optional[Dict[str, Any]]:
        rec = await self.db.get_session_record(session_id)
        if not rec:
            return None
        return self._archive_summary(await self._refresh_resumable(rec))

    async def get_archive_scrollback(self, session_id: str) -> Optional[str]:
        rec = await self.db.get_session_record(session_id)
        if not rec:
            return None
        return await self._load_scrollback_text(session_id)

    async def delete_archive_record(self, session_id: str) -> bool:
        """Deletes the hub's archived row only; the engine's own conversation files stay (§6)."""
        rec = await self.db.get_session_record(session_id)
        if not rec:
            raise ValueError(f"找不到会话 {session_id}")
        if session_id in self.sessions:
            raise ValueError("会话仍在列表中，请先移除再删除归档记录")
        if not rec.get("archived_at"):
            raise ValueError("会话仍在列表中，请先移除再删除归档记录")
        deleted = await self.db.delete_session_record(session_id)
        return deleted

    async def _scrollback_flush_loop(self) -> None:
        """Write each live session's scrollback once it is 60 s old (spec §1.6/§3).

        The tick is short and the 60 s throttle lives in _scrollback_blob, so the first write lands
        a few seconds after the session's first minute instead of drifting one further minute.
        """
        while not self._shutting_down:
            await asyncio.sleep(5.0)
            try:
                now = time.time()
                for sess in list(self.sessions.values()):
                    if not sess.is_process_alive():
                        continue
                    if now - sess._scrollback_written_at < RESUME_SCROLLBACK_INTERVAL_SEC:
                        continue
                    await self.persist_session(sess)
            except PersistenceUnavailable:
                logger.warning("Scrollback persistence delayed; will retry")

    async def _normalize_archive_on_startup(self) -> Dict[str, Dict[str, str]]:
        """Spec §1.5/§5: a stopped hub's live rows become interrupted + archived at the next start.

        Returns the rows that were live when the hub stopped: {session_id: {"engine", "status"}},
        with the status they had then (a resume-on-start request needs it).
        """
        now = time.time()
        live_at_stop: Dict[str, Dict[str, str]] = {}
        status_to_reason = {
            "exited": "exited", "crashed": "crashed", "terminated": "terminated",
            "completed": "exited", "interrupted": "interrupted",
        }
        for sid in await self.db.list_session_ids():
            rec = await self.db.get_session_record(sid)
            if not rec:
                continue
            if rec.get("archived_at") and rec.get("resumable") is not None:
                continue
            fields: Dict[str, Any] = {}
            status = str(rec.get("status") or "")
            if not rec.get("archived_at"):
                fields["archived_at"] = now
                fields["ended_at"] = rec.get("ended_at") or now
                if status in LIVE_STATUSES or status == RECOVERING_STATUS:
                    live_at_stop[sid] = {"engine": str(rec.get("engine") or "").strip().lower(), "status": status}
                    fields["status"] = "interrupted"
                    fields["end_reason"] = "interrupted"
                    fields["current_activity"] = "Hub 停止时会话仍在运行（已中断）"
                else:
                    fields["end_reason"] = rec.get("end_reason") or status_to_reason.get(status, "crashed")
                if not rec.get("last_screen"):
                    lines = [ln for ln in str(rec.get("scrollback_text") or "").splitlines() if ln.strip()]
                    fields["last_screen"] = "\n".join(lines[-20:])
            merged = dict(rec)
            merged.update(fields)
            ok, reason = self.compute_resumable(merged)
            fields["resumable"] = 1 if ok else 0
            fields["resume_block_reason"] = None if ok else reason
            await self.db.update_archive_fields(sid, **fields)
        return live_at_stop

    async def close_session(self, session_id: str, source: str = "console") -> Dict[str, Any]:
        """Close a session, never hanging behind a Doubao recovery that holds the resume lock.

        P0-2: `_recover_doubao_once` holds `_resume_lock(session_id)` across its spawn, which may
        block for as long as the CLI takes to start. Taking that lock first (as the close used to)
        made a terminate/close wait behind the very task it is meant to cancel -- forever, when the
        spawn blocks. The recovery is therefore cancelled and awaited OUTSIDE the lock: it unwinds
        at its next await, and its `async with` releases the lock. Only then is the lock taken (bounded,
        a backstop only) and `_close_session` run against whatever live object the id now lists.
        """
        await self._cancel_doubao_recovery(session_id)
        lock = self._resume_lock(session_id)
        acquired = False
        try:
            await asyncio.wait_for(lock.acquire(), CLOSE_RESUME_LOCK_WAIT_SEC)
            acquired = True
        except asyncio.TimeoutError:
            logger.warning(
                "[%s] close: the resume lock was still held %.1f s after cancelling the recovery; "
                "closing anyway", session_id, CLOSE_RESUME_LOCK_WAIT_SEC,
            )
        try:
            # A death that landed while the close was cancelling may have scheduled the recovery
            # again; it is stopped here too, before the object is closed.
            await self._cancel_doubao_recovery(session_id)
            return await self._close_session(session_id, source)
        finally:
            if acquired:
                lock.release()

    async def _close_session(self, session_id: str, source: str) -> Dict[str, Any]:
        """B9: removes a session from the live list without rewriting the status an ended process already earned.

        A session whose process was alive is terminated and emits a `terminated` worker event; one
        that had already ended keeps its own final status and activity. Either way the session leaves
        the live list as an archived record (spec §5).
        K5: `source` says who did it -- "console" (the 总控台 pane) or "mcp" (the parent agent through
        terminate_subagent), because the event text used to claim the user did it even when the parent
        had. "auto_cleanup" identifies the Hub's completed-session timeout.
        Returns {"found": bool, "was_alive": bool, "status": str}, plus an additive "doubao_cancel"
        diagnostic for a Doubao session (the pre-kill cloud cancel's outcome).
        """
        # Doubao auto-recovery runs in its own task; a close must end it first, or the recovery would
        # spawn a CLI for a session the user is closing. Not a terminate message: the close writes
        # its own one lifecycle event below.
        was_recovering = False
        current = self.sessions.get(session_id)
        if current is not None:
            was_recovering = str(current.status or "") == RECOVERING_STATUS
        await self._cancel_doubao_recovery(session_id)
        sess = self.sessions.get(session_id)
        if not sess:
            return {"found": False, "was_alive": False, "status": None}
        was_alive = sess.is_process_alive()
        # r4 #8: the archive's last row reads the screen, and that read is a core call; the close
        # takes the death path's worker snapshot first (the same reads the stop's `snapshot_all`
        # makes), so the archive writes every field without touching the core on the loop.
        archive_snapshot = await sess._death_snapshot_async()
        # Doubao runs with `JobPolicy::ClientOnly`: the kill spares the shared service, so the cloud
        # turn this TUI client owns would keep running (and stall on its next permission prompt with
        # no TUI attached). This close is the one place that cancels it first; a resume's
        # predecessor, a planned stop, the link-loss watchdog and a cancelled recovery all kill
        # without it by design.
        doubao_cancel: Dict[str, Any] = {}
        before_kill = None
        if (sess.engine or "").strip().lower() == "doubao":
            async def _cancel_cloud_turn(one: AgentSession) -> None:
                doubao_cancel.update(await self._cancel_doubao_turn(one))
            before_kill = _cancel_cloud_turn
        terminated = await sess.terminate(before_kill=before_kill)
        if terminated:
            sess.end_reason = "terminated"
        cancel_state = str(doubao_cancel.get("state") or "")
        if cancel_state and cancel_state != "not_needed":
            logger.info("[%s] doubao cloud turn cancel: %s", session_id, doubao_cancel)
            try:
                await self.record_worker_event(
                    session_id,
                    {
                        "type": "doubao_cloud_cancel",
                        "category": "lifecycle",
                        "status": f"doubao_cloud_cancel:{cancel_state}",
                        "content": doubao_cancel_content(doubao_cancel),
                    },
                )
            except Exception:
                logger.exception("[%s] recording the cloud cancel event failed", session_id)
        if was_recovering and not terminated:
            # The session being recovered has no process any more; the user still ended it, so its
            # row says terminated and the parent gets the one terminated event a terminate owes it
            # (the exit callback cannot: the death it would announce was already consumed).
            sess.status = "terminated"
            sess.end_reason = "terminated"
            sess.terminated_by_user = True
            sess.current_activity = "Terminated by parent/user"
        if source == "auto_cleanup":
            sess.current_activity = TERMINATED_MESSAGES["auto_cleanup"]
        await self._archive_session(sess, snapshot=archive_snapshot)
        if self.sessions.get(session_id) is sess:
            del self.sessions[session_id]
        # r2-kimi 5: the row is written, but the core may still learn the code the death record
        # lacked, and it refuses the retire until that record is drained. The object stays as the
        # id's tombstone so that code reaches the row it belongs to; a resume drops it.
        self._closed_sessions[session_id] = sess
        # The death record this kill published is drained now, while the id still has its object,
        # so the exit path and the retire that follows see it (the core refuses an undrained id).
        if self.core is not None:
            try:
                self._on_core_tick()
            except Exception:
                logger.exception("terminal core: drain after closing %s failed", session_id)
        # W7: the pane the console is about to remove still owns a socket; end it normally instead
        # of leaving the server side open and silent for the rest of the hub's life. Off the loop:
        # the call waits on the core's socket registry. r4b #2: the id left the hub's list above, so
        # its consumer applies nothing of what it still holds (omp 4b F4); this only ends the
        # consumer, bounded, by cancelling it, so no task outlives the close, and waits the same
        # share for the worker call a cancelled consumer may still have in flight (r4 #5).
        await self._end_terminal_requests(session_id)
        try:
            await asyncio.to_thread(self._close_terminal_sockets, session_id)
        except Exception:
            logger.exception("terminal core: closing the sockets of %s failed", session_id)
        self._forget_socket_drops(session_id)
        # rtc-retire: the session is gone for good, so its ring and screen leave the core's table.
        await self._retire_ended_session(session_id, self._incarnations.get(session_id, 0))
        if terminated:
            self._user_terminated.add(session_id)
        self._release_transcripts(session_id)
        # The bridge goes with the session: its pool, its MCP child processes and its folder.
        await self._release_mcp_bridge(session_id)
        if terminated or (was_alive and sess.status == "terminated") or source == "auto_cleanup" \
                or was_recovering:
            await self.record_worker_event(
                session_id,
                {
                    "type": "terminated" if (was_alive or was_recovering) else "closed",
                    "category": "lifecycle",
                    "status": sess.status,
                    "content": (
                        "豆包自动恢复进行中，被用户终止" if was_recovering
                        else TERMINATED_MESSAGES.get(str(source or "").lower(),
                                                     TERMINATED_MESSAGES["console"])
                    ),
                },
            )
        # The id is closed for good: its recovery policy state (budget, crash context) has no reader.
        self._doubao_recovery.pop(session_id, None)
        result = {"found": True, "was_alive": bool(was_alive), "status": sess.status}
        if doubao_cancel:
            # Additive diagnostic only: the MCP tool's own response schema is untouched.
            result["doubao_cancel"] = doubao_cancel
        return result

    def _restart_live_snapshot(self) -> Dict[str, Dict[str, str]]:
        """The sessions a stop would cut off right now, with the status each really has.

        The same predicate `_shutdown` uses for `_stop_live_at`: a status may say `completed`
        while the object still holds a live process (or a text session's core entry).
        """
        return {
            sid: {"engine": str(sess.engine or "").strip().lower(), "status": str(sess.status or "")}
            for sid, sess in self.sessions.items()
            if sess.is_process_alive() or str(sess.status or "") in LIVE_STATUSES
            or str(sess.status or "") == RECOVERING_STATUS
        }

    @property
    def restart_in_progress(self) -> bool:
        """True from the moment a graceful restart is accepted until this process is gone."""
        return bool(self._shutting_down or self._planned_restart
                    or self._restart_phase in ("stopping", "resuming"))

    async def prepare_graceful_restart(self, *, mode: str = "hub",
                                       restart_id: Optional[str] = None,
                                       continue_unfinished_turns: bool = True,
                                       resume_crashed: bool = False,
                                       session_ids: Optional[Iterable[str]] = None,
                                       continue_session_ids: Optional[Iterable[str]] = None,
                                       continue_text: Optional[str] = None,
                                       ) -> Dict[str, Any]:
        """Write the request the next start resumes from, and mark this stop as a restart.

        Runs before the response, so the caller that asked for the restart already knows the
        session snapshot was taken (and can report it), while the stop itself runs afterwards.
        `resume_on_start.json` is written whole through a temp file, so a crash during the write
        never leaves a half request for the next start to consume.
        """
        if self.restart_in_progress:
            raise RuntimeError("Hub 已在关闭或重启中")
        # Doubao auto-recovery: nothing may spawn a Doubao CLI after a restart was accepted. The
        # freeze goes first, then the pending recovery tasks are cancelled -- a session that is
        # `recovering` right now is part of the snapshot below and is archived as interrupted, not
        # left to a recovery that would fight the stop.
        self._recovery_frozen = True
        for sid in list(self._recovery_tasks):
            try:
                self._cancel_recovery_now(sid)
            except Exception:
                logger.exception("[%s] could not cancel its recovery before the restart", sid)
        restart_id = str(restart_id or "").strip() or uuid.uuid4().hex
        requested_at = time.time()
        sessions = self._restart_live_snapshot()
        body: Dict[str, Any] = {
            "restart_id": restart_id,
            "requested_at": requested_at,
            "mode": mode,
            "sessions": sessions,
            "continue_unfinished_turns": bool(continue_unfinished_turns),
            "resume_crashed": bool(resume_crashed),
        }
        if session_ids is not None:
            body["session_ids"] = [str(sid) for sid in session_ids]
        if continue_session_ids is not None:
            body["continue_session_ids"] = [str(sid) for sid in continue_session_ids]
        if continue_text:
            body["continue_text"] = str(continue_text)
        # From here on this stop is a restart: the middleware answers 503 "restarting" instead of
        # "closed", the archive keeps every cut-off session resumable, and a second request is 409.
        # The flags go first, before the file write yields to the loop, so a concurrent request is
        # refused instead of overwriting this one's snapshot.
        self._planned_restart = True
        self._restart_phase = "stopping"
        self._restart_id = restart_id
        self._restart_mode = mode
        self._restart_requested_at = requested_at
        # The fence, taken here and not by `_shutdown`: a session that exits while the request
        # file is being written (a thread doing the I/O, an await before it) is still one of the
        # sessions this restart means to resume. `_on_session_exit` reads `_stop_live_at`, so this
        # synchronous assignment closes the window between "restart accepted" and "stop began".
        self._stop_live_at = dict(sessions)
        try:
            await asyncio.to_thread(self._write_resume_request, body)
        except BaseException:
            self._planned_restart = False
            self._restart_phase = "idle"
            self._restart_id = None
            self._restart_mode = None
            self._restart_requested_at = None
            # No request on disk means no restart: the snapshot taken above must not outlive it,
            # or a death after the failed write would be fenced as if a resume awaited it. Recovery
            # goes back on too: the stop this freeze belonged to never happened.
            self._stop_live_at = {}
            self._recovery_frozen = False
            raise
        return {
            "restart_id": restart_id,
            "mode": mode,
            "requested_at": requested_at,
            "sessions": sessions,
            "session_count": len(sessions),
        }

    def _write_resume_request(self, body: Dict[str, Any]) -> None:
        path = self.data_dir / RESTART_REQUEST_NAME
        temp = path.with_name(f".{RESTART_REQUEST_NAME}.tmp")
        temp.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)

    def restart_status(self) -> Dict[str, Any]:
        """The restart's phase and progress, as GET /api/hub/restart-status reports it."""
        return {
            "ok": True,
            "phase": self._restart_phase,
            "restart_id": self._restart_id,
            "mode": self._restart_mode,
            "requested_at": self._restart_requested_at,
            "target_count": self._restart_target_count,
            "resumed_count": self._restart_resumed_count,
            "skipped_count": self._restart_skipped_count,
            "failed_count": self._restart_failed_count,
            "result": self._restart_result,
        }

    async def archive_all_sessions_on_shutdown(self, *, planned: Optional[bool] = None) -> int:
        """Share one shutdown operation between the HTTP stop and lifespan exit.

        `planned` says whether this stop is a restart whose sessions the next start will resume;
        None lets `_shutdown` decide from a pending `resume_on_start.json`.
        """
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(self._shutdown(planned=planned))
        return await asyncio.shield(self._shutdown_task)

    async def _shutdown(self, *, planned: Optional[bool] = None) -> int:
        """graceful-budget, in §6.6's order: snapshot the screens, then kill, then archive and drain.

        The snapshot is taken before the kill, so the archived rows carry the last screen and
        scrollback even when a kill costs a session its last bytes; `kill_all` ends every process
        tree in parallel inside the recorded 2 s, and `shutdown` stops the core's ticker last. Every
        blocking core call runs off the loop (F5): `/health`, the console socket and the stop ack
        must stay answered while nine readers are being snapshotted.

        The one budget starts here and every later share is what is left of it. r4 #8: the first
        reconcile drain is not part of the bounded work — `_on_core_tick` only takes the records the
        core already queued (`drain`'s own table read is bounded at 50 ms, §5.3) — and the steps
        that run after the budget is spent still take `SHUTDOWN_STEP_FLOOR_SEC` each (and the
        producer-cancel wait its own 0.3 s), so with a wedged core the stop can reach about 9 s,
        never 8 s plus a fresh per-step timeout.
        """
        # One drain before the decision below: a record still buffered from just before the stop
        # (a death that already happened, or a spawn's first `alive`) is applied while the ordinary
        # exit path can still take it, so the reasons and `is_process_alive` read the core's truth
        # instead of a stale object, and a death the hub did not cause keeps its normal ending.
        # r2-kimi 2: the core may withhold a death record for one tick (contract 5), so one drain is
        # not enough: a second, one drain interval later, still runs before `_shutting_down`, and a
        # death it applies keeps its own classification and its ordinary lifecycle event.
        # r4b F5/kimi 4: the budget starts here, so the reconcile drains spend it instead of running
        # before it; a reconciling drain is bounded by what is left, and a second one is skipped
        # when the first already spent its share.
        if planned is None:
            # A restart writes `resume_on_start.json` before stopping the hub. Reading it (without
            # taking it) is what tells this stop apart from the user's final one, however the stop
            # was started: an API call or a plain signal.
            planned = RestartResumeRequest.peek(self.data_dir) is not None
        self._planned_restart = bool(planned)
        # Doubao auto-recovery: a stop is not a turn failure, and a recovery that spawned a CLI
        # mid-stop would fight the kill and the archive. Freeze first (the flag is read before every
        # spawn), then cancel the pending backoffs -- what is still `recovering` is cut off, and the
        # archive below records it as interrupted, resumable, and resumed by the next start.
        self._recovery_frozen = True
        for sid in list(self._recovery_tasks):
            try:
                self._cancel_recovery_now(sid)
            except Exception:
                logger.exception("[%s] could not cancel its recovery during the stop", sid)
        stop_id = uuid.uuid4().hex[:8]
        # Before any drain, kill or archive: the sessions that were alive when the stop began, and
        # the status each really had (`completed` idle vs `running` mid-turn). A planned restart
        # restores them with this status, and a death inside the stop window never downgrades one
        # of them to `crashed`.
        snapshot = {
            sid: {"engine": str(sess.engine or "").strip().lower(), "status": str(sess.status or "")}
            for sid, sess in self.sessions.items()
            if sess.is_process_alive() or str(sess.status or "") in LIVE_STATUSES
            or str(sess.status or "") == RECOVERING_STATUS
        }
        if self._planned_restart and self._stop_live_at:
            # `prepare_graceful_restart` already fenced this restart and recorded what was live
            # *then*, with the status it had at the request; a session that started or finished
            # since is added, but nothing recorded earlier is overwritten (the later object may
            # already say `crashed` for a death this stop caused).
            for sid, info in snapshot.items():
                self._stop_live_at.setdefault(sid, info)
        else:
            self._stop_live_at = snapshot
        deadline = time.monotonic() + SHUTDOWN_MAX_SEC
        for attempt in range(SHUTDOWN_RECONCILE_DRAINS):
            if attempt:
                remaining = deadline - time.monotonic() - SHUTDOWN_SNAPSHOT_MAX_SEC
                if remaining <= 0:
                    logger.warning("Shutdown skipped its second reconcile drain: budget spent")
                    break
                await asyncio.sleep(min(SHUTDOWN_RECONCILE_GAP_SEC, remaining))
            try:
                self._on_core_tick()
            except Exception:
                logger.exception("Shutdown could not drain the terminal core before stopping")
                break
        self._shutting_down = True
        self.db.stop_accepting()
        if self._retry_timer is not None:
            self._retry_timer.cancel()
            self._retry_timer = None
        # Scheme B: each MCP pool owns real stdio child processes. Close them early, inside what is
        # left of the budget, so a server is gone before the sessions' own teardown starts; the
        # bridge folders go too (a restart resumes the session and writes bridge.json again).
        # This runs after the fence, so a cancelled call's event is dropped rather than written late.
        bridged_ids = set(self.mcp_pool_registry.sessions())
        self.mcp_pool_registry.stop_reaper()
        try:
            await self.mcp_pool_registry.close_all(
                timeout_sec=max(0.1, min(5.0, deadline - time.monotonic())))
        except Exception:
            logger.exception("Shutdown could not close the MCP pools")
        for _bridged_id in bridged_ids:
            try:
                remove_session_bridge_dir(self.runtime_configs_dir, _bridged_id)
            except Exception:
                logger.warning("Shutdown could not remove the MCP bridge folder of %s", _bridged_id)
        # r4b #2: what the panes asked for before the stop is still each session's, so every
        # consumer applies its queue now (bounded, inside the shared budget) and ends. The tasks
        # are cancelled below with the other producers, so nothing of this reaches the core after
        # its stop. The kill and the final rows still get their own share.
        # r4 #5: a consumer cancelled at its share's end can leave a core call in a worker, so the
        # stop waits for those too, on the same deadline, before `kill_all` and `shutdown`; a
        # worker still past its check after that wait gets a logged core error (worker-guard-bound).
        queued_ids = [sid for sid in list(self._terminal_request_consumers)]
        drain_by = time.monotonic() + max(SHUTDOWN_STEP_FLOOR_SEC, min(
            SHUTDOWN_CLOSE_SOCKETS_MAX_SEC,
            deadline - time.monotonic() - SHUTDOWN_FINAL_ROW_RESERVE_SEC
            - SHUTDOWN_ARCHIVE_RESERVE_SEC))
        for session_id in queued_ids:
            await self._finish_terminal_requests(
                session_id, max(0.0, drain_by - time.monotonic()))
        await self._await_request_applies(list(self._terminal_request_applies), drain_by)
        # kimi 4: a death that happened just before this shutdown already scheduled its
        # finalization (native transcript drain, final row, one lifecycle event). Those tasks run
        # their body instead of being cancelled and meeting a `_shutting_down` early return; only
        # the deaths `kill_all` is about to cause are the shutdown's own.
        self._pre_shutdown_exits = {sid for sid, task in self._exit_tasks.items() if not task.done()}
        pre = [task for sid, task in self._exit_tasks.items()
               if sid in self._pre_shutdown_exits and not task.done()]
        if pre:
            try:
                await asyncio.wait(pre, timeout=max(
                    0.0, min(deadline - time.monotonic() - 0.5, NATIVE_TRANSCRIPT_DRAIN_SEC + 1.0)))
            except Exception:
                logger.exception("Shutdown could not wait for the exits that were already running")
        tasks = [task for task in self._background_tasks if task not in pre]
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=0.3)
            except asyncio.TimeoutError:
                logger.error("Timed out cancelling hub producers")
        sessions = list(self.sessions.values())
        reasons = {}
        for sess in sessions:
            if self._planned_restart and sess.session_id in self._stop_live_at:
                # A planned restart: whatever happened to the process inside the stop window, this
                # session was cut off on purpose, so it is interrupted, never crashed.
                reasons[sess.session_id] = "interrupted"
                sess.status = "interrupted"
                sess.current_activity = "Hub 停止时会话仍在运行（已中断）"
            elif sess.is_process_alive() or str(sess.status or "") == RECOVERING_STATUS:
                # Doubao auto-recovery: a session cut off while `recovering` has no process, but it
                # is still mid-turn; the stop ends it as an interruption the next start resumes.
                reasons[sess.session_id] = "interrupted"
                sess.status = "interrupted"
                sess.current_activity = "Hub 停止时会话仍在运行（已中断）"
            else:
                reasons[sess.session_id] = sess.end_reason or sess.classify_end_reason(sess.exit_code)
        # A graceful stop cuts these sessions off: their briefs stay for a resume after the restart,
        # and the record tells the next start's prune to keep them once more (the archive below
        # would otherwise delete them with the session). The status recorded here is the one from
        # before the stop: the archived row calls every survivor `interrupted`.
        interrupted_ids = [sid for sid, reason in reasons.items() if reason == "interrupted"]
        kept_meta: Dict[str, Dict[str, str]] = {}
        for sess in sessions:
            sid = sess.session_id
            if reasons.get(sid) != "interrupted":
                continue
            before = self._stop_live_at.get(sid) if self._planned_restart else None
            kept_meta[sid] = {
                "engine": str((before or {}).get("engine") or sess.engine or "").strip().lower(),
                "status": str((before or {}).get("status") or "running").strip().lower(),
            }
        self._remember_briefs_kept_at_stop(interrupted_ids, kept_meta)
        if not interrupted_ids:
            # Nothing was kept for a resume, so no manifest may outlive this stop: a stale one
            # would let a later start fetch sessions this stop has already settled.
            self._delete_kept_at_stop()
        snapshots: Dict[str, Dict[str, Any]] = {}
        core = self.core
        if core is not None:
            # §6.6: snapshot_all first, so the archive keeps what the kill can take away. It gets
            # its own sub-budget (a slow reader must not eat the kill's and the archive's share).
            budget_ms = int(max(SHUTDOWN_STEP_FLOOR_SEC, min(
                SHUTDOWN_SNAPSHOT_MAX_SEC,
                deadline - time.monotonic() - SHUTDOWN_ARCHIVE_RESERVE_SEC)) * 1000)
            try:
                taken = await asyncio.wait_for(
                    asyncio.to_thread(core.snapshot_all, 250, RESUME_SCROLLBACK_MAX_BYTES, budget_ms),
                    timeout=min(SHUTDOWN_SNAPSHOT_MAX_SEC + 0.5,
                                max(SHUTDOWN_STEP_FLOOR_SEC, budget_ms / 1000.0 + 0.25)),
                )
                for snapshot in taken or ():
                    snapshots[str(snapshot.get("session_id") or "")] = snapshot
            except Exception:
                logger.exception("Shutdown could not snapshot the terminal core")
            # R5b: a session the snapshot missed (a deadline) would be archived with its core reads
            # back on the loop. They run here, off the loop, inside what is left of the snapshot's
            # share; an id that still has no snapshot falls back to the archive's own reads.
            missing = [sess for sess in sessions if sess.session_id not in snapshots]
            if missing:
                share = max(SHUTDOWN_STEP_FLOOR_SEC, min(
                    SHUTDOWN_SNAPSHOT_MAX_SEC,
                    deadline - time.monotonic() - SHUTDOWN_ARCHIVE_RESERVE_SEC
                    - SHUTDOWN_KILL_MAX_SEC))
                reads = [asyncio.ensure_future(asyncio.to_thread(self._read_session_snapshot, sess))
                         for sess in missing]
                done, pending = await asyncio.wait(reads, timeout=share)
                for task in pending:
                    task.cancel()
                for sess, task in zip(missing, reads):
                    if task.done() and not task.cancelled():
                        try:
                            snapshots[sess.session_id] = task.result()
                        except Exception:
                            logger.exception("Shutdown could not snapshot %s", sess.session_id)
            # r3-kimi 1/4: every archive and forced-final-row path below gets a snapshot, so not one
            # of them reads the core. A session whose reads missed (the share ran out, or the core's
            # table was busy) gets an empty one: its live reads are what would stall the same stop
            # again, and the stored row keeps what earlier persists already wrote (COALESCE).
            for sess in sessions:
                snapshots.setdefault(sess.session_id, dict(EMPTY_SNAPSHOT))
        # r4 #5: the stop's own snapshots are in hand, so from here nothing a session asked for may
        # enter the core again: a request worker still running after the stop's wait refuses at its
        # guard rather than reaching the core after `kill_all` or `shutdown`.
        self._core_calls_closed = True
        # F5: the kill is bounded by what is left of the one budget, not by a fresh 2 s; the
        # core's own grace and the wait share it, so the archive still gets its share. R5a: the
        # grace stays under the wait, so a kill that uses all of it cannot outlive the stop's own
        # wait and the normal path never logs a timeout.
        kill_left = max(SHUTDOWN_STEP_FLOOR_SEC,
                        deadline - time.monotonic() - SHUTDOWN_ARCHIVE_RESERVE_SEC)
        kill_wait = min(SHUTDOWN_KILL_MAX_SEC, kill_left)
        stops = []
        if core is not None:
            stops.append(asyncio.to_thread(core.kill_all, max(100, int(kill_wait * 1000) - 100)))
        if stops:
            try:
                await asyncio.wait_for(asyncio.gather(*stops, return_exceptions=True),
                                       timeout=kill_wait + 0.1)
            except asyncio.TimeoutError:
                logger.error("Timed out stopping session processes")
        if core is not None and sessions:
            try:
                self._on_core_tick()
            except Exception:
                logger.exception("Shutdown could not drain the terminal core's exit records")
        if core is not None and sessions:
            # W7: every open pane is about to lose its session, so each socket is closed with 1000
            # now. One batch off the loop, inside what is left of the shared budget after the kill's
            # share and before the final rows'. `retire` is not run here; the stop tears the core
            # down itself.
            close_share = max(SHUTDOWN_STEP_FLOOR_SEC, min(
                SHUTDOWN_CLOSE_SOCKETS_MAX_SEC,
                deadline - time.monotonic() - SHUTDOWN_FINAL_ROW_RESERVE_SEC))
            closers = [asyncio.to_thread(self._close_terminal_sockets, sess.session_id)
                       for sess in sessions]
            try:
                await asyncio.wait_for(asyncio.gather(*closers, return_exceptions=True),
                                       timeout=close_share)
            except asyncio.TimeoutError:
                logger.error("Timed out closing the console's terminal sockets")
            for sess in sessions:
                self._forget_socket_drops(sess.session_id)
        archived = 0
        remaining = list(sessions)
        try:
            async with asyncio.timeout(max(0.001, deadline - time.monotonic()
                                           - SHUTDOWN_FINAL_ROW_RESERVE_SEC)):
                for sess in sessions:
                    await self.db.run_internal(self._archive_session(
                        sess,
                        end_reason=reasons[sess.session_id],
                        snapshot=snapshots.get(sess.session_id),
                        keep_brief=reasons[sess.session_id] == "interrupted",
                    ))
                    remaining.remove(sess)
                    archived += 1
        except (asyncio.TimeoutError, PersistenceUnavailable):
            logger.exception("Shutdown archived only %d/%d sessions", archived, len(sessions))
        except Exception:
            # r4 #1: the archive's own except only covered the budget and the store. Anything else
            # costs the archive loop's remaining sessions their archive row, but not the forced
            # rows below, the core's stop or the store's flush.
            logger.exception("Shutdown's archive loop failed after %d/%d sessions", archived,
                             len(sessions))
        finally:
            if remaining:
                await self._write_remaining_final_rows(remaining, reasons, snapshots, deadline)
            self.sessions.clear()
            self._closed_sessions.clear()
            self._late_code_writes.clear()
            self._socket_drops.clear()
            with self._transcript_lock:
                self._claimed_transcripts.clear()
            self._notify_waiters()
            # Parent waiters receive one durable terminal signal and then reconnect to the same
            # opaque URL after the replacement Hub has restored the inbox. A planned restart sends
            # none: its sessions come back, so a settlement here would be a false failure.
            try:
                await self.wait_inbox.publish_shutdown(planned=self._planned_restart, stop_id=stop_id)
                await self.wait_inbox.close(planned=self._planned_restart)
            except Exception:
                logger.exception("Could not publish Hub shutdown to wait inbox")
            for entry in self.pending_questions.values():
                event = entry.get("event")
                if isinstance(event, asyncio.Event):
                    event.set()
            if core is not None:
                # §6.6: the ticker stops last; the sessions' job objects already ended their trees.
                # F5: stopping it joins the ticker thread, so it runs off the loop inside what is
                # left of the one shared budget; its failure must not skip the database flush.
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(core.shutdown),
                        timeout=max(0.05, min(SHUTDOWN_CORE_STOP_MAX_SEC,
                                              deadline - time.monotonic())),
                    )
                except Exception:
                    logger.exception("Shutdown could not stop the terminal core")
            try:
                await self.db.close(timeout=max(0.001, deadline - time.monotonic()))
            except PersistenceUnavailable:
                logger.exception("Shutdown could not flush every accepted write")
        return archived

    async def _write_remaining_final_rows(self, remaining: List[AgentSession],
                                          reasons: Dict[str, str],
                                          snapshots: Dict[str, Dict[str, Any]],
                                          deadline: float) -> None:
        """kimi 4: no session leaves the stop without a final row, and one bad record costs one row.

        r4 #1: `_prepare_final_row` stats the session's record and walks the object; a raise there
        used to leave the loop, so the sessions after it got no row, their writes were never
        awaited, and the exception skipped `core.shutdown` and `db.close`. Each session is therefore
        prepared and queued inside its own guard, and this whole step is bounded by what is left of
        the stop's budget. r2-kimi 1: it must not re-run the archive body (that is what stalled) and
        its writes must be tasks, not coroutines (`asyncio.wait` rejects the latter).
        """
        final = []
        try:
            for sess in remaining:
                session_snapshot = snapshots.get(sess.session_id)
                self._prepare_final_row_guarded(sess, end_reason=reasons.get(sess.session_id),
                                                snapshot=session_snapshot)
                try:
                    final.append(asyncio.create_task(self.db.run_internal(
                        self.persist_session(sess, force_scrollback=True, final=True,
                                             snapshot=session_snapshot))))
                except Exception:
                    logger.exception("Shutdown could not queue the final row of %s", sess.session_id)
            if final:
                done, pending = await asyncio.wait(
                    final, timeout=max(SHUTDOWN_STEP_FLOOR_SEC,
                                       deadline - time.monotonic() - SHUTDOWN_STORE_RESERVE_SEC))
                for task in pending:
                    task.cancel()
                for task in done:
                    if not task.cancelled() and task.exception() is not None:
                        logger.error("Shutdown's forced final row failed", exc_info=task.exception())
        except Exception:
            logger.exception("Shutdown could not finish the remaining final rows")

    def _prepare_final_row_guarded(self, session: AgentSession, end_reason: Optional[str] = None,
                                   snapshot: Optional[Dict[str, Any]] = None) -> None:
        """`_prepare_final_row` where one session's failure must cost that session's row only."""
        try:
            self._prepare_final_row(session, end_reason=end_reason, snapshot=snapshot)
        except Exception:
            logger.exception("Shutdown could not prepare the final row of %s", session.session_id)
            # The row still goes out with what the object already has: an archive time and the
            # status the stop decided, and nothing the probe that raised would have added.
            try:
                session.archived_at = session.archived_at or time.time()
                session.end_reason = session.end_reason or end_reason
                if session.end_reason:
                    session.status = session.end_reason
            except Exception:
                logger.exception("Shutdown could not mark %s archived", session.session_id)

    async def _add_transcript_message(self, session_id: str, *args: Any, **kwargs: Any) -> None:
        """Store an intermediate message and mark the session's transcript as changed.

        The mark is counted once the row is readable (when the enclosing write is accepted), so a
        transcript poll never records a version whose content it could not read yet.
        """
        await self.db.add_intermediate_message(session_id, *args, **kwargs)

        def mark() -> None:
            self._transcript_message_marks[session_id] = self._transcript_message_marks.get(session_id, 0) + 1

        if getattr(self.db, "in_unit", False):
            self.db.on_accept(mark)
        else:
            mark()

    def _ensure_session_context_tracker(
        self,
        session: AgentSession,
        initial_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Optional[ContextWindowTracker]:
        eng = str(session.engine or "").strip().lower()
        if eng not in SUPPORTED_CONTEXT_ENGINES:
            return None
        if session._context_tracker is not None:
            if session.effective_model and not session._context_tracker.model:
                session._context_tracker.model = str(session.effective_model)
            return session._context_tracker
        snap = session.profile_snapshot if isinstance(session.profile_snapshot, dict) else {}
        omp_overlay = (self.runtime_configs_dir / f"omp_compaction_{session.session_id}.yml") if eng == "omp" else None
        model_hint = session.effective_model or snap.get("cli_model") or snap.get("model")
        tracker = ContextWindowTracker(
            eng,
            model=model_hint,
            catalog=self.context_window_catalog,
            session_compaction_threshold=snap.get("compaction_threshold"),
            extra_env=snap.get("env"),
            cli_args=session.args or snap.get("args"),
            omp_overlay_path=omp_overlay,
            initial_snapshot=initial_snapshot,
        )
        session._context_tracker = tracker
        return tracker

    def _observe_context_record(self, session: AgentSession, rec: Any) -> bool:
        if not isinstance(rec, dict):
            return False
        tracker = self._ensure_session_context_tracker(session)
        if tracker is None:
            return False
        return tracker.observe_record(rec)

    def _backfill_archived_context_window(self, meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        eng = str(meta.get("engine") or "").strip().lower()
        if eng not in SUPPORTED_CONTEXT_ENGINES:
            return None
        snap = meta.get("profile_snapshot")
        if isinstance(snap, str):
            try:
                snap = json.loads(snap)
            except Exception:
                snap = {}
        snap_dict = snap if isinstance(snap, dict) else {}
        sid = str(meta.get("session_id") or "").strip()
        omp_overlay = (self.runtime_configs_dir / f"omp_compaction_{sid}.yml") if (eng == "omp" and sid) else None
        tracker = ContextWindowTracker(
            eng,
            model=meta.get("effective_model") or snap_dict.get("cli_model") or snap_dict.get("model"),
            catalog=self.context_window_catalog,
            session_compaction_threshold=snap_dict.get("compaction_threshold"),
            extra_env=snap_dict.get("env"),
            cli_args=snap_dict.get("args"),
            omp_overlay_path=omp_overlay,
        )
        native_path = resolve_native_transcript_path(
            eng, meta, home=self.context_window_catalog.home
        )
        if native_path is not None:
            return scan_file_into_tracker(native_path, tracker)
        return tracker.snapshot()

    def transcript_version(self, session_id: str, limit: int) -> Optional[str]:
        """A token that changes whenever the session's transcript can change; None when unknown.

        Built from in-memory state only, so a console poll that finds it unchanged costs neither a
        database read nor a feed build.  It covers every input of get_transcript_view: events,
        stored messages, the parent mailbox, the pending interaction and the session fields the
        feed shows.  A session that is no longer in memory (archived) has no version.
        """
        sess = self.sessions.get(session_id)
        if sess is None:
            return None
        box = self.parent_messages.get(session_id) or []
        last = box[-1] if box and isinstance(box[-1], dict) else {}
        pending = sess.pending_interaction if isinstance(sess.pending_interaction, dict) else {}
        parts = (
            self._transcript_boot, limit,
            self._transcript_event_seq.get(session_id, 0),
            self._transcript_message_marks.get(session_id, 0),
            len(box), str(last.get("id") or ""),
            str(sess.status or ""), bool(sess.final_response_from_previous_turn),
            str(sess.final_response or ""), str(sess.last_task or ""),
            str(pending.get("request_id") or ""), str(pending.get("prompt") or ""),
            context_window_signature(sess.context_window_snapshot()),
        )
        return hashlib.sha1(repr(parts).encode("utf-8", "replace")).hexdigest()[:16]

    async def record_reasoning_parts(self, session_id: str, source: str, thoughts: Iterable[Any]) -> None:
        """Thinking from a native record: a console-only reasoning entry, never an intermediate message.

        Joined into the reply text it reached parent agents as progress, showed in the transcript as
        an ordinary message and hid the final reply's duplicate from the transcript's de-duplication.
        """
        for thought in thoughts:
            text = str(thought or "").strip()
            if text:
                await self.record_telemetry(session_id, {
                    "source": source, "hook_event": "AssistantReasoning", "reasoning": text,
                })

    async def note_native_user_prompt(self, session: "AgentSession", text: str, shown: bool = True) -> None:
        """A user message read from the engine's own record.

        The typed-submit check cites it, and the transcript shows it: a prompt typed straight into
        the TUI exists nowhere else.  The feed drops the copies of the task and of the messages the
        hub delivered itself.  Not a wake event, so parent waiters are unaffected.  Text the engine
        wrote into the user role itself (`shown=False`, or ENGINE_INJECTED_PROMPT) is not shown.
        """
        text = str(text or "").strip()
        session.note_transcript_user_message(text)
        if text and shown and not ENGINE_INJECTED_PROMPT.match(text):
            await self.record_worker_event(session.session_id, {
                "type": "user_message", "category": "input", "status": "info",
                "content": _clip_detail(text),
            })

    async def record_telemetry(self, session_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """Processes telemetry from Claude Hooks, Codex JSONL Tailer, native engine events, or TUI Heuristic Parser.

        The raw tool input/output is reduced first (`_stored_telemetry`), outside the sized write.
        """
        return await self._record_stored_telemetry(session_id, _stored_telemetry(data))

    @logical_write
    async def _record_stored_telemetry(self, session_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        sess = self.sessions.get(session_id)
        if sess and data.get("transcript_path"):
            sess.transcript_path = Path(str(data["transcript_path"]))
        hook_event = data.get("hook_event", "")
        source = data.get("source", "telemetry")
        tool_name = data.get("tool_name")
        tool_fields = data["_tool"]  # see _stored_telemetry
        step_title = data.get("step_title")
        intermediate_list = data.get("intermediate_messages") or []
        final_text = data.get("final_assistant_text")

        # 600-character summaries for status/trace consumers.
        input_str = tool_fields["input_str"]
        resp_str = tool_fields["resp_str"]

        # The transcript feed shows a tool's arguments and output (clipped details).
        call_id = str(data.get("call_id") or "").strip()
        tool_data: Dict[str, Any] = {"tool": tool_name or "", "call_id": call_id}
        if hook_event == "PostToolUse":
            tool_data["output"] = tool_fields["output_detail"]
            if isinstance(data.get("tool_ok"), bool):
                tool_data["ok"] = data["tool_ok"]
        else:
            tool_data["input"] = tool_fields["input_detail"]
            if hook_event == "ReportStep":
                tool_data["step_marker"] = True  # a step counter (`llm_inference`), not a real tool
            if data.get("tool_title"):
                tool_data["title"] = str(data["tool_title"])[:300]
            elif tool_fields["full_title"]:
                tool_data["title"] = tool_fields["full_title"]

        step_num = sess.step_count if sess else 0

        if hook_event in ("PreToolUse", "ToolCall", "ReportStep", "TuiToolDetected"):
            if sess:
                if sess.status == "completed":
                    self.begin_new_turn(sess, status="running")
                elif sess.status == "starting":
                    sess.status = "running"
                sess.step_count += 1
                step_num = sess.step_count
                if step_title:
                    sess.current_activity = f"Step {step_num}: {step_title}"
                elif tool_name:
                    sess.current_activity = f"Step {step_num}: Executing tool [{tool_name}] {input_str[:80]}"
            if tool_name:
                await self.db.add_tool_call(
                    session_id=session_id,
                    step_num=step_num,
                    tool_name=tool_name,
                    input_summary=input_str or (step_title or ""),
                    status="completed" if hook_event != "PreToolUse" else "running",
                    source=source,
                )

        elif hook_event == "PostToolUse":
            await self.db.complete_latest_tool_call(session_id, tool_name, resp_str)
            if sess and tool_name:
                sess.current_activity = f"Step {sess.step_count}: Completed tool [{tool_name}]"

        for msg in intermediate_list:
            if msg and str(msg).strip():
                await self._add_transcript_message(session_id, step_num, str(msg).strip(), source=source)

        if (tool_name and hook_event in ("PreToolUse", "ToolCall", "ReportStep", "TuiToolDetected")) or (
            hook_event == "PostToolUse" and (tool_name or tool_fields["has_response"])
        ):
            # A result without a tool name (Claude, Kimi, AGY records) still closes its call in the
            # transcript; the feed pairs it by call id or call order.
            body = resp_str if hook_event == "PostToolUse" else input_str
            await self.record_worker_event(session_id, {
                "type": "tool_result" if hook_event == "PostToolUse" else "tool_call",
                "category": "progress",
                "status": "running",
                "content": f"{tool_name}: {body}" if tool_name else body,
                "data": tool_data,
            })
        elif hook_event == "AssistantReasoning" and str(data.get("reasoning") or "").strip():
            # Reasoning is console-only: it is not an intermediate message, so status/trace
            # readers (parent agents) do not receive it.
            await self.record_worker_event(session_id, {
                "type": "reasoning",
                "category": "progress",
                "status": "running",
                "content": data["reasoning"],  # clipped by _stored_telemetry
            })
        elif hook_event == "AssistantMessage" and intermediate_list:
            await self.record_worker_event(session_id, {
                "type": "progress",
                "category": "progress",
                "status": "running",
                "content": "\n".join(str(msg).strip() for msg in intermediate_list if msg and str(msg).strip()),
            })

        if hook_event in ("Stop", "SubagentStop", "TurnComplete") and final_text and str(final_text).strip():
            f_source = "native_transcript"
            if sess:
                if sess.step_count == 0:
                    sess.step_count = 1
                    step_num = 1
                sess.set_final_response(str(final_text).strip(), f_source)
                if hook_event in ("Stop", "SubagentStop", "TurnComplete"):
                    sess.current_activity = f"Step {sess.step_count}: Turn completed (final response captured)"

        if hook_event in ("Stop", "SubagentStop", "TurnComplete"):
            await self.record_worker_event(
                session_id,
                {
                    "type": "turn_completed",
                    "category": "turn_completed",
                    "status": "turn_idle",
                    "content": str(final_text or "").strip(),
                },
            )

        if sess:
            await self.persist_session(sess)

        return {"ok": True, "session_id": session_id, "step_count": step_num}

    async def _on_tui_tool_detected(self, session_id: str, tool_name: str, tool_arg: str):
        await self.record_telemetry(
            session_id,
            {
                "source": "tui_screen_parser",
                "hook_event": "TuiToolDetected",
                "tool_name": tool_name,
                "tool_input": tool_arg,
            },
        )

    @logical_write
    async def record_worker_event(self, session_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Persist an observed native/lifecycle event and wake parent listeners."""
        sess = self.sessions.get(session_id)
        ev_type = payload.get("type", "message")
        content = (payload.get("content") or "").strip()
        if sess:
            if ev_type == "turn_completed":
                # Any turn end closes a held one-shot error: it may never end a later turn, and a
                # turn that already ended must not be ended a second time.
                sess._pending_engine_error = None
            if ev_type == "turn_completed" and getattr(sess, "_turn_completion_emitted", False):
                if content:
                    sess.set_final_response(content, "turn_completed")
                await self.persist_session(sess)
                return {"session_id": session_id, "type": ev_type, "duplicate": True}
            if ev_type in ("question", "approval_request"):
                sess.status = "waiting_parent"
                prefix = "Waiting for parent approval" if ev_type == "approval_request" else "Waiting for parent answer"
                sess.current_activity = f"{prefix}: {content[:80]}"
            elif ev_type == "message" and content:
                await self._add_transcript_message(session_id, sess.step_count, content, source="native_message")
            if ev_type == "turn_completed":
                if sess.step_count == 0:
                    sess.step_count = 1
                if content:
                    # Preserve the engine's native answer source when completion is also observed
                    # through a hook or another watcher.
                    sess.set_final_response(content, "turn_completed")
                if sess.status in ("starting", "running") and sess.pending_interaction is None:
                    sess.status = "completed"
                    if not str(sess.current_activity or "").startswith(
                        ("Task completed", "Turn completed", f"Step {sess.step_count}: Turn completed")
                    ):
                        sess.current_activity = f"Step {sess.step_count}: Turn completed (final response captured)"
            if ev_type == "turn_completed":
                # A native turn end makes a later process exit a clean one.
                sess.completion_reported = True
                sess._turn_completion_emitted = True
                event_data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                outcome = str(event_data.get("outcome") or "").strip()
                if outcome in ("error", "aborted"):
                    sess.last_turn_outcome = outcome
                    sess.last_turn_error = (
                        {
                            "kind": str(event_data.get("error_kind") or "other"),
                            "retryable": bool(event_data.get("retryable")),
                            "message": str(event_data.get("error") or ""),
                        }
                        if outcome == "error" else None
                    )

        record = {
            "session_id": session_id,
            "launch_source": sess.launch_source if sess else None,
            "timestamp": round(time.time(), 3),
            "type": ev_type,
            "category": payload.get("category", ev_type),
            "content": content,
            "status": payload.get("status", "info"),
            "files_changed": payload.get("files_changed", []),
            "request_id": payload.get("request_id"),
            "interaction": parent_interaction_view(payload.get("interaction")),
            "turn_id": getattr(sess, "turn_id", None),
        }
        data = dict(payload["data"]) if isinstance(payload.get("data"), dict) else {}
        if isinstance(payload.get("interaction"), dict):
            # The persisted tail has no interaction column; keep its display fields (never the
            # engine metadata with tokens) so a restored transcript still shows the question.
            data["interaction"] = transcript_interaction_view(payload["interaction"])
        if data:
            record["data"] = data
        seq = await self.db.insert_worker_event(record)
        record["seq"] = seq
        if ev_type == "turn_completed":
            record["result_id"] = f"result:{session_id}:{record.get('turn_id') or seq}"
            undelivered = self._undelivered_view(sess) if sess else []
            if undelivered:
                record["undelivered_messages"] = undelivered
        elif ev_type == UNDELIVERED_EVENT_TYPE:
            record["result_id"] = f"undelivered:{session_id}:{data.get('message_id') or seq}"
        # The parent inbox has its own durable cursor and only receives wake-worthy events.  Tool,
        # progress and ordinary delivery telemetry remains in worker_events for the console/audit.
        if ev_type in WAKE_EVENT_TYPES:
            await self.wait_inbox.publish_event(record)
        if sess:
            await self.persist_session(sess)
        def publish():
            self.global_seq = max(self.global_seq, seq)
            self._transcript_event_seq[session_id] = max(self._transcript_event_seq.get(session_id, 0), seq)
            self.worker_events.append(record)
            if len(self.worker_events) > 2000:
                self.worker_events = self.worker_events[-2000:]
            self._remember_worker_message(session_id, record)
            self._notify_waiters()
        self.db.on_accept(publish)
        return record

    async def summarize_transcript(self, session_id: str) -> Dict[str, Any]:
        """
        Produces a structured, CLI-specific transcript summary (for omp, kimi, codex, agy, claude)
        so the Parent Agent never needs to read noisy raw TUI screen dumps.
        """
        sess = self.sessions.get(session_id)
        raw_fallback = ""
        if sess:
            meta = sess.to_dict()
            t_path = sess.transcript_path
            raw_fallback = sess.read_screen(max_lines=30).text
        else:
            persisted = await self.db.get_session_record(session_id)
            if not persisted:
                raise ValueError(f"Session '{session_id}' not found in live memory or SQLite history.")
            raw_fallback = persisted.pop("scrollback_text", "")
            meta = persisted
            tp_str = meta.get("transcript_path") or ""
            t_path = Path(tp_str) if tp_str else None

        tools = await self.db.get_recent_tool_calls(session_id, limit=20)
        inter_msgs = await self.db.get_recent_intermediate_messages(session_id, limit=15)

        summary = await asyncio.to_thread(self.summarizer_registry.summarize_session,
            profile_id=meta.get("profile_id", "generic"),
            transcript_path=t_path,
            session_meta=meta,
            db_tools=tools,
            db_messages=inter_msgs,
            raw_screen_fallback=raw_fallback,
        )

        # Only inactive sessions can acquire a derived conclusion. During a new turn the native
        # end record must replace the kept answer; a summary may still describe the previous turn.
        if sess:
            changed = False
            if int(summary.get("step_count") or 0) > sess.step_count:
                sess.step_count = int(summary["step_count"])
                changed = True
            if summary.get("latest_conclusion") and sess.status not in ("starting", "running", "waiting_parent") and not sess.final_response_from_previous_turn:
                sess.set_final_response(summary["latest_conclusion"], "transcript_summarizer")
                changed = True
            if changed:
                await self.persist_session(sess)

        return summary

    async def get_subagent_status_and_trace(
        self,
        session_id: str,
        recent_tools_limit: int = 15,
        recent_messages_limit: int = 10,
    ) -> Dict[str, Any]:
        """Queries full live OR post-lifecycle telemetry, tool execution trace, intermediate messages, and CLI-specific transcript summary."""
        sess = self.sessions.get(session_id)
        if sess:
            if sess.kind == "tui" and sess.status in LIVE_STATUSES:
                await self.poll_tui_screen_interactions_once(sess)
            await self.persist_session(sess)
            meta = sess.to_dict()
        else:
            persisted = await self.db.get_session_record(session_id)
            if not persisted:
                raise ValueError(f"Session '{session_id}' not found in live memory or SQLite history.")
            persisted.pop("scrollback_text", "")
            meta = persisted

        tools = await self.db.get_recent_tool_calls(session_id, limit=recent_tools_limit)
        inter_msgs = await self.db.get_recent_intermediate_messages(session_id, limit=recent_messages_limit)
        transcript_summary = await self.summarize_transcript(session_id)

        final_resp = meta.get("final_response")
        final_src = meta.get("final_response_source")
        if (not final_resp or final_src == "terminal_turn_snapshot") and (sess is None or sess.status not in ("starting", "running", "waiting_parent")) and transcript_summary.get("latest_conclusion"):
            final_resp = transcript_summary["latest_conclusion"]
            final_src = "transcript_summarizer"

        view = {
            "session_id": session_id,
            "is_alive_in_memory": sess is not None and (
                sess.is_process_alive() or sess.status in ("starting", "running", "waiting_parent")
            ),
            "lifecycle_status": meta.get("status"),
            "profile_id": meta.get("profile_id"),
            "engine": meta.get("engine"),
            "title": meta.get("title"),
            "cwd": meta.get("cwd"),
            "step_count": max(meta.get("step_count", 0), transcript_summary.get("step_count", 0), len(tools)),
            "current_activity": meta.get("current_activity", ""),
            "last_task": meta.get("last_task", ""),
            "pending_question_id": meta.get("pending_question_id"),
            "pending_interaction": (
                parent_interaction_view(sess.pending_interaction) if sess
                else parent_interaction_view(meta.get("pending_interaction"))
            ),
            "recent_tool_calls": tools,
            "intermediate_messages": inter_msgs,
            "final_response": final_resp,
            "final_response_source": final_src,
            # D2: the answer is still the previous turn's while the flag says so.
            "from_previous_turn": bool(meta.get("from_previous_turn", False)),
            "files_changed": meta.get("files_changed", []),
            # A10: the real outcome of the startup/resume text, when there was one.
            "last_injection": meta.get("last_injection"),
            # K8 (fix 9d): the last few submit records (startup text, live messages), newest last.
            "recent_injections": meta.get("recent_injections") or [],
            # Round 2: false only when the profile's bypass_approvals was on for this launch;
            # null for engines without hub approval (pwsh).
            "high_risk_approval": (
                sess.high_risk_approval if sess else self._record_high_risk_approval(meta)
            ),
            **resolve_session_approval_fields(sess.profile_snapshot if sess else meta.get("profile_snapshot")),
            "transcript_summary": transcript_summary,
        }
        # Only a turn that ended on an error / abort names it; an ordinary answer omits both.
        view.update(parent_turn_outcome_fields(meta))
        return view

    @staticmethod
    def _record_high_risk_approval(rec: Dict[str, Any]) -> Optional[bool]:
        """Round 2: high_risk_approval of a stored record (from its launch snapshot)."""
        snap = rec.get("profile_snapshot")
        if isinstance(snap, str):
            try:
                snap = json.loads(snap) if snap else {}
            except Exception:
                snap = {}
        snap = snap if isinstance(snap, dict) else {}
        return high_risk_approval_state(
            rec.get("engine") or snap.get("engine"), snap.get(BYPASS_APPROVALS_KEY) is True
        )

    async def get_subagent_final_response(self, session_id: str) -> Dict[str, Any]:
        """Retrieves the Sub-Agent's clean final response and transcript summary both during and after its lifecycle."""
        transcript_summary = await self.summarize_transcript(session_id)
        sess = self.sessions.get(session_id)
        if sess:
            if not sess.final_response and sess.status not in ("starting", "running", "waiting_parent") and transcript_summary.get("latest_conclusion"):
                sess.set_final_response(transcript_summary["latest_conclusion"], "transcript_summarizer")
            await self.persist_session(sess)

        rec = await self.db.get_session_record(session_id)
        if not rec:
            raise ValueError(f"Session '{session_id}' not found in live memory or SQLite history.")

        final_resp = rec.get("final_response")
        final_src = rec.get("final_response_source")
        if (not final_resp or final_src == "terminal_turn_snapshot") and (sess is None or sess.status not in ("starting", "running", "waiting_parent")) and transcript_summary.get("latest_conclusion"):
            final_resp = transcript_summary["latest_conclusion"]
            final_src = "transcript_summarizer"

        return {
            "session_id": session_id,
            "profile_id": rec.get("profile_id"),
            "lifecycle_status": rec.get("status"),
            "step_count": max(rec.get("step_count", 0), transcript_summary.get("step_count", 0)),
            "created_at": rec.get("created_at"),
            "ended_at": rec.get("ended_at"),
            "exit_code": rec.get("exit_code"),
            "final_response": final_resp,
            "final_response_source": final_src,
            # D2: a live session knows the answer above is the previous turn's; an archived record
            # has no live flag and shows the stored value exactly as before.
            "from_previous_turn": bool(
                sess is not None and getattr(sess, "final_response_from_previous_turn", False)
            ),
            "files_changed": rec.get("files_changed", []),
            "transcript_summary": transcript_summary,
        }

    @staticmethod
    def _auto_approval_argv_matches(argv: List[str], pattern: List[str]) -> bool:
        return len(argv) == len(pattern) and all(fnmatch.fnmatchcase(actual, wanted) for actual, wanted in zip(argv, pattern))

    def _auto_approval_rule_matches(self, session: AgentSession, interaction: Dict[str, Any], rule: Dict[str, Any]) -> bool:
        """Match only structured, simple, low-risk requests against a session rule."""
        metadata = interaction.get("metadata") or {}
        argv = metadata.get("argv")
        command = str(metadata.get("command") or metadata.get("raw_command") or "").strip()
        # Automatic approval is intentionally limited to requests with a structured argv.  A
        # display string is not sufficient evidence: splitting shell text would make wrappers,
        # quoting and redirections ambiguous and could turn a safe-looking rule into execution.
        if not isinstance(argv, list) or not argv \
                or any(not isinstance(item, str) for item in argv) \
                or AUTO_APPROVAL_SHELL_META_RE.search(command or " ".join(argv)) \
                or AUTO_APPROVAL_HARD_RISK_RE.search(command or " ".join(argv)):
            return False
        if any(bool(metadata.get(key)) for key in (
                "force_manual", "hard_deny", "requires_manual", "elevated", "credential_access",
                "write", "delete", "upload", "process_control")):
            return False
        match = rule.get("match") or {}
        tools = [str(item).lower() for item in (match.get("tool") or [])]
        tool_name = str(metadata.get("tool") or metadata.get("tool_name") or "").lower()
        if tools and tool_name not in tools:
            return False
        patterns = match.get("command_argv") or []
        if not patterns:
            return False
        if not any(self._auto_approval_argv_matches([str(item) for item in argv], pattern) for pattern in patterns):
            return False
        constraints = rule.get("constraints") or {}
        if bool(metadata.get("outside_workspace")):
            return False
        if constraints.get("network") is False and bool(metadata.get("network")):
            return False
        if constraints.get("shell_composition") is False and AUTO_APPROVAL_SHELL_META_RE.search(command):
            return False
        # Ordinary session rules never authorize workspace escapes.  The caller may include a
        # path even for a read-only tool; rejecting it here keeps an underspecified rule from
        # becoming an outside-workspace write grant.
        try:
            cwd = Path(session.cwd).resolve()
            requested_cwd = metadata.get("cwd")
            if requested_cwd and not Path(str(requested_cwd)).resolve().is_relative_to(cwd):
                return False
            requested_path = metadata.get("path") or metadata.get("destination")
            if requested_path and not Path(str(requested_path)).resolve().is_relative_to(cwd):
                return False
        except (OSError, ValueError):
            return False
        path_glob = str(match.get("path_glob") or "")
        if path_glob:
            path_value = str(metadata.get("path") or metadata.get("destination") or "")
            relative_value = ""
            if path_value:
                try:
                    relative_value = str(Path(path_value).resolve().relative_to(cwd)).replace("\\", "/")
                except (OSError, ValueError):
                    relative_value = ""
            if not path_value or not (
                    fnmatch.fnmatchcase(path_value, path_glob)
                    or fnmatch.fnmatchcase(relative_value, path_glob)):
                return False
        return True

    def _consume_auto_approval_rule(self, session: AgentSession, interaction: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        snapshot = session.profile_snapshot if isinstance(session.profile_snapshot, dict) else {}
        rules = snapshot.get("auto_approval_rules") or []
        now = time.time()
        for rule in rules:
            if not isinstance(rule, dict) or rule.get("effect") != "approve_once":
                continue
            created = float(rule.get("_created_at") or now)
            ttl = int(rule.get("expires_in_seconds") or 0)
            uses = int(rule.get("_uses") or 0)
            if (ttl and now >= created + ttl) or uses >= int(rule.get("max_uses") or 1):
                continue
            if not self._auto_approval_rule_matches(session, interaction, rule):
                continue
            rule["_uses"] = uses + 1
            return {
                "rule_id": rule.get("id"),
                "decision": "approve_once",
                "remaining_uses": max(0, int(rule.get("max_uses") or 1) - rule["_uses"]),
                "expires_at": (created + ttl) if ttl else None,
            }
        return None

    @staticmethod
    def _auto_approve_once_prefix_matches(
        session: AgentSession, interaction: Dict[str, Any]
    ) -> Optional[str]:
        """The spawn-time prefix an approval matches, or None.

        Only a complete command from an engine's own transcript can match: omp records it with
        `command_source=transcript` and `command_truncated=False`; agy fills the same fields from its
        transcript. A cut-off copy never matches, whether it came off the screen or is omp's own
        start row cut at 200 characters + `…` (the flag alone is not trusted: a caller that builds
        the metadata by hand must not get past the cut text either). Shell composition is refused
        even when the prefix fits (`;`, `|`, `&`, redirection, a backtick, `$(` or a newline).
        """
        snapshot = session.profile_snapshot if isinstance(session.profile_snapshot, dict) else {}
        prefixes = snapshot.get("auto_approve_once_prefixes") or []
        if not prefixes:
            return None
        engine = str(session.engine or snapshot.get("engine") or "").strip().lower()
        if engine not in AUTO_APPROVE_ONCE_ENGINES:
            return None
        metadata = interaction.get("metadata") or {}
        # Only an explicit False says the command is complete; a record without the flag is not
        # trusted with an automatic approval.
        if metadata.get("command_source") != "transcript" or metadata.get("command_truncated") is not False:
            return None
        command = str(metadata.get("command") or "").strip()
        if not command:
            return None
        if screen_command_clipped(command):
            return None
        if any(ord(ch) < 32 or ord(ch) == 0x7F for ch in command):
            return None
        if any(token in command for token in AUTO_APPROVE_ONCE_BLOCKED_TOKENS):
            return None
        for prefix in prefixes:
            if isinstance(prefix, str) and command_starts_with_prefix(command, prefix):
                return prefix
        return None

    async def _auto_approve_once_prefix(
        self, session: AgentSession, interaction: Dict[str, Any], request_id: str
    ) -> bool:
        """Answer one approval with `approve` (once) when a spawn prefix matches it.

        The cap is per session and stored with the launch snapshot, so it counts across a resume.
        The cap's refusal is left on the interaction for the approval event to carry: the parent
        still gets the request, and it says why the automatic approval stopped.
        """
        prefix = self._auto_approve_once_prefix_matches(session, interaction)
        if prefix is None:
            return False
        snapshot = session.profile_snapshot if isinstance(session.profile_snapshot, dict) else {}
        used = int(snapshot.get("auto_approve_once_uses") or 0)
        if used >= AUTO_APPROVE_ONCE_MAX_USES:
            interaction.setdefault("metadata", {})["auto_approve_once_cap_reached"] = True
            return False
        command = str((interaction.get("metadata") or {}).get("command") or "")
        try:
            result = await self.respond_to_interaction(
                session.session_id, decision="approve", request_id=request_id
            )
        except Exception:
            logger.exception("[%s] automatic prefix approval failed for %s", session.session_id, request_id)
            return False
        count = used + 1
        snapshot["auto_approve_once_uses"] = count
        interaction["auto_approval"] = {
            "rule": "auto_approve_once_prefix",
            "decision": "approve_once",
            "prefix": prefix,
            "count": count,
            "max_uses": AUTO_APPROVE_ONCE_MAX_USES,
        }
        await self.record_worker_event(
            session.session_id,
            {
                "type": "approval_auto_resolved",
                "category": "approval_auto_resolved",
                "status": (result or {}).get("response_state") or "sent",
                "decision": "approve_once",
                "request_id": request_id,
                "content": (
                    f"Automatic approval {count}/{AUTO_APPROVE_ONCE_MAX_USES} matched prefix {prefix!r}"
                ),
                "data": {
                    "rule": "auto_approve_once_prefix",
                    "decision": "approve_once",
                    "command": command,
                    "prefix": prefix,
                    "count": count,
                    "max_uses": AUTO_APPROVE_ONCE_MAX_USES,
                },
            },
        )
        return True

    @logical_write
    async def set_auto_approval_rules(self, session_id: str, rules: Any) -> Dict[str, Any]:
        session = self.sessions.get(session_id)
        if session is None:
            raise ValueError(f"Session '{session_id}' not found in active sessions.")
        normalized = normalize_auto_approval_rules(rules)
        session.profile_snapshot["auto_approval_rules"] = normalized
        await self.persist_session(session, final=True)
        return {"session_id": session_id, "auto_approval_rules": normalized}

    @logical_write
    async def register_pending_interaction(
        self,
        session: AgentSession,
        kind: str,
        title: str,
        prompt: str,
        options: List[str],
        source: str,
        request_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Registers a structured high-risk approval request (`kind="approval_request"`) or interactive
        multi-choice question (`kind="question"`) detected from Transcript JSONL or TUI screen,
        transitions the session to `waiting_parent`, and emits a sequenced event to wake the Parent Agent.
        """
        req_id = request_id or f"int-{uuid.uuid4().hex[:8]}"
        resolved = getattr(session, "_resolved_interactions", {})
        if req_id in resolved:
            return resolved[req_id]
        if session.pending_interaction and req_id in self._interaction_ids(session.pending_interaction):
            return session.pending_interaction
        from_screen = str(source or "").endswith("_screen_detector")
        if request_id and not from_screen:
            # D7: one prompt = one pending interaction. A machine record (kimi wire, agy transcript)
            # of a prompt the screen detector registered first adopts that registration.
            adopted = await self._adopt_screen_interaction(
                session, kind, req_id, title, prompt, source, dict(metadata or {})
            )
            if adopted is not None:
                return adopted

        interaction: Dict[str, Any] = {
            "request_id": req_id,
            "session_id": session.session_id,
            "engine": session.engine or self._infer_engine(session.profile_id, {}),
            "kind": kind,  # "approval_request" or "question"
            "title": title,
            "prompt": prompt,
            "options": list(options),
            "source": source,
            "created_at": round(time.time(), 3),
            "metadata": dict(metadata or {}),
        }
        if from_screen:
            interaction["origin"] = "screen"
            # D7: remembered until a machine record adopts it (also after it has been answered).
            session._unadopted_screen_interaction = interaction
        session.pending_interaction = interaction
        session.pending_question_id = req_id
        session.status = "waiting_parent"

        if req_id not in self.pending_questions:
            self.pending_questions[req_id] = {
                "request_id": req_id,
                "session_id": session.session_id,
                "question": prompt,
                "asked_at": time.time(),
                "answered": False,
                "answer": None,
                "event": asyncio.Event(),
                "interaction": interaction,
                **(metadata or {}),
            }
        else:
            self.pending_questions[req_id]["interaction"] = interaction

        auto_match = None
        if kind == "approval_request":
            auto_match = self._consume_auto_approval_rule(session, interaction)
        if auto_match is not None:
            interaction["auto_approval"] = auto_match
            try:
                action_result = await self.respond_to_interaction(
                    session.session_id,
                    decision="approve",
                    request_id=req_id,
                )
            except Exception:
                logger.exception("[%s] automatic approval failed for %s", session.session_id, req_id)
                for candidate in session.profile_snapshot.get("auto_approval_rules") or []:
                    if isinstance(candidate, dict) and candidate.get("id") == auto_match.get("rule_id"):
                        candidate["_uses"] = max(0, int(candidate.get("_uses") or 1) - 1)
                        break
                interaction.pop("auto_approval", None)
            else:
                await self.record_worker_event(
                    session.session_id,
                    {
                        "type": "approval_auto_resolved",
                        "category": "approval_auto_resolved",
                        "status": action_result.get("response_state") or "sent",
                        "decision": "approve_once",
                        "request_id": req_id,
                        "rule_id": auto_match["rule_id"],
                        "remaining_uses": auto_match.get("remaining_uses"),
                        "expires_at": auto_match.get("expires_at"),
                        "content": f"Automatic approval rule {auto_match['rule_id']} matched",
                        "interaction": interaction,
                    },
                )
                return interaction

        if kind == "approval_request" and await self._auto_approve_once_prefix(session, interaction, req_id):
            return interaction

        opts_lines = "\n".join(f"  [{i + 1}] {opt}" for i, opt in enumerate(options)) if options else "  (free-text reply)"
        ev_type = "approval_request" if kind == "approval_request" else "question"
        cap_note = ""
        if (interaction.get("metadata") or {}).get("auto_approve_once_cap_reached"):
            cap_note = (
                f"\n- Automatic approval stopped: this session already used its cap of "
                f"{AUTO_APPROVE_ONCE_MAX_USES} auto-approved commands, so this request goes to you."
            )
        # An approval whose card never exposed a raw command can only be judged on a summary. Say
        # so, and replace the cwd-layout advice with the anti-blind-approval rule.
        is_opaque = kind == "approval_request" and bool(
            (interaction.get("metadata") or {}).get("opaque_command")
        )
        opaque_note = ""
        guidance = (
            "Repeated approvals outside the worker's cwd mean a wrong layout: "
            "answer this one, then put the task's own outputs under cwd instead of approving each call; "
            "leave files it did not create in place and never widen cwd to cover them."
        )
        if is_opaque:
            opaque_note = "- Warning: Opaque approval (no raw command exposed by engine; summary only).\n"
            guidance = (
                "WARNING: No raw command text was exposed by the engine — the title above is only an "
                "unverified natural-language summary. Do NOT blindly approve shell/script/delete/"
                "process-stopping actions from a summary alone; prefer denying and instructing the "
                "worker to stay inside cwd with safe commands, switching to an engine that shows raw "
                "commands, or escalating to the user."
            )
        formatted_content = (
            f"{'Approval request' if kind == 'approval_request' else 'Interactive question'}\n"
            f"- Engine: `{interaction['engine']}` (`{source}`) | request_id=`{req_id}`\n"
            f"- Title: {title}\n"
            f"- Details: {prompt}\n"
            f"{opaque_note}"
            f"- Options:\n{opts_lines}\n"
            f"Use respond_to_subagent(session_id='{session.session_id}', "
            f"request_id='{req_id}') with decision='approve' / 'approve_session' / 'deny' for approvals, "
            "option_index=1..N for choices, or custom_input for free text. "
            "Free text alone denies an approval; approve_session may persist an engine allow rule. "
            f"{guidance}"
            f"{cap_note}"
        )
        await self.record_worker_event(
            session.session_id,
            {
                "type": ev_type,
                "category": "approval_waiting_reply" if kind == "approval_request" else "question_waiting_reply",
                "status": "waiting_parent",
                "request_id": req_id,
                "content": formatted_content,
                "interaction": interaction,
            },
        )
        return interaction

    @staticmethod
    def _interaction_ids(interaction: Optional[Dict[str, Any]]) -> Set[str]:
        """The request id of an interaction plus the ids it was known by before an adoption (D7)."""
        if not interaction:
            return set()
        ids = {str(i) for i in (interaction.get("aliases") or []) if i}
        if interaction.get("request_id"):
            ids.add(str(interaction["request_id"]))
        return ids

    async def _adopt_screen_interaction(
        self,
        session: AgentSession,
        kind: str,
        request_id: str,
        title: str,
        prompt: str,
        source: str,
        metadata: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """D7: a machine record of the prompt the screen detector already registered.

        Pending: the screen registration takes the record's id (the old id stays an alias, so an
        answer that quotes either id works) and no second event wakes the parent. Already answered
        within SCREEN_ADOPT_WINDOW_SEC: the record is that prompt, already handled; nothing is
        registered. Anything else (another kind, another command) is a new prompt: None.
        """
        cand = getattr(session, "_unadopted_screen_interaction", None)
        if not cand or cand.get("kind") != kind:
            return None
        record_cmd = _collapsed(metadata.get("command") or "")[:40]
        screen_text = _collapsed(
            f"{(cand.get('metadata') or {}).get('command') or ''} {cand.get('prompt') or ''}"
        )
        if record_cmd and record_cmd not in screen_text:
            return None
        pending = session.pending_interaction
        if pending is cand:
            old_id = str(cand.get("request_id") or "")
            entry = self.pending_questions.get(old_id)
            cand["aliases"] = [i for i in (list(cand.get("aliases") or []) + [old_id]) if i]
            cand["request_id"] = request_id
            cand["title"] = title or cand.get("title")
            cand["prompt"] = prompt or cand.get("prompt")
            cand["source"] = f"{source} (adopted {cand.get('source')})"
            cand["metadata"] = {**(cand.get("metadata") or {}), **metadata}
            cand.pop("origin", None)
            session.pending_question_id = request_id
            if entry is not None:
                entry["request_id"] = request_id
                entry["interaction"] = cand
                self.pending_questions[request_id] = entry
            session._unadopted_screen_interaction = None
            await self.persist_session(session)
            return cand
        if pending is None and (time.time() - float(cand.get("created_at") or 0)) <= SCREEN_ADOPT_WINDOW_SEC:
            # Answered before its machine record was read: the same prompt, already handled.
            session._unadopted_screen_interaction = None
            resolved = dict(cand, request_id=request_id, aliases=[cand.get("request_id")], already_resolved=True)
            remembered = getattr(session, "_resolved_interactions", {})
            remembered[request_id] = resolved
            while len(remembered) > 128:
                remembered.pop(next(iter(remembered)))
            session._resolved_interactions = remembered
            return resolved
        return None

    @logical_write
    async def clear_pending_interaction(self, session: AgentSession, request_id: Optional[str] = None):
        """Clears an active pending interaction when resolved via Parent response or native Transcript event."""
        if not session.pending_interaction:
            return
        ids = self._interaction_ids(session.pending_interaction)
        if request_id and request_id not in ids:
            return
        metadata = session.pending_interaction.get("metadata") or {}
        if metadata.get("response_state") in ("sent", "unconfirmed"):
            metadata["response_state"] = "confirmed"
        resolved = getattr(session, "_resolved_interactions", {})
        for qid in ids:
            resolved[qid] = session.pending_interaction
        while len(resolved) > 128:
            resolved.pop(next(iter(resolved)))
        session._resolved_interactions = resolved
        session.pending_interaction = None
        if session.pending_question_id in ids:
            session.pending_question_id = None
        for qid in ids:
            if qid in self.pending_questions:
                self.pending_questions[qid]["answered"] = True
                self.db.on_accept(self.pending_questions[qid]["event"].set)
        # D7: the answered prompt may still be drawn for a moment; the screen detector waits.
        session._prompt_quiet_until = time.time() + TUI_PROMPT_REDETECT_QUIET_SEC
        session._seen_tui_prompt_signatures.clear()
        if session.status == "waiting_parent":
            session.status = "running"
        await self.persist_session(session)

    @staticmethod
    def _resolve_approval_choice(
        dec_norm: str,
        option_index: Optional[int],
        custom_input: Optional[str],
        options: List[str],
        option_actions: Optional[List[str]] = None,
    ) -> tuple:
        """D7: (action, chosen label, option index) for an approval prompt of kimi / omp / codex / agy.

        action is approve_once | approve_session | deny | deny_feedback. An option picked by number
        or by its exact label acts as that option; free text without a decision denies the call and
        is sent as feedback (the engines' "type to deny and steer"). No decision at all is refused:
        a high-risk call is never approved by default. `option_actions` (aligned with `options`)
        is what the detector read for each option (codex: from its shortcut key); without it the
        label is classified.
        """
        feedback = (custom_input or "").strip()
        known = list(option_actions or [])
        if len(known) != len(options):
            known = []

        def raw_action(idx: int) -> str:
            return str(known[idx]) if known else classify_approval_label(options[idx])

        def action_of(idx: int) -> str:
            return _normalized_approval_action(raw_action(idx), options[idx])

        def by_label(idx: int, with_feedback: bool) -> tuple:
            label = options[idx]
            action = action_of(idx)
            if action == "deny" and with_feedback and feedback:
                action = "deny_feedback"
            if action == "deny_feedback" and not (with_feedback and feedback):
                action = "deny"
            return action, label, idx + 1

        def label_for(action: str) -> str:
            want = "deny" if action == "deny_feedback" else action
            for i, opt in enumerate(options):
                if raw_action(i) == want:
                    return opt
            return action

        idx = option_index
        if idx is None and dec_norm.isdigit():
            idx = int(dec_norm)
        if dec_norm and dec_norm in APPROVAL_DENY_DECISIONS:
            # A deny that names an allowing row would approve the very call it refuses: the two
            # parameters disagree and neither may win silently.
            if idx is not None and 1 <= int(idx) <= len(options) and action_of(int(idx) - 1) not in (
                "deny",
                "deny_feedback",
            ):
                raise ValueError(
                    "冲突的审批参数：decision=deny 不能与允许类 option_index 同时使用"
                )
        elif dec_norm and (
            dec_norm in APPROVAL_APPROVE_DECISIONS or dec_norm in APPROVAL_SESSION_DECISIONS
        ):
            if idx is not None and 1 <= int(idx) <= len(options) and action_of(int(idx) - 1) in (
                "deny",
                "deny_feedback",
            ):
                raise ValueError(
                    "冲突的审批参数：允许类 decision 不能与拒绝类 option_index 同时使用"
                )
        if idx is not None:
            if not 1 <= int(idx) <= len(options):
                raise ValueError(f"option_index 超出范围：可选 1..{len(options)}")
            return by_label(int(idx) - 1, True)
        if dec_norm:
            if dec_norm in APPROVAL_APPROVE_DECISIONS:
                action = "approve_once"
            elif dec_norm in APPROVAL_SESSION_DECISIONS:
                action = "approve_session"
            elif dec_norm in APPROVAL_DENY_DECISIONS:
                action = "deny_feedback" if feedback else "deny"
            else:
                raise ValueError(
                    f"无法识别的审批决定「{dec_norm}」：请用 approve / approve_session / deny，"
                    f"或 option_index / custom_input"
                )
            return action, label_for(action), None
        if feedback:
            low = feedback.lower()
            for i, opt in enumerate(options):
                if low == opt.strip().lower():
                    return by_label(i, False)
            as_decision = low.replace(" ", "_")
            if as_decision in APPROVAL_APPROVE_DECISIONS:
                return "approve_once", label_for("approve_once"), None
            if as_decision in APPROVAL_SESSION_DECISIONS:
                return "approve_session", label_for("approve_session"), None
            if as_decision in APPROVAL_DENY_DECISIONS:
                return "deny", label_for("deny"), None
            return "deny_feedback", label_for("deny_feedback"), None
        raise ValueError(
            "审批请求需要明确的决定：decision=approve / approve_session / deny，或 option_index，"
            "或 custom_input（自由文本＝拒绝并把文本作为反馈）"
        )

    @staticmethod
    def _write_keys_scheduled(sess: AgentSession, loop, steps: List[tuple]) -> None:
        """Writes (offset_sec, text) steps to the PTY: on the loop's timer, or in order with sleeps."""
        if loop is not None:
            for offset, text in steps:
                if offset <= 0:
                    sess.write_input(text)
                else:
                    loop.call_later(offset, sess.write_input, text)
            return
        elapsed = 0.0
        for offset, text in steps:
            if offset > elapsed:
                time.sleep(offset - elapsed)
                elapsed = offset
            sess.write_input(text)

    def _answer_omp_approval(
        self,
        sess: AgentSession,
        loop,
        inter: Dict[str, Any],
        meta: Dict[str, Any],
        action: str,
        custom_input: Optional[str],
    ) -> tuple:
        """D7: omp's tool approval box. Ctrl+Q approves once; the session row (only when it exists)
        is reached with arrow keys from the selected row, then Enter; Escape denies, once only (the
        owner's doubleEscapeAction is rewind); typed text + Enter denies and steers. omp ignores
        keys for 500 ms after the box opens, so nothing is sent before 0.6 s have passed."""
        feedback = _one_line(custom_input)
        created = float(inter.get("created_at") or 0.0)
        guard = max(0.0, OMP_PROMPT_KEY_GUARD_SEC - (time.time() - created)) if created else 0.0
        note = ""
        if meta.get("omp_prompt") == "settings":
            # The settings-change confirm (Allow once / Always for this session / Deny).
            keys = {"approve_once": [(0.0, "\r")], "approve_session": [(0.0, "\x1b[B"), (0.15, "\r")],
                    "deny": [(0.0, "\x1b")], "deny_feedback": [(0.0, "\x1b")]}[action]
            self._write_keys_scheduled(sess, loop, [(guard + off, k) for off, k in keys])
            if action == "deny_feedback" and feedback:
                note = "omp 设置变更确认不接受反馈文本：已拒绝，反馈请另用 send_to_subagent 发送"
            return f"OMP settings confirm {action} ({keys!r})", note
        if action == "approve_once":
            steps = [(0.0, "\x11")]
            trace = "OMP approval Ctrl+Q (Approve once)"
        elif action == "approve_session":
            screen_opts = list(meta.get("omp_options") or [])
            label = meta.get("session_label")
            if label and label in screen_opts:
                move = screen_opts.index(label) - int(meta.get("selected_index") or 0)
                arrows = ("\x1b[B" * move) if move >= 0 else ("\x1b[A" * -move)
                steps = [(0.0, arrows), (0.15, "\r")] if arrows else [(0.0, "\r")]
                trace = f"OMP approval {abs(move)}x{'Down' if move >= 0 else 'Up'} + Enter ({label})"
            else:
                steps = [(0.0, "\x11")]
                trace = "OMP approval Ctrl+Q (Approve once; no session row)"
                note = "这个 omp 审批框没有「本会话允许」选项（规则触发的提示只有 Approve / Deny）：本次只允许了一次"
        elif action == "deny_feedback":
            steps = [(0.0, feedback), (0.4, "\r")]
            trace = f"OMP approval typed feedback {feedback!r} + Enter (Deny and send message)"
        else:
            steps = [(0.0, "\x1b")]
            trace = "OMP approval Escape (Deny)"
        self._write_keys_scheduled(sess, loop, [(guard + off, k) for off, k in steps])
        return trace, note

    def _answer_agy_approval(
        self,
        sess: AgentSession,
        loop,
        meta: Dict[str, Any],
        action: str,
        chosen_label: str,
        custom_input: Optional[str],
    ) -> tuple:
        """D7: agy picks an option with its digit at once (no Enter). The key is looked up by label
        among the options read from the screen; the option that persists to settings.json is never
        sent. Deny with feedback = deny, then the feedback is typed as the next message."""
        feedback = (custom_input or "").strip()
        opts = [o for o in (meta.get("agy_options") or []) if isinstance(o, dict)]
        if not opts:
            # A registration without the screen's options: the layout captured on 2026-11-07.
            opts = [
                {"key": "1", "label": "Yes, run command", "action": "approve_once"},
                {"key": "2", "label": "Yes, and always allow in this conversation", "action": "approve_session"},
                {"key": "4", "label": "No, cancel", "action": "deny"},
            ]
        # Never sent: an option that persists to settings.json (allow or deny), nor the
        # conversation-wide deny rule (round 3: the 6-option MCP tool prompt has both).
        sendable = [o for o in opts if o.get("action") not in ("persist", "deny_session")]
        want = "deny" if action == "deny_feedback" else action
        chosen = next((o for o in sendable if o.get("label") == chosen_label and o.get("action") == want), None)
        if chosen is None:
            chosen = next((o for o in sendable if o.get("action") == want), None)
        note = ""
        if chosen is None and want == "approve_session":
            chosen = next((o for o in sendable if o.get("action") == "approve_once"), None)
            note = "这个 agy 提示没有「本对话允许」选项：本次只允许了一次"
        if chosen is None and want == "deny":
            chosen = {"key": "\x1b", "label": "esc to cancel", "action": "deny"}
        if chosen is None:
            raise ValueError("agy 审批提示里没有可用的允许选项，未发送任何按键")
        sess.write_input(str(chosen["key"]))
        trace = f"AGY permission prompt key {chosen['key']!r} ({chosen.get('label')})"
        if action == "deny_feedback" and feedback:
            trace += f" + feedback as next message {feedback!r}"
        return trace, note

    def _answer_claude_approval(
        self,
        sess: AgentSession,
        loop,
        meta: Dict[str, Any],
        action: str,
        chosen_label: str,
        custom_input: Optional[str],
    ) -> tuple:
        """Claude Code permission prompt: digits select an option at once; Escape cancels."""
        feedback = (custom_input or "").strip()
        opts = [o for o in (meta.get("claude_options") or []) if isinstance(o, dict)]
        if not opts:
            opts = [
                {"key": "1", "label": "Yes", "action": "approve_once"},
                {"key": "2", "label": "Yes, allow for this session", "action": "approve_session"},
                {"key": "3", "label": "No, and tell Claude what to do differently (esc)", "action": "deny"},
            ]
        sendable = [o for o in opts if o.get("action") not in ("persist", "deny_session")]
        want = "deny" if action == "deny_feedback" else action
        chosen = next((o for o in sendable if o.get("label") == chosen_label and o.get("action") == want), None)
        if chosen is None:
            chosen = next((o for o in sendable if o.get("action") == want), None)
        note = ""
        downgraded = False
        if chosen is None and want == "approve_session":
            chosen = next((o for o in sendable if o.get("action") == "approve_once"), None)
            downgraded = True
            note = "这个 claude 提示没有「本会话允许/不再询问」选项（由高风险审批规则触发的提示只有 Yes / No）：本次只允许了一次"
        elif chosen is not None and want == "approve_session" and chosen.get("persists"):
            note = f"已发送 {str(chosen['key'])!r}（不再询问该命令）：claude 已将该放行规则写入项目 .claude/settings.local.json"
        if chosen is None and want == "deny":
            chosen = {"key": "\x1b", "label": "esc to cancel", "action": "deny"}
        if chosen is None:
            raise ValueError("claude 审批提示里没有可用的允许选项，未发送任何按键")
        key_to_send = "\x1b" if action == "deny_feedback" else str(chosen["key"])
        sess.write_input(key_to_send)
        trace = f"Claude permission prompt key {key_to_send!r} ({chosen.get('label')})"
        if action == "deny_feedback" and feedback:
            trace += f" + feedback as next message {feedback!r}"
        return trace, note, downgraded

    @staticmethod
    def _claim_doubao_send(inter: Dict[str, Any]) -> Dict[str, Any]:
        """Claim a Doubao card for this call: `response_state="sending"` on the LIVE interaction.

        Runs with no `await` between the check and the write, so two concurrent responses (identical
        or conflicting) can never both reach the PTY. Returns the metadata dict the answer writes
        `sent`/`unconfirmed` into. A failure before any confirming keystroke pops the claim again.
        """
        meta = inter.get("metadata")
        if not isinstance(meta, dict):
            meta = {}
            inter["metadata"] = meta
        if meta.get("response_state") in APPROVAL_ANSWERED_STATES:
            raise ValueError("该请求已发送回应，正在等待原生确认；不会重复发送按键")
        meta["response_state"] = "sending"
        return meta

    def _read_doubao_card(self, sess: AgentSession) -> Optional[Dict[str, Any]]:
        """The card the CLI draws right now, or None when the active region has no card footer."""
        screen = sess.read_screen(max_lines=max(38, int(getattr(sess, "rows", 38) or 38))).text
        if not screen.strip():
            return None
        return parse_doubao_prompt(screen)

    def _read_doubao_card_if(self, sess: AgentSession, signature: Optional[str]) -> Optional[Dict[str, Any]]:
        """The live card only when it is still the registered one (signature identity)."""
        parsed = self._read_doubao_card(sess)
        if parsed is None or not signature or parsed.get("signature") != signature:
            return None
        return parsed

    async def _await_doubao_card(
        self, sess: AgentSession, signature: str, timeout: float, target: Optional[int] = None
    ) -> tuple:
        """Poll until the card shows `target` on its cursor; ("gone"/"replaced"/"stale") otherwise."""
        deadline = time.monotonic() + timeout
        while True:
            parsed = self._read_doubao_card(sess)
            if parsed is None:
                return None, "gone"
            if parsed.get("signature") != signature:
                return parsed, "replaced"
            if target is None or parsed.get("selected_index") == target:
                return parsed, "ok"
            if time.monotonic() >= deadline:
                return parsed, "stale"
            await asyncio.sleep(0.05)

    async def _navigate_doubao_cursor(
        self, sess: AgentSession, signature: str, target_idx: int
    ) -> Dict[str, Any]:
        """Move Ink's cursor to `target_idx` with relative arrows, verified against the screen.

        Ink clamps at both ends, so exact relative steps are safe; Enter is only ever sent after the
        live parse shows the cursor on the target row (a stray Enter would approve row 1).
        """
        parsed = self._read_doubao_card_if(sess, signature)
        if parsed is None:
            raise ValueError("豆包卡片在导航期间已关闭或变化；未发送确认回车")
        for _attempt in range(2):
            current = parsed.get("selected_index")
            if current == target_idx:
                return parsed
            if not isinstance(current, int):
                raise ValueError("豆包卡片没有可用的光标；未发送按键")
            step = "\x1b[B" if target_idx > current else "\x1b[A"
            for _ in range(abs(target_idx - current)):
                sess.write_input(step)
                await asyncio.sleep(DOUBAO_ARROW_STEP_DELAY_SEC)
            parsed, state = await self._await_doubao_card(sess, signature, 0.45, target_idx)
            if state in ("gone", "replaced"):
                raise ValueError("豆包卡片在导航期间已关闭或变化；未发送确认回车")
        if parsed.get("selected_index") != target_idx:
            raise ValueError("豆包卡片光标未能移动到目标选项；已中止发送回车以防误操作")
        return parsed

    @staticmethod
    def _doubao_approval_in_flight(sess: AgentSession) -> bool:
        """True when the open card already has an answer in flight (`APPROVAL_ANSWERED_STATES`).

        A second decision on such a card would race the first one, so the cancel leaves it alone
        and falls back to the footer's own Esc.
        """
        inter = getattr(sess, "pending_interaction", None)
        meta = inter.get("metadata") if isinstance(inter, dict) else None
        return isinstance(meta, dict) and str(meta.get("response_state") or "") in APPROVAL_ANSWERED_STATES

    async def _read_doubao_screen_off_loop(self, sess: AgentSession) -> str:
        """The visible screen for the cancel, read in a worker (the core call must not hold the loop)."""
        try:
            reply = await asyncio.to_thread(
                sess.read_screen, max(38, int(getattr(sess, "rows", 38) or 38))
            )
        except Exception:
            logger.exception("[%s] doubao cancel: screen read failed", sess.session_id)
            return ""
        return str(getattr(reply, "text", "") or "")

    async def _write_doubao_cancel_key(self, sess: AgentSession, key: str) -> bool:
        """One keystroke, written in a worker; False when the core's queue refused it (nothing sent)."""
        try:
            return bool(await asyncio.to_thread(sess.write_input, key))
        except Exception:
            logger.exception("[%s] doubao cancel: writing %r failed", sess.session_id, key)
            return False

    async def _doubao_cancel_card_action(
        self, sess: AgentSession, card: Dict[str, Any], stop_idx: int, result: Dict[str, Any]
    ) -> str:
        """Move Ink's cursor onto `Reject and stop` and press Enter: "sent" / "failed" / "skip".

        Ink drops every key pressed within 400 ms of painting a card, so the guard runs first, and
        the card is asked again after it: an approval answer claimed *during* the guard is a card
        this cancel must leave alone. "skip" means nothing went out (the card closed, an answer was
        claimed, or the cursor could not be proved to be on the row): the caller's lone Esc is then
        the CLI's own `Esc stop`. A blind Enter is never sent -- row 1 of a confirmation card is
        `Allow once`.
        """
        await asyncio.sleep(DOUBAO_PROMPT_KEY_GUARD_SEC)
        if self._doubao_approval_in_flight(sess):
            # An answer was claimed while the guard ran: this cancel must not race it, and the
            # caller's own Esc (the CLI's `S.stop()`) is the action that stops the turn.
            logger.info("[%s] doubao cancel: an approval answer was claimed during the guard; Esc instead",
                        sess.session_id)
            return "skip"
        try:
            await self._navigate_doubao_cursor(sess, str(card.get("signature") or ""), stop_idx)
        except Exception as exc:
            logger.info("[%s] doubao cancel: cursor not proved on the stop row (%s); Esc instead",
                        sess.session_id, exc)
            return "skip"
        await asyncio.sleep(DOUBAO_CANCEL_KEY_GAP_SEC)
        if not await self._write_doubao_cancel_key(sess, "\r"):
            return "failed"
        result["keys"].append("enter")
        result["evidence"] = f"reject_and_stop_row_{stop_idx}"
        return "sent"

    async def _doubao_cancel_esc_action(
        self, sess: AgentSession, result: Dict[str, Any]
    ) -> str:
        """A lone `\\x1b` (the CLI's `S.stop()`), spaced on both sides: "sent" / "failed".

        Lone, because any byte within the CLI's 30 ms sequence timer would merge it into an escape
        sequence, and never `\\x03`: two Ctrl+C presses quit the CLI and one clears drafts.
        """
        await asyncio.sleep(DOUBAO_CANCEL_KEY_GAP_SEC)
        if not await self._write_doubao_cancel_key(sess, "\x1b"):
            return "failed"
        result["keys"].append("esc")
        await asyncio.sleep(DOUBAO_CANCEL_KEY_GAP_SEC)
        return "sent"

    async def _await_doubao_cancel_settled(
        self, sess: AgentSession, budget: float, had_card: bool, failed_baseline: int
    ) -> Tuple[str, str]:
        """Poll the screen until the turn is provably gone.

        Returns ("stopped"|"failed"|"process_exited"|"busy"|"card", evidence).

        The CLI's own receipt wins over every other signal: a `stop_failed: …` row means the cloud
        stop did not happen even when the `esc to interrupt` row is already gone. Only a receipt
        newer than `failed_baseline` (the count on the screen this action was decided on) counts:
        a row already there -- or one an earlier attempt drew -- proves nothing about this one and
        must not fail the attempt on its first tick.
        """
        deadline = time.monotonic() + max(0.0, float(budget))
        baseline = max(0, int(failed_baseline))
        state = "busy"
        while True:
            screen = await self._read_doubao_screen_off_loop(sess)
            if not sess.is_process_alive():
                # Honest: a dead local TUI does not prove the cloud turn it started has stopped.
                return "process_exited", "process_exited"
            if len(DOUBAO_CANCEL_FAILED_RE.findall(screen or "")) > baseline:
                return "failed", "stop_failed"
            if str(screen or "").strip():
                card = parse_doubao_prompt(screen)
                busy = _doubao_bottom_is_busy(screen)
                if card is None and not busy:
                    return "stopped", "card_closed" if had_card else "busy_row_gone"
                state = "card" if card is not None else "busy"
            if time.monotonic() >= deadline:
                return state, "still_busy" if state == "busy" else "card_open"
            await asyncio.sleep(DOUBAO_CANCEL_POLL_SEC)

    async def _run_doubao_cancel(self, sess: AgentSession, result: Dict[str, Any]) -> None:
        """The cancel itself (see `_cancel_doubao_turn`): read, act once, verify, escalate once."""
        screen = await self._read_doubao_screen_off_loop(sess)
        if not sess.is_process_alive():
            # It died between the caller's own check and this read: nothing was sent, and the
            # cloud turn it may have owned is no longer provable from here.
            result["state"], result["evidence"] = "process_exited", "process_exited"
            return
        if not screen.strip():
            result["evidence"] = "no_screen"
            return
        card = parse_doubao_prompt(screen)
        busy = _doubao_bottom_is_busy(screen)
        if card is None and not busy:
            # Idle: the parent/user ended a session that is not working on anything.
            result["evidence"] = "idle"
            return
        answered = self._doubao_approval_in_flight(sess)
        stop_idx = None if answered else doubao_stop_row_index(card)
        # The receipt baseline is the screen this action is decided on: only a `stop_failed:` row
        # that appears AFTER the key proves anything about this attempt.
        failed_baseline = len(DOUBAO_CANCEL_FAILED_RE.findall(screen))
        if stop_idx is not None:
            verdict = await self._doubao_cancel_card_action(sess, card, stop_idx, result)
            if verdict == "failed":
                result["state"] = "not_sent"
                result["evidence"] = "write_refused"
                return
        if not result["keys"]:
            # No usable stop row (or a response is already in flight): the footer's own Esc.
            if card is not None and answered:
                result["evidence"] = "approval_in_flight_esc"
            verdict = await self._doubao_cancel_esc_action(sess, result)
            if verdict == "failed":
                result["state"] = "not_sent"
                result["evidence"] = "write_refused"
                return
        had_card = card is not None
        state, evidence = await self._await_doubao_cancel_settled(
            sess, DOUBAO_CANCEL_SETTLE_SEC, had_card, failed_baseline
        )
        if state == "stopped":
            result["state"], result["evidence"] = "stopped", evidence
            return
        if state == "process_exited":
            # Nothing is left to escalate into, and the turn's fate is unknown: never "stopped".
            result["state"], result["evidence"] = "process_exited", evidence
            return
        if len(result["keys"]) >= DOUBAO_CANCEL_MAX_KEYS:
            result["state"] = "failed" if state == "failed" else "timeout"
            result["evidence"] = evidence
            return
        # One escalation: a card drawn while the first Esc was in flight gets its own stop row,
        # otherwise one more lone Esc. Never a second Enter on the same signature.
        screen = await self._read_doubao_screen_off_loop(sess)
        if not sess.is_process_alive():
            result["state"], result["evidence"] = "process_exited", "process_exited"
            return
        card_now = parse_doubao_prompt(screen)
        stop_now = None
        if card_now is not None and "enter" not in result["keys"] \
                and not self._doubao_approval_in_flight(sess):
            stop_now = doubao_stop_row_index(card_now)
        failed_baseline = len(DOUBAO_CANCEL_FAILED_RE.findall(screen))
        if stop_now is not None:
            verdict = await self._doubao_cancel_card_action(sess, card_now, stop_now, result)
            if verdict == "skip":
                # Only "nothing went out" falls back to Esc; a refused write is not retried blind.
                verdict = await self._doubao_cancel_esc_action(sess, result)
        else:
            verdict = await self._doubao_cancel_esc_action(sess, result)
        if verdict == "failed":
            # The primary action already put a key out: "nothing was sent" would be a lie, so the
            # state the first attempt earned is kept and only the evidence names this failure.
            result["state"] = "failed" if state == "failed" else "timeout"
            result["evidence"] = "escalation_write_refused"
            return
        state, evidence = await self._await_doubao_cancel_settled(
            sess, DOUBAO_CANCEL_ESCALATE_SETTLE_SEC, had_card or card_now is not None,
            failed_baseline,
        )
        if state == "stopped":
            result["state"], result["evidence"] = "stopped", evidence
        elif state == "process_exited":
            # The TUI died while the escalation was settling: the cloud turn is still unproven.
            result["state"], result["evidence"] = "process_exited", evidence
        elif state == "failed":
            result["state"], result["evidence"] = "failed", evidence
        else:
            # Still busy, or a card is still open, after the whole budget: the turn did not stop.
            result["state"], result["evidence"] = "timeout", evidence

    async def _cancel_doubao_turn(self, sess: AgentSession) -> Dict[str, Any]:
        """Interrupt the cloud turn a Doubao TUI client owns, before that client is killed.

        Why this exists: the Doubao CLI runs under `JobPolicy::ClientOnly`, so `kill` spares the
        shared `doubao.exe --type=service` daemon. The agent loop itself runs in the cloud and
        reaches local tools through that daemon, so the turn outlives the TUI -- and its next
        `ask_risky` permission card then waits inside Doubao for an approval no TUI is left to
        give. One cancel action goes out first; the caller kills afterwards, whatever happens here.

        The action: Enter on the card's own `Reject and stop` row (server-side
        `decide({decision: "reject_and_stop"})`, which also stops a turn whose `activeTurn` is
        already absent, e.g. a resumed stale card), else a lone `\\x1b` (`S.stop()`); at most one
        escalation, at most `DOUBAO_CANCEL_MAX_KEYS` actions, and `DOUBAO_CANCEL_TOTAL_MAX_SEC` caps
        the whole call. An idle session gets zero keystrokes.

        Returns `{"state", "keys", "elapsed_ms", "evidence"}`; `state` is `not_needed` (nothing to
        cancel, zero keys), `stopped` (the CLI proved the turn gone), `failed` (the CLI's
        `stop_failed` receipt), `timeout`, `process_exited` (the TUI died before the stop could be
        proved -- never read as `stopped`), `not_sent` (nothing was written) or `error`.
        """
        started = time.monotonic()
        result: Dict[str, Any] = {"state": "not_needed", "keys": [], "evidence": "", "elapsed_ms": 0}

        def finish() -> Dict[str, Any]:
            result["elapsed_ms"] = int(round((time.monotonic() - started) * 1000))
            return result

        if (sess.engine or "").strip().lower() != "doubao":
            result["evidence"] = "not_doubao"
            return finish()
        if not (sess.has_process and sess.is_process_alive()):
            # A recovery that already lost its process has no cloud turn left to stop.
            result["evidence"] = "no_process"
            return finish()
        session_id = str(sess.session_id or "")
        if session_id in self._doubao_cancel_inflight:
            result["evidence"] = "reentry"
            return finish()
        self._doubao_cancel_inflight.add(session_id)
        claim = self._tui_writer_queue(sess).claim("cancel")
        try:
            # One ceiling around the whole helper, the writer wait included: the claim timeout
            # bounds the wait itself, and the total cap bounds claim + cancel together.
            async with asyncio.timeout(DOUBAO_CANCEL_TOTAL_MAX_SEC):
                try:
                    await asyncio.wait_for(claim.wait_turn(), DOUBAO_CANCEL_CLAIM_TIMEOUT_SEC)
                except asyncio.TimeoutError:
                    # Another writer is typing startup text or a message: no key may interleave it.
                    result["state"] = "not_sent"
                    result["evidence"] = "writer_busy"
                    return finish()
                await self._run_doubao_cancel(sess, result)
        except (asyncio.TimeoutError, TimeoutError):
            result["state"] = "timeout"
            result["evidence"] = "total_budget"
        except Exception:
            logger.exception("[%s] doubao cancel failed; the kill runs anyway", session_id)
            result["state"] = "error"
            result["evidence"] = "exception"
        finally:
            claim.release()
            self._doubao_cancel_inflight.discard(session_id)
        return finish()

    async def _doubao_await_clear(
        self, sess: AgentSession, inter: Dict[str, Any], timeout: float = 0.6
    ) -> bool:
        """Post-send proof: THE card that was answered left the screen.

        The session's pending interaction is compared by identity: a card the user replaced while
        the CLI was closing the old one is a different dict, and this answer is done either way —
        the replacement's own metadata is never touched.
        """
        deadline = time.monotonic() + timeout
        while True:
            await asyncio.sleep(0.15)
            if sess.pending_interaction is not inter:
                return True
            await self._refresh_doubao_prompt_state(sess)
            if sess.pending_interaction is not inter:
                return True
            if time.monotonic() >= deadline:
                return False

    async def _answer_doubao_interaction(
        self,
        sess: AgentSession,
        inter: Dict[str, Any],
        meta: Dict[str, Any],
        decision: str,
        approval_action: Optional[str],
        chosen_index: Optional[int],
        chosen_label: str,
        custom_input: Optional[str],
        explicit_option_index: Optional[int] = None,
    ) -> tuple:
        """Answer one Doubao Ink card, verified live (bundle 2.37.2, module 5501).

        Ink ignores keys for 400 ms after painting a card, digits are a no-op on the real cards,
        and Enter confirms whatever row the cursor sits on. So: re-read the card, wait out the
        guard, move the cursor with relative arrows, prove the cursor arrived, and only then press
        Enter (confirmation card) or Enter + `Ctrl+S` (question card). `Always allow` persists a
        global allow rule and is never auto-selected. A card that changed or closed sends nothing.

        The caller has already claimed the card (`response_state="sending"`). If anything fails
        before the first confirming keystroke (`\\r`, `\\x13`, `\\x1b`), the claim is released so the
        parent can retry cleanly; once a key went out the state stays `sent`.
        """
        signature = str(meta.get("prompt_signature") or "")
        try:
            if not signature:
                raise ValueError("豆包卡片缺少签名；未发送按键")
            parsed = await self._read_doubao_card_if_retry(sess, signature)
            if parsed is None:
                raise ValueError("豆包卡片已关闭或变化；未发送按键")
            created = float(inter.get("created_at") or 0.0)
            remaining = DOUBAO_PROMPT_KEY_GUARD_SEC - (time.time() - created) if created else 0.0
            if remaining > 0:
                await asyncio.sleep(remaining)
                parsed = self._read_doubao_card_if(sess, signature)
                if parsed is None:
                    raise ValueError("豆包卡片在输入保护期内已关闭或变化；未发送按键")
            notes: List[str] = []
            text = _doubao_text_answer(custom_input)
            return await self._answer_doubao_card(
                sess, inter, meta, signature, parsed, decision, approval_action,
                chosen_index, chosen_label, text, explicit_option_index, notes,
            )
        except BaseException:
            if meta.get("response_state") == "sending":
                meta.pop("response_state", None)
            raise

    async def _answer_doubao_card(
        self,
        sess: AgentSession,
        inter: Dict[str, Any],
        meta: Dict[str, Any],
        signature: str,
        parsed: Dict[str, Any],
        decision: str,
        approval_action: Optional[str],
        chosen_index: Optional[int],
        chosen_label: str,
        text: str,
        explicit_option_index: Optional[int],
        notes: List[str],
    ) -> tuple:
        if parsed.get("kind") == "approval_request":
            options = list(parsed.get("options") or [])
            actions = list(parsed.get("option_actions") or [])
            if len(actions) != len(options):
                actions = [classify_doubao_option(label) for label in options]

            def index_of(action: str) -> Optional[int]:
                for i, act in enumerate(actions):
                    if act == action:
                        return i + 1
                return None

            target: Optional[int] = (
                chosen_index if isinstance(chosen_index, int) and 1 <= chosen_index <= len(options) else None
            )
            if target is not None and actions[target - 1] == "persist":
                notes.append(
                    "豆包的「Always allow / 允许所有」会写入全局账号授权，绝不自动选择；"
                    "本次按「允许一次」处理"
                )
                target = None
                approval_action = "approve_once"
            if target is not None:
                approval_action = actions[target - 1]
                chosen_label = options[target - 1]
            if target is None:
                if approval_action == "approve_session":
                    target = index_of("approve_session")
                    if target is None:
                        target = index_of("approve_once")
                        approval_action = "approve_once"
                        notes.append("豆包卡片没有「允许类似操作」选项，已降级为「允许一次」")
                    else:
                        notes.append("豆包的「允许类似操作」覆盖同类操作，并不等于允许所有操作")
                elif approval_action == "deny_feedback":
                    target = index_of("deny_feedback") or index_of("deny")
                    notes.append(
                        "豆包确认卡不接受内联拒绝反馈；已选择拒绝，反馈请另用 send_to_subagent 发送"
                    )
                elif approval_action == "deny":
                    target = index_of("deny") or index_of("deny_feedback")
                elif approval_action == "approve_once":
                    target = index_of("approve_once")
                    if target is None:
                        raise ValueError("当前豆包确认卡没有可用的允许选项；未发送按键")
            if target is None:
                # No Reject row (or a deny the card cannot express): the footer's own Esc stops it.
                meta["response_state"] = "sent"
                sess.write_input("\x1b")
                chosen_label = "Esc"
                return await self._finish_doubao_answer(
                    sess, inter, notes, "Doubao confirmation Esc (deny)", None, chosen_label,
                    approval_action,
                )
            chosen_label = options[target - 1]
            approval_action = actions[target - 1]
            await self._navigate_doubao_cursor(sess, signature, target)
            meta["response_state"] = "sent"
            sess.write_input("\r")
            trace = f"Doubao confirmation cursor -> {chosen_label} + Enter"
            return await self._finish_doubao_answer(
                sess, inter, notes, trace, target, chosen_label, approval_action
            )

        # ── Question card (`ask`): radio/checkbox rows + Submit/Skip actions, Ctrl+S submits ──
        nav_rows = list(parsed.get("nav_rows") or [])
        if not nav_rows:
            raise ValueError("豆包问题卡片没有可读的行；未发送按键")
        if explicit_option_index is not None and not (
            1 <= int(explicit_option_index) <= len(nav_rows)
        ):
            # Never fall back to row 1: that would answer a question nobody chose.
            raise ValueError(f"option_index 超出范围：可选 1..{len(nav_rows)}")
        denied = decision in APPROVAL_DENY_DECISIONS or decision in ("skip", "cancel")
        if denied:
            # A deny answers the card itself (Esc/Skip), never the `Other:` text row.
            if text:
                notes.append("decision 为拒绝/跳过：custom_input 未发送")
            return await self._doubao_skip_question(sess, inter, meta, parsed, signature, notes)
        if parsed.get("multi_question"):
            raise ValueError(
                "豆包多问题/混合卡片暂不支持自动填写，请在终端直接回答或发送 deny 跳过"
            )

        target = int(explicit_option_index) if explicit_option_index is not None else None
        if target is None and text:
            # `custom_input` alone answers the card's own text row (`Other:` / `Answer:`).
            target = next(
                (i + 1 for i, row in enumerate(nav_rows) if row.get("kind") == "text"), None
            )
            if target is not None:
                return await self._doubao_type_answer(
                    sess, inter, meta, signature, notes, target, text
                )
        if target is None and isinstance(chosen_index, int) and 1 <= chosen_index <= len(nav_rows):
            target = chosen_index
        if target is None and chosen_label:
            low = str(chosen_label).strip().lower()
            target = next(
                (
                    i + 1
                    for i, row in enumerate(nav_rows)
                    if str(row.get("label") or "").strip().lower() == low
                ),
                None,
            )
        if target is None:
            raise ValueError("豆包问题卡片没有可选的答案行；未发送按键")
        row = nav_rows[target - 1]
        label = str(row.get("label") or "")
        if row.get("kind") == "text":
            if not text:
                raise ValueError("选择 Other 选项时必须提供 custom_input")
            return await self._doubao_type_answer(
                sess, inter, meta, signature, notes, target, text
            )
        if row.get("kind") == "option" and text:
            notes.append("custom_input 已忽略：所选的是选项而不是文本行")
        if row.get("kind") == "option":
            return await self._doubao_select_option(
                sess, inter, meta, signature, notes, parsed, target, label
            )
        # An action row (`Submit` / `Skip` / `Reject and stop`): Enter runs it, no Ctrl+S.
        await self._navigate_doubao_cursor(sess, signature, target)
        meta["response_state"] = "sent"
        sess.write_input("\r")
        return await self._finish_doubao_answer(
            sess, inter, notes, f"Doubao question action {target} ({label}) + Enter",
            target, label, None,
        )

    async def _doubao_skip_question(
        self,
        sess: AgentSession,
        inter: Dict[str, Any],
        meta: Dict[str, Any],
        parsed: Dict[str, Any],
        signature: str,
        notes: List[str],
    ) -> tuple:
        """Reject a question card: Esc when the footer's Esc skips, else the card's own Skip row."""
        esc_action = str(parsed.get("esc_action") or "")
        nav_rows = list(parsed.get("nav_rows") or [])
        skip_index = next(
            (i + 1 for i, row in enumerate(nav_rows) if row.get("decision") == "skip"), None
        )
        if esc_action != "skip" and skip_index is not None:
            await self._navigate_doubao_cursor(sess, signature, skip_index)
            meta["response_state"] = "sent"
            sess.write_input("\r")
            return await self._finish_doubao_answer(
                sess, inter, notes, "Doubao question cursor -> Skip + Enter", skip_index, "Skip", None
            )
        meta["response_state"] = "sent"
        sess.write_input("\x1b")
        return await self._finish_doubao_answer(
            sess, inter, notes, f"Doubao question Esc ({esc_action or 'stop'})", None,
            f"Esc {esc_action}".strip(), None,
        )

    async def _doubao_type_answer(
        self,
        sess: AgentSession,
        inter: Dict[str, Any],
        meta: Dict[str, Any],
        signature: str,
        notes: List[str],
        target: int,
        text: str,
    ) -> tuple:
        """Type into the card's `Other:`/`Answer:` row and submit it with Ctrl+S.

        `Ctrl+U` is the renderer's own clear (`i.ctrl && "u" === t → a.replace(0, a.chars.length)`),
        so a row that already carries text (`Other: old`) is emptied before the new text, never
        appended to. The card is re-read after typing and again just before `Ctrl+S`.
        """
        await self._navigate_doubao_cursor(sess, signature, target)
        if self._read_doubao_card_if(sess, signature) is None:
            raise ValueError("豆包卡片在填写期间已关闭或变化；未发送文本")
        sess.write_input("\x15")
        await asyncio.sleep(DOUBAO_ARROW_STEP_DELAY_SEC)
        sess.write_input(text)
        await asyncio.sleep(DOUBAO_ARROW_STEP_DELAY_SEC)
        if self._read_doubao_card_if(sess, signature) is None:
            raise ValueError("豆包卡片在提交前已关闭或变化；未发送 Ctrl+S")
        meta["response_state"] = "sent"
        sess.write_input("\x13")
        return await self._finish_doubao_answer(
            sess, inter, notes, f"Doubao question text {text!r} + Ctrl+S", target, text, None
        )

    async def _doubao_select_option(
        self,
        sess: AgentSession,
        inter: Dict[str, Any],
        meta: Dict[str, Any],
        signature: str,
        notes: List[str],
        parsed: Dict[str, Any],
        target: int,
        label: str,
    ) -> tuple:
        """Select one radio/checkbox row, prove it is checked, then submit with Ctrl+S."""
        checked_before = [int(i) for i in parsed.get("checked_indices") or []]
        await self._navigate_doubao_cursor(sess, signature, target)
        already = bool(parsed.get("multi_select")) and target in checked_before
        if already:
            # The row is checked: a second Enter would toggle the choice OFF on a multi-select.
            if self._read_doubao_card_if(sess, signature) is None:
                raise ValueError("豆包卡片在选择期间已关闭或变化；未发送 Ctrl+S")
            meta["response_state"] = "sent"
            sess.write_input("\x13")
            return await self._finish_doubao_answer(
                sess, inter, notes,
                f"Doubao question option {target} ({label}) already checked + Ctrl+S",
                target, label, None,
            )
        meta["response_state"] = "sent"
        await self._doubao_press_option(sess, signature, target)
        if self._read_doubao_card_if(sess, signature) is None:
            # The card left the screen while the row was being selected: nothing is left to submit.
            return await self._finish_doubao_answer(
                sess, inter, notes, f"Doubao question option {target} ({label}) + Enter",
                target, label, None,
            )
        sess.write_input("\x13")
        return await self._finish_doubao_answer(
            sess, inter, notes, f"Doubao question option {target} ({label}) + Enter + Ctrl+S",
            target, label, None,
        )

    async def _doubao_press_option(
        self, sess: AgentSession, signature: str, target: int
    ) -> None:
        """Enter on one option row, proved by the row's own checked mark (retried once if dropped).

        Enter either selects the row or, on a multi-select card, toggles it — so a second press is
        only ever sent while the row is still provably unchecked.
        """
        for _attempt in range(2):
            sess.write_input("\r")
            deadline = time.monotonic() + 0.35
            while True:
                live = self._read_doubao_card_if(sess, signature)
                if live is None:
                    return
                if target in [int(i) for i in live.get("checked_indices") or []]:
                    return
                if time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.05)
        raise ValueError("豆包卡片没有确认选项已选中；未发送 Ctrl+S")

    async def _read_doubao_card_if_retry(self, sess: AgentSession, signature: str) -> Optional[Dict[str, Any]]:
        """The registered card, retried once after 0.15 s in case the read caught a mid-redraw."""
        parsed = self._read_doubao_card_if(sess, signature)
        if parsed is None:
            await asyncio.sleep(0.15)
            parsed = self._read_doubao_card_if(sess, signature)
        return parsed

    async def _finish_doubao_answer(
        self,
        sess: AgentSession,
        inter: Dict[str, Any],
        notes: List[str],
        trace: str,
        chosen_index: Optional[int],
        chosen_label: str,
        approval_action: Optional[str],
    ) -> tuple:
        rid = str(inter.get("request_id") or "")
        cleared = await self._doubao_await_clear(sess, inter)
        if cleared:
            # Either the CLI closed the card, or the user replaced it with a new one: this answer
            # is done. The replacement (if any) keeps its own metadata, untouched.
            sess._doubao_unconfirmed_since.pop(rid, None)
            return trace, notes, "confirmed", chosen_index, chosen_label, approval_action
        if sess.pending_interaction is inter:
            meta = inter.get("metadata")
            if not isinstance(meta, dict):
                meta = {}
                inter["metadata"] = meta
            meta["response_state"] = "unconfirmed"
            sess._doubao_unconfirmed_since[rid] = time.monotonic()
            notes.append("输入已送达，豆包卡片关闭确认将由后台轮询完成；不会自动重发")
        return trace, notes, "unconfirmed", chosen_index, chosen_label, approval_action

    async def _deliver_deny_feedback(self, session_id: str, text: str) -> None:
        """D7 (agy, claude, codex): the feedback of a deny, typed as the next message once the prompt
        has closed.

        A new interaction pending by then would take the text as its own answer (a deny), so the
        feedback is dropped instead, and the drop is recorded. A dropped codex feedback also ends the
        hold on its abort, so the turn ends now instead of after CODEX_DENY_FEEDBACK_HOLD_SEC."""
        sess = self.sessions.get(session_id)
        if sess is None or not sess.is_process_alive():
            return
        if sess.pending_interaction is not None:
            sess._codex_abort_hold_until = 0.0
            logger.warning("[%s] deny feedback not typed: a new interaction is pending", session_id)
            await self._add_transcript_message(
                session_id, sess.step_count,
                f"[Parent deny feedback NOT delivered: a new interaction was pending] {text}",
                source="parent_approval_proxy",
            )
            return
        await self.deliver_parent_message(session_id, text, also_write_pty=True)

    @logical_write
    async def respond_to_interaction(
        self,
        session_id: str,
        decision: Optional[str] = None,
        option_index: Optional[int] = None,
        custom_input: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Executes the Parent Agent's approval decision (`approve`, `approve_session`, `deny`) or
        multi-choice selection (`option_index` 1-based, or `custom_input`) using the exact protocol
        verified for each CLI engine (`kimi`, `omp`, `codex`, `agy`, `claude`, `doubao`).
        """
        sess = self.sessions.get(session_id)
        if not sess:
            raise ValueError(f"Active session '{session_id}' not found.")

        # request_id is the idempotency key for approvals/questions.  A retried deny or answer
        # returns the original compact outcome and never writes another native key.
        if request_id and request_id in getattr(sess, "_responded_request_ids", {}):
            return dict(sess._responded_request_ids[request_id], idempotent=True)

        eng = (sess.engine or self._infer_engine(sess.profile_id, {})).lower()
        await self.poll_tui_screen_interactions_once(sess)
        inter = sess.pending_interaction or {}
        if not inter:
            raise ValueError("没有待处理的审批或选择请求；未发送按键")
        if request_id and request_id not in self._interaction_ids(inter):
            raise ValueError("request_id 已过期或不匹配当前请求；未发送按键")
        if (inter.get("metadata") or {}).get("response_state") in APPROVAL_ANSWERED_STATES:
            raise ValueError("该请求已发送回应，正在等待原生确认；不会重复发送按键")
        target_qid = request_id or inter.get("request_id") or sess.pending_question_id
        q_entry = self.pending_questions.get(target_qid) if target_qid else None
        if not inter and q_entry and q_entry.get("interaction"):
            inter = q_entry["interaction"]

        kind = inter.get("kind") or "approval_request"
        options: List[str] = list(inter.get("options") or [])
        meta: Dict[str, Any] = dict(inter.get("metadata") or (q_entry or {}))

        dec_norm = (decision or "").strip().lower().replace(" ", "_")
        chosen_idx_1based: Optional[int] = option_index
        chosen_label: str = ""
        # D7: an approval prompt of a TUI engine is answered by what the choice does (approve once,
        # approve for the session, deny, deny with feedback), mapped to that engine's own keys.
        approval_action: Optional[str] = None
        requested_approval_action: Optional[str] = None
        notes: List[str] = []
        if kind == "approval_request" and eng in ("kimi", "omp", "codex", "claude", "agy", "doubao"):
            approval_action, chosen_label, chosen_idx_1based = self._resolve_approval_choice(
                dec_norm, option_index, custom_input, options, meta.get("option_actions")
            )
            requested_approval_action = approval_action

        # Map semantic decision or custom_input matching onto 1-based option_index
        if approval_action is not None:
            pass
        elif chosen_idx_1based is None:
            if dec_norm in ("1", "2", "3", "4", "5", "6", "7", "8", "9"):
                chosen_idx_1based = int(dec_norm)
            elif custom_input and options:
                ci_clean = custom_input.strip().lower()
                for idx, opt_txt in enumerate(options):
                    if ci_clean == opt_txt.strip().lower() or ci_clean in opt_txt.strip().lower():
                        chosen_idx_1based = idx + 1
                        break

        if approval_action is None and chosen_idx_1based is None and dec_norm:
            if dec_norm in ("approve", "allow", "allow_once", "yes", "y", "ok", "accept"):
                chosen_idx_1based = 1
            elif dec_norm in ("approve_session", "allow_session", "always", "a", "session"):
                chosen_idx_1based = 2 if len(options) >= 2 else 1
            elif dec_norm in ("deny", "reject", "no", "n", "cancel"):
                # Find option containing Reject / Deny / No, otherwise 3 or last
                deny_idx = None
                for idx, opt_txt in enumerate(options):
                    if any(w in opt_txt.lower() for w in ("reject", "deny", "no,", "no ")):
                        deny_idx = idx + 1
                        break
                chosen_idx_1based = deny_idx or (3 if len(options) >= 3 else max(1, len(options)))

        if approval_action is not None:
            pass
        elif chosen_idx_1based is not None and 1 <= chosen_idx_1based <= len(options):
            chosen_label = options[chosen_idx_1based - 1]
        elif custom_input:
            chosen_label = custom_input.strip()
        elif dec_norm:
            chosen_label = dec_norm
        else:
            chosen_idx_1based = 1
            chosen_label = options[0] if options else "Approve once"

        action_trace = ""
        delivered = False
        response_state = "sent"

        try:
            loop = asyncio.get_running_loop()
        except Exception:
            loop = None

        # ── Engine 1: Kimi CLI (`ApprovalPanelComponent` & `QuestionDialogComponent`) ──────────
        if eng == "kimi":
            if kind == "approval_request":
                # In Kimi ApprovalPanelComponent:
                # 1 = Approve once, 2 = Approve for this session, 3 = Reject, 4 = Reject with feedback
                feedback = _one_line(custom_input)
                if approval_action == "deny_feedback":
                    self._write_keys_scheduled(sess, loop, [(0.0, "4"), (0.25, feedback + "\r")])
                    action_trace = f"Kimi ApprovalPanel key '4' + feedback {feedback!r}"
                else:
                    key_num = {"approve_once": "1", "approve_session": "2", "deny": "3"}[approval_action]
                    sess.write_input(key_num)
                    action_trace = f"Kimi ApprovalPanel key {key_num!r} ({chosen_label})"
                    if approval_action == "approve_session":
                        notes.append(
                            "kimi 的「本会话允许」对危险命令不生效，Bash 也只记住完全相同的命令文本：同类操作下次仍会询问"
                        )
                delivered = True
            else:
                # In Kimi QuestionDialogComponent:
                # Single-select: pressing number key 1..N selects option AND advances to Submit tab!
                # Then sending "\r" after 250ms triggers executeSubmitAction(0) ("Submit").
                raw_opts_count = int(meta.get("raw_options_count") or len(options) or 2)
                is_multi = bool(meta.get("multi_select", False))
                if custom_input and (chosen_idx_1based is None or chosen_idx_1based > raw_opts_count):
                    other_key = str(raw_opts_count + 1)
                    sess.write_input(other_key)
                    if loop:
                        loop.call_later(0.25, sess.write_input, custom_input.strip() + "\r")
                        loop.call_later(0.55, sess.write_input, "\r")
                    else:
                        time.sleep(0.25)
                        sess.write_input(custom_input.strip() + "\r")
                        time.sleep(0.25)
                        sess.write_input("\r")
                    action_trace = f"Kimi QuestionDialog Other key {other_key!r} + text {custom_input.strip()!r} + Submit('\\r')"
                else:
                    key_num = str(chosen_idx_1based or 1)
                    sess.write_input(key_num)
                    if is_multi:
                        # In multi-select, Tab advances to Submit tab, then Enter submits
                        if loop:
                            loop.call_later(0.2, sess.write_input, "\t")
                            loop.call_later(0.45, sess.write_input, "\r")
                        else:
                            time.sleep(0.2)
                            sess.write_input("\t")
                            time.sleep(0.25)
                            sess.write_input("\r")
                    else:
                        if loop:
                            loop.call_later(0.25, sess.write_input, "\r")
                        else:
                            time.sleep(0.25)
                            sess.write_input("\r")
                    action_trace = f"Kimi QuestionDialog option key {key_num!r} ({chosen_label}) + Submit('\\r')"
                delivered = True

        # ── Engine 2: OMP (`ask` tool selector `class qR` & `showHookConfirm`) ────────────────
        elif eng == "omp" and kind == "approval_request":
            action_trace, note = self._answer_omp_approval(sess, loop, inter, meta, approval_action, custom_input)
            if note:
                notes.append(note)
                if approval_action == "approve_session":
                    approval_action = "approve_once"
            delivered = True

        elif eng == "omp":
            raw_opts_count = int(meta.get("raw_options_count") or max(1, len(options) - 1))
            clamp_ups = "\x1b[A" * (len(options) + 4)
            if custom_input and (chosen_idx_1based is None or "other" in chosen_label.lower()):
                # "Other (type your own)" is at 0-based index `raw_opts_count`
                downs = "\x1b[B" * raw_opts_count
                sess.write_input(clamp_ups)
                if loop:
                    loop.call_later(0.15, sess.write_input, downs + "\r")
                    loop.call_later(0.45, sess.write_input, custom_input.strip() + "\r")
                else:
                    time.sleep(0.15)
                    sess.write_input(downs + "\r")
                    time.sleep(0.25)
                    sess.write_input(custom_input.strip() + "\r")
                action_trace = f"OMP selector clamp_top + {raw_opts_count}xDown (Other) + text {custom_input.strip()!r}"
            else:
                target_0_idx = max(0, (chosen_idx_1based or 1) - 1)
                downs = "\x1b[B" * target_0_idx
                sess.write_input(clamp_ups)
                if loop:
                    loop.call_later(0.15, sess.write_input, downs + "\r")
                else:
                    time.sleep(0.15)
                    sess.write_input(downs + "\r")
                action_trace = f"OMP selector clamp_top + {target_0_idx}xDown + '\\r' ({chosen_label})"
            delivered = True

        # ── Engine 3: Codex CLI (Approval modal & `request_user_input_async`) ─────────────────
        elif eng == "codex":
            if kind == "approval_request":
                feedback = _one_line(custom_input)
                if meta.get("codex_prompt") == "trust":
                    parsed = parse_codex_trust_prompt(
                        sess.read_screen(max_lines=max(38, sess.rows)).text
                    )
                    if parsed is None:
                        raise ValueError("Codex 信任页已关闭或变化；未发送按键")
                    if approval_action in ("deny", "deny_feedback"):
                        sess.write_input("\x1b")
                        action_trace = "Codex trust page Esc (Back to Agent Command Center)"
                        if feedback:
                            notes.append("信任页没有拒绝反馈输入；只发送了 Esc")
                    else:
                        sess.write_input("\r")
                        action_trace = f"Codex trust page Enter ({chosen_label or 'Trust and continue'})"
                    sess.trust_auto_dismiss_exhausted = False
                    delivered = True
                elif meta.get("codex_prompt") == "mcp":
                    parsed = parse_codex_approval_prompt(sess.read_screen(max_lines=max(38, sess.rows)).text)
                    if not parsed or self._codex_mcp_identity(parsed) != tuple(meta.get("prompt_identity") or ()):
                        raise ValueError("Codex MCP 审批弹窗已变化或关闭；未发送按键")
                    wanted = "deny" if approval_action in ("deny", "deny_feedback") else "approve_once"
                    choices = list(meta.get("option_actions") or [])
                    if wanted not in choices:
                        raise ValueError("当前 Codex MCP 弹窗没有对应选项；未发送按键")
                    idx = choices.index(wanted)
                    chosen_idx_1based, chosen_label = idx + 1, options[idx]
                    if approval_action == "approve_session":
                        notes.append("当前 MCP 弹窗没有会话放行选项，本次仅批准一次")
                    approval_action = wanted
                    meta["response_state"] = "sent"
                    inter["metadata"] = meta
                    sess.write_input("\x1b[A" * len(options) + "\x1b[B" * idx + "\r")
                    action_trace = f"Codex MCP selector option {idx + 1} + Enter"
                    # Make one immediate, non-waiting reconciliation pass.  Any later native
                    # confirmation is observed by the watcher and surfaced by HTTP poll.
                    await self._refresh_codex_mcp_response(sess)
                    response_state = "confirmed" if meta.get("response_state") == "confirmed" else "unconfirmed"
                    meta["response_state"] = response_state
                    if response_state == "unconfirmed":
                        notes.append("输入已送达，原生审批确认将由 HTTP poll 返回；不会自动重发")
                    if feedback:
                        notes.append("MCP Cancel 不支持拒绝反馈输入；未向终端追加反馈")
                elif approval_action in ("deny", "deny_feedback"):
                    # `n` aborts the codex turn. The feedback goes in afterwards as the next message
                    # through the checked submit (below): typed raw with Enter 0.25 s after `n`, it
                    # stayed in the composer unsent (2026-11-12, codex-5eaf74c6 / codex-aeb2403d).
                    if approval_action == "deny_feedback":
                        # The rollout watcher holds the abort for that message instead of ending the turn.
                        sess._codex_abort_hold_until = time.monotonic() + CODEX_DENY_FEEDBACK_HOLD_SEC
                    self._write_keys_scheduled(sess, loop, [(0.0, "n")])
                    action_trace = "Codex approval key 'n' (Reject)" + (
                        f" + feedback as next message {feedback!r}" if approval_action == "deny_feedback" else ""
                    )
                elif approval_action == "approve_session" and meta.get("codex_session_key") == "p":
                    # Round 2 (owner): a command prompt's "don't ask again" is p, read from the
                    # screen. codex writes a permanent allow rule for the command prefix.
                    sess.write_input("p")
                    action_trace = "Codex approval key 'p' (don't ask again for this command prefix; permanent)"
                    notes.append(
                        "已发送 p：永久放行。codex 已把这个命令前缀的放行规则写入 "
                        "~/.codex/rules/default.rules，之后所有 codex 会话（包括你自己用的 codex）都不再询问；"
                        "要撤销请删除该文件里对应的规则"
                    )
                elif approval_action == "approve_session" and (
                    meta.get("codex_session_key") == "a"
                    # a record registered before round 2 carries only the prompt kind
                    or ("codex_session_key" not in meta and meta.get("codex_prompt") == "edit")
                ):
                    sess.write_input("a")
                    action_trace = "Codex approval key 'a' (don't ask again for these files)"
                else:
                    sess.write_input("y")
                    action_trace = "Codex approval key 'y' (Approve once)"
                    if approval_action == "approve_session":
                        approval_action = "approve_once"
                        notes.append(
                            "这个 codex 提示上没有读到「不再询问」选项：本次只允许了一次"
                        )
                delivered = True
            else:
                # For Codex `request_user_input_async` / question prompt:
                reply_txt = custom_input.strip() if custom_input else chosen_label
                sess.write_input(reply_txt)
                if loop:
                    loop.call_later(0.25, sess.write_input, "\r")
                else:
                    time.sleep(0.25)
                    sess.write_input("\r")
                action_trace = f"Codex question reply {reply_txt!r} + '\\r'"
                delivered = True

        # ── Engine 4: AGY CLI (Permission prompt & `ask_question` selector) ───────────────────
        elif eng == "agy":
            if kind == "approval_request":
                action_trace, note = self._answer_agy_approval(
                    sess, loop, meta, approval_action, chosen_label, custom_input
                )
                if note:
                    notes.append(note)
                    if approval_action == "approve_session":
                        approval_action = "approve_once"
                delivered = True
            else:
                clamp_ups = "\x1b[A" * (len(options) + 3)
                if custom_input and not option_index:
                    # Select 'Other' at bottom of options list
                    downs = "\x1b[B" * len(options)
                    sess.write_input(clamp_ups)
                    if loop:
                        loop.call_later(0.15, sess.write_input, downs + "\r")
                        loop.call_later(0.4, sess.write_input, custom_input.strip() + "\r")
                    else:
                        time.sleep(0.15)
                        sess.write_input(downs + "\r")
                        time.sleep(0.25)
                        sess.write_input(custom_input.strip() + "\r")
                    action_trace = f"AGY ask_question Other + {custom_input.strip()!r}"
                else:
                    target_0_idx = max(0, (chosen_idx_1based or 1) - 1)
                    downs = "\x1b[B" * target_0_idx
                    sess.write_input(clamp_ups)
                    if loop:
                        loop.call_later(0.15, sess.write_input, downs + "\r")
                    else:
                        time.sleep(0.15)
                        sess.write_input(downs + "\r")
                    action_trace = f"AGY ask_question clamp_top + {target_0_idx}xDown + '\\r' ({chosen_label})"
                delivered = True

        # ── Engine 5: Claude Code CLI (Permission prompt & `AskUserQuestion` selector) ──────
        elif eng == "claude":
            if kind == "approval_request":
                action_trace, note, downgraded = self._answer_claude_approval(
                    sess, loop, meta, approval_action, chosen_label, custom_input
                )
                if note:
                    notes.append(note)
                if downgraded and approval_action == "approve_session":
                    approval_action = "approve_once"
                delivered = True
            else:
                raw_opts_count = int(meta.get("raw_options_count") or max(1, len(options) - 1))
                if custom_input and (chosen_idx_1based is None or chosen_idx_1based > raw_opts_count):
                    other_key = str(raw_opts_count + 1)
                    steps = [(0.0, other_key), (0.2, custom_input.strip() + "\r")]
                    self._write_keys_scheduled(sess, loop, steps)
                    action_trace = f"Claude AskUserQuestion Other key {other_key!r} + {custom_input.strip()!r}"
                else:
                    key_num = str(chosen_idx_1based or 1)
                    self._write_keys_scheduled(sess, loop, [(0.0, key_num), (0.2, "\r")])
                    action_trace = f"Claude AskUserQuestion option key {key_num!r} ({chosen_label}) + '\\r'"
                delivered = True

        # ── Engine 6: Doubao CLI Ink cards (confirm / ask, module 5501 of the bundle) ────────
        elif eng == "doubao":
            # Ink drops keys for 400 ms after paint, digits are a no-op on real cards, and Enter
            # confirms the highlighted row: keys are only sent after the live card was re-read,
            # the target row was reached (cursor verified), and the card identity matched.
            # The claim is the check-and-write of one uninterrupted step of the event loop, so two
            # concurrent calls can never both send keys.
            meta = self._claim_doubao_send(inter)
            action_trace, doubao_notes, response_state, chosen_idx_1based, chosen_label, approval_action = (
                await self._answer_doubao_interaction(
                    sess, inter, meta, decision=dec_norm, approval_action=approval_action,
                    chosen_index=chosen_idx_1based, chosen_label=chosen_label, custom_input=custom_input,
                    explicit_option_index=option_index,
                )
            )
            notes.extend(doubao_notes)
            delivered = True

        # ── Generic / Fallback TUI ─────────────────────────────────
        else:
            if q_entry and not q_entry.get("answered"):
                q_entry["answered"] = True
                q_entry["answer"] = chosen_label
                self.db.on_accept(q_entry["event"].set)
            sess.write_input(chosen_label)
            if loop:
                loop.call_later(0.25, sess.write_input, "\r")
            else:
                sess.write_input("\r")
            action_trace = f"Generic PTY write {chosen_label!r} + '\\r'"
            delivered = True

        # Mark pending question/interaction as resolved
        self.parent_messages.setdefault(session_id, []).append({
            "id": f"pmsg-{uuid.uuid4().hex[:8]}",
            "session_id": session_id,
            "timestamp": round(time.time(), 3),
            "content": custom_input.strip() if custom_input and custom_input.strip() else chosen_label,
            "resolved_question_id": target_qid,
            "read_by_worker": bool(delivered),
        })
        if response_state != "unconfirmed":
            await self.clear_pending_interaction(sess, target_qid)
        sess.current_activity = ("Awaiting native approval confirmation" if response_state == "unconfirmed"
                                 else f"Parent responded ({chosen_label[:50]})")
        await self._add_transcript_message(
            session_id,
            sess.step_count,
            f"[Parent Delegated Response -> {chosen_label}] ({action_trace})",
            source="parent_approval_proxy",
        )
        await self._record_tui_injection(
            sess,
            {
                "at": round(time.time(), 3),
                "ok": bool(delivered),
                "reason": f"interaction_{kind}",
                "attempts": 1,
                "mode": "interaction_response",
                "label": "未确认" if response_state == "unconfirmed" else ("成功" if delivered else "失败"),
            },
        )
        await self.persist_session(sess, final=True)

        if eng in ("agy", "claude", "codex") and approval_action == "deny_feedback" and (custom_input or "").strip():
            # D7: agy, claude and codex end the turn on a deny; the feedback goes in as the next message
            # once the composer is back (after the interaction above is cleared, never into the prompt).
            feedback_text = (custom_input or "").strip()
            if loop is not None:
                loop.call_later(AGY_DENY_FEEDBACK_DELAY_SEC, lambda: self._schedule(self._deliver_deny_feedback(session_id, feedback_text)))
            else:
                await asyncio.sleep(AGY_DENY_FEEDBACK_DELAY_SEC)
                await self._deliver_deny_feedback(session_id, feedback_text)

        response = {
            "ok": True,
            "delivered": delivered,
            "response_state": response_state,
            "session_id": session_id,
            "engine": eng,
            "resolved_request_id": target_qid,
            "interaction_kind": kind,
            "chosen_option_index": chosen_idx_1based,
            "chosen_label": chosen_label,
            "approval_action": approval_action,
            **(
                {"requested_approval_action": requested_approval_action}
                if requested_approval_action and requested_approval_action != approval_action
                else {}
            ),
            "action_trace": action_trace,
            "notes": notes,
        }
        if target_qid:
            sess._responded_request_ids[target_qid] = dict(response)
        return response

    def begin_new_turn(self, session: AgentSession, status: Optional[str] = None) -> None:
        """T1/D2: a message to a completed session (or a resume) starts a new turn.

        This is the one definition of the decision "the previous final reply is kept until the new
        turn overwrites it". Both paths call it: a live follow-up from deliver_parent_message and
        both resume paths (§5.3), right after db.reset_session_after_resume. The answer and its
        source stay in place, and the flag marks them as belonging to the ended turn:
        set_final_response lets the new turn's first source replace them whatever its rank. The
        priority table still governs the rest of that turn. completion_reported restarts with the
        turn, so a later exit is judged on this turn's evidence.
        """
        session._turn_completion_emitted = False
        session.turn_id = f"turn-{uuid.uuid4().hex[:12]}"
        # P0-1: a new turn has submitted nothing yet; its own submit proves it again.
        session._turn_submitted_for_turn_id = None
        session.final_response_from_previous_turn = bool(session.final_response)
        # Doubao auto-recovery: a turn that really completed earns the next one a fresh per-turn
        # attempt counter. The rolling window across turns is kept, which is what caps a service
        # that keeps dropping; only a clean turn says the service is well again.
        budget = (self._doubao_recovery.get(session.session_id) or {}).get("budget")
        if budget is not None:
            budget.note_turn_end(completion_reported=bool(session.completion_reported))
        session.completion_reported = False
        session.last_turn_outcome = None
        session.last_turn_error = None
        session.undelivered_messages = []
        session._pending_engine_error = None
        session._omp_error_busy_at = None
        session._codex_reconnect = None
        session._seen_tui_prompt_signatures.clear()
        # A turn also begins with no server call at all: a telemetry/transcript watcher sees a
        # completed session working again (omp's own retry after a false engine error). The parent's
        # handles still name the previous turn and hold its uncollected completion, so re-arm them
        # exactly as send_to_subagent/resume_subagent do for a follow-up message; otherwise the next
        # poll answers with the stale turn's result and its new completion is never awaited.
        self.wait_inbox.rearm_session_turn(session.session_id, session.turn_id)
        # Everything already in the transcript belongs to the turn that just ended; the turn-end
        # sweep may only complete this new turn from a record appended after it (a resumed session
        # attaches to a file that already holds the old answer).
        ref = session.conversation_ref if isinstance(session.conversation_ref, dict) else {}
        native_path = session.transcript_path or ref.get("session_file")
        if native_path:
            try:
                session._native_turn_end_offset = Path(str(native_path)).stat().st_size
            except OSError:
                pass
        if status is not None:
            session.status = status

    def _begin_recovered_turn(self, session: AgentSession, attempt: int = 1,
                              max_attempts: int = 1) -> None:
        """Doubao auto-recovery: continue the SAME turn in the revived process.

        `begin_new_turn` would mint a new `turn_id` and re-arm the parent's wait handles, so a
        recovery that followed it would settle the turn the parent is still awaiting as a stale one.
        Everything a turn needs to restart safely is reset here instead, and the identity is kept:
        the same `turn_id`, the same `wait_handle`, the same `created_at` and the same step count.
        `final_response_from_previous_turn` is forced on: whatever answer the row still holds is an
        earlier turn's, and the recovered turn's first answer replaces it whatever its source
        priority, exactly as `begin_new_turn` decides for a resume.
        """
        session._turn_completion_emitted = False
        session.final_response_from_previous_turn = True
        session.completion_reported = False
        session.last_turn_outcome = ""
        session.last_turn_error = None
        session.undelivered_messages = []
        session._pending_engine_error = None
        session._omp_error_busy_at = None
        session._codex_reconnect = None
        session._seen_tui_prompt_signatures.clear()
        session.current_activity = attempt_activity(attempt, max_attempts)

    @staticmethod
    def _tui_writer_queue(session: Any) -> TuiWriterQueue:
        """K6 (fix 9c): the session's one-writer-at-a-time queue (made on first use)."""
        writer = getattr(session, "tui_writer", None)
        if writer is None:
            writer = TuiWriterQueue()
            session.tui_writer = writer
        return writer

    @staticmethod
    def _unchecked_live_result() -> Dict[str, Any]:
        """K6 (fix 9c): last_injection for a live message sent without any check of its submit."""
        return {
            "at": round(time.time(), 3),
            "ok": None,
            "reason": "live_write_unchecked",
            "attempts": 1,
            "mode": "parent_message",
            "label": "未确认",
        }

    def _tui_composer_located(self, session: AgentSession) -> bool:
        """K6 (fix 9c): the hub knows the engine's composer and finds it on the current screen."""
        if getattr(session, "kind", "tui") != "tui":
            return False
        engine = str(getattr(session, "engine", "") or "").strip().lower()
        if engine not in TUI_COMPOSER_SHAPES:
            return False
        screen = session.read_screen(max_lines=40).text
        return self._tui_input_line(screen, session.engine) is not None

    def _live_submit_checked(self, session: AgentSession) -> bool:
        """A live message goes through the checked submit: an engine in TUI_LIVE_SUBMIT_CHECKED
        (owner decision engines-checked) whose composer is on the current screen."""
        engine = str(getattr(session, "engine", "") or "").strip().lower()
        return engine in TUI_LIVE_SUBMIT_CHECKED and self._tui_composer_located(session)

    async def _deliver_live_text_to_tui(
        self,
        sess: AgentSession,
        text: str,
        turn_before: Optional[Dict[str, Any]],
        pending_note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """K6 (fix 9c): a live message with Enter to a TUI session; {pty_written, injection, queued}.

        The message takes its place in the session's writer queue at once. Then:
          - nobody ahead of it and no composer the hub can locate (an unknown engine, a screen
            without a composer): today's unchecked delivery right now -- the text, Enter
            TUI_UNCHECKED_ENTER_DELAY_SEC later, last_injection ok:null "live_write_unchecked";
          - otherwise a background task waits for its turn and types it: through
            _submit_text_to_tui (K5 settle -> Enter -> K3 proof -> retry/D3) when the composer is
            located then, else the unchecked way. Its real outcome replaces the "submitting" record
            in last_injection. The caller's reply is not held for it.
        Outside a running event loop (scripts, tests) the old synchronous unchecked write stays.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            written = sess.write_input(text)
            if written:
                sess.last_injection = self._unchecked_live_result()
            sess.write_input("\r")
            return {"pty_written": written, "injection": "live_write" if written else "none",
                    "queued": False}
        claim = self._tui_writer_queue(sess).claim("parent_message")
        eng = str(getattr(sess, "engine", "") or "").strip().lower()
        if claim.first and eng not in TUI_LIVE_SUBMIT_CHECKED and not self._live_submit_checked(sess):
            written = sess.write_input(text)
            if not written:
                claim.release()
                return {"pty_written": False, "injection": "none", "queued": False}
            sess.last_injection = self._unchecked_live_result()
            loop.call_later(TUI_UNCHECKED_ENTER_DELAY_SEC, self._press_unchecked_enter, sess, claim)
            return {"pty_written": True, "injection": "live_write", "queued": False}
        submit_key = str((getattr(sess, "profile_snapshot", None) or {}).get("submit_key") or "\r")
        # K8 (fix 9d): one id for this message's "submitting" record and its outcome, so the outcome
        # replaces that entry in recent_injections instead of adding a second one.
        submit_id = f"inj-{uuid.uuid4().hex[:8]}"
        sess.last_injection = self._live_submitting_record(submit_id)
        self._schedule(
            self._submit_queued_live_text(
                sess, text, submit_key, claim, turn_before, submit_id, pending_note
            )
        )
        return {"pty_written": False, "injection": "pending", "queued": True,
                "submit_id": submit_id}

    @staticmethod
    def _live_submitting_record(submit_id: str = "") -> Dict[str, Any]:
        """K6 (fix 9c): last_injection while a live message waits for its turn or is being proved.

        K8 (fix 9d): `submit_id` ties it to the outcome that replaces it in recent_injections.
        """
        return {
            "submit_id": submit_id or f"inj-{uuid.uuid4().hex[:8]}",
            "at": round(time.time(), 3),
            "ok": None,
            "reason": "submitting",
            "pending": True,
            "attempts": 0,
            "mode": "parent_message",
            "label": "提交中",
        }

    @staticmethod
    def _press_unchecked_enter(sess: AgentSession, claim: TuiWriterClaim) -> None:
        """K6 (fix 9c): the Enter of an unchecked live message; the next writer may type after it."""
        try:
            sess.write_input("\r")
        finally:
            claim.release()

    async def _submit_queued_live_text(
        self,
        sess: AgentSession,
        text: str,
        submit_key: str,
        claim: TuiWriterClaim,
        turn_before: Optional[Dict[str, Any]],
        submit_id: str = "",
        pending_note: Optional[str] = None,
    ) -> None:
        """K6 (fix 9c): type one live message once its turn in the writer queue comes, and record it.

        The composer is looked for again when the turn comes (the startup text may have been ahead
        of it). An Enter the engine refused (K3, kimi "Error: LLM not set") is typed again after a
        short pause within the same attempt limit. A submit that failed for certain (ok:false) on a
        message that had started a new turn puts the completed turn back, so the session is not
        left "running" with no turn behind it.
        """
        result: Dict[str, Any]
        try:
            await claim.wait_turn()
            # The writer ahead (the startup text, an earlier message) recorded its own outcome
            # meanwhile; this message is the one being submitted now.
            submit_id = submit_id or f"inj-{uuid.uuid4().hex[:8]}"
            sess.last_injection = self._live_submitting_record(submit_id)
            size_before = 0
            if sess.transcript_path:
                try:
                    size_before = Path(sess.transcript_path).stat().st_size
                except OSError:
                    pass
            if not sess.is_process_alive():
                result = {"ok": False, "reason": "process_gone", "attempts": 0, "label": "失败"}
            elif sess.engine == "codex" or self._live_submit_checked(sess):
                result = await self._submit_text_to_tui(sess, text, submit_key)
                retypes = 0
                while result.pop("retype", False) and sess.is_process_alive():
                    retypes += 1
                    logger.warning(
                        "[%s] the engine refused a live message (%s) after %s Enter(s); typing it again",
                        sess.session_id, result.get("rejected"), result.get("attempts"),
                    )
                    await asyncio.sleep(TUI_LIVE_RETYPE_PAUSE_SEC)
                    result = await self._submit_text_to_tui(
                        sess, text, submit_key, prior=dict(result, retyped=retypes)
                    )
            elif sess.write_input(
                f"\x1b[200~{str(text).replace(chr(13), ' ').replace(chr(10), ' ').strip()}\x1b[201~"
                if str(getattr(sess, "engine", "") or "").strip().lower() in ("claude", "agy")
                else text
            ):
                clean = str(text).replace("\r", " ").replace("\n", " ").strip()
                probe = clean[:30].strip()
                tail = clean[-30:].strip()
                eng = str(getattr(sess, "engine", "") or "").strip().lower()
                marks = self._tui_submit_marks(sess, sess.read_screen(max_lines=40).text, eng, probe)
                marks["expected_text"] = clean
                await asyncio.sleep(TUI_UNCHECKED_ENTER_DELAY_SEC)
                sess.write_input(submit_key or "\r")
                if eng in TUI_LIVE_SUBMIT_CHECKED and clean:
                    state, reason = await self._confirm_tui_submit(
                        sess,
                        probe,
                        tail,
                        size_before,
                        eng,
                        echoed=False,
                        deadline=time.time() + TUI_SUBMIT_CONFIRM_SEC,
                        marks=marks,
                        typed_len=len(clean),
                    )
                    if state == "aborted":
                        # The session is being closed: this message is not typed again (no extra
                        # Enter), and the claim it holds goes back for the pre-kill cancel.
                        result = {"ok": False, "reason": "session_terminated", "attempts": 1,
                                  "label": "失败"}
                    elif state == "confirmed":
                        result = {
                            "ok": True,
                            "reason": reason,
                            "attempts": 1,
                            "echoed": False,
                            "label": "成功",
                        }
                    else:
                        result = self._unchecked_live_result()
                else:
                    result = self._unchecked_live_result()
            else:
                result = {"ok": False, "reason": "write_failed", "attempts": 0, "label": "失败"}
        except asyncio.CancelledError:
            claim.release()
            raise
        except PersistenceUnavailable:
            raise
        except Exception as e:
            logger.exception("[%s] live message submit failed", getattr(sess, "session_id", "?"))
            result = {"ok": False, "reason": "submit_error", "detail": str(e)[:200], "attempts": 0,
                      "label": "失败"}
        try:
            result["mode"] = "parent_message"
            result["at"] = round(time.time(), 3)
            if submit_id:
                result["submit_id"] = submit_id
            if result.get("ok") is not True and result.get("recovery_required") and turn_before is not None:
                self._restore_turn_after_failed_message(sess, turn_before)
            elif result.get("ok") is False and turn_before is not None:
                self._restore_turn_after_failed_message(sess, turn_before)
            if result.get("ok") is False and pending_note:
                # A definite failure: the worker never read the [Hub MCP] block either, so it goes
                # back on the session for the next message that really lands.  ok is None means the
                # submit could not be proved -- the text may be sitting in the composer, so re-adding
                # the block would duplicate it.
                self._restore_pending_mcp_bridge_note(sess, pending_note)
            await self._record_tui_injection(sess, result)
        finally:
            claim.release()

    @staticmethod
    def _restore_pending_mcp_bridge_note(sess: Optional["AgentSession"], note: Optional[str]) -> None:
        """Give the bridge note back to a session whose message certainly never reached the worker.

        Called only on a definite failure: an unconfirmed submit (ok is None) may well have been
        typed, so re-injecting would duplicate the block on the next message.
        """
        if sess is None or not note:
            return
        if getattr(sess, "_pending_mcp_bridge_note", None):
            return
        sess._pending_mcp_bridge_note = note
        logger.info("[%s] bridge note kept: the message that carried it was never delivered",
                    getattr(sess, "session_id", "?"))

    def _restore_turn_after_failed_message(
        self, sess: AgentSession, turn_before: Dict[str, Any]
    ) -> None:
        """K6 (fix 9c): undo begin_new_turn for a message that certainly never reached the engine.

        Only while nothing has moved the session on since (still "running", no completion reported).
        """
        if sess.status != "running" or sess.completion_reported:
            return
        sess.status = turn_before["status"]
        sess.completion_reported = bool(turn_before["completion_reported"])
        sess.last_turn_outcome = turn_before.get("last_turn_outcome")
        sess.last_turn_error = turn_before.get("last_turn_error")
        sess._turn_completion_emitted = bool(turn_before["turn_completion_emitted"])
        sess.final_response_from_previous_turn = bool(turn_before["from_previous_turn"])

    @logical_write
    async def deliver_parent_message(
        self,
        session_id: str,
        text: str,
        request_id: Optional[str] = None,
        also_write_pty: bool = True,
        press_enter: bool = True,
        clear_input: bool = False,
        source: str = "parent",
    ) -> Dict[str, Any]:
        """`source` names the sender for the transcript: "parent" (an agent over MCP) or "console"."""
        sess = self.sessions.get(session_id)
        if clear_input:
            if str(text).strip():
                raise ValueError("clear_input must be sent alone with empty text")
            return await self._clear_tui_draft(sess)
        if not str(text).strip():
            return {"delivered": False, "reason": "empty_text", "session_id": session_id,
                    "pty_written": False, "injection": "none"}
        if sess and sess.engine == "codex" and getattr(sess, "_tui_draft_pending", None):
            if not self._reconcile_codex_submit(sess):
                # codex-624fde89 (2026-11-16): mid-turn the old hint pointed at clear_input, which
                # _clear_tui_draft refuses during a turn, so the parent was left with no way forward.
                mid_turn = sess.status not in ("completed", "idle")
                return {"delivered": False, "reason": "input_recovery_required", "session_id": session_id,
                        "pty_written": False, "injection": "none",
                        "recovery_hint": (
                            "The composer still holds text the hub typed but never submitted (an earlier "
                            "message or a draft): the worker has not read it, and this message was not sent. "
                            + ("clear_input works only between turns: wait for this turn to end, inspect the "
                               "draft, clear it with empty text and clear_input=true, then send; to stop the "
                               "worker now, call terminate_subagent."
                               if mid_turn else
                               "Inspect the draft, then send empty text with clear_input=true; do not resend blindly.")
                        )}
        # T1: this message may start a new turn on a session that already reported completion. The
        # status is captured before the delivery branches change it, and the reset itself runs at
        # the end, only when the text really reached the session — a failed delivery must not leave
        # the session "running" with no turn behind it.
        starts_new_turn = bool(sess is not None and sess.status == "completed")
        # K6 (fix 9c): what begin_new_turn changes, so a live message whose submit later fails for
        # certain can put the completed turn back (see _submit_queued_live_text).
        turn_before = (
            {
                "status": sess.status,
                "completion_reported": sess.completion_reported,
                "last_turn_outcome": sess.last_turn_outcome,
                "last_turn_error": sess.last_turn_error,
                "turn_completion_emitted": getattr(sess, "_turn_completion_emitted", False),
                "from_previous_turn": sess.final_response_from_previous_turn,
            }
            if starts_new_turn else None
        )
        # If there is an active structured approval/question interaction on this session,
        # route through our engine-aware responder automatically!
        if sess and sess.pending_interaction:
            t_clean = text.strip()
            opt_idx: Optional[int] = None
            dec: Optional[str] = None
            if t_clean.isdigit():
                opt_idx = int(t_clean)
            elif t_clean.lower() in (
                "approve",
                "allow",
                "allow once",
                "yes",
                "y",
                "approve_session",
                "allow for this session",
                "always",
                "deny",
                "reject",
                "no",
                "n",
            ):
                dec = t_clean.lower().replace(" ", "_")
            res = await self.respond_to_interaction(
                session_id=session_id,
                decision=dec,
                option_index=opt_idx,
                custom_input=None if (opt_idx or dec) else t_clean,
                request_id=request_id,
            )
            return {
                "delivered": res.get("delivered", True),
                "session_id": session_id,
                "resolved_question_id": res.get("resolved_request_id"),
                "pty_written": True,
                "injection": "interaction",
                "interaction_response": res,
            }

        resolved_question_id = None

        target_qid = request_id or (sess.pending_question_id if sess else None)
        if target_qid and target_qid in self.pending_questions:
            q_entry = self.pending_questions[target_qid]
            if not q_entry["answered"]:
                q_entry["answered"] = True
                q_entry["answer"] = text
                self.db.on_accept(q_entry["event"].set)
                resolved_question_id = target_qid

        box = self.parent_messages.setdefault(session_id, [])
        msg_rec = {
            "id": f"pmsg-{uuid.uuid4().hex[:8]}",
            "session_id": session_id,
            "timestamp": round(time.time(), 3),
            "content": text,
            "resolved_question_id": resolved_question_id,
            "read_by_worker": bool(resolved_question_id),
            "source": source,
        }
        box.append(msg_rec)

        # Scheme B: a bridged session created without an initial task carries the [Hub MCP] block
        # pending, and the first text really typed gets it in front once. The mailbox record above
        # keeps the caller's own words.
        pty_text = text
        pending_note: Optional[str] = None
        if sess is not None and also_write_pty and not resolved_question_id:
            pending_note = getattr(sess, "_pending_mcp_bridge_note", None)
            if pending_note:
                sess._pending_mcp_bridge_note = None
                pty_text = with_mcp_bridge_note(text, pending_note)

        pty_written = False
        # K6 (fix 9c): a live message handed to the background submit (typed and proved there).
        live_queued = False
        live_injection: Optional[str] = None
        live_submit_id: Optional[str] = None
        if sess and also_write_pty and not resolved_question_id:
            if (press_enter and sess.kind == "tui" and pty_text.rstrip("\r\n").strip()
                  and sess.is_process_alive()):
                # K6 (fix 9c): a live message with Enter goes through the same checked submit as
                # the startup text when the composer can be located, one writer at a time.
                live = await self._deliver_live_text_to_tui(
                    sess, pty_text.rstrip("\r\n"), turn_before, pending_note=pending_note
                )
                pty_written = live["pty_written"]
                live_injection = live["injection"]
                live_queued = live["queued"]
                live_submit_id = live.get("submit_id")
            else:
                clean_txt = pty_text.rstrip("\r\n") if press_enter else pty_text
                if sess.engine == "codex":
                    claim = self._tui_writer_queue(sess).claim("draft_input")
                    try:
                        await claim.wait_turn()
                        if getattr(sess, "_tui_draft_pending", None) or sess.pending_interaction:
                            raise ValueError("Input is pending; inspect or clear the draft before writing")
                        line = self._tui_input_line(sess.read_screen(max_lines=40).text, "codex")
                        if not self._codex_composer_empty(sess, line):
                            raise ValueError("Cannot write into a nonempty or unavailable composer")
                        pty_written = sess.write_input(clean_txt)
                        if pty_written:
                            sess._tui_draft_pending = {"reason": "unsubmitted_draft"}
                    finally:
                        claim.release()
                else:
                    pty_written = sess.write_input(clean_txt)
                if pty_written and clean_txt:
                    live_submit_id = f"inj-{uuid.uuid4().hex[:8]}"
                    # W11: a live steering write is the last injection too, so the tool result no
                    # longer shows last_injection:null after a send_to_subagent. K6 (fix 9c): a
                    # text sent with Enter was never checked here, so it does not claim ok:true.
                    sess.last_injection = (
                        dict(self._unchecked_live_result(), submit_id=live_submit_id) if press_enter else {
                            "submit_id": live_submit_id,
                            "at": round(time.time(), 3),
                            "ok": True,
                            "reason": "live_write",
                            "attempts": 0,
                            "mode": "parent_message",
                            "label": "已写入",
                        }
                    )
                if press_enter:
                    try:
                        loop = asyncio.get_running_loop()
                        loop.call_later(TUI_UNCHECKED_ENTER_DELAY_SEC, sess.write_input, "\r")
                    except Exception:
                        sess.write_input("\r")

        if pending_note and not pty_written and not live_queued:
            # The [Hub MCP] block was taken off the session but the text demonstrably never
            # reached the worker (write refused, or the process is gone): put it back so the next
            # message that does land still teaches the worker the bridge.  A queued hand-off
            # restores it only on a definite failure, inside _submit_queued_live_text.
            self._restore_pending_mcp_bridge_note(sess, pending_note)

        if sess and starts_new_turn and press_enter and (pty_written or live_queued) and not resolved_question_id:
            # T1: send_to_subagent's live write, the console's send and a parent reply all land
            # here. The completed turn's answer is cleared and the status goes back to running, so
            # the wait in send_to_subagent sees a turn in progress instead of status_completed.
            # K6 (fix 9c): a message handed to the background submit starts the turn now too, so
            # that wait does not return at once; a submit that then fails for certain undoes it.
            self.begin_new_turn(sess, status="running")

        if sess:
            await self.persist_session(sess, final=True)

        return {
            "delivered": None if live_queued else True,
            "session_id": session_id,
            "resolved_question_id": resolved_question_id,
            "pty_written": pty_written,
            # K6 (fix 9c): "pending" = handed to the background submit; its outcome lands in
            # last_injection (pty_written stays false until then, as for a pending startup text).
            "injection": live_injection or ("live_write" if pty_written else "none"),
            "mailbox_message_id": msg_rec["id"],
            **({"submit_id": live_submit_id} if live_submit_id else {}),
            # codex-624fde89 (2026-11-16): delivered=null alone read as "sent"; say plainly that a
            # queued message has not reached the worker yet.
            **({"state": "queued", "note": LIVE_QUEUED_NOTE} if live_queued else {}),
        }

    def get_worker_events(self, session_id: str = "all", after_seq: int = 0) -> List[Dict[str, Any]]:
        target_ids = session_targets(session_id)

        results = []
        for ev in self.worker_events:
            if ev["seq"] <= after_seq:
                continue
            if target_ids and ev["session_id"] not in target_ids:
                continue
            results.append(ev)
        return results

    async def get_transcript_view(
        self, session_id: str, limit: int = FEED_DEFAULT_LIMIT, since: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Build the engine-neutral transcript the console shows by default (see transcript_feed).

        This deliberately does not invoke the CLI-specific transcript summarizer.  The console
        polls this endpoint several times a second for visible panes, so it only gathers the
        normalized worker events and small persisted tails; `transcript_feed` does the shaping.
        `since` is the `version` of the caller's last full answer: while it still matches, the
        answer is only `{"unchanged": true}` (see transcript_version).
        """
        try:
            limit = max(10, min(FEED_MAX_LIMIT, int(limit)))
        except (TypeError, ValueError):
            limit = FEED_DEFAULT_LIMIT
        # Taken before anything is read: a change that lands during the build gets a new version.
        sess = self.sessions.get(session_id)
        if sess is not None:
            self._ensure_session_context_tracker(sess)
        version = self.transcript_version(session_id, limit)
        if since and version and since == version:
            return {"session_id": session_id, "unchanged": True, "version": version}
        if sess is not None:
            meta = sess.to_dict()
        else:
            meta = await self.db.get_session_record(session_id)
            if not meta:
                raise ValueError(f"找不到会话 {session_id}")
            if meta.get("context_window") is None:
                eng = str(meta.get("engine") or "").strip().lower()
                if eng in SUPPORTED_CONTEXT_ENGINES:
                    if session_id in self._archived_context_cache:
                        cw = self._archived_context_cache[session_id]
                    else:
                        cw = await asyncio.to_thread(self._backfill_archived_context_window, dict(meta))
                        self._archived_context_cache[session_id] = cw
                        if cw is not None:
                            try:
                                await self.db.update_archive_fields(
                                    session_id,
                                    context_window_json=json.dumps(cw, ensure_ascii=False),
                                )
                            except Exception:
                                pass
                    meta["context_window"] = cw

        # A tool is two events and the feed hides plumbing, so read a wider event window than the
        # entry limit.  The memory ring is freshest; SQLite fills the gap after a restart or once
        # the session has left the live map.  Sequence numbers make the merge deterministic.
        window = limit * 3 + 60
        persisted_events = await self.db.get_recent_worker_events(session_id, window)
        events_by_seq = {int(item.get("seq")): item for item in persisted_events if item.get("seq") is not None}
        for item in self.get_worker_events(session_id=session_id, after_seq=0):
            if item.get("seq") is not None:
                events_by_seq[int(item["seq"])] = item
        events = sorted(events_by_seq.values(), key=lambda item: int(item.get("seq") or 0))[-window:]
        messages = await self.db.get_recent_intermediate_messages(session_id, 40)

        parent_messages = self.parent_messages.get(session_id)
        if parent_messages is None:
            parent_messages = meta.get("parent_messages") or []
        feed = build_transcript_feed(
            session_id=session_id,
            meta=meta,
            events=events,
            messages=messages,
            parent_messages=parent_messages,
            pending_interaction=sess.pending_interaction if sess else meta.get("pending_interaction"),
            limit=limit,
            window_saturated=len(persisted_events) >= window,
        )
        feed["version"] = version
        return feed

    async def get_pending_interactions(self, session_id: str = "all") -> List[Dict[str, Any]]:
        """Returns active unresolved pending interactions (`waiting_parent`) for the target session(s)."""
        target_ids = session_targets(session_id)
        pending: List[Dict[str, Any]] = []
        for sid, sess in list(self.sessions.items()):
            if target_ids and sid not in target_ids:
                continue
            if sess is not None and sess.kind == "tui" and sess.status in LIVE_STATUSES:
                await self.poll_tui_screen_interactions_once(sess)
            if sess is not None and sess.status == "waiting_parent" and sess.pending_interaction:
                item = dict(parent_interaction_view(sess.pending_interaction) or {})
                item.setdefault("session_id", sid)
                pending.append(item)
        return pending

    def _transcript_watch_alive(self, session: AgentSession) -> bool:
        """Follow all turns and briefly drain delayed native records after process exit."""
        if self.sessions.get(session.session_id) is not session:
            return False
        try:
            if session.is_process_alive():
                return True
        except Exception:
            return False
        if session.terminated_by_user:
            return False
        if session.ended_at is None:
            session.ended_at = time.time()
        return time.time() < session.ended_at + NATIVE_TRANSCRIPT_DRAIN_SEC

    @staticmethod
    def _skip_unstorable_record(session: AgentSession, reader: str, error: Exception) -> None:
        """A native record that can never be stored is skipped; its reader keeps following.

        Re-raising it (as for storage that is down or closing) ended the reader for good, and the
        session stayed "running" through every later turn end. The rest of the batch it was read
        with is lost with it; record_telemetry already reduces tool input/output, so only an
        unforeseen huge record lands here.
        """
        logger.warning("%s skipped a record too large to store (%s): %s", reader, session.session_id, error)

    async def _end_aborted_codex_turn(
        self, session: AgentSession, reason: str, feedback_missing: bool = False
    ) -> bool:
        """An aborted codex turn is over: Codex is idle at its prompt with no answer for this turn.

        It ends the way task_complete does (turn_completed, so the parent's wait URL returns done),
        with data.outcome "aborted" and a final response that says so, not an answer. Returns True;
        the bool is the callers' turn-end guard.
        """
        missing = "the deny's feedback never reached Codex; " if feedback_missing else ""
        if session.status == "waiting_parent" and session.pending_interaction is None:
            session.status = "running"  # so the turn end below can mark it completed
        await self.record_worker_event(
            session.session_id,
            {
                "type": "turn_completed",
                "category": "turn_completed",
                "status": "turn_idle",
                "content": (
                    f"Codex turn aborted ({reason}): {missing}the turn ended without a final answer "
                    f"and Codex is idle at its prompt."
                ),
                "data": {"outcome": "aborted", "abort_reason": reason, "feedback_missing": feedback_missing},
            },
        )
        session.current_activity = f"Turn aborted ({reason}) — idle at prompt"
        await self.persist_session(session)
        return True

    async def _watch_codex_rollout(self, session: AgentSession, root: Optional[Path] = None):
        """Live tails the Codex rollout jsonl files for a spawned Codex session.

        `root` points the watcher at a synthetic copy of the layout for tests; production uses
        ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl.
        """
        codex_root = Path(root) if root is not None else codex_sessions_root()
        if not codex_root.exists():
            return

        target_file: Optional[Path] = None
        offset = 0
        scan_start = time.time()

        if session.resume_attach and session.conversation_ref:
            # Spec §4: attach directly to the known rollout (no discovery heuristic), tail from its end.
            ref_path = str(session.conversation_ref.get("rollout_path") or "")
            if ref_path and os.path.isfile(ref_path):
                target_file = Path(ref_path)
                offset = int(session.attach_offset or 0)
                await self._claim_transcript(session, target_file)
        else:
            while self._transcript_watch_alive(session):
                await asyncio.sleep(self._transcript_scan_interval(time.time() - scan_start))
                if not self._transcript_watch_alive(session):
                    break
                candidates = []
                date_dirs = [
                    d for d in self._codex_date_dirs(
                        codex_root, self._session_spawn_anchor(session), time.time()
                    )
                    if d.is_dir()
                ]
                rollout_iter = (
                    (p for d in date_dirs for p in d.glob("rollout-*.jsonl"))
                    if date_dirs
                    else codex_root.rglob("rollout-*.jsonl")
                )
                for candidate in rollout_iter:
                    try:
                        # V2/Q2: only a rollout created after this session's process started. The marker
                        # check and the launch-order fallback live in _claim_conversation.
                        if not self._conversation_created_after(candidate, session):
                            continue
                        candidates.append(candidate)
                    except OSError:
                        continue
                target_file = await self._claim_conversation(session, candidates, levels_up=0)
                if target_file:
                    break

        if not target_file:
            return

        turn_has_step = False
        rescan_at = 0.0
        # The reason of an abort held for a deny's feedback (see respond_to_interaction): the next
        # user message continues the turn; none by session._codex_abort_hold_until ends it.
        held_abort: Optional[str] = None
        while self._transcript_watch_alive(session):
            # The record is read every tick; the folder checks below at most once a second.
            if time.monotonic() >= rescan_at:
                rescan_at = time.monotonic() + TRANSCRIPT_RESCAN_INTERVAL_SEC
                if session.resume_attach:
                    # A resumed codex may start a new rollout for the same session id; accept it when
                    # it appears and tail it from the beginning (everything in it is new).
                    switched = await self._codex_resume_new_rollout(session, codex_root, target_file, scan_start)
                    if switched is not None:
                        target_file = switched
                        offset = 0
                elif session.session_id not in self._transcript_marker_ids(target_file):
                    upgraded = await self._codex_upgrade_to_marked_rollout(session, codex_root, target_file, scan_start)
                    if upgraded is not None:
                        target_file = upgraded
                        offset = 0
            try:
                lines, offset = read_complete_lines(target_file, offset)
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    self._observe_context_record(session, obj)
                    otype = obj.get("type")
                    payload = obj.get("payload") or {}
                    ptype = payload.get("type")

                    if otype == "response_item":
                        if ptype in ("custom_tool_call", "function_call"):
                            turn_has_step = True
                            session._codex_last_tool_call_id = payload.get("call_id")
                            tname = payload.get("name") or payload.get("tool_name") or ptype
                            targs = payload.get("arguments") or payload.get("input") or ""
                            await self.record_telemetry(
                                session.session_id,
                                {
                                    "source": "codex_jsonl",
                                    "hook_event": "ToolCall",
                                    "tool_name": tname,
                                    "tool_input": targs,
                                    "call_id": payload.get("call_id"),
                                },
                            )
                            if tname in ("request_user_input", "request_user_input_async"):
                                try:
                                    parsed_args = json.loads(targs) if isinstance(targs, str) else (targs or {})
                                except Exception:
                                    parsed_args = {}
                                qs = parsed_args.get("questions") or []
                                q0 = qs[0] if qs and isinstance(qs[0], dict) else {}
                                q_title = str(q0.get("header") or q0.get("id") or "Codex Question")
                                q_prompt = str(q0.get("question") or q0.get("title") or targs)
                                raw_opts = q0.get("options") or []
                                opt_labels = [
                                    str(o.get("label") or o.get("value") or o) if isinstance(o, dict) else str(o)
                                    for o in raw_opts
                                ]
                                await self.register_pending_interaction(
                                    session=session,
                                    kind="question",
                                    title=q_title,
                                    prompt=q_prompt,
                                    options=opt_labels,
                                    source="codex_jsonl_request_user_input",
                                    request_id=payload.get("call_id") or f"codex-q-{uuid.uuid4().hex[:6]}",
                                    metadata={"raw_options_count": len(opt_labels), "tool_name": tname},
                                )
                        elif ptype in ("custom_tool_call_output", "function_call_output"):
                            out_val = payload.get("output") or ""
                            await self.record_telemetry(
                                session.session_id,
                                {
                                    "source": "codex_jsonl",
                                    "hook_event": "PostToolUse",
                                    "tool_name": payload.get("name") or payload.get("call_id") or ptype,
                                    "tool_response": out_val,
                                    "call_id": payload.get("call_id"),
                                },
                            )
                            if (
                                session.pending_interaction
                                and (
                                    (
                                        payload.get("call_id") in self._interaction_ids(session.pending_interaction)
                                        and (session.pending_interaction.get("metadata") or {}).get("tool_name") == "request_user_input"
                                    )
                                    or (
                                        ptype == "custom_tool_call_output"
                                        and session.pending_interaction.get("kind") == "approval_request"
                                        and (
                                            (session.pending_interaction.get("metadata") or {}).get("codex_prompt") != "mcp"
                                            or payload.get("call_id") == (session.pending_interaction.get("metadata") or {}).get("native_call_id")
                                        )
                                    )
                                )
                            ):
                                await self.clear_pending_interaction(session)
                        elif ptype == "message" and payload.get("role") == "user":
                            parts = payload.get("content") or []
                            user_txts = [
                                str(p.get("text") or "")
                                for p in parts
                                if isinstance(p, dict)
                                and p.get("text")
                                and "<environment_context>" not in str(p.get("text"))
                            ]
                            if user_txts:
                                await self.note_native_user_prompt(session, " ".join(user_txts).strip())
                                if session.pending_interaction:
                                    await self.clear_pending_interaction(session)
                                turn_has_step = False
                                # The deny's feedback (or any message) arrived: the held abort was not
                                # the end of this turn.
                                held_abort = None
                                session._codex_abort_hold_until = 0.0
                                if session.status == "completed":
                                    self.begin_new_turn(session, status="running")
                        elif ptype == "message" and payload.get("role") == "assistant":
                            parts = payload.get("content") or []
                            texts = [
                                p.get("text", "")
                                for p in parts
                                if isinstance(p, dict) and p.get("type") in ("output_text", "text") and p.get("text")
                            ]
                            if texts:
                                msg_txt = "\n".join(texts).strip()
                                if not turn_has_step:
                                    turn_has_step = True
                                    await self.record_telemetry(
                                        session.session_id,
                                        {
                                            "source": "codex_jsonl",
                                            "hook_event": "ReportStep",
                                            "tool_name": "llm_inference",
                                            "tool_input": msg_txt[:200],
                                        },
                                    )
                                await self.record_telemetry(
                                    session.session_id,
                                    {
                                        "source": "codex_jsonl",
                                        "hook_event": "AssistantMessage",
                                        "intermediate_messages": [msg_txt],
                                        "final_assistant_text": msg_txt,
                                    },
                                )
                    elif otype == "event_msg" and ptype in ("exec_approval_request", "apply_patch_approval_request"):
                        cmd_desc = payload.get("command") or payload.get("reason") or json.dumps(payload, ensure_ascii=False)[:300]
                        if isinstance(cmd_desc, list):
                            cmd_desc = " ".join(str(x) for x in cmd_desc)
                        # D7: codex 0.165 no longer writes these to the rollout (the screen detector
                        # catches its prompts); kept for older builds, with the current labels.
                        is_edit = ptype == "apply_patch_approval_request"
                        await self.register_pending_interaction(
                            session=session,
                            kind="approval_request",
                            title=f"Codex {ptype}",
                            prompt=f"Would you like to run/apply: {cmd_desc}",
                            options=(
                                ["Yes, proceed (y)", "Yes, and don't ask again for these files (a)",
                                 "No, and tell Codex what to do differently (esc)"]
                                if is_edit else
                                ["Yes, proceed (y)", "No, and tell Codex what to do differently (esc)"]
                            ),
                            source="codex_jsonl_approval",
                            request_id=payload.get("call_id") or f"codex-appr-{uuid.uuid4().hex[:6]}",
                            # No screen was read here, so no `p` is ever sent from this record:
                            # a command prompt answers approve_session with y (approve once).
                            metadata={
                                "codex_prompt": "edit" if is_edit else "command",
                                "codex_session_key": "a" if is_edit else "",
                                "option_actions": (
                                    ["approve_once", "approve_session", "deny"] if is_edit
                                    else ["approve_once", "deny"]
                                ),
                            },
                        )
                    elif otype == "event_msg" and ptype == "task_complete":
                        last_msg = payload.get("last_agent_message")
                        error = payload.get("error")
                        if error:
                            # The 429 retry limit, insufficient quota and the 413 gateway page all
                            # arrive on task_complete itself; treating it as success handed the
                            # parent a screen dump (or an empty answer) as the turn's result.
                            if isinstance(error, dict):
                                err_message = str(error.get("message") or error.get("errorMessage") or "")
                                err_info = error.get("codex_error_info")
                            else:
                                err_message, err_info = str(error), None
                            # Real shape: {"response_too_many_failed_attempts": {"http_status_code": 429}}.
                            # The status sits in the nested variant object, never on the outer dict, so
                            # reading only the outer key left the retry-limit hint unused.
                            err_status = None
                            if isinstance(err_info, dict):
                                err_status = err_info.get("http_status_code") or next(
                                    (
                                        value.get("http_status_code")
                                        for value in err_info.values()
                                        if isinstance(value, dict) and value.get("http_status_code")
                                    ),
                                    None,
                                )
                            info = classify_engine_error(
                                err_message,
                                code=err_info if isinstance(err_info, str) else None,
                                http_status=err_status,
                            )
                            await self._end_or_hold_engine_error(
                                session, "codex", info,
                                {"partial_response": str(last_msg)} if last_msg else None,
                            )
                            continue
                        if last_msg:
                            if not turn_has_step:
                                turn_has_step = True
                                await self.record_telemetry(
                                    session.session_id,
                                    {
                                        "source": "codex_jsonl",
                                        "hook_event": "ReportStep",
                                        "tool_name": "llm_inference",
                                        "tool_input": str(last_msg)[:200],
                                    },
                                )
                            session.set_final_response(str(last_msg), "codex_task_complete")
                        await self.record_worker_event(
                            session.session_id,
                            {
                                "type": "turn_completed",
                                "category": "turn_completed",
                                "status": "turn_idle",
                                "content": str(last_msg or ""),
                            },
                        )
                    elif otype == "event_msg" and ptype == "turn_aborted":
                        # A deny (`n`), Esc in the console or a replaced task. Codex then sits idle at
                        # its prompt, so the abort ends the turn and wakes the parent like
                        # task_complete; before 2026-11-13 it only set "waiting_parent" with nothing
                        # pending, and the parent's wait URL stayed "waiting" for good.
                        abort_reason = str(payload.get("reason") or "interrupted")
                        if session.pending_interaction:
                            await self.clear_pending_interaction(session)
                        await self.db.complete_latest_tool_call(
                            session.session_id, None, f"Turn aborted ({abort_reason})"
                        )
                        held = time.monotonic() < getattr(session, "_codex_abort_hold_until", 0.0)
                        # The console's "turn interrupted" row.
                        await self.record_worker_event(
                            session.session_id,
                            {
                                "type": "turn_aborted",
                                "category": "turn_completed",
                                "status": "running" if held else "turn_idle",
                                "content": f"Codex turn aborted ({abort_reason})",
                            },
                        )
                        if held:
                            held_abort = abort_reason
                            session.current_activity = (
                                f"Turn aborted ({abort_reason}) by a deny; its feedback follows as the next message"
                            )
                            await self.persist_session(session)
                        else:
                            await self._end_aborted_codex_turn(session, abort_reason)
                if held_abort is not None and time.monotonic() >= getattr(session, "_codex_abort_hold_until", 0.0):
                    # The deny's feedback never reached Codex (dropped, or its submit failed).
                    await self._end_aborted_codex_turn(session, held_abort, feedback_missing=True)
                    held_abort = None
            except PersistenceRecordTooLarge as exc:
                self._skip_unstorable_record(session, "Codex rollout watcher", exc)
            except PersistenceUnavailable:
                raise
            except Exception:
                pass
            await asyncio.sleep(TRANSCRIPT_TAIL_INTERVAL_SEC)

        if session.resume_attach and session.status in ("exited", "crashed"):
            # Research: an archived codex session refuses to resume; surface its own instruction.
            screen = session.read_screen(max_lines=40).text.lower()
            if "is archived" in screen or "unarchive" in screen:
                await self._mark_codex_archived(session)

    @staticmethod
    def _codex_date_dirs(root: Path, anchor: float, now: float) -> List[Path]:
        """A13: the sessions/<Y>/<M>/<D> folders a resume can possibly write into.

        The spawn date, plus every day up to today when the resume crosses midnight — never a
        recursive walk over the whole store, which is what made the check slow on a year of rollouts.
        """
        try:
            start = datetime.datetime.fromtimestamp(float(anchor))
            end = datetime.datetime.fromtimestamp(float(now))
        except (OverflowError, OSError, ValueError):
            return []
        days: List[Path] = []
        day = start.date()
        last = end.date()
        for _ in range(4):
            days.append(Path(root) / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}")
            if day >= last:
                break
            day = day + datetime.timedelta(days=1)
        return days

    async def _codex_resume_new_rollout(
        self, session: AgentSession, root: Path, current: Path, scan_start: float
    ) -> Optional[Path]:
        ref = session.conversation_ref or {}
        sid = str(ref.get("session_id") or "")
        if not sid or (time.time() - scan_start) > 60.0:
            return None
        candidates: List[Path] = []
        for folder in self._codex_date_dirs(
            Path(root), self._session_spawn_anchor(session), time.time()
        ):
            if not folder.is_dir():
                continue
            for candidate in folder.glob("rollout-*.jsonl"):
                try:
                    if candidate == Path(current) or not self._conversation_created_after(candidate, session):
                        continue
                    if self._codex_session_id_from_rollout(candidate) != sid:
                        continue
                    candidates.append(candidate)
                except OSError:
                    continue
        if not candidates:
            return None
        candidates.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0)
        chosen = candidates[-1]
        if not await self._claim_transcript(session, chosen):
            return None
        session.conversation_ref = {"session_id": sid, "rollout_path": str(chosen)}
        await self.persist_session(session)
        return chosen

    async def _codex_upgrade_to_marked_rollout(
        self, session: AgentSession, root: Path, current: Path, scan_start: float
    ) -> Optional[Path]:
        """If an unmarked rollout was claimed before Codex flushed the prompt containing our session_id,
        upgrade to the rollout that explicitly carries our session_id marker once it appears."""
        if (time.time() - scan_start) > 120.0:
            return None
        for folder in self._codex_date_dirs(
            Path(root), self._session_spawn_anchor(session), time.time()
        ):
            if not folder.is_dir():
                continue
            for candidate in folder.glob("rollout-*.jsonl"):
                try:
                    if candidate == Path(current) or not self._conversation_created_after(candidate, session):
                        continue
                    if session.session_id not in self._transcript_marker_ids(candidate):
                        continue
                    if self._codex_rollout_ownership_problem(session, candidate, check_cwd=False):
                        continue
                    if self._transcript_claimed_by_other(candidate, session):
                        continue
                    with self._transcript_lock:
                        old_key = self._transcript_key(current)
                        if self._claimed_transcripts.get(old_key) == session.session_id:
                            self._claimed_transcripts.pop(old_key, None)
                    if await self._claim_transcript(session, candidate):
                        return candidate
                except OSError:
                    continue
        return None

    async def _mark_codex_archived(self, session: AgentSession) -> None:
        reason = CODEX_ARCHIVED_MESSAGE.format(sid=(session.conversation_ref or {}).get("session_id") or "")
        session.resumable = False
        session.resume_block_reason = reason
        await self.db.update_archive_fields(session.session_id, resumable=0, resume_block_reason=reason)
        session.emit_virtual_ansi(f"\r\n\x1b[1;31m✖ {reason}\x1b[0m\r\n")
        await self.record_worker_event(
            session.session_id,
            {"type": "error", "category": "lifecycle", "status": "failed", "content": reason},
        )

    @classmethod
    def _omp_new_transcripts(cls, session: AgentSession, omp_session_dir: Path) -> List[Path]:
        """OMP session files in omp_session_dir created after this session's process, newest first.

        omp writes its session file `<ts>_<uuid>.jsonl` directly in `--session-dir` and keeps the
        session's artifacts beside it in `<ts>_<uuid>/` (tool logs, blobs and, since 2026-11-15, a
        `changes.jsonl` tool-call log). Only the top level is read: the artifact log appears ~0.5 s
        after the session file and is then often the newest `.jsonl`, and a watcher that claims it
        never sees a step, a final answer or the end of the turn.
        """
        found: List[Tuple[float, Path]] = []
        try:
            entries = list(os.scandir(omp_session_dir))
        except OSError:
            return []
        for entry in entries:
            try:
                if not entry.name.endswith(".jsonl") or not entry.is_file():
                    continue
                path = Path(entry.path)
                if cls._conversation_created_after(path, session):
                    found.append((entry.stat().st_mtime, path))
            except OSError:
                continue
        found.sort(key=lambda item: item[0], reverse=True)
        return [path for _, path in found]

    async def _watch_omp_session(self, session: AgentSession, omp_session_dir: Path):
        """Live tails OMP's dedicated session JSONL file inside omp_session_dir for tool calls, thoughts, and final responses."""
        target_file: Optional[Path] = None
        offset = 0
        scan_start = time.time()
        if session.resume_attach and session.conversation_ref:
            # Spec §4: omp appends to the same session file, so attach to it and tail from the end.
            ref_path = str(session.conversation_ref.get("session_file") or "")
            if ref_path and os.path.isfile(ref_path):
                target_file = Path(ref_path)
                offset = int(session.attach_offset or 0)
                await self._claim_transcript(session, target_file)
        else:
            while self._transcript_watch_alive(session):
                await asyncio.sleep(self._transcript_scan_interval(time.time() - scan_start))
                if not self._transcript_watch_alive(session):
                    break
                # This directory is created by the hub for this one session (`--session-dir`), so a
                # cross-session attach is already impossible; claim it anyway so the rule is uniform.
                for candidate in self._omp_new_transcripts(session, omp_session_dir):
                    if await self._claim_transcript(session, candidate):
                        target_file = candidate
                        break
                if target_file:
                    break
        if not target_file:
            return

        turn_has_step = False
        pending_tool_calls: Dict[str, Dict[str, Any]] = {}
        # (start, end) of the record being applied, so a failure costs that record only.
        applying: Optional[Tuple[int, int]] = None
        # (classified error, monotonic since) of an omp stopReason "error" whose record is still
        # last; any later record is the retry and clears it.
        error_hold: Optional[Tuple[Dict[str, Any], float]] = None
        while self._transcript_watch_alive(session):
            applying = None
            try:
                records, offset = read_complete_records(target_file, offset)
                for record_start, record_end, line in records:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    error_hold = None
                    session._omp_error_busy_at = None
                    applying = (record_start, record_end)
                    self._observe_context_record(session, obj)
                    otype = obj.get("type")
                    ctype = obj.get("customType")
                    if otype == "custom" and ctype == "tool_execution_start":
                        turn_has_step = True
                        data = obj.get("data") or {}
                        call_id = str(data.get("toolCallId") or "").strip()
                        cached_tc = pending_tool_calls.pop(call_id, None) if call_id else None
                        tname = data.get("toolName") or (cached_tc or {}).get("name") or "tool"
                        raw_args = data.get("args")
                        cached_args = (cached_tc or {}).get("arguments")
                        if isinstance(cached_args, dict) and cached_args:
                            # The start record is a display copy: omp cuts every string argument
                            # longer than 200 characters to 200 + "…" and leaves some keys out. The
                            # assistant message's tool call has the arguments in full, so it wins.
                            targs = {**(raw_args if isinstance(raw_args, dict) else {}), **cached_args}
                        else:
                            targs = raw_args if raw_args is not None else {}
                        intent = str(
                            data.get("intent")
                            or (cached_tc or {}).get("intent")
                            or (targs.get("intent") if isinstance(targs, dict) else "")
                            or (targs.get("i") if isinstance(targs, dict) and isinstance(targs.get("i"), str) else "")
                            or ""
                        ).strip()
                        cmd_val = ""
                        if isinstance(targs, dict):
                            cmd_val = str(
                                targs.get("command")
                                or targs.get("cmd")
                                or targs.get("path")
                                or targs.get("file_path")
                                or ""
                            )
                        elif isinstance(targs, str):
                            cmd_val = targs
                        session._inflight_transcript_tool = {
                            "tool_name": str(tname or "tool"),
                            "command": cmd_val,
                            "args": targs,
                            "call_id": call_id,
                        }
                        if call_id:
                            session._open_transcript_tools[call_id] = session._inflight_transcript_tool
                        await self.record_telemetry(
                            session.session_id,
                            {
                                "source": "omp_jsonl",
                                "hook_event": "PreToolUse",
                                "tool_name": tname,
                                "tool_input": targs,
                                "call_id": call_id,
                                "tool_title": intent or None,
                                "step_title": intent or None,
                            },
                        )
                        if tname == "ask" and isinstance(targs, dict):
                            qs = targs.get("questions") or []
                            q0 = qs[0] if qs and isinstance(qs[0], dict) else targs
                            q_header = str(q0.get("header") or q0.get("id") or "OMP Ask")
                            q_prompt = str(q0.get("question") or "Sub-Agent is asking a question")
                            raw_opts = q0.get("options") or []
                            opt_labels = [
                                str(o.get("label") or o) if isinstance(o, dict) else str(o)
                                for o in raw_opts
                            ]
                            display_opts = list(opt_labels) + ["Other (type your own)"]
                            await self.register_pending_interaction(
                                session=session,
                                kind="question",
                                title=q_header,
                                prompt=q_prompt,
                                options=display_opts,
                                source="omp_jsonl_ask_tool",
                                request_id=str(data.get("toolCallId") or f"omp-ask-{uuid.uuid4().hex[:6]}"),
                                metadata={
                                    "raw_options_count": len(opt_labels),
                                    "recommended": q0.get("recommended"),
                                    "multi": bool(q0.get("multi", False)),
                                },
                            )
                    elif otype == "message":
                        msg = obj.get("message") or {}
                        role = msg.get("role")
                        content = msg.get("content") or []
                        if role == "user":
                            user_txts = []
                            if isinstance(content, list):
                                for part in content:
                                    if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                                        user_txts.append(str(part["text"]))
                            elif isinstance(content, str) and content.strip():
                                user_txts.append(content.strip())
                            if user_txts:
                                await self.note_native_user_prompt(session, " ".join(user_txts).strip())
                            session._inflight_transcript_tool = None
                            session._open_transcript_tools.clear()
                            if session.pending_interaction:
                                await self.clear_pending_interaction(session)
                            turn_has_step = False
                            if session.status == "completed":
                                self.begin_new_turn(session, status="running")
                        elif role == "toolResult":
                            result_call_id = str(msg.get("toolCallId") or "").strip()
                            session._open_transcript_tools.pop(result_call_id, None)
                            # A finished call asks nothing any more, even if its resolution was lost.
                            session._omp_open_approvals.pop(result_call_id, None)
                            session._inflight_transcript_tool = next(
                                reversed(session._open_transcript_tools.values()), None
                            )
                            pending = session.pending_interaction
                            pending_call_id = str(((pending or {}).get("metadata") or {}).get("call_id") or "")
                            # A side-by-side call's result does not answer the approval of another call.
                            if pending and (not pending_call_id or not result_call_id
                                            or pending_call_id == result_call_id):
                                await self.clear_pending_interaction(session)
                            tr_payload: Dict[str, Any] = {
                                "source": "omp_jsonl",
                                "hook_event": "PostToolUse",
                                "tool_name": msg.get("toolName"),
                                "tool_response": content,
                                "call_id": result_call_id,
                            }
                            if "isError" in msg:
                                tr_payload["tool_ok"] = not bool(msg.get("isError"))
                            await self.record_telemetry(session.session_id, tr_payload)
                        elif role == "assistant" and msg.get("stopReason") == "error":
                            # pi-ai persists a failed model call as an assistant message with
                            # stopReason "error" and errorMessage; omp usually retries it at once
                            # (its auto-retry recovery is written on the same record). Only an error
                            # still last after OMP_ERROR_TURN_END_SEC means the turn is over.
                            error_message = str(
                                msg.get("errorMessage") or "omp reported a model error"
                            ).strip()
                            info = classify_engine_error(
                                error_message, http_status=msg.get("errorStatus")
                            )
                            error_hold = (info, time.monotonic())
                            session.current_activity = (
                                f"Engine error ({info['kind']}) — waiting to see if omp retries: "
                                f"{error_message[:80]}"
                            )
                            await self.persist_session(session)
                        elif role == "assistant" and isinstance(content, list):
                            thoughts = []
                            texts = []
                            has_tool_use = False
                            for part in content:
                                if not isinstance(part, dict):
                                    continue
                                ptype = part.get("type")
                                if ptype == "thinking" and part.get("thinking"):
                                    thoughts.append(str(part["thinking"]).strip())
                                elif ptype == "text" and part.get("text"):
                                    texts.append(str(part["text"]).strip())
                                elif ptype in ("toolCall", "tool_use"):
                                    has_tool_use = True
                                    turn_has_step = True
                                    tc_id = str(part.get("id") or "").strip()
                                    tc_args = part.get("arguments") if isinstance(part.get("arguments"), dict) else {}
                                    tc_intent = str(
                                        part.get("intent")
                                        or (tc_args.get("i") if isinstance(tc_args.get("i"), str) else "")
                                        or ""
                                    ).strip()
                                    if tc_id:
                                        if len(pending_tool_calls) >= 64:
                                            pending_tool_calls.pop(next(iter(pending_tool_calls)), None)
                                        pending_tool_calls[tc_id] = {
                                            "name": str(part.get("name") or ""),
                                            "arguments": tc_args,
                                            "intent": tc_intent,
                                        }
                                    if part.get("name") == "ask" and isinstance(part.get("arguments"), dict):
                                        targs = part["arguments"]
                                        qs = targs.get("questions") or []
                                        q0 = qs[0] if qs and isinstance(qs[0], dict) else targs
                                        q_header = str(q0.get("header") or q0.get("id") or "OMP Ask")
                                        q_prompt = str(q0.get("question") or "Sub-Agent is asking a question")
                                        raw_opts = q0.get("options") or []
                                        opt_labels = [
                                            str(o.get("label") or o) if isinstance(o, dict) else str(o)
                                            for o in raw_opts
                                        ]
                                        display_opts = list(opt_labels) + ["Other (type your own)"]
                                        await self.register_pending_interaction(
                                            session=session,
                                            kind="question",
                                            title=q_header,
                                            prompt=q_prompt,
                                            options=display_opts,
                                            source="omp_jsonl_ask_tool",
                                            request_id=str(part.get("id") or f"omp-ask-{uuid.uuid4().hex[:6]}"),
                                            metadata={
                                                "raw_options_count": len(opt_labels),
                                                "recommended": q0.get("recommended"),
                                                "multi": bool(q0.get("multi", False)),
                                            },
                                        )
                            inter = texts
                            is_end_turn = not has_tool_use and msg.get("stopReason") in OMP_TURN_END_STOP_REASONS
                            final_txt = "\n".join(texts).strip() if is_end_turn else None
                            if final_txt and not turn_has_step:
                                turn_has_step = True
                                await self.record_telemetry(
                                    session.session_id,
                                    {
                                        "source": "omp_jsonl",
                                        "hook_event": "ReportStep",
                                        "tool_name": "llm_inference",
                                        "tool_input": final_txt[:200],
                                    },
                                )
                            await self.record_reasoning_parts(session.session_id, "omp_jsonl", thoughts)
                            await self.record_telemetry(
                                session.session_id,
                                {
                                    "source": "omp_jsonl",
                                    "hook_event": "TurnComplete" if is_end_turn else "AssistantMessage",
                                    "intermediate_messages": inter,
                                    "final_assistant_text": final_txt,
                                },
                            )
                            if is_end_turn:
                                # This row is the turn's durable end: the sweep must not complete
                                # it again (begin_new_turn raises the floor for the next turn).
                                session._native_turn_end_offset = record_end
                    applying = None
                if error_hold is not None:
                    # The quiet window is shared with the tail sweep: both paths read and update
                    # the same monotonic mark, so a "still working" screen seen by either one
                    # gives the retried record a full window before the old error may end the turn.
                    now = time.monotonic()
                    busy_at = session._omp_error_busy_at
                    quiet_since = max(error_hold[1], busy_at) if busy_at is not None else error_hold[1]
                    if now - quiet_since >= OMP_ERROR_TURN_END_SEC:
                        if self._tui_screen_shows_work(session):
                            # omp is still retrying/thinking on screen (a retry with max thinking
                            # plus TTFT can outlast the hold by minutes), so the error row is not
                            # the turn's end yet. The error class does not decide this: only the
                            # live screen says whether omp actually stopped, and a later record
                            # clears the hold either way.
                            session._omp_error_busy_at = time.monotonic()
                        else:
                            info = error_hold[0]
                            # Claim every row read so far: the sweep and the next turn treat this
                            # error as the end of the current turn, not as an answer to complete
                            # twice. Only once the turn really ends: an interaction awaiting the
                            # parent declines the end, and claiming past the row would lose it for
                            # the rest of the session.
                            if await self._end_engine_error_turn(session, "omp", info):
                                session._native_turn_end_offset = offset
                                error_hold = None
                            else:
                                # Restart the window: the engine's retry record gets its full time
                                # from the moment the parent answers the interaction, not from the
                                # first row.
                                error_hold = (info, time.monotonic())
                                session._omp_error_busy_at = None
            except PersistenceRecordTooLarge as exc:
                # An unstorable record is skipped; the batch's remaining records are still read
                # on the next pass instead of being thrown away with it.
                self._skip_unstorable_record(session, "OMP session watcher", exc)
                if applying is not None:
                    offset = applying[1]
            except PersistenceUnavailable:
                raise
            except Exception as exc:
                # One record the watcher cannot apply must not cost the rest of the batch (the
                # already-read rows would be lost with its offset): only that record is skipped,
                # and the turn-end sweep completes the turn if it was the turn's last one.
                logger.warning("OMP session watcher skipped a record (%s): %s", session.session_id, exc)
                if applying is not None:
                    offset = applying[1]
            await asyncio.sleep(TRANSCRIPT_TAIL_INTERVAL_SEC)

    @classmethod
    def _omp_turn_end_record(
        cls, path: Path, after_offset: int
    ) -> Optional[Tuple[int, int, str, Optional[Dict[str, Any]]]]:
        """(start, end, final text, error) when omp's session file ends with a finished turn.

        omp writes a turn's answer as an assistant message with no tool call and a terminal
        stopReason; any row after it (a tool start, a user message) means the turn went on. A turn
        that gave up on the model call ends with stopReason "error" instead, and its entry carries
        the classified error (the text is empty). Only a row starting at or after `after_offset`
        counts, so a turn already accounted for — or an answer a resumed session inherited — never
        completes the new turn.
        """
        try:
            size = Path(path).stat().st_size
        except OSError:
            return None
        if size <= after_offset:
            return None
        read_from = max(int(after_offset), size - OMP_TURN_END_TAIL_SCAN_BYTES)
        try:
            with Path(path).open("rb") as stream:
                stream.seek(read_from)
                blob = stream.read(size - read_from)
        except OSError:
            return None
        # The last COMPLETE row: a row still being written has no trailing newline yet.
        line_end = blob.rfind(b"\n")
        if line_end < 0:
            return None
        line_start = blob.rfind(b"\n", 0, line_end) + 1
        start = read_from + line_start
        if start < after_offset:
            return None
        try:
            obj = json.loads(blob[line_start:line_end].decode("utf-8", "replace"))
        except Exception:
            return None
        msg = obj.get("message") if isinstance(obj, dict) else None
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            return None
        if msg.get("stopReason") == "error":
            message = str(msg.get("errorMessage") or "omp reported a model error").strip()
            info = classify_engine_error(message, http_status=msg.get("errorStatus"))
            return start, read_from + line_end + 1, "", info
        if msg.get("stopReason") not in OMP_TURN_END_STOP_REASONS:
            return None
        texts: List[str] = []
        for part in msg.get("content") or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") in ("toolCall", "tool_use"):
                return None
            if part.get("type") == "text" and part.get("text"):
                texts.append(str(part["text"]).strip())
        text = "\n".join(part for part in texts if part).strip()
        if not text:
            return None
        return start, read_from + line_end + 1, text, None

    async def _sweep_omp_turn_ends(self) -> int:
        """Completes an omp turn whose last record the tail watcher never applied.

        The watcher makes a turn end immediate, but it is a live tail: a record it could not
        apply (one exception inside a record's processing), or a watcher that ended, used to
        leave the session "running" for good — the group wait never settled and the final
        response stayed empty although the session file already held it. The file is the
        durable record, so the same turn-end rule is applied to its tail here.
        """
        completed = 0
        for session in list(self.sessions.values()):
            try:
                if (session.engine or "").strip().lower() != "omp" or session.kind != "tui":
                    continue
                if session.status not in ("starting", "running") or session.pending_interaction is not None:
                    continue
                if not session.transcript_path or not session.is_process_alive():
                    continue
                # The claim below must belong to the turn this read was started for: a new turn
                # begins while the read runs in a worker (a follow-up message right after the
                # answer), raises the offset and bumps the turn id, and writing the older offset
                # over it would complete the new turn with the previous answer.
                start_offset = int(getattr(session, "_native_turn_end_offset", 0) or 0)
                turn_id = session.turn_id
                found = await asyncio.to_thread(
                    self._omp_turn_end_record,
                    Path(str(session.transcript_path)),
                    start_offset,
                )
                if not found or self.sessions.get(session.session_id) is not session:
                    continue
                if int(getattr(session, "_native_turn_end_offset", 0) or 0) != start_offset \
                        or session.turn_id != turn_id:
                    continue
                if session.status not in ("starting", "running") or session.pending_interaction is not None:
                    continue
                _start, end, text, error_info = found
                if error_info is not None:
                    # The file's own mtime is the durable retry window: an error row still last
                    # after OMP_ERROR_TURN_END_SEC means omp did not retry, so the turn is over.
                    # A live screen that still shows omp working outranks the file: it is retrying
                    # (backoff + thinking + TTFT can outlast the window by minutes), and ending the
                    # turn now would publish a false engine_error. The quiet window restarts at
                    # the last busy observation on the mark shared with the watcher, so the
                    # retried record gets a full window to flush once the screen clears.
                    now = time.monotonic()
                    if self._tui_screen_shows_work(session):
                        session._omp_error_busy_at = now
                        continue
                    try:
                        age = time.time() - Path(str(session.transcript_path)).stat().st_mtime
                    except OSError:
                        age = 0.0
                    if age < OMP_ERROR_TURN_END_SEC:
                        continue
                    busy_at = getattr(session, "_omp_error_busy_at", None)
                    if busy_at is not None and now - busy_at < OMP_ERROR_TURN_END_SEC:
                        continue
                if error_info is not None:
                    # Only a turn that really ended is claimed: declining to end it (an
                    # interaction is pending) keeps the row for the next pass instead of losing it.
                    if await self._end_engine_error_turn(session, "omp", error_info):
                        session._native_turn_end_offset = end
                        session._inflight_transcript_tool = None
                        completed += 1
                    continue
                # Claim the row first: the watcher or a second sweep pass must not emit it again.
                session._native_turn_end_offset = end
                session._inflight_transcript_tool = None
                await self.record_worker_event(
                    session.session_id,
                    {
                        "type": "turn_completed",
                        "category": "turn_completed",
                        "status": "turn_idle",
                        "content": text,
                        "data": {"source": "omp_tail_sweep"},
                    },
                )
                completed += 1
            except Exception:
                logger.exception("Turn-end sweep failed for %s", session.session_id)
        return completed

    async def _omp_turn_end_sweep_loop(self):
        while not self._shutting_down:
            await asyncio.sleep(OMP_TURN_END_SWEEP_INTERVAL_SEC)
            await self._sweep_omp_turn_ends()

    @staticmethod
    def _kimi_resolved_interaction_ids(lines: List[str]) -> Set[str]:
        """D7: ids of the `interaction.resolved` records in one read of kimi's wire.jsonl."""
        ids: Set[str] = set()
        for raw in lines:
            if '"interaction.resolved"' not in raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            if obj.get("type") == "interaction.resolved" and obj.get("id"):
                ids.add(str(obj["id"]))
        return ids

    async def _drain_kimi_wire_interactions_once(self, session: AgentSession) -> Optional[Dict[str, Any]]:
        """Synchronously drains Kimi's wire.jsonl for interaction.request / interaction.resolved."""
        tpath = getattr(session, "transcript_path", None)
        if not tpath:
            return session.pending_interaction
        target_file = Path(tpath)
        if not target_file.is_file():
            return session.pending_interaction
        offset = int(getattr(session, "_kimi_wire_interaction_offset", 0) or 0)
        try:
            lines, session._kimi_wire_interaction_offset = read_complete_lines(target_file, offset)
            if not lines:
                return session.pending_interaction
            resolved_in_batch = self._kimi_resolved_interaction_ids(lines)
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("type") == "interaction.request":
                    req_id = str(obj.get("id") or f"kimi-int-{uuid.uuid4().hex[:6]}")
                    ikind = obj.get("kind") or "question"
                    req_obj = obj.get("request") or {}
                    if req_id in resolved_in_batch:
                        cand = getattr(session, "_unadopted_screen_interaction", None)
                        if cand and session.pending_interaction is not cand and cand.get("kind") == (
                            "approval_request" if ikind == "approval" else "question"
                        ):
                            session._unadopted_screen_interaction = None
                        continue
                    if ikind == "approval":
                        disp = req_obj.get("display") or {}
                        cmd_str = disp.get("command") or req_obj.get("description") or req_obj.get("action") or "action"
                        await self.register_pending_interaction(
                            session=session,
                            kind="approval_request",
                            title=f"Kimi Approval: {req_obj.get('toolName') or 'Shell'} ({req_obj.get('action') or 'run'})",
                            prompt=f"Command/Action requiring approval: {cmd_str}",
                            options=[
                                "Approve once",
                                "Approve for this session",
                                "Reject",
                                "Reject with feedback",
                            ],
                            source="kimi_wire_jsonl_interaction_request",
                            request_id=req_id,
                            metadata={"command": str(disp.get("command") or "")},
                        )
                    else:
                        qs = req_obj.get("questions") or []
                        q0 = qs[0] if qs and isinstance(qs[0], dict) else req_obj
                        q_header = str(q0.get("header") or "Kimi Question")
                        q_prompt = str(q0.get("question") or "Sub-Agent is asking a question")
                        raw_opts = q0.get("options") or []
                        opt_labels = [
                            f"{o.get('label', '')}" + (f" — {o.get('description')}" if o.get("description") else "")
                            if isinstance(o, dict)
                            else str(o)
                            for o in raw_opts
                        ]
                        display_opts = list(opt_labels) + ["Other (custom text input)"]
                        await self.register_pending_interaction(
                            session=session,
                            kind="question",
                            title=q_header,
                            prompt=q_prompt,
                            options=display_opts,
                            source="kimi_wire_jsonl_interaction_request",
                            request_id=req_id,
                            metadata={
                                "raw_options_count": len(opt_labels),
                                "multi_select": bool(q0.get("multi_select", False)),
                            },
                        )
                elif obj.get("type") == "interaction.resolved":
                    await self.clear_pending_interaction(session, str(obj.get("id") or ""))
        except PersistenceUnavailable:
            raise
        except Exception:
            pass
        return session.pending_interaction

    async def _watch_kimi_session(self, session: AgentSession, root: Optional[Path] = None):
        """Live tails Kimi Code CLI's wire.jsonl for toolCalls, assistant thoughts/messages, and turn ends.

        `root` points the watcher at a synthetic copy of the layout for tests; production uses
        ~/.kimi-code/sessions/<session>/agents/main/wire.jsonl.
        """
        kimi_root = (
            Path(root) if root is not None else kimi_store_root() / "sessions"
        )
        if not kimi_root.exists():
            return

        target_file: Optional[Path] = None
        offset = 0
        scan_start = time.time()

        if session.resume_attach and session.conversation_ref:
            # Spec §4: kimi appends to the same wire.jsonl; attach and tail from the end.
            session_dir = str(session.conversation_ref.get("session_dir") or "")
            ref_path = os.path.join(session_dir, "agents", "main", "wire.jsonl") if session_dir else ""
            if ref_path and os.path.isfile(ref_path):
                target_file = Path(ref_path)
                offset = int(session.attach_offset or 0)
                await self._claim_transcript(session, target_file)

        while target_file is None and self._transcript_watch_alive(session):
            await asyncio.sleep(self._transcript_scan_interval(time.time() - scan_start))
            if not self._transcript_watch_alive(session):
                break
            # First try exact match via Kimi TUI banner: Session: session_<uuid>
            scr_txt = session.read_screen(max_lines=35).text
            m = re.search(r"(session_[0-9a-f\-]{20,})", scr_txt)
            if m:
                # The TUI banner names the exact conversation, so this path needs no time heuristic;
                # it still must not be a transcript another hub session is already tailing (V2).
                kimi_sid = m.group(1)
                exact = list(kimi_root.rglob(f"{kimi_sid}/agents/main/wire.jsonl"))
                if exact and exact[0].exists() and await self._claim_transcript(session, exact[0]):
                    target_file = exact[0]
                    break

            candidates = []
            for p in kimi_root.rglob("wire.jsonl"):
                try:
                    # V2/Q2: a wire.jsonl that already existed is not this session's; only a session
                    # directory created after the launch. The marker check lives in _claim_conversation.
                    if not self._conversation_created_after(p, session, levels_up=2):
                        continue
                    candidates.append(p)
                except OSError:
                    pass
            target_file = await self._claim_conversation(session, candidates, levels_up=2)
            if target_file:
                break

        if not target_file:
            return
        session.transcript_path = target_file
        session._kimi_wire_interaction_offset = offset
        await self.persist_session(session)

        latest_assistant_text: Optional[str] = None
        turn_has_step = False
        # Current Kimi writes every step twice: streamed loop events as it works, then the whole
        # assistant / tool messages (agent.message.appended, batched at the end of a multi-step
        # turn).  Once the stream is seen, the messages are a second copy of the same step.
        streamed_steps = False
        step_texts: List[str] = []  # streamed text parts of the current step
        # Kimi ends a turn with `turn.ended` (reason completed / cancelled / failed). Builds before
        # 2026-11-13 also wrote a legacy `agent.turn.ended` event in the end-of-turn batch, often
        # after the next prompt; current builds write only `turn.ended` (kimi-ed1ee650 stayed
        # "running" when the watcher waited for the legacy event). Once `turn.ended` is seen, the
        # legacy event is a late copy and must not end the next turn.
        turn_ended_rows = False
        while self._transcript_watch_alive(session):
            try:
                await self._drain_kimi_wire_interactions_once(session)
                lines, offset = read_complete_lines(target_file, offset)
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    self._observe_context_record(session, obj)

                    if obj.get("type") in ("interaction.request", "interaction.resolved"):
                        continue

                    if obj.get("type") == "turn.prompt" and (obj.get("origin") or {}).get("kind") == "user":
                        # K3 (fix 9): kimi's record of a user message the TUI really accepted. The
                        # typed-submit check reads it from the session; no second reader of the file.
                        parts = obj.get("input") or []
                        await self.note_native_user_prompt(session, " ".join(
                            str(p.get("text") or "") for p in parts if isinstance(p, dict)
                        ))
                        turn_has_step = False
                        latest_assistant_text = None
                        step_texts = []
                        if session.status == "completed":
                            self.begin_new_turn(session, status="running")
                        continue

                    if obj.get("type") == "turn.step.retrying":
                        # Kimi retries a failed step on its own; the turn usually recovers. There is
                        # no turn end here, only the activity the parent polls for progress.
                        fields = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
                        next_attempt = fields.get("nextAttempt")
                        max_attempts = fields.get("maxAttempts")
                        attempt = (
                            f"{next_attempt}/{max_attempts}"
                            if next_attempt is not None and max_attempts is not None
                            else str(next_attempt or "?")
                        )
                        error_name = str(fields.get("errorName") or "").strip()
                        error_message = str(fields.get("errorMessage") or "").strip()
                        session.current_activity = f"Retrying ({attempt}): {error_name} {error_message}".strip()
                        await self.persist_session(session)
                        continue

                    turn_end = obj.get("type") == "turn.ended" and obj.get("agentId", "main") == "main"
                    if turn_end:
                        turn_ended_rows = True
                    elif obj.get("kind") == "event" and obj.get("type") == "agent.turn.ended":
                        if turn_ended_rows:
                            continue
                        turn_end = True
                    if turn_end:
                        reason = str(obj.get("reason") or "completed")
                        if reason == "failed":
                            # Current Kimi: a failed turn carries reason "failed" and an error object
                            # (code/name, message, details.statusCode, retryable). A failed turn used
                            # to return done with empty content.
                            raw_error = obj.get("error")
                            error = raw_error if isinstance(raw_error, dict) else {}
                            message = str(
                                error.get("message")
                                or error.get("errorMessage")
                                or (raw_error if isinstance(raw_error, str) else "")
                                or obj.get("errorMessage")
                                or "Kimi reported a failed turn"
                            ).strip()
                            details = error.get("details") if isinstance(error.get("details"), dict) else {}
                            info = classify_engine_error(
                                message,
                                code=error.get("code") or error.get("name"),
                                http_status=details.get("statusCode"),
                            )
                            if isinstance(error.get("retryable"), bool):
                                # The engine's own judgement wins over the kind's default.
                                info["retryable"] = error["retryable"]
                            await self._end_or_hold_engine_error(session, "kimi", info)
                            continue
                        if latest_assistant_text:
                            if not turn_has_step:
                                turn_has_step = True
                                await self.record_telemetry(
                                    session.session_id,
                                    {
                                        "source": "kimi_wire_jsonl",
                                        "hook_event": "ReportStep",
                                        "tool_name": "llm_inference",
                                        "tool_input": latest_assistant_text[:200],
                                    },
                                )
                            session.set_final_response(latest_assistant_text, "native_transcript")
                        await self.record_worker_event(
                            session.session_id,
                            {
                                "type": "turn_completed",
                                "category": "turn_completed",
                                "status": "turn_idle",
                                "content": latest_assistant_text or "",
                            },
                        )
                        step_texts = []
                        continue

                    if obj.get("type") == "context.append_loop_event":
                        ev = obj.get("event") or {}
                        ev_type = ev.get("type")
                        if ev_type in ("content.part", "tool.call", "tool.result"):
                            streamed_steps = True
                        if ev_type == "step.begin":
                            step_texts = []
                        elif ev_type == "content.part":
                            part = ev.get("part") or {}
                            if part.get("type") == "think" and part.get("think"):
                                await self.record_reasoning_parts(session.session_id, "kimi_wire_jsonl", [part["think"]])
                            elif part.get("type") == "text" and part.get("text"):
                                txt = str(part["text"]).strip()
                                # The step's whole text is the answer, as the skipped whole message had it.
                                step_texts.append(txt)
                                latest_assistant_text = "\n".join(step_texts)
                                await self.record_telemetry(
                                    session.session_id,
                                    {
                                        "source": "kimi_wire_jsonl",
                                        "hook_event": "AssistantMessage",
                                        "intermediate_messages": [txt],
                                        "final_assistant_text": txt,
                                    },
                                )
                        elif ev_type == "tool.call":
                            turn_has_step = True
                            await self.record_telemetry(
                                session.session_id,
                                {
                                    "source": "kimi_wire_jsonl",
                                    "hook_event": "PreToolUse",
                                    "tool_name": ev.get("name") or "kimi_tool",
                                    "tool_input": ev.get("args") or "",
                                },
                            )
                        elif ev_type == "tool.result":
                            await self.record_telemetry(
                                session.session_id,
                                {
                                    "source": "kimi_wire_jsonl",
                                    "hook_event": "PostToolUse",
                                    "tool_name": ev.get("name"),
                                    "tool_response": ev.get("output") or ev.get("result") or "",
                                },
                            )
                        continue

                    outer_msg = obj.get("message")
                    if not isinstance(outer_msg, dict):
                        continue
                    inner = outer_msg.get("message") if isinstance(outer_msg.get("message"), dict) else outer_msg
                    role = inner.get("role")
                    content = inner.get("content") or []
                    tool_calls = inner.get("toolCalls") or []
                    if streamed_steps and role in ("assistant", "tool"):
                        continue

                    if role == "assistant":
                        thoughts = []
                        texts = []
                        if isinstance(content, list):
                            for part in content:
                                if not isinstance(part, dict):
                                    continue
                                if part.get("type") == "think" and part.get("think"):
                                    thoughts.append(str(part["think"]).strip())
                                elif part.get("type") == "text" and part.get("text"):
                                    texts.append(str(part["text"]).strip())
                        if texts:
                            latest_assistant_text = "\n".join(texts)
                        await self.record_reasoning_parts(session.session_id, "kimi_wire_jsonl", thoughts)
                        if texts:
                            await self.record_telemetry(
                                session.session_id,
                                {
                                    "source": "kimi_wire_jsonl",
                                    "hook_event": "AssistantMessage",
                                    "intermediate_messages": texts,
                                    "final_assistant_text": latest_assistant_text,
                                },
                            )
                        for tc in tool_calls:
                            turn_has_step = True
                            fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                            tname = fn.get("name") or tc.get("name") or "kimi_tool"
                            targs = fn.get("arguments") or tc.get("arguments") or ""
                            await self.record_telemetry(
                                session.session_id,
                                {
                                    "source": "kimi_wire_jsonl",
                                    "hook_event": "PreToolUse",
                                    "tool_name": tname,
                                    "tool_input": targs,
                                },
                            )
                    elif role == "tool":
                        await self.record_telemetry(
                            session.session_id,
                            {
                                "source": "kimi_wire_jsonl",
                                "hook_event": "PostToolUse",
                                "tool_response": content,
                            },
                        )
            except PersistenceRecordTooLarge as exc:
                self._skip_unstorable_record(session, "Kimi wire watcher", exc)
            except PersistenceUnavailable:
                raise
            except Exception:
                pass
            await asyncio.sleep(TRANSCRIPT_TAIL_INTERVAL_SEC)

    async def _watch_agy_transcript(self, session: AgentSession, root: Optional[Path] = None):
        """Live tails AGY CLI's transcript.jsonl.

        `root` points the watcher at a synthetic copy of the layout for tests; production is
        ~/.gemini/antigravity-cli/brain/<uuid>/.system_generated/logs/transcript.jsonl (V3).
        """
        brain_root = Path(root) if root is not None else agy_brain_root()
        if not brain_root.exists():
            return

        target_file: Optional[Path] = None
        offset = 0
        scan_start = time.time()
        ref_path = ""

        if session.resume_attach and session.conversation_ref:
            # Spec §4: attach directly to the archived brain dir. agy silently starts an EMPTY
            # conversation for an unknown id, so a new conversation dir here means the resume failed.
            brain_dir = str(session.conversation_ref.get("brain_dir") or "")
            ref_path = os.path.join(brain_dir, ".system_generated", "logs", "transcript.jsonl") if brain_dir else ""
            if ref_path and os.path.isfile(ref_path):
                target_file = Path(ref_path)
                offset = int(session.attach_offset or 0)
                await self._claim_transcript(session, target_file)

        if target_file is None and session.resume_attach and ref_path:
            # A3/V3: the archived brain dir is the reference. Some brain dirs hold no
            # transcript.jsonl until the resumed turn writes one, so wait for that file INSIDE the
            # same dir — and keep looking for a different new conversation, which is the failure.
            resume_attach_offset = int(session.attach_offset or 0)
            verify_deadline = self._session_spawn_anchor(session) + AGY_RESUME_VERIFY_WINDOW_SEC
            # R7: the wait for the transcript file gets its own 120 s deadline. The 30 s verify
            # window is only about stray conversations; the old loop spun for the session's whole
            # life when the file never appeared, and gave up at the first failed claim.
            transcript_deadline = time.time() + AGY_RESUME_TRANSCRIPT_WAIT_SEC
            while target_file is None and self._transcript_watch_alive(session):
                if time.time() > transcript_deadline:
                    logger.warning(
                        "agy 恢复：%.0f 秒内未能接管 transcript %s，停止监听会话 %s",
                        AGY_RESUME_TRANSCRIPT_WAIT_SEC, ref_path, session.session_id,
                    )
                    return
                if os.path.isfile(ref_path):
                    candidate = Path(ref_path)
                    if await self._claim_transcript(session, candidate):
                        target_file = candidate
                        offset = resume_attach_offset
                        break
                    # R7: a failed claim means another watcher still owns the file; keep waiting
                    # (until the deadline above) instead of abandoning the resume.
                if time.time() <= verify_deadline:
                    stray = self._agy_new_conversation_dir(session, brain_root)
                    if stray is not None:
                        await self._mark_agy_resume_failed(session)
                        return
                await asyncio.sleep(0.5)
            if target_file is None:
                return

        while target_file is None and not session.resume_attach and self._transcript_watch_alive(session):
            await asyncio.sleep(self._transcript_scan_interval(time.time() - scan_start))
            if not self._transcript_watch_alive(session):
                break
            # Off the event loop: four agy sessions starting together once kept the loop busy with
            # back-to-back walks of the whole brain tree, and the hub stopped answering.
            candidates = await asyncio.to_thread(self._agy_new_transcripts, session, brain_root)
            target_file = await self._claim_conversation(session, candidates, levels_up=2)
            if target_file:
                break

        if not target_file:
            return

        attach_size = int(session.attach_offset or 0)
        resume_confirmed = not session.resume_attach
        # A3: the stray scan is bounded to the first 30 s after the resume spawn; past that it stops.
        verify_deadline = self._session_spawn_anchor(session) + AGY_RESUME_VERIFY_WINDOW_SEC
        stray_scan_at = 0.0  # the folder scan runs at most every TRANSCRIPT_RESCAN_INTERVAL_SEC
        turn_has_step = False
        # agy tasks this turn handed to its own background runner and whose result has not come
        # back yet, by the id its start row and its callback both name. A turn end waits for them
        # with no time limit (owner, 2026-11-15); only a new user turn clears the ledger.
        bg_tasks: Set[str] = set()
        # The last ERROR_MESSAGE row while nothing has followed it: (error text, monotonic time seen).
        error_tail: Optional[Tuple[str, float]] = None
        while self._transcript_watch_alive(session):
            if session.resume_attach and not resume_confirmed:
                try:
                    if os.path.getsize(target_file) > attach_size:
                        resume_confirmed = True
                except OSError:
                    pass
                if (not resume_confirmed and time.time() <= verify_deadline
                        and time.monotonic() >= stray_scan_at):
                    stray_scan_at = time.monotonic() + TRANSCRIPT_RESCAN_INTERVAL_SEC
                    stray = self._agy_new_conversation_dir(session, brain_root)
                    if stray is not None:
                        await self._mark_agy_resume_failed(session)
                        return
            try:
                lines, offset = read_complete_lines(target_file, offset)
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    self._observe_context_record(session, obj)
                    if obj.get("type") == "ERROR_MESSAGE":
                        err_txt = str(obj.get("error") or obj.get("content") or "").strip() or "agy engine error"
                        error_tail = (err_txt, time.monotonic())
                        await self.record_worker_event(
                            session.session_id,
                            {"type": "error", "category": "progress", "status": "running", "content": err_txt},
                        )
                        continue
                    error_tail = None  # any later row means agy recovered or moved on
                    if obj.get("type") == "SYSTEM_MESSAGE":
                        # agy delivers a background task's result as a system message naming the
                        # task as its sender. That task is no longer outstanding; the planner row
                        # the callback triggers is the one that can end the turn.
                        msg_text = str(obj.get("content") or "")
                        if AGY_BG_TASK_DONE_RE.search(msg_text):
                            for task_id in AGY_MESSAGE_SENDER_RE.findall(msg_text):
                                bg_tasks.discard(task_id)
                        continue
                    if obj.get("type") == "USER_INPUT":
                        user_txt = str(obj.get("content") or "").strip()
                        if user_txt:
                            await self.note_native_user_prompt(session, user_txt)
                        session._inflight_transcript_tool = None
                        session._agy_response_tools = []
                        # A new turn supersedes a task the previous one still had in the ledger:
                        # its finish message would name an id nothing waits for any more, and the
                        # stale id must not suppress this turn's end.
                        bg_tasks.clear()
                        if session.pending_interaction is not None:
                            await self.clear_pending_interaction(session)
                        turn_has_step = False
                        if session.status == "completed":
                            self.begin_new_turn(session, status="running")
                        continue
                    if obj.get("type") == "GENERIC":
                        session._inflight_transcript_tool = None
                        session._agy_response_tools = []
                        if session.pending_interaction is not None:
                            await self.clear_pending_interaction(session)
                        gen_content = str(obj.get("content") or "").strip()
                        # A long command agy moved to its own background runner: the row that
                        # starts it names the task its callback will carry.
                        bg_tasks.update(AGY_BG_TASK_START_RE.findall(gen_content))
                        await self.record_telemetry(
                            session.session_id,
                            {
                                "source": "agy_transcript",
                                "hook_event": "PostToolUse",
                                "tool_response": gen_content[:2000],
                            },
                        )
                        continue
                    if obj.get("type") == "PLANNER_RESPONSE":
                        thinking = (obj.get("thinking") or "").strip()
                        content = (obj.get("content") or "").strip()
                        tcalls = obj.get("tool_calls") or []
                        # The real store writes tool_calls as a JSON string; an empty list (or an
                        # absent key) is the end-of-turn marker W6 needs.
                        if isinstance(tcalls, str):
                            try:
                                tcalls = json.loads(tcalls) if tcalls.strip() else []
                            except Exception:
                                tcalls = []
                        if not isinstance(tcalls, list):
                            tcalls = []
                        await self.record_reasoning_parts(session.session_id, "agy_transcript", [thinking])
                        if content:
                            await self.record_telemetry(
                                session.session_id,
                                {
                                    "source": "agy_transcript",
                                    "hook_event": "AssistantMessage",
                                    "intermediate_messages": [content],
                                    "final_assistant_text": content or None,
                                },
                            )
                        response_calls: List[Dict[str, Any]] = []
                        for tc in tcalls:
                            if isinstance(tc, dict):
                                turn_has_step = True
                                tname = tc.get("name") or tc.get("tool_name") or "agy_tool"
                                targs = tc.get("args") or tc.get("arguments") or ""
                                parsed_tc_args = targs if isinstance(targs, dict) else {}
                                if isinstance(targs, str):
                                    try:
                                        parsed_tc_args = json.loads(targs) if targs.strip() else {}
                                    except Exception:
                                        parsed_tc_args = {}
                                if not isinstance(parsed_tc_args, dict):
                                    parsed_tc_args = {}
                                # agy writes every argument value as JSON text
                                # (`"CommandLine": "\"ls\""`); decode them once here.
                                parsed_tc_args = json_valued_arguments(parsed_tc_args)
                                if parsed_tc_args:
                                    targs = parsed_tc_args
                                tc_cmd = str(
                                    parsed_tc_args.get("CommandLine")
                                    or parsed_tc_args.get("command")
                                    or parsed_tc_args.get("Path")
                                    or parsed_tc_args.get("path")
                                    or (targs if isinstance(targs, str) else "")
                                    or ""
                                )
                                session._inflight_transcript_tool = {
                                    "tool_name": str(tname),
                                    "command": tc_cmd,
                                    "args": parsed_tc_args or targs,
                                    "call_id": str(tc.get("id") or obj.get("step_index") or ""),
                                }
                                response_calls.append(session._inflight_transcript_tool)
                                await self.record_telemetry(
                                    session.session_id,
                                    {
                                        "source": "agy_transcript",
                                        "hook_event": "PreToolUse",
                                        "tool_name": tname,
                                        "tool_input": targs,
                                    },
                                )
                                if tname in ("ask_question", "default_api:ask_question"):
                                    parsed_args = targs if isinstance(targs, dict) else {}
                                    if isinstance(targs, str):
                                        try:
                                            parsed_args = json.loads(targs)
                                        except Exception:
                                            parsed_args = {}
                                    qs = parsed_args.get("questions") or []
                                    q0 = qs[0] if qs and isinstance(qs[0], dict) else parsed_args
                                    q_prompt = str(q0.get("question") or "AGY Sub-Agent is asking a question")
                                    raw_opts = [str(o) for o in (q0.get("options") or [])]
                                    await self.register_pending_interaction(
                                        session=session,
                                        kind="question",
                                        title="AGY ask_question",
                                        prompt=q_prompt,
                                        options=raw_opts + ["Other (custom text input)"],
                                        source="agy_transcript_ask_question",
                                        request_id=f"agy-ask-{obj.get('step_index', uuid.uuid4().hex[:6])}",
                                        metadata={
                                            "raw_options_count": len(raw_opts),
                                            "multi_select": bool(q0.get("is_multi_select", False)),
                                        },
                                    )
                        if response_calls:
                            # Every call of this planner response, not only the last: an agy
                            # approval prompt must fit exactly one of them.
                            session._agy_response_tools = response_calls
                        if not tcalls:
                            # W6: a planner response with no pending tool calls is AGY's end of
                            # turn; the next transcript row is a new USER_INPUT (or the file ends).
                            # On a resume the watcher attaches at the old file size, so every event
                            # here belongs to a new turn and only one is emitted per turn.
                            # A background task still outstanding means it is NOT the end: agy
                            # ended this planner step only to wait for that task's callback, and
                            # completing here handed the parent the "I have launched ..." line as
                            # the answer before the callback started the very next step.
                            if bg_tasks:
                                session.current_activity = (
                                    f"Waiting for background task {', '.join(sorted(bg_tasks)[:3])}"
                                )
                                await self.persist_session(session)
                                continue
                            final_text = content or ""
                            if final_text:
                                if not turn_has_step:
                                    turn_has_step = True
                                    await self.record_telemetry(
                                        session.session_id,
                                        {
                                            "source": "agy_transcript",
                                            "hook_event": "ReportStep",
                                            "tool_name": "llm_inference",
                                            "tool_input": final_text[:200],
                                        },
                                    )
                                session.set_final_response(final_text, "native_transcript")
                            await self.record_worker_event(
                                session.session_id,
                                {
                                    "type": "turn_completed",
                                    "category": "turn_completed",
                                    "status": "turn_idle",
                                    "content": final_text,
                                },
                            )
                if error_tail is not None and time.monotonic() - error_tail[1] >= AGY_ERROR_TURN_END_SEC:
                    err_txt = error_tail[0]
                    # Keep the tail until the turn really ends: an interaction awaiting the parent
                    # declines the end, and dropping the tail here would forget the error row.
                    if await self._end_agy_error_turn(session, err_txt):
                        error_tail = None
            except PersistenceRecordTooLarge as exc:
                self._skip_unstorable_record(session, "AGY transcript watcher", exc)
            except PersistenceUnavailable:
                raise
            except Exception:
                pass
            await asyncio.sleep(TRANSCRIPT_TAIL_INTERVAL_SEC)

    async def _end_engine_error_turn(
        self,
        session: AgentSession,
        engine_label: str,
        info: Dict[str, Any],
        extra_data: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """An engine's own failure ended the turn: mark it as an error, never as an answer.

        It ends the way a normal turn does (turn_completed, so the parent's wait URL returns done),
        with data.outcome "error", the classified error and a final response that says so. The
        final response's source is engine_error, the highest priority, so no screen, transcript
        summary or native row can replace it later — including on a terminate/archive write. A
        turn that is already over, or waits on the parent, is left alone.

        Returns whether the turn really ended: a caller must not claim an offset past the error
        row (or clear its own hold) when this returned False, or the row is lost and the turn
        hangs once the parent answers the interaction.
        """
        if session.status not in ("starting", "running") or session.pending_interaction is not None:
            return False
        kind = str(info.get("kind") or "other")
        message = str(info.get("message") or "")
        retryable = bool(info.get("retryable"))
        summary = engine_error_summary(engine_label, {"kind": kind, "message": message})
        data: Dict[str, Any] = {
            "outcome": "error", "error": message, "error_kind": kind, "retryable": retryable,
        }
        if extra_data:
            data.update(extra_data)
        session._inflight_transcript_tool = None
        session._agy_response_tools = []
        session._omp_error_busy_at = None
        # The helper's own outcome fields also cover the duplicate guard below (a turn_completed
        # already emitted by another observer returns before the event data is applied).
        session.last_turn_outcome = "error"
        session.last_turn_error = {"kind": kind, "retryable": retryable, "message": message}
        session.set_final_response(summary, "engine_error")
        await self.record_worker_event(
            session.session_id,
            {
                "type": "turn_completed",
                "category": "turn_completed",
                "status": "turn_idle",
                "content": summary,
                "data": data,
            },
        )
        session.current_activity = f"Turn ended on an engine error ({kind}) — idle at prompt: {message[:80]}"
        await self.persist_session(session)
        return True

    async def _end_agy_error_turn(self, session: AgentSession, error: str) -> bool:
        """agy gave up on a model call (its last row is an ERROR_MESSAGE) and is idle at its prompt."""
        return await self._end_engine_error_turn(session, "agy", classify_engine_error(error))

    async def _end_or_hold_engine_error(
        self,
        session: AgentSession,
        engine_label: str,
        info: Dict[str, Any],
        extra_data: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """End the turn now, or hold the error for the screen poll when a prompt blocks the end.

        A one-shot error record (codex `task_complete`, kimi `turn.ended failed`, claude
        `isApiErrorMessage`) is consumed as it is read, so a refused end would otherwise leave the
        turn running with nothing left to end it. The hold is cleared by begin_new_turn and by any
        turn end (record_worker_event), so it can never end a later turn or end one twice.
        """
        if await self._end_engine_error_turn(session, engine_label, info, extra_data):
            return True
        session._pending_engine_error = (
            engine_label,
            dict(info),
            dict(extra_data) if extra_data else None,
        )
        return False

    async def _retry_pending_engine_error(self, session: AgentSession) -> bool:
        """End a held one-shot engine error once the interaction that refused it is answered."""
        held = session._pending_engine_error
        if not held:
            return False
        engine_label, info, extra_data = held
        if not await self._end_engine_error_turn(session, engine_label, info, extra_data):
            return False
        session._pending_engine_error = None
        return True

    @staticmethod
    def _agy_conversation_is_durable(brain_dir: Path) -> bool:
        """A3/V3: a real agy conversation dir — or its conversations/<uuid>.db — not a bare dir.

        The old check keyed on transcript.jsonl existing, which the real store disproves: 2 of the
        60 brain dirs there hold no transcript at all. The brain dir (with content) and the SQLite
        conversation store are the durable signals.
        """
        p = Path(brain_dir)
        try:
            if not p.is_dir():
                return False
            # The store is a sibling of the brain dir: <root>/conversations/<uuid>.db beside
            # <root>/brain/<uuid> (confirmed against the real antigravity-cli layout), never a child
            # of the brain dir — a "conversations" folder inside brain/ is not a conversation.
            db = p.parent.parent / "conversations" / f"{p.name}.db"
            if db.is_file():
                return True
            return any(p.iterdir())
        except OSError:
            return False

    @classmethod
    def _agy_new_transcripts(cls, session: AgentSession, brain_root: Path) -> List[Path]:
        """Transcripts of the conversations started after this session's process.

        agy keeps one conversation per brain/<uuid> dir with its transcript at
        .system_generated/logs/transcript.jsonl, so this checks that one path in each top-level
        dir (a few hundred stats) instead of walking every nested dir (thousands). Runs in a
        worker thread.
        """
        try:
            entries = list(os.scandir(brain_root))
        except OSError:
            return []
        found: List[Path] = []
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
                path = Path(entry.path) / ".system_generated" / "logs" / "transcript.jsonl"
                if not path.is_file():
                    continue
                # V2/Q2: the conversation must be younger than this session's process. A
                # transcript that already existed belongs to somebody else.
                if cls._conversation_created_after(path, session, levels_up=2):
                    found.append(path)
            except OSError:
                continue
        return found

    def _agy_new_conversation_dir(self, session: AgentSession, brain_root: Path) -> Optional[Path]:
        """A3: a conversation dir that proves the resumed agy opened a NEW conversation.

        Only within AGY_RESUME_VERIFY_WINDOW_SEC after the resume spawn, only a dir that is not the
        archived one, and only when it cannot belong to another agy session that is still starting
        (such a dir is "unknown", never a failure — one resume must not fail another's).
        """
        anchor = self._session_spawn_anchor(session)
        now = time.time()
        if now - anchor > AGY_RESUME_VERIFY_WINDOW_SEC:
            return None
        ref = session.conversation_ref or {}
        ref_id = str(ref.get("conversation_id") or "")
        claimed_dirs = {
            str((s.conversation_ref or {}).get("brain_dir") or "")
            for s in list(self.sessions.values())
            if s is not session
        }
        claimed_dirs.discard("")
        pending_elsewhere = False
        for other in list(self.sessions.values()):
            if other is session or (other.engine or "").strip().lower() != "agy":
                continue
            if other.conversation_ref or not other.is_process_alive():
                continue
            other_anchor = self._session_spawn_anchor(other)
            if (anchor - 1.0) <= other_anchor <= now:
                pending_elsewhere = True
                break
        try:
            children = list(Path(brain_root).iterdir())
        except OSError:
            return None
        for child in children:
            try:
                if not child.is_dir() or child.name == ref_id or str(child) in claimed_dirs:
                    continue
                created, exact = self._conversation_creation_time(child, levels_up=0)
                if created is None:
                    continue
                slack = AGY_CONVERSATION_ANCHOR_SLACK_SEC if exact else 1.0
                if created < (anchor - slack):
                    continue
                if not self._agy_conversation_is_durable(child):
                    continue
                if pending_elsewhere:
                    # Another agy session spawned in the same window has not claimed a conversation
                    # yet, so this new dir may be its own: answer "unknown", do not fail this resume.
                    continue
                return child
            except OSError:
                continue
        return None

    async def _mark_agy_resume_failed(self, session: AgentSession) -> None:
        session.resumable = False
        session.resume_block_reason = AGY_RESUME_FAILURE_MESSAGE
        await self.db.update_archive_fields(
            session.session_id, resumable=0, resume_block_reason=AGY_RESUME_FAILURE_MESSAGE
        )
        session.emit_virtual_ansi(f"\r\n\x1b[1;31m✖ {AGY_RESUME_FAILURE_MESSAGE}\x1b[0m\r\n")
        await self.record_worker_event(
            session.session_id,
            {
                "type": "error",
                "category": "lifecycle",
                "status": "failed",
                "content": AGY_RESUME_FAILURE_MESSAGE,
            },
        )

    def _claude_session_projects_root(self, session: Optional[AgentSession] = None) -> Path:
        if session is not None:
            snap = getattr(session, "profile_snapshot", None) or {}
            env_map = snap.get("env") if isinstance(snap.get("env"), dict) else {}
            prof = self.profiles.get(session.profile_id) or {}
            prof_env = prof.get("env") if isinstance(prof.get("env"), dict) else {}
            cfg = (
                snap.get("config_dir")
                or env_map.get("CLAUDE_CONFIG_DIR")
                or prof.get("config_dir")
                or prof_env.get("CLAUDE_CONFIG_DIR")
            )
            if cfg and str(cfg).strip():
                return claude_projects_root(str(cfg).strip())
        return claude_projects_root()

    async def _watch_claude_session(self, session: AgentSession, root: Optional[Path] = None):
        """Live tails Claude Code CLI's session JSONL (`~/.claude/projects/<slug>/<session-uuid>.jsonl`).

        `root` points the watcher at a synthetic copy of the layout for tests; production uses
        `claude_projects_root()` (honoring the profile's `config_dir` / `CLAUDE_CONFIG_DIR`).
        """
        claude_root = Path(root) if root is not None else self._claude_session_projects_root(session)

        target_file: Optional[Path] = None
        offset = 0
        scan_start = time.time()

        if session.resume_attach and session.conversation_ref:
            ref_path = str(session.conversation_ref.get("transcript_path") or "")
            if ref_path and os.path.isfile(ref_path):
                target_file = Path(ref_path)
                offset = int(session.attach_offset or 0)
                await self._claim_transcript(session, target_file)

        while target_file is None and self._transcript_watch_alive(session):
            await asyncio.sleep(self._transcript_scan_interval(time.time() - scan_start))
            if not self._transcript_watch_alive(session):
                break
            if not claude_root.exists():
                continue

            expected_uuid = str((session.conversation_ref or {}).get("session_id") or "").strip()
            if expected_uuid:
                try:
                    exact = list(claude_root.rglob(f"{expected_uuid}.jsonl"))
                except OSError:
                    exact = []
                if exact and exact[0].is_file() and await self._claim_transcript(session, exact[0]):
                    target_file = exact[0]
                    break

            candidates: List[Path] = []
            try:
                for p in claude_root.rglob("*.jsonl"):
                    try:
                        if not self._conversation_created_after(p, session, levels_up=0):
                            continue
                        candidates.append(p)
                    except OSError:
                        continue
            except OSError:
                pass
            target_file = await self._claim_conversation(session, candidates, levels_up=0)
            if target_file:
                break

        if not target_file:
            return

        turn_last_text: Optional[str] = None
        turn_completed_emitted: bool = False
        turn_has_step: bool = False
        seen_topics: Set[str] = set()
        last_screen_probe_at: float = 0.0
        spinner_stat_re = re.compile(
            r"[✻✽✢✳✶·]\s+([^\n(]{2,45}?)\s*\(([^)]*(?:tokens|thought|\ds\b)[^)]*)\)"
        )

        while self._transcript_watch_alive(session):
            try:
                await self._drain_claude_hook_events(session)
                lines, offset = read_complete_lines(target_file, offset)
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    self._observe_context_record(session, obj)
                    otype = obj.get("type")
                    if otype == "user":
                        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                        content = msg.get("content")
                        if isinstance(content, str) and content.strip():
                            session._inflight_transcript_tool = None
                            if session.pending_interaction is not None:
                                await self.clear_pending_interaction(session)
                            turn_last_text = None
                            turn_completed_emitted = False
                            turn_has_step = False
                            if session.status == "completed":
                                self.begin_new_turn(session, status="running")
                                await self.persist_session(session)
                            await self.note_native_user_prompt(session, content.strip(), shown=not obj.get("isMeta"))
                        elif isinstance(content, list):
                            user_texts = [
                                str(b.get("text") or "")
                                for b in content
                                if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
                            ]
                            if user_texts:
                                session._inflight_transcript_tool = None
                                if session.pending_interaction is not None:
                                    await self.clear_pending_interaction(session)
                                turn_last_text = None
                                turn_completed_emitted = False
                                turn_has_step = False
                                if session.status == "completed":
                                    self.begin_new_turn(session, status="running")
                                    await self.persist_session(session)
                                await self.note_native_user_prompt(session, " ".join(user_texts), shown=not obj.get("isMeta"))
                            for b in content:
                                if not isinstance(b, dict) or b.get("type") != "tool_result":
                                    continue
                                session._inflight_transcript_tool = None
                                if session.pending_interaction is not None:
                                    await self.clear_pending_interaction(session)
                                res_content = b.get("content")
                                if isinstance(res_content, list):
                                    res_content = "\n".join(
                                        str(x.get("text") or x) if isinstance(x, dict) else str(x)
                                        for x in res_content
                                    )
                                await self.record_telemetry(
                                    session.session_id,
                                    {
                                        "source": "claude_jsonl",
                                        "hook_event": "PostToolUse",
                                        "tool_response": res_content or "",
                                        "call_id": b.get("tool_use_id"),
                                        "tool_ok": False if b.get("is_error") is True else None,
                                    },
                                )
                    elif otype == "queue-operation":
                        op = obj.get("operation")
                        if op == "enqueue" and obj.get("content"):
                            q_txt = str(obj["content"]).strip()
                            if q_txt:
                                session.note_transcript_user_message(q_txt)
                                await self._add_transcript_message(
                                    session.session_id,
                                    max(1, session.step_count),
                                    f"[Steer queued mid-turn] {q_txt[:240]}",
                                    source="claude_jsonl",
                                )
                                session.current_activity = (
                                    f"Step {max(1, session.step_count)}: Steer message queued ({q_txt[:70]})"
                                )
                                await self.persist_session(session)
                        elif op == "dequeue":
                            turn_last_text = None
                            turn_completed_emitted = False
                            turn_has_step = False
                            await self._add_transcript_message(
                                session.session_id,
                                max(1, session.step_count),
                                "[Steer dequeued] Processing queued parent instruction",
                                source="claude_jsonl",
                            )
                            session.current_activity = (
                                f"Step {max(1, session.step_count)}: Processing queued steer message"
                            )
                            await self.persist_session(session)
                    elif otype == "ai-title" and obj.get("aiTitle"):
                        ai_title = str(obj["aiTitle"]).strip()
                        if ai_title and ai_title not in seen_topics:
                            seen_topics.add(ai_title)
                            await self._add_transcript_message(
                                session.session_id,
                                max(1, session.step_count),
                                f"[Topic] {ai_title}",
                                source="claude_jsonl",
                            )
                    elif otype == "api-request":
                        params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
                        req_model = str(params.get("model") or session.effective_model or "claude")
                        out_cfg = (
                            params.get("output_config")
                            if isinstance(params.get("output_config"), dict)
                            else {}
                        )
                        req_effort = str(out_cfg.get("effort") or session.effective_thinking_level or "")
                        turn_has_step = True
                        turn_completed_emitted = False
                        step_desc = f"LLM inference ({req_model}{':' + req_effort if req_effort else ''})"
                        await self.record_telemetry(
                            session.session_id,
                            {
                                "source": "claude_jsonl",
                                "hook_event": "ReportStep",
                                "tool_name": "llm_inference",
                                "tool_input": {
                                    "model": req_model,
                                    **({"effort": req_effort} if req_effort else {}),
                                },
                                "step_title": step_desc,
                            },
                        )
                    elif otype == "assistant":
                        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                        content = msg.get("content") if isinstance(msg.get("content"), list) else []
                        if obj.get("isApiErrorMessage") is True and obj.get("isSidechain") is not True:
                            # "Not logged in · Please run /login", "API Error: 429 ...": Claude Code
                            # writes this after its own retries, so the record is final. Checked
                            # before the stop_reason branch so the error text is never the answer.
                            err_texts = [
                                str(part.get("text") or "").strip()
                                for part in content
                                if isinstance(part, dict) and part.get("type") == "text" and part.get("text")
                            ]
                            info = classify_engine_error(
                                "\n".join(text for text in err_texts if text) or "Claude reported an API error",
                                code=obj.get("error"),
                                http_status=obj.get("apiErrorStatus"),
                            )
                            turn_completed_emitted = True
                            await self._end_or_hold_engine_error(session, "claude", info)
                            continue
                        stop_reason = msg.get("stop_reason")
                        think_dur_ms = obj.get("thinkingDurationMs")
                        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                        out_details = (
                            usage.get("output_tokens_details")
                            if isinstance(usage.get("output_tokens_details"), dict)
                            else {}
                        )
                        think_toks = out_details.get("thinking_tokens")
                        out_toks = usage.get("output_tokens")
                        thoughts: List[str] = []
                        readable_thoughts: List[str] = []  # thoughts without the redacted-thinking placeholders
                        texts: List[str] = []
                        has_tool_use = False
                        for part in content:
                            if not isinstance(part, dict):
                                continue
                            ptype = part.get("type")
                            if ptype == "thinking":
                                if part.get("thinking"):
                                    thoughts.append(str(part["thinking"]).strip())
                                    readable_thoughts.append(thoughts[-1])
                                else:
                                    meta_parts: List[str] = []
                                    if think_dur_ms is not None:
                                        meta_parts.append(f"{int(think_dur_ms)}ms")
                                    if think_toks is not None:
                                        meta_parts.append(f"thinking_tokens={think_toks}")
                                    if out_toks is not None:
                                        meta_parts.append(f"output_tokens={out_toks}")
                                    thoughts.append(
                                        f"[Thinking completed ({', '.join(meta_parts) or 'encrypted signature'})]"
                                    )
                            elif ptype == "text" and part.get("text"):
                                texts.append(str(part["text"]).strip())
                            elif ptype == "tool_use":
                                has_tool_use = True
                                turn_has_step = True
                                tname = str(part.get("name") or "claude_tool")
                                tinput = part.get("input") if isinstance(part.get("input"), dict) else (part.get("input") or {})
                                cmd_val = ""
                                if isinstance(tinput, dict):
                                    cmd_val = str(
                                        tinput.get("command")
                                        or tinput.get("file_path")
                                        or tinput.get("path")
                                        or tinput.get("url")
                                        or ""
                                    )
                                session._inflight_transcript_tool = {
                                    "tool_name": tname,
                                    "command": cmd_val,
                                    "args": tinput,
                                    "call_id": str(part.get("id") or ""),
                                }
                                await self.record_telemetry(
                                    session.session_id,
                                    {
                                        "source": "claude_jsonl",
                                        "hook_event": "PreToolUse",
                                        "tool_name": tname,
                                        "tool_input": tinput,
                                        "call_id": part.get("id"),
                                    },
                                )
                                if tname == "AskUserQuestion" and isinstance(tinput, dict):
                                    qs = tinput.get("questions") or []
                                    q0 = qs[0] if qs and isinstance(qs[0], dict) else tinput
                                    q_header = str(q0.get("header") or "Claude Question")
                                    q_prompt = str(q0.get("question") or "Claude Sub-Agent is asking a question")
                                    raw_opts = q0.get("options") or []
                                    opt_labels = [
                                        str(o.get("label") or o) if isinstance(o, dict) else str(o)
                                        for o in raw_opts
                                    ]
                                    await self.register_pending_interaction(
                                        session=session,
                                        kind="question",
                                        title=q_header,
                                        prompt=q_prompt,
                                        options=opt_labels + ["Other (custom text input)"],
                                        source="claude_jsonl_ask_user_question",
                                        request_id=str(part.get("id") or f"claude-q-{uuid.uuid4().hex[:6]}"),
                                        metadata={
                                            "raw_options_count": len(opt_labels),
                                            "multi_select": bool(q0.get("multiSelect", False)),
                                        },
                                    )
                        if not turn_has_step and (thoughts or texts):
                            turn_has_step = True
                            req_model = str(msg.get("model") or session.effective_model or "claude")
                            await self.record_telemetry(
                                session.session_id,
                                {
                                    "source": "claude_jsonl",
                                    "hook_event": "ReportStep",
                                    "tool_name": "llm_inference",
                                    "tool_input": {"model": req_model},
                                    "step_title": f"LLM inference ({req_model})",
                                },
                            )
                        if texts:
                            turn_last_text = "\n".join(texts).strip()
                        elif thoughts and session.status == "running":
                            session.current_activity = (
                                f"Step {max(1, session.step_count)}: {thoughts[-1].strip('[]')} — streaming response"
                            )
                        inter = texts
                        is_end_turn = (
                            not has_tool_use
                            and stop_reason in ("end_turn", "stop_sequence")
                        )
                        if is_end_turn:
                            turn_completed_emitted = True
                        final_txt = "\n".join(texts).strip() if is_end_turn else None
                        await self.record_reasoning_parts(session.session_id, "claude_jsonl", readable_thoughts)
                        if inter or is_end_turn:
                            await self.record_telemetry(
                                session.session_id,
                                {
                                    "source": "claude_jsonl",
                                    "hook_event": "TurnComplete" if is_end_turn else "AssistantMessage",
                                    "intermediate_messages": inter,
                                    "final_assistant_text": final_txt,
                                },
                            )
                    elif otype == "system" and obj.get("subtype") == "turn_duration":
                        dur_ms = obj.get("durationMs")
                        if not turn_completed_emitted and session.pending_interaction is None:
                            turn_completed_emitted = True
                            fallback_final = turn_last_text or ""
                            await self.record_telemetry(
                                session.session_id,
                                {
                                    "source": "claude_jsonl",
                                    "hook_event": "TurnComplete",
                                    "intermediate_messages": [],
                                    "final_assistant_text": fallback_final,
                                },
                            )
                        if dur_ms is not None and session.status == "completed":
                            session.current_activity = (
                                f"Step {max(1, session.step_count)}: Turn completed in {float(dur_ms) / 1000.0:.1f}s (final response captured)"
                            )
                            await self.persist_session(session)

                now_ts = time.time()
                if (
                    session.status == "running"
                    and not turn_completed_emitted
                    and (now_ts - last_screen_probe_at) >= 2.4
                ):
                    last_screen_probe_at = now_ts
                    scr_txt = session.read_screen(max_lines=35).text
                    if scr_txt:
                        sp_match = spinner_stat_re.search(scr_txt)
                        clean_lines = [
                            ln.strip()
                            for ln in sanitize_tui_screen_text(scr_txt, max_lines=10, engine="claude")
                            if ln.strip() and not ln.strip().startswith((">", "❯"))
                        ]
                        latest_line = clean_lines[-1] if clean_lines else ""
                        if sp_match:
                            verb = sp_match.group(1).strip()
                            stats = sp_match.group(2).strip()
                            tail_preview = f" — {latest_line[:60]}" if latest_line else ""
                            session.current_activity = (
                                f"Step {max(1, session.step_count)}: {verb} ({stats}){tail_preview}"
                            )
                        elif latest_line:
                            session.current_activity = (
                                f"Step {max(1, session.step_count)}: Streaming response — {latest_line[:70]}"
                            )
            except PersistenceRecordTooLarge as exc:
                self._skip_unstorable_record(session, "Claude transcript watcher", exc)
            except PersistenceUnavailable:
                raise
            except Exception:
                pass
            await asyncio.sleep(TRANSCRIPT_TAIL_INTERVAL_SEC)

    async def _observe_doubao_service_state(self, session: AgentSession, screen_text: str) -> None:
        """Notice a shared-service disconnect, and prove the service ready again.

        A `auth_unavailable` row is recorded on the session (never published: it is not a turn end,
        not an approval and not a wake) as the evidence the exit path needs, because the CLI's exit
        alone (`exit_code=3`) says nothing about the shared service. The row is usually followed by
        an immediate exit; a CLI that keeps drawing it is killed as a client after
        `DOUBAO_LINK_LOSS_KILL_AFTER_SEC` -- the kill only ends this session's client (its
        `job_policy` is `client_only`), and `_on_session_exit` then starts the recovery.

        A screen that draws the idle composer proves the shared service is answering, which is
        what releases the recoveries waiting at the hub-wide gate.
        """
        info = detect_doubao_service_link_loss(screen_text)
        if info is not None:
            if getattr(session, "_doubao_link_loss", None) is None:
                session._doubao_link_loss = info
                session._doubao_link_loss_at = time.time()
                logger.info("[%s] Doubao shared service disconnected (%s): %s",
                            session.session_id, info.get("code"), link_loss_detail(info))
                return
            seen_at = float(getattr(session, "_doubao_link_loss_at", None) or 0.0)
            if (not getattr(session, "_doubao_link_loss_killed", False)
                    and (time.time() - seen_at) >= DOUBAO_LINK_LOSS_KILL_AFTER_SEC
                    and session.is_process_alive()):
                session._doubao_link_loss_killed = True
                logger.info("[%s] Doubao CLI still alive %.0f s after its link loss; ending that client",
                            session.session_id, time.time() - seen_at)
                try:
                    await asyncio.to_thread(session.kill, KILL_GRACE_MS)
                except Exception:
                    logger.exception("[%s] could not end the Doubao client after its link loss",
                                     session.session_id)
            return
        if doubao_has_idle_composer(screen_text):
            self.doubao_service_gate.note_service_ready()

    async def _watch_doubao_session(self, session: AgentSession, root: Optional[Path] = None):
        """Follows one Doubao CLI conversation: `assignment.md` marker, trajectory, screen turn ends.

        `root` points the watcher at a synthetic `doubao_cli` layout for tests; production uses
        `%LOCALAPPDATA%\\doubao_cli`. The conversation id is learnt from the marker the hub's task
        carries, so two sessions starting together never bind each other's conversation. A turn's
        answer comes from `trajectory.jsonl` when that file was appended, else from `--export`
        (a pure-text turn may leave no local row), else from the screen's `◆` block.
        """
        data_root = Path(root) if root is not None else doubao_data_root()
        conversation_id = ""
        transcript_paths: List[Path] = []
        offsets: Dict[str, int] = {}

        if session.resume_attach and session.conversation_ref:
            conversation_id = str(session.conversation_ref.get("session_id") or "").strip()
            ref_path = str(session.conversation_ref.get("transcript_path") or "")
            if ref_path and os.path.isfile(ref_path):
                path = Path(ref_path)
                transcript_paths = [path]
                offsets[self._transcript_key(path)] = int(session.attach_offset or 0)
                await self._claim_transcript(session, path)
                session.conversation_ref = {
                    **dict(session.conversation_ref),
                    "session_id": conversation_id or path.parents[3].name,
                    "cwd": session.cwd,
                    "transcript_path": str(path),
                }
                await self.persist_session(session)
                conversation_id = str(
                    session.conversation_ref.get("session_id") or conversation_id
                ).strip()

        if (
            session.resume_attach
            and conversation_id
            and int(getattr(session, "_doubao_export_rows", 0) or 0) <= 0
        ):
            # A resumed conversation's cloud view already holds the earlier turns. Count them
            # before the watch loop so the replayed history can never complete the new turn: a
            # turn is done only once `--export` grew past this baseline (or the trajectory/screen
            # produced a fresh answer). An archive written before this counter existed says 0,
            # which is exactly what this seeding repairs.
            binary = str(getattr(session, "command", "") or "").strip() or resolve_doubao_binary()
            seeded = await asyncio.to_thread(export_doubao_session, binary, conversation_id)
            if seeded is not None:
                # An empty export is a real baseline (0 rows); None means the probe failed and
                # the count stays unknown, so only in-turn evidence may end a turn.
                session._doubao_export_baseline_known = True
                if seeded:
                    session._doubao_export_rows = len(seeded)
                    if isinstance(session.conversation_ref, dict):
                        session.conversation_ref["export_rows"] = len(seeded)
                        await self.persist_session(session)

        scan_start = time.time()
        last_discovery = 0.0
        last_screen_at = 0.0
        last_export_probe = 0.0
        idle_since = 0.0
        turn_busy = False
        turn_text: Optional[str] = None
        turn_evidence = False
        baseline_reply: Optional[str] = (
            str(session.final_response or "").strip() or None
            if session.resume_attach and session.final_response_from_previous_turn
            else None
        )
        seen_turn_id = session.turn_id

        while self._transcript_watch_alive(session):
            now = time.time()
            if session.turn_id != seen_turn_id:
                # A new turn starts with no native or screen output of its own yet.
                seen_turn_id = session.turn_id
                turn_text = None
                turn_evidence = False
            if (not conversation_id or not transcript_paths) and (
                now - scan_start < DOUBAO_DISCOVERY_WINDOW_SEC
            ) and (now - last_discovery >= self._transcript_scan_interval(now - scan_start)):
                last_discovery = now
                found = await asyncio.to_thread(
                    find_doubao_session_by_marker,
                    session.session_id,
                    created_at=self._session_spawn_anchor(session),
                    data_root=data_root,
                )
                if not found:
                    scr_id = session.read_screen(max_lines=40).text
                    screen_id = parse_doubao_exit_resume_id(scr_id) or parse_doubao_status_session_id(scr_id)
                    if screen_id:
                        found = (screen_id, [])
                if found:
                    conversation_id, found_paths = found
                    transcript_paths = [Path(p) for p in found_paths]
                    # Merge, never replace: `export_rows`/`cwd` recorded earlier must survive.
                    ref = dict(session.conversation_ref) if isinstance(session.conversation_ref, dict) else {}
                    ref["session_id"] = conversation_id
                    ref.setdefault("cwd", session.cwd)
                    session.conversation_ref = ref
                    for path in transcript_paths:
                        offsets.setdefault(self._transcript_key(path), 0)
                    if transcript_paths:
                        await self._claim_transcript(session, transcript_paths[0])
                        session.conversation_ref["transcript_path"] = str(transcript_paths[0])
                        session.transcript_path = transcript_paths[0]
                    await self.persist_session(session)

            try:
                for path in list(transcript_paths):
                    key = self._transcript_key(path)
                    try:
                        records, offset = read_complete_records(path, offsets.get(key, 0))
                    except OSError:
                        continue
                    offsets[key] = offset
                    for _start, _end, line in records:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        self._observe_context_record(session, obj)
                        for event in parse_doubao_trajectory_record(obj):
                            kind = event.get("kind")
                            if kind == "user_text":
                                await self.note_native_user_prompt(session, str(event.get("text") or ""))
                                turn_text = None
                                turn_evidence = False
                            elif kind == "assistant_text":
                                turn_text = str(event.get("text") or "").strip() or turn_text
                                turn_evidence = True
                                await self.record_telemetry(
                                    session.session_id,
                                    {
                                        "source": "doubao_trajectory",
                                        "hook_event": "AssistantMessage",
                                        "intermediate_messages": [event.get("text")],
                                        "final_assistant_text": event.get("text"),
                                    },
                                )
                            elif kind == "reasoning":
                                await self.record_reasoning_parts(
                                    session.session_id, "doubao_trajectory", [event.get("text")]
                                )
                            elif kind == "tool_call":
                                session._inflight_transcript_tool = {
                                    "tool_name": str(event.get("name") or "tool"),
                                    "command": json.dumps(event.get("arguments"), ensure_ascii=False)
                                    if isinstance(event.get("arguments"), (dict, list))
                                    else str(event.get("arguments") or ""),
                                    "args": event.get("arguments"),
                                    "call_id": str(event.get("call_id") or ""),
                                }
                                await self.record_telemetry(
                                    session.session_id,
                                    {
                                        "source": "doubao_trajectory",
                                        "hook_event": "PreToolUse",
                                        "tool_name": event.get("name") or "tool",
                                        "tool_input": event.get("arguments"),
                                        "call_id": event.get("call_id") or None,
                                    },
                                )
                            elif kind == "tool_result":
                                await self.record_telemetry(
                                    session.session_id,
                                    {
                                        "source": "doubao_trajectory",
                                        "hook_event": "PostToolUse",
                                        "tool_response": event.get("content") or "",
                                        "call_id": event.get("call_id") or None,
                                    },
                                )
            except PersistenceRecordTooLarge as exc:
                self._skip_unstorable_record(session, "Doubao trajectory watcher", exc)
            except PersistenceUnavailable:
                raise
            except Exception:
                pass

            if now - last_screen_at >= DOUBAO_SCREEN_POLL_SEC:
                last_screen_at = now
                screen_text = session.read_screen(max_lines=max(40, int(getattr(session, "rows", 38) or 38))).text
                await self._observe_doubao_service_state(session, screen_text)
                # A busy marker is only drawn near the composer, and `Processing` only as a
                # status row with a leading glyph; a transcript row that merely quotes it must
                # not hold the turn open.
                busy = _doubao_bottom_is_busy(screen_text)
                input_line = self._tui_input_line(screen_text, "doubao")
                composer_idle = input_line is not None and input_line.strip() in (
                    "", DOUBAO_COMPOSER_PLACEHOLDER
                )
                clean_rows = sanitize_tui_screen_text(screen_text, max_lines=20, engine="doubao")
                screen_reply = extract_doubao_screen_reply(clean_rows)
                if getattr(session, "_startup_inject_pending", False):
                    # While the startup/resume task is still booting and typing, any `◆` block
                    # drawn on screen is replayed history (never the new turn's answer). Keep
                    # refreshing the baseline as replay arrives and hold the idle settle timer.
                    if screen_reply:
                        baseline_reply = screen_reply
                    idle_since = 0.0
                    await asyncio.sleep(TRANSCRIPT_TAIL_INTERVAL_SEC)
                    continue
                if busy:
                    idle_since = 0.0
                    if baseline_reply is None:
                        # The turn started before the watcher saw an idle screen: the `◆` block
                        # drawn right now is still the previous answer and becomes the baseline.
                        baseline_reply = screen_reply
                    if not turn_busy:
                        turn_busy = True
                        if session.status == "completed":
                            self.begin_new_turn(session, status="running")
                            await self.persist_session(session)
                            turn_text = None
                            turn_evidence = False
                elif not composer_idle:
                    # Text still sits on the composer: a draft, never an idle prompt.
                    idle_since = 0.0
                else:
                    if idle_since <= 0.0:
                        idle_since = now
                    if baseline_reply is None:
                        baseline_reply = screen_reply
                    if session.status in ("starting", "running") and session.pending_interaction is None:
                        # Only an answer that DIFFERS from the pre-turn `◆` block is fresh.
                        # The resume replay draws the previous turn's `▍` + `◆` again, so
                        # "drawn after a user prompt" alone would accept that old answer.
                        screen_fresh = bool(screen_reply) and screen_reply != str(baseline_reply or "")
                        export_due = now - last_export_probe >= DOUBAO_EXPORT_PROBE_SEC
                        if now - idle_since >= DOUBAO_IDLE_SETTLE_SEC and (
                            turn_busy or turn_evidence or screen_fresh or export_due
                        ):
                            if export_due:
                                last_export_probe = now
                            ended = await self._finish_doubao_turn(
                                session,
                                conversation_id,
                                turn_text,
                                screen_text,
                                baseline_reply=str(baseline_reply or ""),
                                allow_export=export_due or turn_evidence or screen_fresh,
                                turn_busy_seen=turn_busy,
                            )
                            if ended:
                                # A card the parent has not answered yet keeps the turn open:
                                # its "Reject and stop" also ends the turn without another
                                # busy phase.
                                turn_busy = False
                                turn_text = None
                                turn_evidence = False
                                baseline_reply = screen_reply
                    else:
                        # No live turn: this answer is the baseline the next turn must differ from.
                        baseline_reply = screen_reply
            await asyncio.sleep(TRANSCRIPT_TAIL_INTERVAL_SEC)

    async def _finish_doubao_turn(
        self,
        session: AgentSession,
        conversation_id: str,
        turn_text: Optional[str],
        screen_text: str,
        *,
        baseline_reply: str = "",
        allow_export: bool = True,
        turn_busy_seen: bool = False,
    ) -> bool:
        """End one Doubao turn; False while an interaction blocks the end or this turn has no answer.

        A turn ends only from THIS turn's evidence: a trajectory assistant row, an `--export` row
        grown past the rows counted before it, or a `◆` block that differs from the pre-turn
        baseline. A mid-turn `Worked for 12s` screen that still shows the previous answer is not
        evidence, so no empty `turn_completed` is ever emitted. A resumed session never accepts an
        export row it did not see grow (the seeding in `_watch_doubao_session` sets the count); if
        that seeding failed, only a turn whose busy frame was observed may use export at all.
        """
        if session.status not in ("starting", "running") or session.pending_interaction is not None:
            return False
        # Only the CLI's own non-assistant rows can name an engine failure; `◆` prose cannot.
        tail = "\n".join(str(screen_text or "").splitlines()[-12:])
        info = detect_doubao_error(tail)
        if info is not None:
            ended = await self._end_or_hold_engine_error(session, "doubao", info)
            if ended:
                session._inflight_transcript_tool = None
            return ended

        answer = str(turn_text or "").strip()
        source = "doubao_native" if answer else ""
        if not answer and conversation_id and allow_export:
            binary = str(getattr(session, "command", "") or "").strip() or resolve_doubao_binary()
            rows = await asyncio.to_thread(export_doubao_session, binary, conversation_id)
            seen_rows = int(getattr(session, "_doubao_export_rows", 0) or 0)
            grown = bool(rows) and len(rows) > seen_rows
            # On a resume the export holds the previous turns. Without a known baseline only a
            # turn the watcher saw working may claim its last row.
            resumed_unknown_baseline = (
                bool(session.resume_attach)
                and seen_rows <= 0
                and not bool(getattr(session, "_doubao_export_baseline_known", False))
            )
            if grown and (not resumed_unknown_baseline or turn_busy_seen):
                reply = str(rows[-1].get("response") or "").strip()
                session._doubao_export_rows = len(rows)
                if isinstance(session.conversation_ref, dict):
                    session.conversation_ref["export_rows"] = len(rows)
                    await self.persist_session(session)
                if reply:
                    answer, source = reply, "doubao_export"
        clean = sanitize_tui_screen_text(screen_text, max_lines=20, engine="doubao")
        screen_reply = extract_doubao_screen_reply(clean)
        # Equality with the pre-turn answer means a replay of the previous turn (resume), never
        # this turn's answer -- even when the replayed `▍` row sits above it.
        screen_fresh = bool(screen_reply) and screen_reply != str(baseline_reply or "")
        if not answer and screen_fresh:
            answer, source = screen_reply, "doubao_screen"
        if not answer:
            return False
        if source != "doubao_export":
            # This turn also occupies one `--export` row even though its answer came from
            # elsewhere; count it so the next turn's probe needs a row past this one. The
            # archive written before this counter existed says 0, which the resume seeding fixes.
            session._doubao_export_rows = int(getattr(session, "_doubao_export_rows", 0) or 0) + 1
            if isinstance(session.conversation_ref, dict):
                session.conversation_ref["export_rows"] = session._doubao_export_rows
                await self.persist_session(session)
        session._inflight_transcript_tool = None
        session.set_final_response(answer, source)
        await self.record_worker_event(
            session.session_id,
            {
                "type": "turn_completed",
                "category": "turn_completed",
                "status": "turn_idle",
                "content": answer,
            },
        )
        return True

    @classmethod
    def _tui_input_line(cls, screen_text: str, engine: str = "") -> Optional[str]:
        """W2/K2: the text on the engine's composer ("" when it is empty), or None when none is drawn.

        The real captures show three different composers:
          kimi   a framed box: "│ > …" on its first row, the wrapped rest of the text on the rows
                 below it, then "╰───╯" (height varies with the task text)
          omp    a bare ❯ row under a rule, with status lines below it
          codex  a bare › row (placeholder "Ask Codex to do anything") above its status line
        Looking only at the last non-empty line (the old code) always found a status line instead.
        K2 (fix 9): a box is located by its frame, so the whole text of a composer of any height is
        returned; the old bottom-rows search missed the "│ > " row of a tall box altogether.
        K7 (fix 9d): the same for omp/agy/codex, whose long text wraps onto the rows under the
        prompt row (_tui_wrapped_glyph_composer).
        """
        lines = [ln.rstrip() for ln in str(screen_text or "").splitlines()]
        span = cls._tui_composer_span(lines, engine)
        return span[0] if span is not None else None

    @classmethod
    def _tui_composer_span(cls, lines: List[str], engine: str = "") -> Optional[tuple]:
        """K2 (fix 9): (text, first_row, last_row, wrapped_rows) of the composer, or None.

        first_row/last_row index `lines` and cover the composer's whole drawing (a box's borders
        included); wrapped_rows counts the text rows below its first one, which is how much taller
        it is than a one-line composer. The composer is searched from the bottom: its lowest row
        (a box's bottom border) must lie in the bottom TUI_PROMPT_SCAN_ROWS rows, as before, while
        the composer itself may reach any height above that. K7 (fix 9d): for a glyph composer
        (TUI_GLYPH_COMPOSER_FRAMES) the span is the prompt row and its wrapped rows; its closing
        row is the one that must lie in the bottom rows.
        """
        eng = (engine or "").strip().lower()
        window = max(0, len(lines) - TUI_PROMPT_SCAN_ROWS)
        if TUI_COMPOSER_SHAPES.get(eng) == "box":
            framed = cls._tui_framed_box_composer(lines, window)
            if framed is not None:
                return framed
            # An early or synthetic screen whose box is not closed yet: the "│ > " row in the
            # bottom rows, plus the box rows that follow it.
            for i in range(len(lines) - 1, window - 1, -1):
                match = TUI_INPUT_BOX_RE.match(lines[i]) or TUI_INPUT_BOX_OPEN_RE.match(lines[i])
                if match:
                    last = i
                    while last + 1 < len(lines) and TUI_BOX_SIDE_RE.match(lines[last + 1]):
                        last += 1
                    parts = [match.group(1).rstrip()] + [
                        cls._tui_box_row_text(row) for row in lines[i + 1:last + 1]
                    ]
                    return " ".join(p for p in parts if p), i, last, last - i
            # Only the boxed composer is kimi's input row; a ❯ row above it is submitted history.
            # A synthetic/early screen may show only a bare ❯ row. Accept the LAST ❯ row when
            # every non-empty row below it is wrapped text (a long task wraps onto the following
            # screen rows); never accept it when chrome follows, because then the ❯ is restored
            # history in the middle of the transcript.
            for i in range(len(lines) - 1, window - 1, -1):
                if not lines[i].strip():
                    continue
                match = TUI_INPUT_GLYPH_RE.match(lines[i])
                if match is None:
                    # Possibly a wrapped continuation row of a ❯ above it: keep scanning upward.
                    continue
                below = [ln.strip() for ln in lines[i + 1:] if ln.strip()]
                if any(not cls._tui_plain_continuation(ln) for ln in below):
                    return None
                return match.group(1).rstrip(), i, i, 0
            return None
        frame = TUI_GLYPH_COMPOSER_FRAMES.get(eng)
        if frame is not None:
            return cls._tui_wrapped_glyph_composer(lines, window, frame)
        for i in range(len(lines) - 1, window - 1, -1):
            match = TUI_INPUT_GLYPH_RE.match(lines[i])
            if match:
                return match.group(1).rstrip(), i, i, 0
        return None

    @classmethod
    def _tui_wrapped_glyph_composer(
        cls, lines: List[str], window: int, frame: Dict[str, str]
    ) -> Optional[tuple]:
        """K7 (fix 9d): a glyph composer (omp/agy/codex) with the rows its text wrapped onto.

        Only the LOWEST prompt row on screen is a candidate; every prompt row above it is submitted
        history. A prompt glyph indented like a wrapped row (column 2 or more) is part of the text
        ("a > b" broken before the ">"), not a prompt. The rows under the prompt row that are
        indented at least as far as its text are its wrapped rows, and they count only when the
        engine's closing row (TUI_GLYPH_COMPOSER_FRAMES "bottom") follows them with no answer row
        (TUI_GLYPH_HISTORY_BELOW_RE) further down -- a history row is followed by its answer.
        A prompt row in the bottom TUI_PROMPT_SCAN_ROWS rows is the composer as before (one row when
        no closed frame is found); one above them only with its whole frame ("top" row right above
        it as well) and the closing row inside the bottom rows, the K2 rule for kimi's box.
        """
        for i in range(len(lines) - 1, -1, -1):
            match = TUI_INPUT_GLYPH_RE.match(lines[i])
            if match is None or len(lines[i]) - len(lines[i].lstrip()) >= 2:
                continue
            indent = max(2, match.start(1))
            opened = not frame.get("top") or (i > 0 and cls._tui_frame_row_is(lines[i - 1], frame["top"]))
            j = i + 1
            if opened and frame.get("bottom") == "rule":
                while (
                    j < len(lines)
                    and (j - i) <= 40
                    and bool(lines[j].strip())
                    and not TUI_RULE_ROW_RE.match(lines[j])
                    and not TUI_GLYPH_HISTORY_BELOW_RE.match(lines[j])
                ):
                    j += 1
            else:
                while j < len(lines) and cls._tui_glyph_wrapped_row(lines[j], indent):
                    j += 1
            closed = (
                j < len(lines)
                and cls._tui_frame_row_is(lines[j], frame.get("bottom") or "")
                and not any(TUI_GLYPH_HISTORY_BELOW_RE.match(ln) for ln in lines[j + 1:])
            )
            if closed and (not frame.get("require_frame") or opened) and (i >= window or (opened and j >= window)):
                parts = [match.group(1).rstrip()] + [ln.strip() for ln in lines[i + 1:j]]
                return " ".join(p for p in parts if p), i, j - 1, j - 1 - i
            # C3: when a tall wrapped message (e.g. agy 29-row paste with `> ↑ 58 more lines`) has a
            # valid top rule (`opened`) and fills all remaining rows to the bottom of the screen
            # (`j == len(lines)`), its closing bottom rule has scrolled below the last visible row.
            if (
                not closed
                and opened
                and frame.get("bottom") == "rule"
                and j == len(lines)
                and (j - 1 - i) >= 3
                and j >= window
            ):
                parts = [match.group(1).rstrip()] + [ln.strip() for ln in lines[i + 1:j]]
                return " ".join(p for p in parts if p), i, j - 1, j - 1 - i
            if i >= window and not frame.get("require_frame"):
                return match.group(1).rstrip(), i, i, 0
            break

        # C3: when a tall wrapped message (>36 rows) overflows the 40-row screen, the opening rule
        # and prompt row scroll above row 0 while the closing rule row still sits in the bottom
        # `window` rows and every row above it is a wrapped continuation row of the composer.
        if frame.get("bottom") == "rule":
            for j in range(len(lines) - 1, max(window - 1, 9), -1):
                if not cls._tui_frame_row_is(lines[j], "rule"):
                    continue
                if any(TUI_GLYPH_HISTORY_BELOW_RE.match(ln) for ln in lines[j + 1:]):
                    break
                all_wrapped = all(
                    bool(lines[k].strip())
                    and not TUI_RULE_ROW_RE.match(lines[k])
                    and not TUI_GLYPH_HISTORY_BELOW_RE.match(lines[k])
                    for k in range(j)
                )
                if all_wrapped:
                    parts = [ln.strip() for ln in lines[:j] if ln.strip()]
                    return " ".join(parts), 0, j - 1, j - 1
                break
        return None

    @staticmethod
    def _tui_glyph_wrapped_row(row: str, indent: int) -> bool:
        """K7 (fix 9d): a row the composer's text wrapped onto: text indented at least `indent`."""
        return bool(row.strip()) and len(row) - len(row.lstrip()) >= indent and not TUI_RULE_ROW_RE.match(row)

    @staticmethod
    def _tui_frame_row_is(row: str, kind: str) -> bool:
        """K7 (fix 9d): the row is the frame row TUI_GLYPH_COMPOSER_FRAMES names ("" matches any)."""
        if kind == "rule":
            return bool(TUI_RULE_ROW_RE.match(row))
        if kind == "blank":
            return not row.strip()
        return not kind

    @classmethod
    def _tui_framed_box_composer(cls, lines: List[str], window: int) -> Optional[tuple]:
        """K2 (fix 9): the lowest closed box whose first row is "│ > …", read from its frame.

        Every bottom border inside the bottom rows is tried from the bottom up; a box whose first
        row is not a "│ > " row (kimi's Welcome box) is skipped. Its text rows are joined with one
        space: kimi wraps at spaces and drops the space it wrapped at.
        """
        for bottom in range(len(lines) - 1, window - 1, -1):
            if not TUI_BOX_BOTTOM_RE.match(lines[bottom]):
                continue
            top = bottom - 1
            while top >= 0 and TUI_BOX_SIDE_RE.match(lines[top]):
                top -= 1
            if top < 0 or top + 1 >= bottom or not TUI_BOX_TOP_RE.match(lines[top]):
                continue
            body = lines[top + 1:bottom]
            first = TUI_INPUT_BOX_RE.match(body[0]) or TUI_INPUT_BOX_OPEN_RE.match(body[0])
            if first is None:
                continue
            parts = [first.group(1).rstrip()] + [cls._tui_box_row_text(row) for row in body[1:]]
            return " ".join(p for p in parts if p), top, bottom, len(body) - 1
        return None

    @staticmethod
    def _tui_box_row_text(row: str) -> str:
        """K2 (fix 9): the text inside one box row, without its side bars and padding."""
        text = row.strip()
        if text[:1] in ("│", "┃", "|"):
            text = text[1:]
        if text[-1:] in ("│", "┃", "|"):
            text = text[:-1]
        return text.strip()

    @staticmethod
    def _tui_plain_continuation(line: str) -> bool:
        """True for a wrapped continuation row, False for chrome (response bullet, box, status)."""
        return not line.startswith((
            "●", "✗", "•", "╭", "╰", "│", "┃", "|", "Never Ask", "context:",
            "MCP server", "Working", "thinking", "? for shortcuts",
        ))

    @classmethod
    def _tui_prompt_visible(cls, screen_text: str, engine: str = "") -> bool:
        """V2(a)/W2: the engine's input row is on screen, so typing lands in its composer."""
        return cls._tui_input_line(screen_text, engine) is not None

    @classmethod
    def _tui_chrome_rows(cls, screen_text: str, engine: str = "") -> List[str]:
        """The rows an indicator may occupy: the bottom chrome, minus the composer's own rows.

        Only the bottom rows are read: a startup banner still visible far above the composer (kimi's
        welcome box, omp's MCP list) does not mean the engine is still starting, and a transcript row
        that merely quotes "Working…" must not hold readiness back forever.
        K2 (fix 9): the bottom rows are counted as if the composer were one line tall, so the rows
        right above a tall composer ("⠋ Preparing Kimi Code…" over kimi's 12-row box) are still
        read; the composer's own rows are not (they hold the typed text, not an indicator).
        """
        lines = [ln.rstrip() for ln in str(screen_text or "").splitlines()]
        span = cls._tui_composer_span(lines, (engine or "").strip().lower())
        wrapped = span[3] if span is not None else 0
        first = max(0, len(lines) - TUI_PROMPT_SCAN_ROWS - wrapped)
        return [
            ln for idx, ln in enumerate(lines)
            if idx >= first and (span is None or not span[1] <= idx <= span[2])
        ]

    @classmethod
    def _tui_busy_indicator(cls, screen_text: str, engine: str = "") -> str:
        """K1: the startup/busy indicator currently on screen, or "" when the engine is settled."""
        eng = (engine or "").strip().lower()
        rows = cls._tui_chrome_rows(screen_text, eng)
        for phrase in TUI_BUSY_PHRASES.get(eng, ()):
            if any(phrase in ln for ln in rows):
                return phrase
        line_re = TUI_BUSY_LINE_RES.get(eng)
        if line_re is not None:
            for ln in rows:
                if line_re.match(ln):
                    return "spinner"
        return ""

    @classmethod
    def _tui_ready(cls, screen_text: str, engine: str = "") -> tuple:
        """V2(a)/W2/K1: (ready, reason) for the composer AND against the startup indicators.

        K1 is the second half of readiness: every engine draws its composer before it accepts input,
        so a visible composer is necessary but never sufficient. The caller still owns the "screen
        did not change for TUI_READY_STABLE_SEC" half.
        """
        if cls._tui_input_line(screen_text, engine) is None:
            return False, "no_prompt"
        busy = cls._tui_busy_indicator(screen_text, engine)
        if busy:
            return False, f"busy:{busy}"
        return True, "stable_prompt"

    @classmethod
    def _tui_startup_past_dialogs(cls, screen_text: str, input_line: Optional[str],
                                  session: Any = None) -> bool:
        """A live screen proving this launch is past its startup dialogs.

        Non-blank, the engine's composer row is located, and no known dialog (folder trust,
        update banner, a pending interaction) is on it. The typed startup window accepts this in
        place of a conversation claim for a resumed session, whose claim predates the new process.
        A composer over a busy indicator still counts: every engine draws its dialogs before the
        composer, and a resumed turn that is already working has nothing left to answer.
        """
        if not str(screen_text or "").strip():
            return False
        if cls._tui_blocking_dialog(screen_text, session):
            return False
        return input_line is not None

    @staticmethod
    def _tui_agent_active(screen_text: str) -> bool:
        """W3/K2: the screen shows the agent working or answering, which confirms a submit."""
        return bool(TUI_AGENT_ACTIVE_RE.search(str(screen_text or "")))

    @classmethod
    def _tui_status_row_shows_work(cls, screen_text: str, engine: str = "") -> bool:
        """True when the engine's live status row carries a busy indicator.

        Only the row's own shape counts (its spinner glyph plus timer, or a bare state word), read
        in the bottom chrome only: a transcript answer that says "Worked for 12s" or "Generating
        report..." higher up is history, not a live indicator, and must never be read as work.
        """
        eng = (engine or "").strip().lower()
        line_re = TUI_BUSY_LINE_RES.get(eng)
        if line_re is None:
            return False
        return any(line_re.match(ln) for ln in cls._tui_chrome_rows(screen_text, eng))

    def _tui_screen_shows_work(self, session: AgentSession) -> bool:
        """True while this session's live screen visibly shows the engine working.

        omp is read from its status row alone: "Thinking"/"Working…" are drawn only in that row
        while a model call is in flight, and the row is what the idle screen replaces with the
        model line (π). Its scrollback keeps finished answers, so the cross-engine active phrases
        ("Worked for", "Generating", "Running a command") must not be read there: a dead turn would
        otherwise never end while its old output stayed on screen. The other engines keep that
        reader, whose in-flight rows are part of the conversation rather than a status bar.
        Only positive evidence counts: an empty screen -- a headless session, a core without a
        grid, a test fixture -- is not work, or a timer that waits on this answer could never fire.
        """
        screen = session.read_screen(max_lines=40).text
        if not str(screen or "").strip():
            return False
        engine = (session.engine or "").strip().lower()
        if engine == "omp":
            return self._tui_status_row_shows_work(screen, engine)
        return bool(
            self._tui_busy_indicator(screen, engine) or self._tui_agent_active(screen)
        )

    @classmethod
    def _tui_blocking_dialog(cls, screen_text: str, session: Any = None) -> str:
        """D3: the known trust/update dialog on screen ("" when there is none).

        A dialog the hub already registered as a structured interaction counts as known too: an
        Enter there would answer that dialog for the agent instead of submitting the task.
        """
        if session is not None and getattr(session, "pending_interaction", None):
            return "pending_interaction"
        text = str(screen_text or "")
        for phrase in TUI_TRUST_DIALOG_PHRASES + TUI_UPDATE_DIALOG_PHRASES:
            if phrase in text:
                return phrase
        if TUI_TRUST_FOLDER_RE.search(text):
            # The question wrapped; no literal phrase above can match it.
            return "Trust this folder?"
        return ""

    @staticmethod
    def _composer_holds(line: Optional[str], probe: str, tail: str) -> bool:
        """True when the located composer row still shows part of the typed text.

        A long task wraps: its START sits on the composer's first row, while a horizontally
        scrolled composer (codex) may instead show its END. Either proves the text is still there.
        K2 (fix 9): whitespace is ignored on both sides, because a wrapped composer's rows are joined
        with one space wherever the engine broke the line, which may not be where the text had one;
        so are the characters terminals draw differently (screen_echo_key).
        """
        if line is None:
            return False
        flat = screen_echo_key(line)
        for part in (probe, tail):
            key = screen_echo_key(part)
            if key and (key in flat or (len(key) >= 12 and key[:-2] in flat)):
                return True
        return False

    @staticmethod
    def _tui_paste_placeholder_holds(engine: str, line: Optional[str], typed_len: int) -> bool:
        """K7 (fix 9d): the composer shows the engine's paste placeholder for the typed text.

        codex draws a long typed burst as "[Pasted Content N chars]"; N summed over every such
        placeholder on the composer must be within TUI_PASTE_PLACEHOLDER_SLACK_CHARS of the length
        the hub typed (after its newline flattening). claude draws bracketed paste bursts > 800
        chars as "[Pasted text #1]" (single-line) or "[Pasted text #1 +N lines]" without a char
        count. Engines without a placeholder never match.
        """
        eng = (engine or "").strip().lower()
        pattern = TUI_PASTE_PLACEHOLDER_RES.get(eng)
        if pattern is None or line is None or typed_len <= 0:
            return False
        if eng == "claude":
            return bool(pattern.search(line))
        if eng == "agy":
            if not pattern.search(line):
                return False
            counts = [int(n) for n in pattern.findall(line) if str(n).isdigit()]
            return (
                not counts
                or any(abs(c - typed_len) <= max(TUI_PASTE_PLACEHOLDER_SLACK_CHARS, 16) for c in counts)
                or abs(sum(counts) - typed_len) <= max(TUI_PASTE_PLACEHOLDER_SLACK_CHARS, 16)
            )
        counts = [int(n) for n in pattern.findall(line) if str(n).isdigit()]
        if eng == "codex" and counts:
            # ConPTY may split a paste: the composer contains a literal prefix plus a placeholder.
            # Counting the placeholder alone never reaches the expected total in that case.
            literal_len = len(pattern.sub("", line).strip())
            return abs(sum(counts) + literal_len - typed_len) <= TUI_PASTE_PLACEHOLDER_SLACK_CHARS
        return bool(counts) and abs(sum(counts) - typed_len) <= TUI_PASTE_PLACEHOLDER_SLACK_CHARS

    @classmethod
    def _composer_holds_typed(
        cls, line: Optional[str], probe: str, tail: str, engine: str = "", typed_len: int = 0
    ) -> bool:
        """K7 (fix 9d): _composer_holds, or the engine's paste placeholder standing for the text."""
        return cls._composer_holds(line, probe, tail) or cls._tui_paste_placeholder_holds(
            engine, line, typed_len
        )

    @staticmethod
    def _tui_submit_proof_rules(engine: str = "") -> Dict[str, Any]:
        """K3 (fix 9): the engine's submit-proof rules (TUI_SUBMIT_PROOF_RULES over the defaults)."""
        eng = (engine or "").strip().lower()
        return {**TUI_DEFAULT_SUBMIT_PROOF, **TUI_SUBMIT_PROOF_RULES.get(eng, {})}

    @staticmethod
    def _tui_reject_count(screen_text: str, rules: Dict[str, Any]) -> int:
        """K3 (fix 9): how many of the engine's refusals of an Enter are on screen."""
        text = str(screen_text or "")
        return sum(text.count(phrase) for phrase in rules.get("reject_phrases") or ())

    @classmethod
    def _tui_history_rows_holding(cls, screen_text: str, glyph: str, probe: str) -> int:
        """K3 (fix 9): submitted-message rows ("❯ …" for kimi) on screen holding the text's start."""
        if not glyph or not probe:
            return 0
        count = 0
        for row in str(screen_text or "").splitlines():
            row = row.strip()
            if row.startswith(glyph) and cls._composer_holds(row[len(glyph):], probe, ""):
                count += 1
        return count

    @classmethod
    def _tui_submit_marks(
        cls, session: Any, screen_text: str, engine: str, probe: str
    ) -> Dict[str, int]:
        """K3 (fix 9): the evidence already present before an Enter; only what the Enter adds counts.

        An "Error: LLM not set" line from an earlier refused Enter stays on kimi's screen, a resumed
        kimi redraws the old "❯ …" rows, and the transcript may already hold user messages.
        """
        rules = cls._tui_submit_proof_rules(engine)
        return {
            "rejects": cls._tui_reject_count(screen_text, rules),
            "history": cls._tui_history_rows_holding(screen_text, rules.get("history_glyph") or "", probe),
            "user_seq": int(getattr(session, "transcript_user_seq", 0) or 0),
            # K6 (fix 9c): a working indicator already up before the Enter (a live message to an
            # agent mid-turn, codex's "Worked for" row of the last turn) proves nothing about it.
            "active": cls._tui_agent_active(screen_text),
        }

    def _probe_transcript_for_user_submit(
        self,
        session: Any,
        size_before: int,
        probe: str,
        tail: str,
        expected_text: Optional[str] = None,
    ) -> bool:
        """Directly scans bytes appended to session.transcript_path since size_before for a matching user message."""
        tpath = getattr(session, "transcript_path", None)
        if not tpath:
            return False
        try:
            p = Path(tpath)
            if not p.is_file() or p.stat().st_size <= max(0, int(size_before)):
                return False
            with open(p, "rb") as f:
                f.seek(max(0, int(size_before)))
                lines = f.read().decode("utf-8", errors="replace").splitlines()
        except OSError:
            return False

        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            otype = obj.get("type")
            candidates: List[str] = []
            # 1) Claude: type == "user" or queue-operation enqueue
            if otype == "user":
                msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                c = msg.get("content")
                if isinstance(c, str) and c.strip():
                    candidates.append(c.strip())
                elif isinstance(c, list):
                    txts = [
                        str(b.get("text") or "")
                        for b in c
                        if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
                    ]
                    if txts:
                        candidates.append(" ".join(txts).strip())
            elif otype == "queue-operation" and obj.get("operation") == "enqueue" and obj.get("content"):
                candidates.append(str(obj.get("content")).strip())
            # 2) AGY: type == "USER_INPUT"
            elif otype == "USER_INPUT" and obj.get("content"):
                candidates.append(str(obj.get("content")).strip())
            # 3) OMP: type == "message" and message.role == "user"
            elif otype == "message":
                msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                if msg.get("role") == "user":
                    c = msg.get("content")
                    if isinstance(c, str) and c.strip():
                        candidates.append(c.strip())
                    elif isinstance(c, list):
                        txts = [
                            str(b.get("text") or "")
                            for b in c
                            if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
                        ]
                        if txts:
                            candidates.append(" ".join(txts).strip())
            # 4) Codex: type == "response_item" and payload.type == "message" and payload.role == "user"
            elif otype == "response_item":
                payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                if payload.get("type") == "message" and payload.get("role") == "user":
                    parts = payload.get("content") or []
                    txts = [
                        str(b.get("text") or "")
                        for b in parts
                        if isinstance(b, dict)
                        and b.get("text")
                        and "<environment_context>" not in str(b.get("text"))
                    ]
                    if txts:
                        candidates.extend(txts)
            # 5) Kimi: type == "turn.prompt" and origin.kind == "user"
            elif otype == "turn.prompt" and (obj.get("origin") or {}).get("kind") == "user":
                parts = obj.get("input") or []
                txts = [str(b.get("text") or "") for b in parts if isinstance(b, dict) and b.get("text")]
                if txts:
                    candidates.append(" ".join(txts).strip())

            for txt in candidates:
                matches = (txt.replace("\r\n", "\n").strip() == expected_text.replace("\r\n", "\n").strip()
                           if expected_text is not None else self._composer_holds(txt, probe, tail))
                if txt and matches:
                    if hasattr(session, "note_transcript_user_message"):
                        session.note_transcript_user_message(txt)
                    return True
        return False

    def _reconcile_codex_submit(self, session: AgentSession) -> bool:
        draft = getattr(session, "_tui_draft_pending", None) or {}
        if draft.get("expected_text") and draft.get("attempts") == 1 and self._probe_transcript_for_user_submit(
            session, draft["size_before"], "", "", expected_text=draft["expected_text"]
        ):
            session._tui_draft_pending = None
            return True
        return False

    def _capture_submit_diagnostic(self, session: AgentSession, reason: str) -> Optional[str]:
        """Keep bounded ANSI evidence locally; never return private screen contents in the tool reply."""
        try:
            target = self.data_dir / "diagnostics" / f"submit-{uuid.uuid4().hex}.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            screen = session.read_screen()
            evidence = {"session_id": session.session_id, "reason": reason, "at": time.time(),
                        "cols": session.cols, "rows": session.rows,
                        "screen_cols": screen.cols, "screen_rows": screen.rows,
                        "raw_ansi_tail": session.read_raw_tail(SUBMIT_DIAGNOSTIC_TAIL_CHARS)}
            target.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
            return str(target)
        except OSError:
            logger.warning("Could not save submit diagnostic for %s", session.session_id)
            return None

    @staticmethod
    def _codex_composer_shows_whole(line: Optional[str], expected: str) -> bool:
        """The Codex composer shows the whole expected text (compared by screen_echo_key).

        Either all of it is visible, or the composer scrolled (TUI_CODEX_SCROLL_MARK_RE marks the
        hidden rows) and what is visible is exactly the text's end, at least
        TUI_CODEX_SCROLLED_MIN_CHARS long. A partial draft is never accepted: a scrolled view of a
        draft that is still growing shows the end of what arrived so far, not of the whole text.
        """
        if line is None:
            return False
        want = screen_echo_key(expected)
        if not want:
            return False
        if screen_echo_key(line) == want:
            return True
        padded = f" {line} "
        for mark in TUI_CODEX_SCROLL_MARK_RE.finditer(padded):
            seen = screen_echo_key(padded[:mark.start()] + padded[mark.end():])
            if TUI_CODEX_SCROLLED_MIN_CHARS <= len(seen) < len(want) and want.endswith(seen):
                return True
        return False

    @staticmethod
    def _codex_composer_empty(session: AgentSession, line: Optional[str]) -> bool:
        if line is None:
            return False
        if not line.strip():
            return True
        # The native placeholder is painted after a cursor at column 3. A typed copy of
        # the same words has its cursor after the text, so must still count as a draft.
        return line.strip() == "Ask Codex to do anything" and session.read_screen().cursor_x == 2

    async def _clear_tui_draft(self, session: Optional[AgentSession]) -> Dict[str, Any]:
        if session is None or session.engine != "codex" or not session.is_process_alive():
            raise ValueError("clear_input requires a live Codex TUI session")
        claim = self._tui_writer_queue(session).claim("clear_input")
        try:
            await claim.wait_turn()
            await self.poll_tui_screen_interactions_once(session)
            if session.pending_interaction or session.status not in ("completed", "idle"):
                raise ValueError("Cannot clear input during an approval or active turn")
            screen = session.read_screen(max_lines=40).text
            line = self._tui_input_line(screen, "codex")
            if line is None or self._tui_blocking_dialog(screen, session):
                raise ValueError("Cannot locate a safe Codex composer to clear")
            if self._codex_composer_empty(session, line):
                if getattr(session, "_tui_draft_pending", None):
                    raise ValueError("Draft state is uncertain; inspect the terminal before clearing")
                return {"delivered": False, "reason": "input_already_empty", "pty_written": False,
                        "injection": "none", "session_id": session.session_id}
            # Only a visible nonempty idle draft receives Ctrl+C. Never send it to an empty box.
            if not session.write_input("\x03"):
                raise ValueError("Failed to write clear-input key")
            blank_since = None
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                await asyncio.sleep(.1)
                line = self._tui_input_line(session.read_screen(max_lines=40).text, "codex")
                if self._codex_composer_empty(session, line) and session.is_process_alive():
                    blank_since = blank_since or time.monotonic()
                    if time.monotonic() - blank_since >= .5:
                        session._tui_draft_pending = None
                        return {"delivered": False, "reason": "input_cleared", "pty_written": True,
                                "injection": "none", "session_id": session.session_id,
                                "input_cleared": True}
                else:
                    blank_since = None
            session._tui_draft_pending = {"reason": "clear_unconfirmed"}
            return {"delivered": False, "reason": "clear_unconfirmed", "pty_written": True,
                    "injection": "none", "session_id": session.session_id,
                    "input_cleared": False}
        finally:
            claim.release()

    async def _submit_codex_text(self, session: AgentSession, text: str, submit_key: str) -> Dict[str, Any]:
        """One paste, at most one Enter, and exact native user-message proof. Never retry Enter."""
        # P1-4: the paste and the Enter are PTY writes; a replaced/abandoned object types nothing.
        if not self._tui_startup_session_current(session):
            return self._tui_submit_superseded_result()
        if getattr(session, "_tui_draft_pending", None) and not self._reconcile_codex_submit(session):
            return {"ok": False, "reason": "input_recovery_required", "attempts": 0, "label": "失败"}
        clean = str(text).replace("\r\n", "\n").replace("\r", "\n").strip()
        if not clean:
            return {"ok": False, "reason": "empty_text", "attempts": 0, "label": "失败"}
        screen = session.read_screen(max_lines=40).text
        line = self._tui_input_line(screen, "codex")
        # Three different problems, three different recovery hints: the parent is waiting on a
        # prompt, a dialog owns the screen, or the composer simply is not there (yet).
        if session.pending_interaction:
            return {"ok": False, "reason": "waiting_for_interaction", "attempts": 0, "label": "失败",
                    "interaction_id": (session.pending_interaction or {}).get("request_id")}
        dialog = self._tui_blocking_dialog(screen, session)
        if dialog:
            return {"ok": False, "reason": "blocked_by_dialog", "attempts": 0, "label": "失败",
                    "dialog": dialog}
        if line is None:
            return {"ok": False, "reason": "composer_unavailable", "attempts": 0, "label": "失败"}
        if not self._codex_composer_empty(session, line):
            session._tui_draft_pending = {"reason": "existing_draft"}
            return {"ok": False, "reason": "input_recovery_required", "attempts": 0, "label": "失败"}
        try:
            if not session.transcript_path:
                raise FileNotFoundError("Native transcript is not attached")
            size = Path(session.transcript_path).stat().st_size
        except OSError:
            return {"ok": False, "reason": "native_transcript_unavailable", "attempts": 0, "label": "失败"}
        draft = {"expected_text": clean, "size_before": size, "attempts": 0}
        session._tui_draft_pending = draft
        if not session.write_input(f"\x1b[200~{clean}\x1b[201~"):
            session._tui_draft_pending = None
            return {"ok": False, "reason": "write_failed", "attempts": 0, "label": "失败"}
        screen, echoed, settled, waited = await self._await_typed_text_settled(
            session, "codex", clean[:30], clean[-30:], typed_len=len(clean), expected_text=clean)
        extra = {"echo_settled": settled, "echo_wait_sec": round(waited, 2), "echoed": echoed,
                 "pty_written": True, "extra_press": False}
        reason = "typed_text_not_settled"
        if settled and not self._tui_blocking_dialog(screen, session) and not session.pending_interaction:
            # P1-4: re-check after the settle await: the Enter must never reach a successor's PTY.
            if not self._tui_startup_session_current(session):
                session._tui_draft_pending = None
                return self._tui_submit_superseded_result()
            if session.write_input(submit_key):
                draft["attempts"] = 1
                deadline = time.monotonic() + TUI_SUBMIT_EVIDENCE_SEC
                while time.monotonic() < deadline:
                    if self._reconcile_codex_submit(session):
                        return {"ok": True, "reason": "transcript_user_message", "attempts": 1,
                                "label": "成功", **extra}
                    await asyncio.sleep(TUI_SUBMIT_CONFIRM_POLL_SEC)
                reason = "unconfirmed"
            else:
                reason = "submit_write_failed"
        return {"ok": None if draft["attempts"] else False, "reason": reason,
                "attempts": draft["attempts"], "label": "未确认", "recovery_required": True,
                "diagnostic_path": self._capture_submit_diagnostic(session, reason), **extra}

    def _tui_transcript_proof(
        self,
        session: Any,
        rules: Dict[str, Any],
        size_before: int,
        marks: Dict[str, Any],
        probe: str,
        tail: str,
    ) -> str:
        """K3 (fix 9): the transcript's proof of this submit ("" when it shows none yet)."""
        if rules.get("transcript") == "exact_user_message":
            expected = marks.get("expected_text")
            return "transcript_user_message" if expected is not None and self._probe_transcript_for_user_submit(
                session, size_before, probe, tail, expected_text=expected) else ""
        seq = int(getattr(session, "transcript_user_seq", 0) or 0)
        if seq > int(marks.get("user_seq") or 0) and self._composer_holds(
            str(getattr(session, "transcript_user_text", "") or ""), probe, tail
        ):
            return "transcript_user_message"
        if self._probe_transcript_for_user_submit(session, size_before, probe, tail):
            return "transcript_user_message"
        if rules.get("transcript") == "user_message":
            return ""
        if session.transcript_path:
            try:
                # transcript_grew also covers "the claimed conversation gained the user turn":
                # on a resume the conversation was claimed before the text was typed, so only
                # bytes appended after this Enter prove this turn arrived.
                if Path(session.transcript_path).stat().st_size > size_before:
                    return "transcript_grew"
            except OSError:
                pass
        return ""

    async def _confirm_tui_submit(
        self,
        session: AgentSession,
        probe: str,
        tail: str,
        size_before: int,
        engine: str = "",
        echoed: bool = True,
        deadline: Optional[float] = None,
        marks: Optional[Dict[str, Any]] = None,
        typed_len: int = 0,
    ) -> tuple:
        """V2(b)/W3/K2/K3: confirmation of one Enter, on positive evidence only.

        ("confirmed", reason) needs one of these proofs (per engine, TUI_SUBMIT_PROOF_RULES):
          (a) the text was SEEN on the composer after typing (echoed) and that composer is now
              located and no longer holds it -- an empty composer proves nothing on its own when
              the text was never seen there, which is exactly how round 3 reported success while
              the whole task still sat in kimi's box. K3 (fix 9): never for kimi, which clears
              its box when it refuses an Enter;
          (b) the transcript: it grew, or (kimi) its watcher read a new user message with the text;
          (c) K3 (fix 9): a new submitted-message row ("❯ …") holding the text; or
          (d) the engine's working indicator is on screen (K6, fix 9c: and was not before the Enter).
        ("rejected", phrase) K3 (fix 9): a new refusal (kimi "Error: LLM not set") is on screen.
        ("unsubmitted", reason) only when the text is POSITIVELY still on the located input row.
        ("unknown", reason) when nothing decides it yet. D3 then lets the caller press Enter once
        more, but only with no known trust/update dialog on screen (see _submit_text_to_tui).
        ("aborted", "session_terminated") the moment `terminated_by_user` is set: this wait holds
        the session's TuiWriterQueue claim, and a close/terminate needs that writer to send its
        pre-kill cancel, so the wait gives it back at once instead of spending its evidence window.
        `marks` holds what was there before the Enter (_tui_submit_marks); the last screen read is
        written back into it, as the next Enter's starting point.
        K7 (fix 9d): `typed_len` lets codex's "[Pasted Content N chars]" row count as the text
        still sitting on its composer, so that row is never taken for a cleared composer.
        """
        rules = self._tui_submit_proof_rules(engine)
        marks = marks if marks is not None else {}
        # K2: when the text was never seen on the composer, an empty composer proves nothing, so the
        # look keeps watching for ~15 s instead of deciding. A seen echo keeps the shorter W3 window,
        # except where a cleared composer is no proof at all (K3): then only the transcript, a history
        # row or activity can decide, and those take seconds to show (1.7-7 s for kimi's wire file).
        # The caller may pass a deadline, so retrying cannot stack one full window on top of another.
        long_window = (not echoed) or (not rules.get("cleared_composer"))
        window = TUI_SUBMIT_EVIDENCE_SEC if long_window else TUI_SUBMIT_CONFIRM_SEC
        started = time.time()
        limit = started + window
        if deadline is not None:
            limit = min(limit, deadline)
        if rules.get("transcript") == "exact_user_message":
            # Supported engines have native user records. Do not read screen contents to
            # confirm their submission, even when a screen would offer an earlier answer.
            while time.time() < limit:
                if getattr(session, "terminated_by_user", False):
                    return "aborted", "session_terminated"
                proof = self._tui_transcript_proof(session, rules, size_before, marks, probe, tail)
                if proof:
                    return "confirmed", proof
                await asyncio.sleep(TUI_SUBMIT_CONFIRM_POLL_SEC)
            return "unknown", "unconfirmed"
        last_line: Optional[str] = None
        while time.time() < limit:
            if getattr(session, "terminated_by_user", False):
                # The close/terminate owns the end now, and it needs this writer for its pre-kill
                # cancel: returning here releases the claim at once (see the docstring).
                return "aborted", "session_terminated"
            await asyncio.sleep(TUI_SUBMIT_CONFIRM_POLL_SEC)
            screen = session.read_screen(max_lines=40).text
            marks["screen"] = screen
            last_line = self._tui_input_line(screen, engine)
            if self._tui_reject_count(screen, rules) > int(marks.get("rejects") or 0):
                phrase = next((p for p in rules.get("reject_phrases") or () if p in screen), "rejected")
                return "rejected", phrase
            holds = self._composer_holds_typed(last_line, probe, tail, engine, typed_len)
            if echoed and rules.get("cleared_composer") and last_line is not None and not holds:
                return "confirmed", "input_line_cleared"
            proof = self._tui_transcript_proof(session, rules, size_before, marks, probe, tail)
            if proof:
                return "confirmed", proof
            glyph = rules.get("history_glyph") or ""
            if glyph and self._tui_history_rows_holding(screen, glyph, probe) > int(marks.get("history") or 0):
                return "confirmed", "history_row"
            if rules.get("transcript") != "exact_user_message" and not marks.get("active") and self._tui_agent_active(screen):
                return "confirmed", "agent_active"
            if holds and (not echoed or (long_window and time.time() - started >= TUI_SUBMIT_CONFIRM_SEC)):
                # K2: the text the hub typed is visibly sitting on the composer while nothing
                # indicates work -- "seen still unsent", so the caller may press Enter again (the
                # first Enter was swallowed because the engine was still starting up). A text that
                # was seen before the Enter gets the W3 window first, as it always had.
                return "unsubmitted", "still_in_input_line"
        if last_line is None:
            screen = session.read_screen(max_lines=40).text
            marks["screen"] = screen
            last_line = self._tui_input_line(screen, engine)
        if self._composer_holds_typed(last_line, probe, tail, engine, typed_len):
            return "unsubmitted", "still_in_input_line"
        return "unknown", "unconfirmed"

    @classmethod
    def _tui_typed_tail_shown(cls, lines: List[str], span: Optional[tuple], tail: str) -> bool:
        """K5 (fix 9b): the END of the typed text is drawn on the composer or the rows it wrapped onto.

        The end is what proves the engine took in the whole typed burst: a long text's start scrolls
        out of kimi's box ("↑ 2 more" on its top border). K7 (fix 9d): a glyph composer's span holds
        its wrapped rows when its frame is closed; otherwise it is only its first row, so the rows
        below it are read too. Rows above the
        composer (submitted history) never count. Both sides are compared by screen_echo_key, as in
        _composer_holds.
        """
        key = screen_echo_key(tail)
        if span is None or not key:
            return False
        below = "".join(lines[span[2] + 1:])
        haystack = screen_echo_key(span[0] + below)
        return key in haystack or (len(key) >= 12 and key[:-2] in haystack)

    async def _await_typed_text_settled(
        self, session: AgentSession, engine: str, probe: str, tail: str, typed_len: int = 0,
        expected_text: Optional[str] = None,
    ) -> tuple:
        """K5 (fix 9b): wait until the typed text has settled on the composer; (screen, echoed, settled, waited).

        Settled = the end of the text is shown (_tui_typed_tail_shown) and the composer text has not
        changed for TUI_TYPE_SETTLE_SEC. Only the composer is watched, not the whole screen: a
        spinner or status timer elsewhere (omp's working row, kimi's MCP lines) would otherwise keep
        the wait running until the cap on every submit. After TUI_TYPE_SETTLE_CAP_SEC the caller
        presses Enter anyway, as it always did, with settled=False. `echoed` is whether the last
        look held the text (its start or its end) on the composer.
        K7 (fix 9d): the composer of every known engine is read whole (kimi's box, the wrapped rows
        of omp/agy/codex), and codex's paste placeholder for the typed length counts as the end
        shown, so the cap is a safety net only: reaching it means detection failed, and it warns.
        For codex the cap waits on while the composer keeps changing (TUI_TYPE_STALL_SEC,
        TUI_TYPE_SETTLE_HARD_CAP_SEC), and a scrolled composer showing the text's end counts as
        the whole text (_codex_composer_shows_whole).
        """
        started = time.time()
        cap = started + max(TUI_TYPE_SETTLE_CAP_SEC, TUI_TYPE_SETTLE_SEC,
                            min(30.0, typed_len * .01) if engine == "codex" else 0)
        quiet_key: Any = object()
        quiet_since = started
        while True:
            await asyncio.sleep(TUI_TYPE_SETTLE_POLL_SEC)
            screen = session.read_screen(max_lines=40).text
            lines = [ln.rstrip() for ln in str(screen or "").splitlines()]
            span = self._tui_composer_span(lines, engine)
            line = span[0] if span is not None else None
            shown = self._tui_typed_tail_shown(lines, span, tail) or self._tui_paste_placeholder_holds(
                engine, line, typed_len
            )
            if engine == "codex" and expected_text is not None:
                # Repeated tails can appear before ConPTY has consumed the whole write.
                shown = (self._codex_composer_shows_whole(line, expected_text)
                         or self._tui_paste_placeholder_holds(engine, line, typed_len))
            now = time.time()
            key = (line, shown)
            if key != quiet_key:
                quiet_key, quiet_since = key, now
            echoed = shown or self._composer_holds(line, probe, tail)
            if shown and now - quiet_since >= TUI_TYPE_SETTLE_SEC:
                return screen, echoed, True, now - started
            if (now >= cap and engine == "codex" and now - quiet_since < TUI_TYPE_STALL_SEC
                    and now - started < TUI_TYPE_SETTLE_HARD_CAP_SEC):
                continue  # still being typed in: wait while it grows
            if now >= cap:
                logger.warning(
                    "K5: %s typed text never settled on the composer after %.1fs",
                    getattr(session, "session_id", "?"), now - started,
                )
                return screen, echoed, False, now - started

    async def _submit_text_to_tui(
        self,
        session: AgentSession,
        text: str,
        submit_key: str,
        prior: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """V2(b)(c)/W3/K2: type the text, press Enter, and accept the submit only on evidence.

        K2: the first look at the composer after typing is not allowed to decide anything on its own.
        `echoed` records whether the text was really SEEN on the located composer; an empty composer
        with echoed=False (kimi's box was still booting, then the screen redrew) proves nothing, so
        the check keeps watching for TUI_SUBMIT_EVIDENCE_SEC. If the text then appears on the
        composer with nothing indicating work, one more Enter is pressed (within the same retry
        budget).

        D3: when the evidence window ends with nothing proved (unknown), the hub presses Enter once
        more and watches TUI_SUBMIT_EXTRA_PRESS_SEC. That press counts toward
        TUI_SUBMIT_MAX_TRIES, is skipped entirely while a known trust/update dialog is on screen,
        and if the outcome is still unknown the result stays ok:null / "unconfirmed" with
        extra_press=true so last_injection shows that the extra press really happened.

        K3 (fix 9): when the engine refuses an Enter (kimi "Error: LLM not set") the text is gone
        from its composer. The result then carries retype=true while Enters remain: the caller waits
        for readiness again and calls this once more with `prior` (the earlier result), so the
        attempts, the one D3 extra press and the retype count all continue across the retype.

        K5 (fix 9b): the first Enter is pressed only once the typed text has settled on the composer
        (_await_typed_text_settled), not after a fixed pause; an Enter that reaches kimi while it is
        still taking in a long typed burst becomes a newline in its box. The result carries
        echo_settled / echo_wait_sec, and `echoed` is that settled look.
        """
        if str(session.engine or "").lower() == "codex":
            return await self._submit_codex_text(session, text, submit_key)
        clean = str(text).replace("\r", " ").replace("\n", " ").strip()
        if not clean:
            return {"ok": False, "reason": "empty_text", "attempts": 0, "label": "失败"}
        # P1-4: the text is typed into a PTY. A Doubao recovery that installed a successor under
        # this id while the caller waited must never receive this dead object's keystrokes.
        if not self._tui_startup_session_current(session):
            return self._tui_submit_superseded_result()
        size_before = 0
        if session.transcript_path:
            try:
                size_before = Path(session.transcript_path).stat().st_size
            except OSError:
                size_before = 0
        engine = session.engine
        payload_to_write = (
            f"\x1b[200~{clean}\x1b[201~"
            if str(engine or "").strip().lower() in ("claude", "agy")
            else clean
        )
        session.write_input(payload_to_write)
        probe = clean[:30].strip()
        tail = clean[-30:].strip()
        # K5 (fix 9b): the first Enter waits for the typed text to settle on the composer.
        screen, echoed, settled, waited = await self._await_typed_text_settled(
            session, engine, probe, tail, typed_len=len(clean)
        )
        prior = prior or {}
        attempts = int(prior.get("attempts") or 0)
        extra_press = bool(prior.get("extra_press"))
        retyped = int(prior.get("retyped") or 0)
        extra: Dict[str, Any] = {"retyped": retyped} if retyped else {}
        # K5: how long the first Enter waited, and whether the echo settled or the cap ran out.
        extra["echo_settled"] = settled
        extra["echo_wait_sec"] = round(waited, 2)
        # K2/K5: echoed is the settled look right before the first Enter, and it is what the result
        # reports. The later presses may additionally be judged by (a) once the text has really been
        # seen sitting on the composer -- that is what turns "the box looked empty while kimi was
        # still booting" into one more Enter and a real success instead of one never earned.
        seen = echoed
        # K2: one evidence budget for the whole submit, not one per Enter.
        evidence_deadline = time.time() + TUI_SUBMIT_EVIDENCE_SEC
        # K3 (fix 9): the screen last read before each Enter is that Enter's starting point.
        marks: Dict[str, Any] = {"screen": screen, "expected_text": clean}
        while attempts < TUI_SUBMIT_MAX_TRIES:
            attempts += 1
            # P1-4: the await above (settle / evidence) may have straddled a recovery; the Enter
            # would land in the successor's composer, so it is never pressed on a replaced object.
            if not self._tui_startup_session_current(session):
                return self._tui_submit_superseded_result()
            marks.update(self._tui_submit_marks(session, marks.get("screen") or "", engine, probe))
            session.write_input(submit_key)
            state, reason = await self._confirm_tui_submit(
                session, probe, tail, size_before, engine, echoed=seen,
                deadline=evidence_deadline, marks=marks, typed_len=len(clean),
            )
            if state == "aborted":
                # A close/terminate took the session while the evidence window ran: nothing more is
                # typed (never another Enter), so the caller's writer claim is free again at once.
                return {"ok": False, "reason": "session_terminated", "attempts": attempts,
                        "echoed": echoed, "extra_press": extra_press, "label": "失败", **extra}
            if state == "confirmed":
                return {"ok": True, "reason": reason, "attempts": attempts, "echoed": echoed,
                        "extra_press": extra_press, "label": "成功", **extra}
            if state == "rejected":
                # K3 (fix 9): the engine refused this Enter and cleared its composer; the text is
                # not on screen any more, so pressing Enter again would submit nothing.
                result = {"ok": False, "reason": "rejected_by_engine", "rejected": reason,
                          "attempts": attempts, "echoed": echoed, "extra_press": extra_press,
                          "label": "失败", **extra}
                if attempts < TUI_SUBMIT_MAX_TRIES:
                    result["retype"] = True
                return result
            if state == "unknown":
                if self._tui_submit_proof_rules(engine).get("transcript") == "exact_user_message":
                    return {"ok": None, "reason": "unconfirmed", "attempts": attempts,
                            "echoed": echoed, "extra_press": False, "label": "未确认", **extra}
                # D3: nothing proved either way. Press Enter once more and watch a short window --
                # but never while a known trust/update dialog is on screen, because that Enter
                # would answer the dialog instead of submitting the task.
                marks["screen"] = session.read_screen(max_lines=40).text
                dialog = self._tui_blocking_dialog(marks["screen"], session)
                if extra_press or attempts >= TUI_SUBMIT_MAX_TRIES or dialog:
                    result = {"ok": None, "reason": "unconfirmed", "attempts": attempts,
                              "echoed": echoed, "extra_press": extra_press,
                              "dialog": dialog or None, "label": "未确认", **extra}
                    if extra_press:
                        # The extra press was made and the short D3 window still proved nothing.
                        result["detail"] = "checked_after_extra_press"
                    return result
                extra_press = True
                # The next loop iteration is that one extra Enter; it counts toward the attempt
                # limit and gets the short D3 window instead of the long evidence one.
                evidence_deadline = time.time() + TUI_SUBMIT_EXTRA_PRESS_SEC
                continue
            # "unsubmitted": the text is visibly still on the input row, so one more Enter is safe.
            # K2's one evidence budget for the whole submit stays in force here; only the D3 extra
            # press gets a window of its own.
            seen = True
            await asyncio.sleep(TUI_SUBMIT_RETRY_STEP_SEC * attempts)
        return {"ok": False, "reason": "text_still_in_input_line", "attempts": attempts,
                "echoed": echoed, "extra_press": extra_press, "label": "失败", **extra}

    @staticmethod
    def _tui_ready_banner(session: Any) -> str:
        """K1 (fix 9): the banner this startup waits for ("" for none): fresh spawns only.

        A resume is never gated on it (see TUI_READY_BANNERS): kimi -S draws no composer before its
        Welcome box, which then scrolls away within seconds.
        """
        if int(getattr(session, "resume_count", 0) or 0) > 0:
            return ""
        return TUI_READY_BANNERS.get(str(getattr(session, "engine", "") or "").strip().lower(), "")

    @staticmethod
    def _tui_banner_visible(session: Any, screen_text: str, banner: str) -> bool:
        """K1 (fix 9): the banner is on screen or in the recent scrollback (it may scroll off fast)."""
        if banner in str(screen_text or ""):
            return True
        try:
            return banner in session.read_scrollback(max_lines=TUI_READY_BANNER_HISTORY_ROWS).text
        except Exception:
            return False

    async def _record_tui_injection(self, session: AgentSession, result: Dict[str, Any]) -> None:
        """W3/K6: last_injection, the pane's red/grey line and the persisted row for one typed text.

        K6 (fix 9c): a live message (mode "parent_message") is recorded here too, under its own name;
        an unchecked one (an unknown composer) gets no grey line, as nothing was checked.
        """
        session.last_injection = result
        if result.get("ok") is True:
            # P0-1: a submit this turn's own text is proved -- a startup task, a checked parent
            # follow-up, or a resume text. The turn id is recorded, so a later crash continues this
            # turn instead of replaying turn 1's initial prompt (the mode alone stops saying so once
            # a follow-up rewrites it).
            session._turn_submitted_for_turn_id = session.turn_id
        what = "消息提交" if result.get("mode") == "parent_message" else "启动文本注入"
        delivery_status = "confirmed" if result.get("ok") is True else (
            "failed" if result.get("ok") is False else "unconfirmed"
        )
        await self.record_worker_event(session.session_id, {
            "type": "input_delivery",
            "category": f"delivery_{delivery_status}",
            "status": delivery_status,
            "content": str(result.get("reason") or result.get("label") or delivery_status),
            "request_id": result.get("submit_id"),
        })
        if session.engine == "codex" and session.has_process and result.get("ok") is not True:
            # Native TUIs redraw differences against their own screen. Hub-added ANSI moves
            # the emulator's cursor without moving that native screen and can introduce drift.
            logger.warning("[%s] %s: %s", session.session_id, what, result.get("reason"))
            await self.record_worker_event(session.session_id, {
                "type": "input_delivery", "status": "warning", "content": result.get("reason", "unconfirmed"),
                "request_id": result.get("submit_id"),
            })
        elif result.get("ok") is False:
            # W3: the red line is for a CONFIRMED failure only.
            session.emit_virtual_ansi(
                f"\r\n\x1b[1;31m✖ {what}失败（{result.get('reason')}，尝试 {result.get('attempts')} 次）\x1b[0m\r\n"
            )
        elif result.get("ok") is None and result.get("reason") != "live_write_unchecked":
            session.emit_virtual_ansi(
                f"\r\n\x1b[90m… {what}未确认（unconfirmed）\x1b[0m\r\n"
            )
        # While Codex holds a deny's abort for its feedback, a lost message is reported by the turn
        # end itself (done with feedback_missing), so it does not wake the wait a second time.
        feedback_hold = time.monotonic() < getattr(session, "_codex_abort_hold_until", 0.0)
        if (result.get("mode") == "parent_message" and not feedback_hold
                and self._live_message_undelivered(result)):
            await self._publish_undelivered(session, result)
        if (getattr(session, "_recovery_abandoned", False) or session.superseded
                or (session.session_id in self.sessions
                    and self.sessions[session.session_id] is not session)):
            # P1-4: the object was abandoned or replaced while this text was being typed. Its row
            # belongs to the successor now, so persisting this stale state would overwrite it.
            logger.info("[%s] input delivery not persisted: the session was replaced",
                        session.session_id)
            return
        try:
            await self.persist_session(session)
        except PersistenceUnavailable:
            raise
        except Exception:
            pass

    @staticmethod
    def _live_message_undelivered(result: Dict[str, Any]) -> bool:
        """A live message the worker has not read: a failed submit, or a checked one left unproven.

        An unchecked write (live_write_unchecked: the hub cannot see that engine's composer) and a
        submit still in progress are not reported; nothing was checked yet.
        """
        if result.get("ok") is False:
            return True
        return result.get("ok") is None and result.get("reason") not in ("live_write_unchecked", "submitting")

    @staticmethod
    def _undelivered_recovery_hint(session: AgentSession, result: Dict[str, Any]) -> str:
        """What the parent can do about one undelivered live message (owner decision
        `hub-friction-1116`, interrupt-send: no interrupt-then-send; stopping means terminate, then resume)."""
        mid_turn = session.status not in ("completed", "idle")
        if result.get("reason") in ("process_gone", "write_failed") or not session.is_process_alive():
            return ("The worker's terminal took nothing (its process is gone or refused the text): "
                    "GET wait_url again for the session's end, then resume_subagent with this message.")
        if result.get("reason") == "waiting_for_interaction":
            return ("The worker is waiting for the parent on a prompt, so nothing was typed. Answer it first: "
                    "respond_to_subagent with the request_id from get_subagent_status_and_trace (or "
                    "deliver_parent_message '1' to approve / '2' to go back on a Codex trust page), then send "
                    "this message again.")
        if result.get("reason") == "blocked_by_dialog":
            return ("A trust/update dialog owns the worker's screen and the hub never types behind it. Answer "
                    "or clear it first (respond_to_subagent / deliver_parent_message), then send this message "
                    "again.")
        if result.get("ok") is None:
            return ("The hub pressed Enter, but the worker's transcript does not show the message yet; Codex "
                    "holds a message sent mid-turn until its next tool call. Do not resend it: GET wait_url "
                    "again, and the turn's done result lists it under undelivered_messages only if it never arrived.")
        if result.get("recovery_required"):
            return ("The text is still in the worker's composer, never submitted. " + (
                "clear_input works only between turns: wait for this turn to end (GET wait_url again), "
                "clear the draft with empty text and clear_input=true, then send again; to stop the worker "
                "now, call terminate_subagent, then resume_subagent with this message."
                if mid_turn else
                "Inspect it (read_subagent_screen), clear it with empty text and clear_input=true, then send again."
            ))
        return "Nothing reached the worker: " + (
            "GET wait_url again for this turn's result, and send the message again if it is still needed."
            if mid_turn else "send it again."
        )

    async def _publish_undelivered(self, session: AgentSession, result: Dict[str, Any]) -> None:
        """Wake the parent's wait_url with state=undelivered and list the message in the turn's result."""
        data = {
            "message_id": result.get("submit_id"),
            "reason": str(result.get("reason") or "undelivered"),
            "confirmed_failure": result.get("ok") is False,
            "session_status": session.status,
            "recovery_hint": self._undelivered_recovery_hint(session, result),
            "at": result.get("at") or round(time.time(), 3),
        }
        session.undelivered_messages = [
            item for item in (getattr(session, "undelivered_messages", None) or [])
            if item.get("message_id") != data["message_id"]
        ] + [{"session_id": session.session_id, **data}]
        await self.record_worker_event(session.session_id, {
            "type": UNDELIVERED_EVENT_TYPE,
            "category": "delivery_failed",
            "status": "error" if data["confirmed_failure"] else "warning",
            "content": f"Live message not delivered: {data['reason']}",
            "data": data,
        })

    def _undelivered_view(self, session: AgentSession, reconcile: bool = True) -> List[Dict[str, Any]]:
        """The turn's undelivered messages for a done result. With `reconcile`, a Codex message left
        unconfirmed that the transcript now shows (Codex submitted it after a tool call) is dropped;
        that reads the transcript, so only a settled result asks for it."""
        items = list(getattr(session, "undelivered_messages", None) or [])
        if reconcile and items and session.engine == "codex" and getattr(session, "_tui_draft_pending", None):
            if self._reconcile_codex_submit(session):
                pending = [item for item in items if not item.get("confirmed_failure")]
                items = [item for item in items if item.get("confirmed_failure")]
                session.undelivered_messages = items
                logger.info("[%s] %d unconfirmed message(s) reached the transcript later", session.session_id, len(pending))
        return [dict(item) for item in items]

    def _tui_startup_session_current(self, session: AgentSession) -> bool:
        """P1-4: True while this object still owns its id and its own process is alive.

        The startup watcher awaits (a writer turn, a settle, an evidence window), and a Doubao
        recovery can install a successor under the SAME id while it waits. A keystroke or a
        persisted row from the dead object would then land in the successor's PTY or overwrite the
        successor's row. Every PTY write, every Enter and the persist of the startup submission
        therefore asks this first: the object must not be abandoned, not superseded, still be the
        one `self.sessions` lists for the id, and its process alive.
        """
        if getattr(session, "_recovery_abandoned", False):
            return False
        if bool(getattr(session, "superseded", False)):
            return False
        if bool(getattr(session, "terminated_by_user", False)):
            # A close/terminate already decided this session's end: the startup text must not be
            # typed (it would open a turn nobody waits for, right as the cancel stops the old one),
            # and its submit loops must not keep waiting for evidence that will never come.
            return False
        session_id = str(getattr(session, "session_id", "") or "")
        if session_id in self.sessions and self.sessions[session_id] is not session:
            return False
        try:
            return bool(session.is_process_alive())
        except Exception:
            return False

    @staticmethod
    def _tui_submit_superseded_result() -> Dict[str, Any]:
        """The submit result for a session a recovery replaced: nothing was written, nothing proved."""
        return {"ok": False, "reason": "session_superseded", "attempts": 0, "label": "失败"}

    async def _auto_handle_tui_startup_and_trust(
        self,
        session: AgentSession,
        task_to_inject: Optional[str],
        startup_delay: float = 2.5,
        submit_key: str = "\r",
    ):
        """R1/W4: one dialog watcher for every TUI engine for the whole startup window.

        R1 restored the pre-04dee6f behaviour: an engine with nothing to type (agy/codex/omp argv
        tasks) still watches the trust dialog instead of returning after 500 ms (agy then processed
        its -i prompt behind the dialog forever). W4: the same watcher runs during the readiness
        wait, so a dialog that appears later is answered, and the task text is never typed while a
        known dialog is on screen. W3: the injection outcome is recorded honestly in last_injection.

        K1 (fix 9): a fresh spawn of an engine with a ready banner (kimi's Welcome box) also waits
        for that banner; if it has not shown TUI_READY_BANNER_FALLBACK_SEC after the trust dialog
        was answered (or after spawn), the gate warns and falls back to composer + busy + stable.
        K3 (fix 9): an Enter the engine refused is followed by a new wait for readiness and the
        whole text typed again, within the same attempt limit.
        K6 (fix 9c): with a text to type, the startup holds the session's writer queue from the
        start until that text's outcome is recorded, so a live message sent meanwhile is typed
        after it, never into the middle of it or into a TUI that is still booting.
        """
        claim = self._tui_writer_queue(session).claim("startup_task") if task_to_inject else None
        # The screen poll registers a trust page for the parent only when this watcher no longer
        # owns it: a normal spawn must never flash a fake approval while Enter is being retried.
        session._startup_watch_active = True
        session._startup_watch_until = time.time() + TUI_STARTUP_WINDOW_SEC
        session._startup_inject_pending = True
        try:
            if claim is not None:
                await claim.wait_turn()
                # P1-4: the turn this claim waited for may have taken a while; a recovery that
                # replaced the object meanwhile means this text must never be typed at all.
                if not self._tui_startup_session_current(session):
                    logger.info("[%s] startup text not typed: the session was replaced or ended",
                                session.session_id)
                    return
            await self._watch_tui_startup_and_type(session, task_to_inject, startup_delay, submit_key)
            # P1-4: and never report anything on the successor's behalf after that await either.
            if not self._tui_startup_session_current(session):
                logger.info("[%s] startup watcher finished on a replaced/ended object",
                            session.session_id)
                return
        finally:
            session._startup_watch_active = False
            session._startup_inject_pending = False
            if claim is not None:
                claim.release()

    async def _watch_tui_startup_and_type(
        self,
        session: AgentSession,
        task_to_inject: Optional[str],
        startup_delay: float,
        submit_key: str,
    ):
        """The startup window itself (see _auto_handle_tui_startup_and_trust)."""
        start = time.time()
        deadline = start + TUI_STARTUP_WINDOW_SEC
        typed = not task_to_inject
        # A resumed session already carries the conversation_ref (and, for Claude, the transcript)
        # its previous process claimed. Those prove nothing about the TUI launched now:
        # `codex resume <id>` keeps the same rollout and draws its folder-trust page after the
        # first frame, so reading them as "past startup" skipped the page and left it to the
        # parent. Only a claim made during this launch, or the live screen, ends a typed window.
        preexisting_conv_ref = session.conversation_ref
        preexisting_transcript = bool(
            preexisting_conv_ref and session.engine == "claude"
            and self._session_has_transcript(session)
        )
        trust_dismissed = 0
        # Codex 0.169.0 draws the folder page after its first frame and discards typeahead pressed
        # before then, so one Enter proves nothing: wait for the page text to hold still, press,
        # verify, and press again up to TUI_TRUST_MAX_ATTEMPTS (never dedupe by dialog text).
        trust_screen: Optional[str] = None
        trust_stable_since = time.time()
        trust_presses = 0
        trust_last_press = 0.0
        last_text: Optional[str] = None
        stable_since = time.time()
        ready: Dict[str, Any] = {"ready": False, "reason": "no_screen"}
        banner = "" if typed else self._tui_ready_banner(session)
        banner_anchor = start
        banner_seen_at: Optional[float] = None
        banner_fallback = False
        # K3 (fix 9): the refused submit that is waiting to be typed again, if any.
        rejected: Optional[Dict[str, Any]] = None
        retypes = 0

        while session.status in ("starting", "running"):
            if getattr(session, "_recovery_abandoned", False) or not session.is_process_alive():
                # Doubao auto-recovery (and any other death): an abandoned object or one whose
                # process is already gone must stop typing at once. A recovery that replaced the
                # session owns the new object and its own startup watcher; keystrokes typed into
                # this dead screen would be lost (or land in the successor's PTY).
                return
            await asyncio.sleep(TUI_DIALOG_POLL_SEC)
            if session.status not in ("starting", "running"):
                return
            now = time.time()
            screen_txt = session.read_screen(max_lines=40).text
            if tui_trust_dialog_visible(screen_txt):
                # R1/W4: answer it wherever it appears in the window; never type behind it.
                if TUI_TRUST_NO_FOCUSED_RE.search(screen_txt) and trust_presses == 0:
                    # Wait past Claude's 150ms held->settled remount guard before moving focus down
                    # from "No, exit" to "Yes, I trust this folder", and NEVER press Enter while
                    # "No" is still the focused option.
                    await asyncio.sleep(TUI_TRUST_OPEN_GUARD_SEC)
                    if session.status not in ("starting", "running"):
                        return
                    if not self._tui_startup_session_current(session):
                        return
                    session.write_input("\x1b[B")
                    await asyncio.sleep(0.25)
                    if session.status not in ("starting", "running"):
                        return
                    if not self._tui_startup_session_current(session):
                        return
                    screen_txt = session.read_screen(max_lines=40).text
                    trust_screen = None
                if trust_screen != screen_txt:
                    trust_screen = screen_txt
                    trust_stable_since = time.time()
                if not getattr(session, "trust_auto_dismiss_exhausted", False):
                    stable_for_trust = (time.time() - trust_stable_since) >= TUI_TRUST_STABLE_SEC
                    retry_due = (
                        trust_presses == 0
                        or (time.time() - trust_last_press) >= TUI_TRUST_RETRY_INTERVAL_SEC
                    )
                    if (stable_for_trust and retry_due
                            and trust_presses < TUI_TRUST_MAX_ATTEMPTS
                            and not TUI_TRUST_NO_FOCUSED_RE.search(screen_txt)):
                        # P1-4: the trust Enter is a PTY write too: only this object's own live
                        # process may be pressed, never a successor installed under the same id.
                        if not self._tui_startup_session_current(session):
                            return
                        session.write_input("\r")
                        trust_presses += 1
                        trust_last_press = time.time()
                        trust_dismissed += 1
                        await asyncio.sleep(TUI_TRUST_CONFIRM_SETTLE_SEC)
                        if session.status not in ("starting", "running"):
                            return
                        after = session.read_screen(max_lines=40).text
                        if not tui_trust_dialog_visible(after):
                            trust_screen = None
                            trust_presses = 0
                            last_text = None
                            stable_since = time.time()
                            banner_anchor = time.time()
                            await asyncio.sleep(TUI_DIALOG_POLL_SEC)
                            continue
                        if trust_presses >= TUI_TRUST_MAX_ATTEMPTS:
                            # Give up pressing: the parent answers it through the approval the
                            # screen poll registers (trust_auto_dismiss_exhausted gates that).
                            session.trust_auto_dismiss_exhausted = True
                            logger.warning(
                                "[%s] trust page still on screen after %d Enter(s); leaving it to the "
                                "parent", session.session_id, trust_presses,
                            )
                last_text = None
                stable_since = time.time()
                # K1 (fix 9): the banner's fallback clock starts when the last dialog is answered.
                banner_anchor = time.time()
                if (getattr(session, "trust_auto_dismiss_exhausted", False)
                        and time.time() >= deadline):
                    return
                await asyncio.sleep(TUI_DIALOG_POLL_SEC)
                continue
            trust_screen = None
            trust_presses = 0
            if screen_txt != last_text:
                last_text = screen_txt
                stable_since = now
            input_line = self._tui_input_line(screen_txt, session.engine)
            stable = (now - stable_since) >= TUI_READY_STABLE_SEC
            prompted, prompt_reason = self._tui_ready(screen_txt, session.engine)
            if banner and banner_seen_at is None and not banner_fallback:
                if self._tui_banner_visible(session, screen_txt, banner):
                    banner_seen_at = now
                elif now >= min(banner_anchor + TUI_READY_BANNER_FALLBACK_SEC,
                                deadline - TUI_READY_BANNER_RESERVE_SEC):
                    # K1 (fix 9): an engine update may have changed the banner; do not hang the spawn.
                    banner_fallback = True
                    logger.warning(
                        "[%s] %r did not appear within %.0f s of startup; typing on the composer/busy/"
                        "stable gate instead", session.session_id, banner, now - banner_anchor,
                    )
            if not screen_txt.strip():
                ready = {"ready": False, "reason": "no_screen"}
            elif not prompted:
                # K1: a composer alone is not readiness. The engine draws it while still booting
                # ("⠋ Preparing Kimi Code…", "Connecting to MCP servers:", "Starting MCP servers")
                # and swallows the Enter typed then, so the reason names the indicator that is up.
                ready = {"ready": False, "reason": prompt_reason}
            elif banner and banner_seen_at is None and not banner_fallback:
                # K1 (fix 9): kimi's bare composer before its Welcome box is not ready either.
                ready = {"ready": False, "reason": "waiting_banner"}
            elif not stable:
                ready = {"ready": False, "reason": "waiting_stable"}
            else:
                ready = {"ready": True, "reason": "stable_prompt", "elapsed_sec": round(now - start, 1)}
            if banner:
                ready["banner"] = banner
                ready["banner_seen_sec"] = (
                    round(banner_seen_at - start, 1) if banner_seen_at is not None else None
                )
                if banner_fallback:
                    ready["banner_fallback"] = True

            if not typed and ready["ready"] and (now - start) >= startup_delay:
                if not self._tui_startup_session_current(session):
                    return
                prior = None if rejected is None else dict(rejected, retyped=retypes)
                result = await self._submit_text_to_tui(session, task_to_inject, submit_key, prior=prior)
                if not self._tui_startup_session_current(session) and result.get("reason") != "session_superseded":
                    # P1-4: the submit's own await may have straddled a recovery; never record it.
                    return
                result["ready"] = ready
                result["trust_dismissed"] = trust_dismissed
                result["at"] = round(time.time(), 3)
                result["mode"] = "startup_task"
                if result.pop("retype", False):
                    # K3 (fix 9): the engine refused the Enter and cleared its box. Wait for the
                    # readiness gate again (a fresh stable period at least), then type it all anew.
                    rejected = result
                    retypes += 1
                    logger.warning(
                        "[%s] the engine refused the startup text (%s) after %s Enter(s); typing it "
                        "again once ready", session.session_id, result.get("rejected"),
                        result.get("attempts"),
                    )
                    last_text = None
                    stable_since = time.time()
                    continue
                await self._record_tui_injection(session, result)
                # W4: the text is typed; the readiness wait it could have been lost in is over.
                return

            # R1: stop early only once the agent is clearly past the dialogs. A conversation
            # claimed during this launch still counts; one inherited from the resume does not, so
            # then the live screen must show a composer with no dialog left on it. For claude,
            # conversation_ref is pre-seeded with --session-id before launch, so only a transcript
            # claimed now (or that visible composer) proves it has passed startup dialogs.
            if typed:
                claimed_now = bool(session.conversation_ref) and (
                    session.conversation_ref != preexisting_conv_ref
                    or (
                        session.engine == "claude"
                        and not preexisting_transcript
                        and self._session_has_transcript(session)
                    )
                )
                if claimed_now or self._tui_startup_past_dialogs(
                        screen_txt, input_line, session):
                    return
            if now >= deadline:
                if not typed:
                    if rejected is not None:
                        # K3 (fix 9): refused, and never ready again for the retype: a real failure.
                        result = dict(rejected)
                        result.update({
                            "label": "失败", "at": round(time.time(), 3), "ready": ready,
                            "detail": "not_ready_again_before_deadline",
                        })
                        await self._record_tui_injection(session, result)
                        return
                    await self._record_tui_injection(session, {
                        "ok": None, "reason": "unconfirmed", "attempts": 0,
                        "mode": "startup_task", "at": round(time.time(), 3),
                        "label": "未确认", "ready": ready, "trust_dismissed": trust_dismissed,
                    })
                return

    def _crash_tail(self, sess: AgentSession,
                    snapshot: Optional[Dict[str, Any]] = None) -> str:
        """The last ≤15 lines / ≤1500 chars of output, as the crash event carries them (spec §5).

        r4 #8: the fallback used to read the core here, on the loop, whenever the final row had no
        screen text. The death's own snapshot is all a dead session still has; an empty one is a
        read that missed, and that is "(no output)", not another 50 ms core call on the loop.
        """
        text = sess.last_screen or self._last_screen_text(
            sess, dict(EMPTY_SNAPSHOT) if snapshot is None else snapshot)
        lines = [ln for ln in text.splitlines() if ln.strip()][-15:]
        tail = "\n".join(lines)
        if not tail:
            return "(no output)"
        return tail[-1500:]

    def _exit_event_content(self, session_id: str, exit_code: int, sess: Optional[AgentSession],
                            snapshot: Optional[Dict[str, Any]] = None) -> str:
        resumable = bool(sess.resumable) if sess is not None else False
        hint = f"Call get_subagent_final_response('{session_id}') for the persisted answer and trace."
        if resumable:
            hint += f" Call resume_subagent('{session_id}') to resume this session."
        if sess is not None and sess.end_reason == "crashed":
            return (f"Session crashed (exit_code={exit_code}). "
                    f"Last output:\n{self._crash_tail(sess, snapshot)}\n{hint}")
        return f"Session exited (exit_code={exit_code}). {hint}"

    async def _on_session_exit(self, session: Any, exit_code: Optional[int]):
        """One exited process → at most one lifecycle event for its session id (A7).

        The callback carries the session object: after a resume replaced it, the old object's exit
        must not touch the new session's row, transcript claim or status. A string id is still
        accepted for an older caller.
        """
        obj = session if isinstance(session, AgentSession) else None
        session_id = obj.session_id if obj is not None else str(session)
        if self._planned_restart and session_id in self._stop_live_at:
            # A planned restart: this session was live when the stop began, so its death belongs to
            # the stop, which archives it as interrupted and resumes it. Publishing `crashed` (or
            # `exited`) here would settle the parent's wait handle as a failure for a worker that is
            # coming back -- and a final row with that status would overwrite the real one.
            return
        if self._shutting_down and session_id not in self._pre_shutdown_exits:
            # §6.6: the shutdown archives every session itself. The death record of its own kill
            # arrives while it runs, and this callback must not write a competing final status or a
            # second lifecycle event under the archived one. A death that was already being
            # finalized when the shutdown began is the ordinary exit path, not the shutdown's kill.
            return
        sess = self.sessions.get(session_id)
        if obj is not None and sess is not obj:
            if sess is None:
                rec = await self.db.get_session_record(session_id)
                if rec and rec.get("archived_at"):
                    # close_session already wrote the final record and emitted its one event.
                    self._release_transcripts(session_id)
                    self._user_terminated.discard(session_id)
            # Either a resume already owns this id or the session is gone: this exit is history.
            return
        final_snapshot = dict(EMPTY_SNAPSHOT)
        if sess is not None and not sess.terminated_by_user:
            # r3-kimi 4/7: the death's own snapshot, in a worker, before the transcript drain and
            # the row that stores it, which is where `_finish_read` used to take it. A user
            # termination already took its snapshot in `terminate`. The same reads serve the final
            # row below, so that row costs the loop no core call at all.
            await sess._snapshot_final_response_async()
            final_snapshot = await sess._death_snapshot_async()
        if sess is not None and sess.engine in ("codex", "claude", "omp", "kimi", "agy") and not sess.terminated_by_user:
            # Engines can flush the last JSONL row just after the PTY closes. Let the existing
            # watcher drain it before classifying/persisting the exit and releasing ownership.
            if sess.ended_at is None:
                sess.ended_at = time.time()
            remaining = sess.ended_at + NATIVE_TRANSCRIPT_DRAIN_SEC + 0.1 - time.time()
            if remaining > 0:
                await asyncio.sleep(remaining)
            if self.sessions.get(session_id) is not sess:
                return
            sess.end_reason = sess.classify_end_reason(exit_code)
        if session_id in self._user_terminated or (sess and sess.terminated_by_user):
            # V-5: the user termination already emitted its one lifecycle event.
            # Q12: the process is gone; let go of its transcript and of the one-event marker.
            self._release_transcripts(session_id)
            self._user_terminated.discard(session_id)
            return
        if sess is None:
            rec = await self.db.get_session_record(session_id)
            if rec and rec.get("archived_at"):
                # close_session already wrote the final record and emitted its one event.
                self._release_transcripts(session_id)
                self._user_terminated.discard(session_id)
                return
        if sess is not None and getattr(sess, "_recovery_abandoned", False):
            # Doubao auto-recovery: this object was already superseded by a recovered successor (or
            # its turn belongs to one). Its death must neither rewrite a row nor start a second
            # attempt; the successor owns the id, its row and its own lifecycle event.
            return
        link_loss = detect_doubao_service_link_loss(final_snapshot.get("screen_text") or "") or (
            getattr(sess, "_doubao_link_loss", None) if sess is not None else None
        )
        if sess is not None and link_loss is not None and self._doubao_recovery_eligible(
                session_id, sess, exit_code, link_loss):
            await self._start_doubao_recovery(session_id, sess, exit_code, link_loss, final_snapshot)
            return
        exhausted = None
        if sess is not None and link_loss is not None:
            # The link loss is real but the budget is spent (or the hub may not recover now): the
            # ordinary finalization path carries the exhausted sentence and data, so the parent's
            # wait handle settles as failed on facts instead of on a bare "crashed".
            exhausted = await self._doubao_recovery_exhausted_state(session_id, sess, link_loss)
        await self._finalize_session_exit(session_id, sess, exit_code, final_snapshot,
                                          exhausted=exhausted)

    async def _finalize_session_exit(self, session_id: str, sess: Optional[AgentSession],
                                     exit_code: Optional[int],
                                     snapshot: Optional[Dict[str, Any]] = None,
                                     *, exhausted: Optional[Dict[str, Any]] = None) -> str:
        """The one ordinary exit finalization: final row, one lifecycle event, transcript release.

        Both a natural exit and a Doubao recovery that ran out of attempts end here, so an exhausted
        recovery's row, event and reclaim behave exactly like any other crashed session; `exhausted`
        only replaces the event's text/data with the recovery-specific failure facts.
        """
        end_reason = "exited"
        if sess is not None:
            if exit_code is not None:
                # F1/F2: a death the core gave no code for stays None; a code the death record
                # lacked was already written by the late record, and never becomes a clean 0 here.
                sess.exit_code = exit_code
            self._finalize_session(sess, snapshot=snapshot)
            # A7: the object is the live one, so its status follows its own end state (the PTY reader
            # normally did this already; doing it here keeps the callback self-contained).
            if sess.end_reason:
                sess.status = sess.end_reason
            # The final record writes the scrollback and the mailbox thread once, here (spec §3, A11).
            await self.persist_session(sess, force_scrollback=True, final=True, snapshot=snapshot)
            end_reason = sess.end_reason or "exited"
        ev_type = "crashed" if end_reason == "crashed" else "exited"
        payload: Dict[str, Any] = {
            "type": ev_type,
            "category": "lifecycle",
            "status": end_reason,
            "content": self._exit_event_content(session_id, exit_code, sess, snapshot),
        }
        if exhausted:
            # Doubao auto-recovery spent its budget: the parent-visible failure names the CLI's own
            # code, how many attempts were really made, the last error and the standard two-step
            # hint (`get_subagent_final_response`, plus `resume_subagent` when it is still resumable).
            resumable = bool(getattr(sess, "resumable", False)) if sess is not None else False
            payload["content"] = exhaustion_message(
                session_id,
                exit_code=exhausted.get("exit_code", exit_code),
                attempts=int(exhausted.get("attempts") or 0),
                max_attempts=int(exhausted.get("max_attempts") or 0),
                error_detail=exhausted.get("detail") or "",
                resumable=resumable,
                reason=str(exhausted.get("reason") or ""),
                code=str(exhausted.get("code") or DOUBAO_LINK_LOSS_CODE),
            )
            payload["data"] = exhaustion_event_data(
                int(exhausted.get("attempts") or 0),
                int(exhausted.get("max_attempts") or 0),
                code=str(exhausted.get("code") or DOUBAO_LINK_LOSS_CODE),
                exit_code=exhausted.get("exit_code", exit_code),
            )
        await self.record_worker_event(session_id, payload)
        # Q12: the exit event is out. The process ended on its own, so its conversation is nobody's
        # live transcript any more and the one-lifecycle-event marker must not outlive it.
        self._release_transcripts(session_id)
        self._user_terminated.discard(session_id)
        return end_reason

    # ---------------------------------------------------------------------------------------------
    # Doubao auto-recovery: `auth_unavailable` (the shared service dropped mid-turn)
    # ---------------------------------------------------------------------------------------------

    def _doubao_state(self, session_id: str) -> Dict[str, Any]:
        """The per-session recovery policy state (its budget, its last crash context)."""
        state = self._doubao_recovery.get(session_id)
        if state is None:
            state = {"budget": RecoveryBudget.from_env(), "crash": {}, "last_error": ""}
            self._doubao_recovery[session_id] = state
        return state

    def _doubao_budget(self, session_id: str) -> RecoveryBudget:
        return self._doubao_state(session_id)["budget"]

    def doubao_recovery_view(self, session_id: str) -> Dict[str, Any]:
        """The public counters a status view may show (never the crash object or the snapshot)."""
        budget = (self._doubao_recovery.get(session_id) or {}).get("budget")
        if budget is None:
            return {}
        return {
            "attempts": int(budget.attempts),
            "max_attempts": int(budget.max_attempts),
            "rolling_attempts": budget.rolling_attempts(),
            "rolling_max": int(budget.rolling_max),
        }

    def _doubao_recovery_interrupted(self, session_id: str) -> bool:
        """True when nothing may spawn for this id any more (or the session is now owned elsewhere)."""
        if self._recovery_frozen or self._shutting_down or self._planned_restart:
            return True
        if session_id in self._user_terminated:
            return True
        sess = self.sessions.get(session_id)
        if sess is not None and (sess.terminated_by_user or sess.superseded):
            return True
        return False

    def _doubao_recovery_eligible(self, session_id: str, sess: AgentSession,
                                  exit_code: Optional[int],
                                  link_loss: Optional[Dict[str, Any]]) -> bool:
        """Whether this death is a recoverable shared-service disconnect.

        Only a `auth_unavailable` row plus a doubao TUI that was really mid-work qualifies: the
        status before the death must be starting/running/waiting_parent (never completed), the turn
        must not have reported completion, the user must not have ended it, and the hub must not be
        stopping or restarting. A spent budget also refuses here; the caller then finalizes with the
        exhausted sentence instead of a bare `crashed`.
        """
        if link_loss is None or sess is None:
            return False
        if str(getattr(sess, "engine", "") or "").strip().lower() != "doubao":
            return False
        if str(getattr(sess, "kind", "") or "") != "tui":
            return False
        if sess.terminated_by_user or sess.superseded:
            return False
        if getattr(sess, "_recovery_abandoned", False):
            return False
        status_before = str(getattr(sess, "_status_before_death", None) or sess.status or "")
        if status_before not in ("starting", "running", "waiting_parent"):
            return False
        if bool(getattr(sess, "completion_reported", False)):
            return False
        if not doubao_auto_recovery_enabled():
            return False
        if self._recovery_frozen or self._shutting_down or self._planned_restart:
            return False
        return self._doubao_budget(session_id).can_attempt()

    async def _doubao_recovery_exhausted_state(self, session_id: str, sess: AgentSession,
                                               link_loss: Optional[Dict[str, Any]]
                                               ) -> Optional[Dict[str, Any]]:
        """The failure facts when the link loss is real but no attempt is left (None otherwise)."""
        if link_loss is None or sess is None or not doubao_auto_recovery_enabled():
            return None
        budget = self._doubao_budget(session_id)
        if int(budget.attempts) <= 0:
            return None
        reason = budget.exhausted_reason()
        if not reason:
            return None
        state = self._doubao_state(session_id)
        return {
            "attempts": int(budget.attempts),
            "max_attempts": int(budget.max_attempts),
            "reason": reason,
            "detail": state.get("last_error") or link_loss_detail(link_loss),
            "code": str(link_loss.get("code") or DOUBAO_LINK_LOSS_CODE),
        }

    async def _start_doubao_recovery(self, session_id: str, sess: AgentSession,
                                     exit_code: Optional[int],
                                     link_loss: Dict[str, Any],
                                     final_snapshot: Optional[Dict[str, Any]]) -> None:
        """Abandon the dead object and queue the recovery in its own task.

        The exit callback itself must never await the recovery: `_end_predecessor` waits on this
        exit task while holding the resume lock, and a recovery holding that lock would deadlock.
        The dead object is *abandoned* rather than finalized: its row keeps `recovering` (so a
        planned restart still archives it as interrupted), and every late record for it is ignored.
        """
        budget = self._doubao_budget(session_id)
        attempt = int(budget.attempts) + 1
        max_attempts = int(budget.max_attempts)
        state = self._doubao_state(session_id)
        state["crash"] = {
            "exit_code": exit_code,
            "ended_at": float(sess.ended_at or time.time()),
            "link_loss": dict(link_loss),
            "final_snapshot": dict(final_snapshot or EMPTY_SNAPSHOT),
            "detail": link_loss_detail(link_loss),
        }
        state["last_error"] = link_loss_detail(link_loss)
        try:
            # An approval/question card drawn before the crash belongs to a process that is gone; the
            # re-run raises a fresh one. Left in place, it would linger on the card and could be auto
            # approved against a call that no longer exists.
            await self.clear_pending_interaction(sess)
        except PersistenceUnavailable:
            raise
        except Exception:
            logger.exception("[%s] could not clear the pending interaction before recovery", session_id)
        sess.status = RECOVERING_STATUS
        sess.end_reason = None
        sess.ended_at = None
        sess.exit_code = None
        sess.current_activity = attempt_activity(attempt, max_attempts)
        # D2: whatever answer the row still holds belongs to an earlier turn; the recovered turn's
        # first source replaces it whatever its rank.
        sess.final_response_from_previous_turn = True
        sess._recovery_abandoned = True
        try:
            await self.record_worker_event(
                session_id,
                {
                    # Not a wake type: the parent is still awaiting this turn, and a recovery progress
                    # row must never settle or interrupt it.
                    "type": "auto_recovery",
                    "category": "lifecycle",
                    "status": RECOVERING_STATUS,
                    "content": (
                        f"豆包共享服务断开（{str(link_loss.get('code') or DOUBAO_LINK_LOSS_CODE)}），"
                        f"正在自动恢复（第 {attempt}/{max_attempts} 次）"
                    ),
                    "data": recovery_event_data(
                        attempt, max_attempts,
                        code=str(link_loss.get("code") or DOUBAO_LINK_LOSS_CODE),
                        detail=link_loss_detail(link_loss),
                        exit_code=exit_code,
                    ),
                },
            )
        except PersistenceUnavailable:
            raise
        await self.persist_session(sess)
        task = asyncio.create_task(self._run_doubao_recovery(session_id))
        self._recovery_tasks[session_id] = task
        self._background_tasks.add(task)

        def _done(finished: asyncio.Task) -> None:
            self._background_tasks.discard(finished)
            if self._recovery_tasks.get(session_id) is finished:
                self._recovery_tasks.pop(session_id, None)
            if finished.cancelled():
                return
            error = finished.exception()
            if error is not None:
                # Never leak: the recovery task's failure is logged here, and the session keeps the
                # status it had; the next poll shows a session that never came back.
                logger.error("[%s] the Doubao recovery task failed: %s", session_id, error)

        task.add_done_callback(_done)

    async def _run_doubao_recovery(self, session_id: str) -> None:
        """Backoff → spawn → verify, bounded by the session's budget; never holds the resume lock."""
        state = self._doubao_state(session_id)
        budget: RecoveryBudget = state["budget"]
        succeeded = False
        try:
            while True:
                if self._doubao_recovery_interrupted(session_id):
                    return
                try:
                    attempt = budget.begin_attempt()
                except RuntimeError:
                    await self._fail_doubao_recovery(session_id)
                    return
                delay = budget.delay_for(attempt)
                proceeded = await sleep_with_abort(
                    delay,
                    sleep=self._recovery_sleep,
                    abort=lambda: self._doubao_recovery_interrupted(session_id),
                    poll_sec=DOUBAO_RECOVERY_ABORT_POLL_SEC,
                )
                if not proceeded or self._doubao_recovery_interrupted(session_id):
                    return
                try:
                    await self._recover_doubao_once(session_id, attempt)
                    succeeded = True
                    return
                except DoubaoRecoveryAborted:
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    state["last_error"] = str(error) or error.__class__.__name__
                    logger.warning("[%s] Doubao recovery attempt %s failed: %s",
                                   session_id, attempt, state["last_error"])
                    if self._recovery_frozen or self._shutting_down or self._planned_restart:
                        return
                    if not budget.can_attempt():
                        await self._fail_doubao_recovery(session_id)
                        return
        finally:
            if not succeeded:
                # A lead attempt that never proved the service ready must release the sessions waiting
                # at the gate; a successful one releases them when its composer draws (or on timeout).
                # The token scopes that release to the lead THIS recovery really took: a sibling whose
                # attempt failed before acquiring the gate (or that was cancelled there) settles
                # nothing, so another session's active lead keeps its waiters held.
                self.doubao_service_gate.note_attempt_settled(state.get("lead_token"))

    async def _fail_doubao_recovery(self, session_id: str) -> None:
        """The budget is spent: finalize the row as crashed with the recovery's own failure facts."""
        state = self._doubao_state(session_id)
        crash = state.get("crash") or {}
        sess = self.sessions.get(session_id)
        budget: RecoveryBudget = state["budget"]
        detail = state.get("last_error") or crash.get("detail") or ""
        logger.warning("[%s] Doubao auto-recovery gave up after %s attempt(s): %s",
                       session_id, budget.attempts, detail)
        if sess is not None:
            # The abandoned object becomes the row's owner again for this one finalization; its
            # status returns to an end state and `crashed` is what the parent already awaits.
            sess.current_activity = "豆包自动恢复失败（auth_unavailable）"
            sess._recovery_abandoned = False
            await self._finalize_session_exit(
                session_id, sess, crash.get("exit_code"), crash.get("final_snapshot"),
                exhausted={
                    "attempts": int(budget.attempts),
                    "max_attempts": int(budget.max_attempts),
                    "reason": budget.exhausted_reason() or "自动恢复次数已用尽",
                    "detail": detail,
                    "code": str((crash.get("link_loss") or {}).get("code") or DOUBAO_LINK_LOSS_CODE),
                    "exit_code": crash.get("exit_code"),
                },
            )
            return
        # The row is already final (a shutdown archived it, or a close won): nothing left to write.
        logger.info("[%s] no live object to finalize after the exhausted recovery", session_id)

    async def _recover_doubao_once(self, session_id: str, attempt: int) -> None:
        """One attempt: resume the same conversation, or respawn and replay the exact first text."""
        old = self.sessions.get(session_id)
        record = self._record_from_session(old) if old is not None else (
            await self._load_record_for_resume(session_id) or {}
        )
        if not record:
            raise ValueError(f"找不到会话 {session_id} 的记录，无法自动恢复")
        snapshot = dict(record.get("profile_snapshot") or {})
        record["profile_snapshot"] = snapshot
        if not snapshot:
            raise ValueError("会话缺少启动快照（profile_snapshot），无法自动恢复")

        submitted = self._doubao_turn_was_submitted(old)
        if submitted:
            # A real mid-turn interruption: the revived process reads the same conversation, so one
            # short continuation is all it needs. Never the original task again.
            message: Optional[str] = continuation_prompt()
            raw_text = False
        else:
            message = self._doubao_initial_prompt(session_id, record)
            raw_text = True
        if message is None and submitted is False and not str(snapshot.get("initial_prompt") or "").strip():
            # An interactive Doubao session with no task to submit: there is nothing to replay and
            # nothing to continue, so the attempt only has to bring the CLI back.
            logger.info("[%s] Doubao recovery: no task text to submit; respawning the CLI only", session_id)

        # Same conversation when the CLI recorded it (or its marker is on disk); otherwise a fresh
        # launch that replays the archived first text. Never a guess: an unusable ref is checked.
        ok, reason = self.compute_resumable(record)
        if not ok:
            finder = None
            try:
                finder = await asyncio.to_thread(
                    find_doubao_session_by_marker, session_id,
                    created_at=getattr(old, "created_at", None),
                )
            except Exception as error:  # a scan failure must not lose an otherwise valid recovery
                logger.warning("[%s] Doubao recovery could not scan the CLI store: %s", session_id, error)
            if isinstance(finder, tuple) and len(finder) == 2 and str(finder[0] or "").strip():
                conversation_id, found_paths = finder
                ref = dict(record.get("conversation_ref") or {})
                ref["session_id"] = str(conversation_id)
                ref.setdefault("cwd", str(snapshot.get("cwd") or record.get("cwd") or ""))
                paths = [Path(p) for p in (found_paths or [])]
                if paths:
                    ref["transcript_path"] = str(paths[-1])
                record["conversation_ref"] = ref
                ok, reason = self.compute_resumable(record)
        if ok:
            logger.info("[%s] Doubao recovery attempt %s: resuming conversation %s",
                        session_id, attempt, (record.get("conversation_ref") or {}).get("session_id"))
        else:
            logger.info("[%s] Doubao recovery attempt %s: fresh spawn (resume refused: %s)",
                        session_id, attempt, reason)

        gate = self.doubao_service_gate
        # The slot serializes spawns across the hub, honours the min gap, and lets this session wait
        # for a lead recovery that is still bringing the shared service up (bounded, never forever).
        # Its `lead_token` is what scopes this attempt's release: only the spawn that really became
        # the lead may settle it, never a sibling that failed or was cancelled before getting the slot.
        slot = await gate.acquire_spawn_slot()
        lead_token = slot.get("lead_token")
        state = self._doubao_state(session_id)
        state["lead_token"] = lead_token
        try:
            lock = self._resume_lock(session_id)
            async with lock:
                if self._doubao_recovery_interrupted(session_id):
                    raise DoubaoRecoveryAborted()
                if ok:
                    new = await self._resume_process_session(
                        session_id, record, message,
                        same_turn=True, source="auto_recovery", reuse_bridge=True, raw_text=raw_text,
                    )
                else:
                    new = await self._respawn_doubao_session(session_id, record, message)
        except BaseException:
            gate.abort_spawn_slot(lead_token)
            raise
        gate.finish_spawn_slot()
        new = self.sessions.get(session_id)
        if new is not None and old is not None:
            # The identity the parent is waiting on survives the respawn: the same turn id, the same
            # wait handle, the same creation time and the widest step count (the recovered process
            # continues the turn the parent already has a handle for).
            new.turn_id = old.turn_id or new.turn_id
            new.wait_handle = old.wait_handle
            new.created_at = old.created_at or new.created_at
            new.step_count = max(int(new.step_count or 0), int(old.step_count or 0))
            new._doubao_budget = self._doubao_budget(session_id)
            new.current_activity = attempt_activity(
                attempt, int(self._doubao_budget(session_id).max_attempts))
            await self.persist_session(new)

    def _doubao_turn_was_submitted(self, session: Optional[AgentSession]) -> bool:
        """Whether this turn's own first text really landed in the composer (its Enter succeeded).

        P0-1: the answer may not be read off the latest injection record's mode alone. A follow-up
        (`send_to_subagent`) rewrites `last_injection` to `parent_message`, and only `startup_task`
        used to count, so a crash on turn 2+ replayed turn 1's `initial_prompt`. Submission is
        therefore tracked per turn:
        - `_turn_submitted_for_turn_id` names the turn whose text was proved (it survives the
          recovery that hands the turn to a successor);
        - any successful injection of a submitting mode (`startup_task`, `parent_message`,
          `resume_task`/`resume_prompt`) is the same proof; a follow-up mode means the turn it
          continues already got its own text, so it never makes a brand-new turn 1 replay;
        - a session that already resumed the same conversation once has a turn 1 whose text landed.
        `final_response_from_previous_turn` is NOT used as evidence: `_start_doubao_recovery` sets
        it on every mid-turn death, so it says nothing about this turn's submission.
        Only a brand-new turn 1 whose startup task was never submitted may replay it.
        """
        if session is None:
            return False
        turn_id = str(getattr(session, "turn_id", "") or "")
        if turn_id and str(getattr(session, "_turn_submitted_for_turn_id", "") or "") == turn_id:
            return True
        injection = getattr(session, "last_injection", None)
        if isinstance(injection, dict):
            mode = str(injection.get("mode") or "")
            if mode == "startup_task" and injection.get("ok") is True:
                return True
            if mode in DOUBAO_SUBMITTING_INJECTION_MODES:
                # A follow-up or a resume text is never turn 1's startup task: the turn it carries
                # already had its own submitted text.
                return True
        ref = getattr(session, "conversation_ref", None)
        if int(getattr(session, "resume_count", 0) or 0) > 0 and isinstance(ref, dict) \
                and str(ref.get("session_id") or "").strip():
            return True
        return False

    def _doubao_initial_prompt(self, session_id: str, record: Dict[str, Any]) -> Optional[str]:
        """The exact archived first text, marker included; None only when this spawn had no task.

        A record from before the snapshot kept `initial_prompt` can still be replayed from its own
        task text, but a brief where that text was truncated is no basis for a blind replay: the
        recovery refuses instead of typing half a task.
        """
        snapshot = record.get("profile_snapshot") or {}
        prompt = str(snapshot.get("initial_prompt") or "").strip()
        if prompt:
            return prompt
        task = str(record.get("last_task") or "").strip()
        brief = str(snapshot.get("brief_path") or "").strip()
        if brief and (not task or task.rstrip().endswith(("…", "..."))):
            raise ValueError("无法安全重放初始任务：记录缺少 initial_prompt，且 brief 只存了截断的任务文本")
        if not task:
            return None
        return self._task_with_session_marker(session_id, task)

    async def _respawn_doubao_session(self, session_id: str, record: Dict[str, Any],
                                      prompt: Optional[str]) -> AgentSession:
        """A fresh `doubao` launch under the SAME session id, replaying `prompt` verbatim.

        Used when the crash happened before the CLI owned a conversation (the welcome banner has no
        marker yet), so there is nothing to resume. The spawn keeps the archived identity: the same
        id and turn id, the same wait handle, the same profile/model/env/cwd/extra args, the same
        approval policy and the same MCP wiring -- and the bridge it was already wired to is REUSED
        (the crashed client never released it, and the pool belongs to this hub process), so the
        replayed text goes through the same `HUB_MCP_BRIDGE` file.
        """
        loop = asyncio.get_running_loop()
        snapshot = dict(record.get("profile_snapshot") or {})
        profile_id = str(snapshot.get("profile_id") or record.get("profile_id") or "")
        if not profile_id:
            raise ValueError("会话记录缺少 profile_id，无法自动恢复")
        launch = self.resolve_launch(
            profile_id,
            model=snapshot.get("model"),
            thinking_level=snapshot.get("thinking_level"),
            cwd=str(snapshot.get("cwd") or record.get("cwd") or "") or None,
            env=dict(snapshot.get("env") or {}),
            bypass_approvals=snapshot.get("bypass_approvals"),
            extra_args=list(snapshot.get("extra_args") or []),
            mcp_servers=snapshot.get("mcp_servers") or {},
            disabled_mcp_servers=snapshot.get("disabled_mcp_servers") or [],
            strict_mcp_config=bool(snapshot.get("strict_mcp_config")),
            approval_mode=snapshot.get("approval_mode_override"),
            compaction_threshold=snapshot.get("compaction_threshold"),
            extra_roots=list(snapshot.get("extra_roots") or []),
        )
        engine = str(launch.get("engine") or "").strip().lower()
        if engine != "doubao":
            raise ValueError(f"Profile「{profile_id}」已不是豆包引擎，无法自动恢复")
        task_mode = str(snapshot.get("task_mode") or "pty_input")
        if task_mode != "pty_input":
            raise ValueError(f"豆包会话的 task_mode 应为 pty_input，记录中却是「{task_mode}」")
        startup_delay = 2.5
        try:
            startup_delay = float(snapshot.get("startup_delay_sec") or 2.5)
        except (TypeError, ValueError):
            startup_delay = 2.5
        submit_key = str(snapshot.get("submit_key") or "\r")
        prof_name = str(snapshot.get("profile_name") or (self.profiles.get(profile_id) or {}).get("name")
                        or profile_id)
        sess = AgentSession(
            session_id=session_id,
            profile_id=profile_id,
            profile_name=prof_name,
            kind="tui",
            title=str(record.get("title") or derive_readable_session_title(
                record.get("title"), record.get("last_task"), prof_name, session_id)),
            cwd=str(launch.get("cwd") or ""),
            command=str(launch.get("command") or ""),
            args=[str(a) for a in (launch.get("args") or [])],
            cols=int(record.get("cols") or self.default_cols),
            rows=int(record.get("rows") or self.default_rows),
            core=self._ensure_core(),
            on_exit_cb=self._exit_callback,
            on_tui_tool_cb=self._tool_callback,
        )
        sess.engine = "doubao"
        sess.turn_id = str(record.get("turn_id") or sess.turn_id)
        sess.wait_handle = record.get("wait_handle")
        sess.effective_model = launch.get("model")
        sess.effective_thinking_level = launch.get("thinking_level")
        sess.last_task = str(record.get("last_task") or "")
        sess.created_at = float(record.get("created_at") or time.time())
        sess.step_count = int(record.get("step_count") or 0)
        sess.resume_count = int(record.get("resume_count") or 0)
        sess.status = RECOVERING_STATUS
        snapshot.update({
            "command": launch.get("command"),
            "args": [str(a) for a in (launch.get("args") or [])],
            "env": dict(launch.get("env") or {}),
            "model": launch.get("model"),
            "thinking_level": launch.get("thinking_level"),
            "cli_model": launch.get("cli_model"),
            "cwd": str(launch.get("cwd") or ""),
            "task_mode": task_mode,
            "startup_delay_sec": startup_delay,
            "submit_key": submit_key,
            # What THIS incarnation's first text is; a crash before its Enter replays exactly it.
            "initial_prompt": prompt,
            BYPASS_APPROVALS_KEY: bool(launch.get("bypass_approvals")),
            **resolve_session_approval_fields(launch),
        })
        sess.profile_snapshot = snapshot
        sess.launch_notes = list(launch.get("notes") or [])
        # A fresh conversation: the marker inside `prompt` is how the watcher finds its id again.
        sess.conversation_ref = {}
        sess._doubao_export_rows = 0
        self._ensure_session_context_tracker(sess)
        old = self.sessions.get(session_id)
        if old is not None:
            # The handoff keeps what only the dead object knew.
            # P0-1: whether this turn's own text already landed, so the next crash continues it.
            sess._turn_submitted_for_turn_id = getattr(old, "_turn_submitted_for_turn_id", None)
            # P1-3: a bridged session created without an initial task still owes its first live
            # message the [Hub MCP] block; dropping it here would leave the revived CLI blind to it.
            sess._pending_mcp_bridge_note = getattr(old, "_pending_mcp_bridge_note", None)
            # P1-3: the answer the row holds belongs to an earlier turn. Losing that fact let the
            # live API report that old answer as THIS recovered turn's answer.
            if getattr(old, "final_response", None) \
                    or getattr(old, "final_response_from_previous_turn", False):
                sess.final_response = getattr(old, "final_response", None)
                sess.final_response_source = getattr(old, "final_response_source", None)
                sess.final_response_from_previous_turn = True
        installed = False
        try:
            # The identity is bumped BEFORE the spawn so a retire still pending for the dead entry
            # cannot take the id away from the new incarnation.
            self._next_incarnation(session_id)
            self.sessions[session_id] = sess
            installed = True
            await self._start_with_claim_retry(
                sess.start_pty, loop, env_overrides=dict(launch.get("env") or {}) or None,
            )
        except BaseException:
            if installed and old is not None:
                self.sessions[session_id] = old
            elif installed and self.sessions.get(session_id) is sess:
                self.sessions.pop(session_id, None)
            if sess.has_process:
                await asyncio.to_thread(sess.kill, KILL_GRACE_MS)
            raise
        await self.persist_session(sess)
        self._schedule(self._watch_doubao_session(sess))
        self._schedule(self._watch_tui_interactive_prompts(sess))
        sess._startup_watch_active = True
        sess._startup_watch_until = time.time() + TUI_STARTUP_WINDOW_SEC
        sess._startup_inject_pending = True
        self._schedule(
            self._auto_handle_tui_startup_and_trust(
                sess,
                task_to_inject=prompt,
                startup_delay=startup_delay,
                submit_key=submit_key,
            )
        )
        return sess

    def _cancel_recovery_now(self, session_id: str) -> bool:
        """Synchronous cancel: a stop or a restart must not await a task it is about to abandon."""
        task = self._recovery_tasks.pop(session_id, None)
        if task is None or task.done():
            return False
        task.cancel()
        return True

    async def _cancel_doubao_recovery(self, session_id: str, *, emit_terminated: bool = False,
                                      wait: bool = True, timeout: float = 5.0) -> bool:
        """Stop a session's recovery task, so a terminate/close/restart or a manual resume wins.

        `emit_terminated` publishes the `terminated` lifecycle event a user's terminate owes the
        parent (the exit callback will not: the process is already gone). The recovery task is
        cancelled at its next await, and the wait is bounded, so a task that is mid-spawn cannot
        hold the caller hostage.
        """
        task = self._recovery_tasks.pop(session_id, None)
        if task is None or task.done():
            return False
        task.cancel()
        if wait:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            except Exception:
                logger.exception("[%s] the cancelled Doubao recovery task ended with an error", session_id)
        if emit_terminated:
            try:
                await self.record_worker_event(
                    session_id,
                    {
                        "type": "terminated",
                        "category": "lifecycle",
                        "status": "terminated",
                        "content": "豆包自动恢复进行中，被用户终止",
                        "data": {"reason": "terminated_during_auto_recovery"},
                    },
                )
            except PersistenceUnavailable:
                raise
            except Exception:
                logger.exception("[%s] could not record the termination of its recovery", session_id)
        return True

    

    

    

    

    

    

    

    async def _register_codex_screen_approval(self, session: AgentSession, parsed: Dict[str, Any], scr: str):
        """D7 + round 2 (owner): every option on the screen is offered, each with the action its
        shortcut key means. approve_session sends the key the screen shows for the "don't ask again"
        option: `p` on a command prompt (codex writes a permanent allow rule for that command prefix
        into ~/.codex/rules/default.rules), `a` on an edit prompt (these files, this session)."""
        kind = parsed.get("prompt_kind") or "command"
        if kind == "mcp":
            opts = parsed["options"]
            return await self.register_pending_interaction(
                session=session, kind="approval_request", title="Codex MCP Tool Approval",
                prompt=parsed["header"] + "\n" + parsed["arguments"],
                options=[o["label"] for o in opts], source="codex_tui_screen_detector",
                metadata={"codex_prompt": "mcp", "server": parsed["server"], "tool": parsed["tool"],
                          "arguments": parsed["arguments"], "option_actions": [o["action"] for o in opts],
                          "prompt_identity": self._codex_mcp_identity(parsed),
                          "native_call_id": getattr(session, "_codex_last_tool_call_id", None)},
            )
        opts = [o for o in parsed.get("options") or [] if o.get("action") != "persist"]
        offered = [o["label"] for o in opts]
        actions = [o["action"] for o in opts]
        if not offered:
            offered = ["Yes, proceed (y)", "No, and tell Codex what to do differently (esc)"]
            actions = ["approve_once", "deny"]
        session_key = str(parsed.get("session_key") or "")
        lines = ["Would you like to run the following command?" if kind == "command"
                 else "Would you like to make the following edits?"]
        if parsed.get("reason"):
            lines.append(f"Reason: {parsed['reason']}")
        if parsed.get("command"):
            lines.append(f"$ {parsed['command']}")
        if parsed.get("destination"):
            lines.append(f"Destination: {parsed['destination']}")
        if session_key == "p":
            lines.append(
                "approve_session sends p: permanently allow this command prefix in "
                "~/.codex/rules/default.rules for all Codex sessions."
            )
        elif not session_key:
            lines.append("No session approval option is offered; approve_session approves once.")
        return await self.register_pending_interaction(
            session=session,
            kind="approval_request",
            title="Codex TUI Approval Modal" if kind == "command" else "Codex TUI Edit Approval",
            prompt="\n".join(lines) if len(lines) > 1 else scr.strip()[-600:],
            options=offered,
            source="codex_tui_screen_detector",
            metadata={
                "codex_prompt": kind,
                "command": parsed.get("command") or "",
                "codex_session_key": session_key,
                "option_actions": actions,
            },
        )

    async def _register_codex_trust_approval(
        self, session: AgentSession, parsed: Dict[str, Any], scr: str
    ) -> Dict[str, Any]:
        """The Codex folder-trust page, surfaced to the parent once auto-dismiss gave up.

        Approve/option 1 presses Enter ("Trust and continue"), deny/option 2 presses Esc
        ("Back to Agent Command Center") -- the page's own `enter continue · esc back` footer.
        """
        folder = str(parsed.get("folder") or "")
        lines = ["Codex is asking whether to trust this folder before it accepts any input."]
        if folder:
            lines.append(f"Folder: {folder}")
        lines.append(
            "approve (or option 1) sends Enter = Trust and continue; deny (or option 2) sends Esc = "
            "Back to Agent Command Center."
        )
        return await self.register_pending_interaction(
            session=session,
            kind="approval_request",
            title="Codex Folder Trust",
            prompt="\n".join(lines),
            options=[str(opt.get("label") or "") for opt in parsed.get("options") or []],
            source="codex_tui_screen_detector",
            metadata={
                "codex_prompt": "trust",
                "folder": folder,
                "option_actions": list(parsed.get("option_actions") or []),
                "trust_footer": str(parsed.get("footer") or ""),
                "screen_tail": scr.strip()[-400:],
            },
        )

    async def _register_agy_screen_approval(self, session: AgentSession, parsed: Dict[str, Any], scr: str):
        """D7: agy's options are offered by label; the one that persists to settings.json never is.

        agy cuts a long command on its prompt. The full command comes from the last tool call in
        agy's own transcript when the screen text is its cut copy (command_source=transcript);
        otherwise the screen text is kept and marked cut, so the parent never approves it blind.
        """
        opts = [dict(o) for o in parsed.get("options") or []]
        # Round 3: the conversation-wide deny rule (`No, and always deny … in this conversation`) is
        # not offered either; the parent's choices are approve once / for this conversation / deny.
        offered_opts = [o for o in opts if o.get("action") not in ("persist", "deny_session")]
        offered = [o["label"] for o in offered_opts]
        header = str(parsed.get("header") or "")
        screen_cmd = str(parsed.get("command") or "").strip()
        is_command_prompt = header.startswith(("Requesting permission for", "Run this command?"))

        def open_calls() -> List[Dict[str, Any]]:
            calls = [c for c in (getattr(session, "_agy_response_tools", None) or [])
                     if isinstance(c, dict)]
            if not calls:
                inflight = getattr(session, "_inflight_transcript_tool", None)
                if isinstance(inflight, dict):
                    calls = [inflight]
            return calls

        calls = open_calls()
        full_cmd = agy_transcript_command(screen_cmd, calls) if is_command_prompt else None
        if full_cmd is None and is_command_prompt and screen_command_clipped(screen_cmd):
            # The watcher may not have read the call yet; the prompt shows a cut copy, so wait for
            # the record rather than hand the parent a command that cannot be approved blind.
            deadline = time.monotonic() + AGY_BOX_CALL_WAIT_SEC
            while time.monotonic() < deadline:
                await asyncio.sleep(0.05)
                calls = open_calls()
                full_cmd = agy_transcript_command(screen_cmd, calls)
                if full_cmd is not None:
                    break
        matched = next((c for c in calls if str(c.get("command") or "").strip() == full_cmd), None)
        if full_cmd is not None:
            command, command_source = full_cmd, "transcript"
            # The record is the full command; a record that itself carries the cut mark
            # is still cut, and the matcher refuses it too.
            truncated = screen_command_clipped(full_cmd)
        else:
            command, command_source = screen_cmd, "screen"
            # A command prompt shows a cut copy; a record that is missing, ambiguous or names
            # another call leaves only that copy, which the parent has to treat as cut.
            truncated = screen_command_clipped(screen_cmd) or bool(screen_cmd and is_command_prompt)
        lines: List[str] = []
        if parsed.get("reason"):
            lines.append(f"Reason: {parsed['reason']}")
        if command:
            what = "MCP tool" if header.startswith("Allow calling this tool") else "Requesting permission for"
            lines.append(f"{what}: {command}")
        if header:
            lines.append(header)
        if truncated:
            lines.append(CLIPPED_COMMAND_NOTE)
        return await self.register_pending_interaction(
            session=session,
            kind="approval_request",
            title="AGY TUI Permission Prompt",
            prompt="\n".join(lines) if lines else scr.strip()[-600:],
            options=offered,
            source="agy_tui_screen_detector",
            metadata={
                "agy_options": opts,
                "option_actions": [o.get("action") for o in offered_opts],
                "command": command,
                "command_source": command_source,
                "command_truncated": truncated,
                "transcript_tool": (matched or {}).get("tool_name"),
            },
        )

    async def _omp_tool_call_for_box(self, session: AgentSession, tool: str, screen_cmd: str) -> Optional[Dict[str, Any]]:
        """The transcript tool call behind an omp approval box (see tool_call_for_approval_box).

        omp writes the call to its transcript before it draws the box, but the box can be read
        first; a box that shows no full command waits up to OMP_BOX_CALL_WAIT_SEC for the call.
        """
        deadline = time.monotonic() + OMP_BOX_CALL_WAIT_SEC
        while True:
            calls = list(getattr(session, "_open_transcript_tools", {}).values())
            inflight = getattr(session, "_inflight_transcript_tool", None)
            if not calls and inflight:
                calls = [inflight]
            call = tool_call_for_approval_box(tool, screen_cmd, calls)
            if call is not None or (screen_cmd and not screen_command_clipped(screen_cmd)):
                return call
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.05)

    @staticmethod
    def _omp_approval_fields(
        tool: str, parsed: Optional[Dict[str, Any]], call: Optional[Dict[str, Any]], reason: str = ""
    ) -> Dict[str, Any]:
        """Title, prompt, options and metadata of one omp tool approval (register_pending_interaction).

        `parsed` is the box read off the screen (None: not read), `call` the transcript tool call it
        asks about (None: not known). omp cuts long commands on the box, so the command comes from
        the call (command_source=transcript); otherwise from the box, marked command_truncated with a
        note when the text was cut, so the parent never approves it blind. The transcript's own
        `tool_execution_start` row is a display copy omp cuts at 200 characters + `…`; when the
        assistant message's arguments were never merged into it, the call holds that cut copy, which
        is cut whatever its source says. "Always Approve …" grants
        persist and are not offered. Without the box the options are Approve / Deny, which the
        answer keys (Ctrl+Q / Escape) reach on any box.
        """
        box = parsed or {}
        details = list(box.get("details") or [])
        if not details and reason:
            details = [f"Reason: {reason}"]
        full_cmd = str((call or {}).get("command") or "").strip()
        if full_cmd:
            command, source = full_cmd, "transcript"
            # The box's own `Command:` rows (the last details) are the cut copy of the same text.
            cut_at = next((i for i, row in enumerate(details) if row.startswith("Command:")), len(details))
            details = details[:cut_at]
        else:
            command, source = str(box.get("command") or "").strip(), ("screen" if parsed else "none")
        # A cut command is never complete, whatever the source says: omp's own start row is cut.
        truncated = screen_command_clipped(command)
        tool_label = tool or str((call or {}).get("tool_name") or "")
        lines = [f"Allow tool: {tool_label or '?'}"] + details
        if command and command not in "\n".join(lines):
            lines.append(f"Command: {command}")
        if truncated:
            lines.append(CLIPPED_COMMAND_NOTE)
        elif source == "none":
            lines.append(UNREAD_OMP_BOX_NOTE)
        box_options = list(box.get("options") or [])
        offered = [o for o in (box_options or list(OMP_UNREAD_BOX_OPTIONS)) if classify_approval_label(o) != "persist"]
        return {
            "title": f"OMP Tool Approval ({tool_label or 'tool'})",
            "prompt": "\n".join(lines),
            "options": offered,
            "metadata": {
                "omp_prompt": "tool",
                "omp_options": box_options,
                "selected_index": int(box.get("selected_index") or 0),
                "session_label": box.get("session_label"),
                "command": command,
                "command_source": source,
                "command_truncated": truncated,
                "transcript_tool": (call or {}).get("tool_name"),
                "call_id": (call or {}).get("call_id") or None,
            },
        }

    async def _register_omp_screen_approval(self, session: AgentSession, parsed: Dict[str, Any]):
        """D7: omp's tool approval box, read off the screen: the path without omp's approval events
        (an omp started before they were wired in, or one that stopped sending them)."""
        tool = str(parsed.get("tool") or "").strip()
        call = await self._omp_tool_call_for_box(session, tool, str(parsed.get("command") or "").strip())
        return await self.register_pending_interaction(
            session=session,
            kind="approval_request",
            source="omp_tui_screen_detector",
            **self._omp_approval_fields(tool, parsed, call),
        )

    def _omp_approval_log_path(self, session: AgentSession) -> Optional[Path]:
        """The file engine_policies/omp_approval_event_log.ts appends this session's events to."""
        sid = str(session.session_id or "")
        if not re.match(r"^[A-Za-z0-9_.\-]+$", sid):
            return None
        return self.runtime_configs_dir / f"omp_approvals_{sid}.jsonl"

    def _prime_omp_approval_log(self, session: AgentSession, env: Dict[str, str]) -> None:
        """Points an omp about to start at its session's approval log; only what it writes from now
        on is read (a resumed session's old records are not asked again)."""
        log_path = self._omp_approval_log_path(session)
        if log_path is None:
            return
        env[OMP_APPROVAL_LOG_ENV] = str(log_path)
        try:
            session._omp_approval_offset = log_path.stat().st_size if log_path.is_file() else 0
        except OSError:
            session._omp_approval_offset = 0

    async def _drain_omp_approval_events(self, session: AgentSession) -> None:
        """Reads omp's approval events appended since the last read (omp_approval_event_log.ts).

        A request means omp is about to ask about one tool call; a resolution means that box was
        answered (by anyone) or aborted, and clears its registration. The oldest open request not
        registered yet is registered once nothing else is pending, so side-by-side calls ask one at
        a time. A box the screen detector registered first is adopted by its request.
        """
        log_path = self._omp_approval_log_path(session)
        if log_path is None or not log_path.is_file():
            return
        try:
            lines, session._omp_approval_offset = read_complete_lines(log_path, int(session._omp_approval_offset or 0))
        except OSError:
            return
        opened = session._omp_open_approvals
        try:
            for raw in lines:
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                session._omp_approval_events_live = True
                call_id = str(ev.get("call_id") or "").strip()
                if not call_id:
                    continue
                if ev.get("event") == "tool_approval_requested":
                    opened[call_id] = {"event": ev, "registered": False}
                elif ev.get("event") == "tool_approval_resolved":
                    opened.pop(call_id, None)
                    await self._clear_omp_call_approval(session, call_id)
            pending = session.pending_interaction
            if pending is not None and not (
                pending is getattr(session, "_unadopted_screen_interaction", None)
                and (pending.get("metadata") or {}).get("omp_prompt") == "tool"
            ):
                return
            head = next((cid for cid, entry in opened.items() if not entry["registered"]), None)
            if head is not None:
                opened[head]["registered"] = True
                await self._register_omp_event_approval(session, opened[head]["event"])
        except PersistenceUnavailable:
            raise
        except Exception:
            logger.exception("[%s] reading omp approval events failed", session.session_id)

    async def _clear_omp_call_approval(self, session: AgentSession, call_id: str) -> None:
        """Clears the pending approval of one omp tool call (its box was answered or aborted)."""
        pending = session.pending_interaction
        if not pending:
            return
        meta = pending.get("metadata") or {}
        if omp_approval_request_id(call_id) in self._interaction_ids(pending) or str(meta.get("call_id") or "") == call_id:
            await self.clear_pending_interaction(session)

    @staticmethod
    def _omp_box_shows_call(parsed: Dict[str, Any], tool: str, call: Optional[Dict[str, Any]]) -> bool:
        """Whether a box on screen is the one asking about `tool` / `call` and not an earlier box
        still drawn: the same tool, and (call known) a command the call's command starts with."""
        box_tool = str(parsed.get("tool") or "").strip()
        if tool and box_tool and box_tool != tool:
            return False
        if call is None:
            return True
        return tool_call_for_approval_box(box_tool, str(parsed.get("command") or ""), [call]) is not None

    async def _register_omp_event_approval(self, session: AgentSession, ev: Dict[str, Any]):
        """Registers omp's approval request for one tool call (an event, not the box's text).

        The request is written just before omp draws the box; it waits up to OMP_EVENT_BOX_WAIT_SEC
        for the box (its option rows, for the answer keys) and the call (its full command).
        """
        call_id = str(ev.get("call_id") or "")
        tool = str(ev.get("tool_name") or "").strip()
        max_rows = max(38, int(getattr(session, "rows", 38) or 38))
        deadline = time.monotonic() + OMP_EVENT_BOX_WAIT_SEC
        while True:
            call = session._open_transcript_tools.get(call_id)
            parsed = parse_omp_approval_prompt(session.read_screen(max_lines=max_rows).text)
            if parsed is not None and not self._omp_box_shows_call(parsed, tool, call):
                parsed = None
            if (parsed is not None and call is not None) or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.05)
        fields = self._omp_approval_fields(tool, parsed, call, reason=str(ev.get("reason") or ""))
        fields["metadata"].update({
            "call_id": call_id,
            "detected_by": "omp_event",
            "approval_reason": ev.get("reason"),
            "approval_mode": ev.get("approval_mode"),
        })
        return await self.register_pending_interaction(
            session=session,
            kind="approval_request",
            source="omp_approval_event",
            request_id=omp_approval_request_id(call_id),
            **fields,
        )

    def _omp_box_left_to_events(self, session: AgentSession) -> bool:
        """With omp's approval events live, a box on screen is theirs to register: an open request
        covers it, or its request is expected within OMP_SCREEN_FALLBACK_GRACE_SEC. A box no request
        covers for longer is registered from the screen (omp stopped sending the events)."""
        if not getattr(session, "_omp_approval_events_live", False):
            return False
        if getattr(session, "_omp_open_approvals", None):
            session._omp_uncovered_box_since = 0.0
            return True
        now = time.monotonic()
        if not session._omp_uncovered_box_since:
            session._omp_uncovered_box_since = now
        return now - session._omp_uncovered_box_since < OMP_SCREEN_FALLBACK_GRACE_SEC

    async def _register_claude_screen_approval(self, session: AgentSession, parsed: Dict[str, Any], scr: str):
        """Claude Code permission prompt fallback: options are offered by label."""
        opts = [dict(o) for o in parsed.get("options") or []]
        offered_opts = [o for o in opts if o.get("action") not in ("persist", "deny_session")]
        offered = [o["label"] for o in offered_opts]
        inflight = getattr(session, "_inflight_transcript_tool", None) or {}
        inflight_cmd = str(inflight.get("command") or "").strip()
        screen_cmd = str(parsed.get("command") or "").strip()
        best_cmd = inflight_cmd if (inflight_cmd and len(inflight_cmd) >= len(screen_cmd)) else screen_cmd
        truncated = best_cmd != inflight_cmd and screen_command_clipped(best_cmd)
        lines: List[str] = []
        if parsed.get("reason"):
            lines.append(f"Reason: {parsed['reason']}")
        if best_cmd:
            lines.append(f"Command: {best_cmd}")
        if parsed.get("header"):
            lines.append(parsed["header"])
        if truncated:
            lines.append(CLIPPED_COMMAND_NOTE)
        persists_opt = next((o for o in offered_opts if o.get("action") == "approve_session" and o.get("persists")), None)
        has_session_opt = any(o.get("action") == "approve_session" for o in offered_opts)
        if persists_opt is not None:
            lines.append(
                f"approve_session sends {persists_opt.get('key', '2')}: persist this command's "
                "allow rule in the project's .claude/settings.local.json."
            )
        elif not has_session_opt:
            lines.append("No session approval option is offered; approve_session approves once.")
        return await self.register_pending_interaction(
            session=session,
            kind="approval_request",
            title="Claude Code Permission Prompt",
            prompt="\n".join(lines) if lines else scr.strip()[-600:],
            options=offered,
            source="claude_tui_screen_detector",
            metadata={
                "claude_options": opts,
                "option_actions": [o.get("action") for o in offered_opts],
                "command": best_cmd,
                "command_truncated": truncated,
            },
        )

    def _claude_hook_log_path(self, session: AgentSession) -> Optional[Path]:
        snap = getattr(session, "profile_snapshot", None) or {}
        env_map = snap.get("env") if isinstance(snap.get("env"), dict) else {}
        env_log = str(env_map.get("HUB_CLAUDE_HOOK_LOG") or "").strip()
        if env_log:
            return Path(env_log)
        claude_uuid = str((session.conversation_ref or {}).get("session_id") or "").strip()
        if not claude_uuid and getattr(session, "transcript_path", None):
            try:
                claude_uuid = Path(session.transcript_path).stem
            except Exception:
                claude_uuid = ""
        if claude_uuid and re.match(r"^[A-Za-z0-9_.\-]+$", claude_uuid):
            return self.runtime_configs_dir / f"claude_hooks_{claude_uuid}.jsonl"
        return None

    async def _register_claude_hook_approval(self, session: AgentSession, hook_ev: Dict[str, Any]):
        """Registers a Claude Code permission prompt directly from the native PermissionRequest hook."""
        tname = str(hook_ev.get("tool_name") or "Tool").strip()
        tinput = hook_ev.get("tool_input") if isinstance(hook_ev.get("tool_input"), dict) else {}
        inflight = getattr(session, "_inflight_transcript_tool", None) or {}
        cmd = str(
            tinput.get("command")
            or tinput.get("file_path")
            or tinput.get("path")
            or tinput.get("url")
            or inflight.get("command")
            or ""
        ).strip()
        if not cmd and tinput:
            cmd = json.dumps(tinput, ensure_ascii=False)
        desc = str(tinput.get("description") or "").strip()
        suggestions = (
            hook_ev.get("permission_suggestions")
            if isinstance(hook_ev.get("permission_suggestions"), list)
            else []
        )
        rule_parts: List[str] = []
        for s in suggestions:
            if not isinstance(s, dict):
                continue
            for r in (s.get("rules") or []):
                if isinstance(r, dict):
                    rc = str(r.get("ruleContent") or r.get("toolName") or "").strip()
                    if rc and rc not in rule_parts:
                        rule_parts.append(rc)
            if not rule_parts and s.get("type"):
                rule_parts.append(str(s.get("type")))
        if suggestions:
            rule_desc = ", ".join(rule_parts) if rule_parts else (f"{cmd.split()[0]}:*" if cmd else tname)
            opts = [
                {"key": "1", "label": "Yes", "action": "approve_once"},
                {
                    "key": "2",
                    "label": f"Yes, and don't ask again for: {rule_desc}",
                    "action": "approve_session",
                    "persists": True,
                },
                {"key": "3", "label": "No", "action": "deny"},
            ]
        else:
            opts = [
                {"key": "1", "label": "Yes", "action": "approve_once"},
                {"key": "2", "label": "No", "action": "deny"},
            ]
        offered_opts = [o for o in opts if o.get("action") not in ("persist", "deny_session")]
        offered = [o["label"] for o in offered_opts]
        lines: List[str] = [f"Tool: {tname}"]
        if desc:
            lines.append(f"Reason: {desc}")
        if cmd:
            lines.append(f"Command: {cmd}")
        lines.append("Do you want to proceed?")
        persists_opt = next(
            (o for o in offered_opts if o.get("action") == "approve_session" and o.get("persists")),
            None,
        )
        has_session_opt = any(o.get("action") == "approve_session" for o in offered_opts)
        if persists_opt is not None:
            lines.append(
                f"approve_session sends {persists_opt.get('key', '2')}: persist this command's "
                "allow rule in the project's .claude/settings.local.json."
            )
        elif not has_session_opt:
            lines.append("No session approval option is offered; approve_session approves once.")
        req_id = (
            str(hook_ev.get("tool_use_id") or "").strip()
            or f"claude-perm-{int(float(hook_ev.get('timestamp') or time.time()) * 1000)}"
        )
        return await self.register_pending_interaction(
            session=session,
            kind="approval_request",
            title=f"Claude Code Permission Prompt ({tname})",
            prompt="\n".join(lines),
            options=offered,
            source="claude_permission_request_hook",
            request_id=req_id,
            metadata={
                "claude_options": opts,
                "option_actions": [o.get("action") for o in offered_opts],
                "command": cmd,
                "tool_name": tname,
                "permission_suggestions": suggestions,
            },
        )

    async def _drain_claude_hook_events(self, session: AgentSession) -> Optional[Dict[str, Any]]:
        """Reads any newly appended PermissionRequest records from claude_hooks_<uuid>.jsonl."""
        log_path = self._claude_hook_log_path(session)
        if log_path is None or not log_path.is_file():
            return session.pending_interaction
        offset = int(getattr(session, "_claude_hook_offset", 0) or 0)
        try:
            lines, session._claude_hook_offset = read_complete_lines(log_path, offset)
            for raw in lines:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    ev = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("hook_event_name") == "PermissionRequest":
                    if time.time() < float(getattr(session, "_prompt_quiet_until", 0.0) or 0.0):
                        session._prompt_quiet_until = 0.0
                    await self._register_claude_hook_approval(session, ev)
        except PersistenceUnavailable:
            raise
        except Exception:
            pass
        return session.pending_interaction

    @staticmethod
    def _codex_mcp_identity(parsed: Dict[str, Any]) -> tuple:
        return (parsed.get("server"), parsed.get("tool"), parsed.get("arguments"))

    async def _refresh_codex_mcp_response(self, session: AgentSession) -> None:
        inter = session.pending_interaction
        meta = (inter or {}).get("metadata") or {}
        if meta.get("codex_prompt") != "mcp":
            return
        screen = session.read_screen(max_lines=max(38, session.rows)).text
        if not screen.strip():
            return
        parsed = parse_codex_approval_prompt(screen)
        if not parsed and "MCP server to run tool" in screen:
            return  # An incomplete redraw is not an acknowledgement.
        if not parsed or self._codex_mcp_identity(parsed) != tuple(meta.get("prompt_identity") or ()):
            if meta.get("response_state") in ("sent", "unconfirmed"):
                absent_since = meta.setdefault("absent_since", time.monotonic())
                if time.monotonic() - absent_since < 0.1:
                    return
                meta["response_state"] = "confirmed"
            await self.clear_pending_interaction(session, inter["request_id"])
            # The MCP modal has actually left the screen; an identical following call is new.
            session._prompt_quiet_until = 0
        else:
            meta.pop("absent_since", None)

    @staticmethod
    def _forget_doubao_card_state(session: AgentSession, request_id: str) -> None:
        """Drop the in-memory observations of one card (never persisted in its metadata)."""
        for store in (
            session._doubao_absent_since,
            session._doubao_replaced_count,
            session._doubao_unconfirmed_since,
        ):
            store.pop(request_id, None)

    async def _doubao_unconfirmed_timeout(self, session: AgentSession, request_id: str) -> bool:
        """`True` once an answered card has stayed drawn past `DOUBAO_UNCONFIRMED_TIMEOUT_SEC`.

        The CLI redraws `Submitting, waiting for confirmation…` while it closes an answered card;
        a footer that never goes away would otherwise keep the interaction `unconfirmed` forever.
        The still-live card is handed back to the parent as a NEW request (the old id is never
        repeated), so the session is never permanently wedged.
        """
        since = session._doubao_unconfirmed_since.setdefault(request_id, time.monotonic())
        if time.monotonic() - since < DOUBAO_UNCONFIRMED_TIMEOUT_SEC:
            return False
        await self._add_transcript_message(
            session.session_id,
            session.step_count,
            "[Doubao prompt response unconfirmed timeout; re-opening live card for parent]",
            source="parent_approval_proxy",
        )
        await self.clear_pending_interaction(session, request_id)
        self._forget_doubao_card_state(session, request_id)
        session._prompt_quiet_until = 0.0
        session._seen_tui_prompt_signatures.clear()
        return True

    async def _refresh_doubao_prompt_state(self, session: AgentSession) -> None:
        """Reconcile a registered Doubao card with the screen the CLI actually draws now.

        The CLI has no resolved event for a card, and a user can dismiss one directly in the
        terminal, so the screen is the only evidence: the same signature keeps the request pending
        (with a fresh cursor), a different card or the idle composer proves the old one is gone, and
        a vanished card is confirmed after a short grace. Nothing is ever re-sent from here.

        A card that stays drawn after an answer is not proof that the answer failed: the CLI draws
        `Submitting, waiting for confirmation…` while it closes it. If that footer never goes away,
        `DOUBAO_UNCONFIRMED_TIMEOUT_SEC` hands the still-live card back to the parent as a NEW
        request (the old id is never repeated). Every observation lives on the session, keyed by
        request id — never inside the interaction's persisted metadata.
        """
        inter = session.pending_interaction
        if not inter:
            return
        meta = inter.get("metadata") or {}
        if meta.get("doubao_prompt") is None:
            return
        state = meta.get("response_state")
        if state == "sending":
            # This session is answering the card right now; only the answer itself may change it.
            return
        rid = str(inter.get("request_id") or "")
        screen = session.read_screen(max_lines=max(38, int(getattr(session, "rows", 38) or 38))).text
        if not screen.strip():
            return
        parsed = parse_doubao_prompt(screen)
        same = parsed is not None and parsed.get("signature") == meta.get("prompt_signature")
        if same:
            session._doubao_absent_since.pop(rid, None)
            session._doubao_replaced_count.pop(rid, None)
            meta["selected_index"] = parsed.get("selected_index")
            meta["checked_indices"] = list(parsed.get("checked_indices") or [])
            if state in ("sent", "unconfirmed"):
                # The clock runs with or without the busy footer, so even a permanently wedged
                # `Submitting, waiting for confirmation…` expires instead of pinning the session.
                await self._doubao_unconfirmed_timeout(session, rid)
            return
        if state in ("sent", "unconfirmed") and doubao_card_submitting(screen):
            # In flight: the busy footer replaced the card's own footer, so it no longer parses.
            session._doubao_absent_since.pop(rid, None)
            await self._doubao_unconfirmed_timeout(session, rid)
            return
        now = time.monotonic()
        replaced = parsed is not None
        idle_composer = doubao_has_idle_composer(screen)
        if not (replaced or idle_composer):
            absent_since = session._doubao_absent_since.setdefault(rid, now)
            grace = (
                0.15 if state in ("sent", "unconfirmed") else DOUBAO_CARD_DISAPPEAR_GRACE_SEC
            )
            if now - absent_since < grace:
                return
        elif replaced and not idle_composer and state not in ("sent", "unconfirmed"):
            # A different card took an UNANSWERED card's place: two consecutive observations, so a
            # single mid-redraw frame cannot drop a request the parent is about to answer.
            count = session._doubao_replaced_count.get(rid, 0) + 1
            session._doubao_replaced_count[rid] = count
            if count < 2:
                return
        if state in ("sent", "unconfirmed"):
            # The keys went out; the card's absence (or replacement) is the native acknowledgement.
            meta["response_state"] = "confirmed"
            await self.clear_pending_interaction(session, rid)
            self._forget_doubao_card_state(session, rid)
            session._prompt_quiet_until = 0.0
            return
        # Nobody answered it: the user pressed Esc/answered in the console, or the card was closed.
        await self._add_transcript_message(
            session.session_id,
            session.step_count,
            "[Doubao prompt closed externally before parent response]",
            source="parent_approval_proxy",
        )
        await self.clear_pending_interaction(session, rid)
        self._forget_doubao_card_state(session, rid)
        session._prompt_quiet_until = 0.0

    async def _watch_codex_network_stall(self, session: AgentSession, screen_text: str) -> None:
        """Codex's "Reconnecting..." status line is shown as progress, never interrupted.

        With no network no rollout record arrives, so the TUI keeps the status line; the poll that
        already read the screen reports the line (activity plus one progress event) and clears the
        state when the line goes away. A line that comes back is a new episode and a new event.
        The turn itself is the engine's to end (owner decision 2026-11-16).
        """
        if (session.engine or "").strip().lower() != "codex" or session.status not in ("starting", "running"):
            session._codex_reconnect = None
            return
        detail = codex_reconnect_detail(screen_text)
        if detail is None:
            session._codex_reconnect = None
            return
        if isinstance(session._codex_reconnect, dict):
            return
        session._codex_reconnect = {"detail": detail}
        session.current_activity = f"Reconnecting — {detail or 'waiting for the network'}"
        await self.record_worker_event(
            session.session_id,
            {
                "type": "error",
                "category": "progress",
                "status": "running",
                "content": detail or "Codex is reconnecting: connection failed",
            },
        )
        await self.persist_session(session)

    async def poll_tui_screen_interactions_once(self, session: AgentSession) -> Optional[Dict[str, Any]]:
        """Synchronously checks a live TUI session's hooks/transcript/screen once for approval or multi-choice prompts."""
        if bool(getattr(session, "terminated_by_user", False)):
            # A close/terminate already owns this session's end. A card still drawn inside the
            # pre-kill cancel window must not re-open the session (`waiting_parent`) or register a
            # stale interaction a parent could answer into a TUI that is about to be killed.
            return None
        eng = (session.engine or self._infer_engine(session.profile_id, {})).lower()
        if eng == "codex":
            await self._refresh_codex_mcp_response(session)
        if eng == "doubao":
            await self._refresh_doubao_prompt_state(session)
        if eng == "claude":
            await self._drain_claude_hook_events(session)
        elif eng == "kimi":
            await self._drain_kimi_wire_interactions_once(session)
        elif eng == "omp":
            await self._drain_omp_approval_events(session)
        if await self._retry_pending_engine_error(session):
            # The held one-shot error was this turn's end; there is nothing left to report.
            return None
        if session.pending_interaction is not None:
            return session.pending_interaction
        # D7: an answered prompt can stay on screen for a moment; it is not a new one.
        if time.time() < float(getattr(session, "_prompt_quiet_until", 0.0) or 0.0):
            return None
        max_rows = max(38, int(getattr(session, "rows", 38) or 38))
        scr = session.read_screen(max_lines=max_rows).text
        if not scr.strip():
            return None

        # 1) Codex TUI approval modal: a command prompt (y / p / esc) or an edit prompt (y / a / esc).
        codex_prompt = parse_codex_approval_prompt(scr) if eng == "codex" else None
        if codex_prompt is not None:
            sig = (f"codex_mcp:{self._codex_mcp_identity(codex_prompt)}" if codex_prompt.get("prompt_kind") == "mcp"
                   else f"codex_appr:{hash(scr.strip()[-400:])}")
            if sig not in session._seen_tui_prompt_signatures:
                session._seen_tui_prompt_signatures.add(sig)
                return await self._register_codex_screen_approval(session, codex_prompt, scr)
            return None

        # 1b) Codex folder-trust page ("Folder access" / "Trust this folder?"). The startup watcher
        # answers it normally; it is registered for the parent only after that watcher gave up
        # (trust_auto_dismiss_exhausted) or is no longer alive inside its window, so a healthy spawn
        # never flashes a fake approval while Enter is being retried.
        if eng == "codex":
            trust_prompt = parse_codex_trust_prompt(scr)
            if trust_prompt is not None:
                watcher_owns = bool(getattr(session, "_startup_watch_active", False)) and (
                    time.time() < float(getattr(session, "_startup_watch_until", 0.0) or 0.0)
                )
                if watcher_owns and not getattr(session, "trust_auto_dismiss_exhausted", False):
                    return None
                sig = f"codex_trust:{hash(scr.strip()[-400:])}"
                if sig not in session._seen_tui_prompt_signatures:
                    session._seen_tui_prompt_signatures.add(sig)
                    return await self._register_codex_trust_approval(session, trust_prompt, scr)
                return None

        # 2) AGY TUI permission prompt ("Run this command?" + numbered options, mapped by label)
        agy_prompt = parse_agy_approval_prompt(scr) if eng == "agy" else None
        if agy_prompt is not None:
            sig = f"agy_appr:{hash(scr.strip()[-400:])}"
            if sig not in session._seen_tui_prompt_signatures:
                session._seen_tui_prompt_signatures.add(sig)
                return await self._register_agy_screen_approval(session, agy_prompt, scr)
            return None

        # 2b) AGY TUI `ask_question` multi-choice selector ("Question 1/" or "Navigate · enter Select").
        # Only used if transcript.jsonl has not been claimed yet; once session.transcript_path is bound,
        # _watch_agy_transcript handles ask_question from PLANNER_RESPONSE.tool_calls losslessly.
        if eng == "agy" and not session.transcript_path and (
            "Question 1/" in scr
            or "Navigate · enter Select" in scr
            or "Write-in..." in scr
        ):
            sig = f"agy_q:{hash(scr.strip()[-350:])}"
            if sig not in session._seen_tui_prompt_signatures:
                session._seen_tui_prompt_signatures.add(sig)
                q_text = "AGY Sub-Agent Question"
                opts: List[str] = []
                for sline in scr.splitlines():
                    sclean = sline.strip()
                    if sclean.startswith("Question 1/") and ":" in sclean:
                        q_text = sclean.split(":", 1)[1].strip()
                    elif sclean.startswith("? ") and len(sclean) > 4:
                        q_text = sclean[2:].strip()
                    m_opt = re.match(r"^[>\s]*(\d+)\.\s+(.+)$", sclean)
                    if m_opt:
                        opt_lbl = m_opt.group(2).strip()
                        # Clean the line-overlap artifacts a wrapped prompt leaves behind
                        for noise_tok in ("mini/antigravity", "complete:", "hub_worker.py"):
                            if noise_tok in opt_lbl:
                                opt_lbl = opt_lbl.split(noise_tok)[0].strip()
                        opts.append(opt_lbl)
                if not opts:
                    opts = ["Option 1", "Option 2", "Write-in..."]
                return await self.register_pending_interaction(
                    session=session,
                    kind="question",
                    title="AGY TUI ask_question",
                    prompt=q_text,
                    options=opts,
                    source="agy_tui_screen_detector",
                    metadata={"raw_options_count": max(1, len(opts) - 1)},
                )
            return None

        # 3) Kimi TUI ApprovalPanel fallback ("Approve once" + "Approve for this session").
        # Only used if wire.jsonl has not been claimed yet; once session.transcript_path is bound,
        # _drain_kimi_wire_interactions_once handles Kimi approvals and questions directly from wire.jsonl.
        if eng == "kimi" and not session.transcript_path and ("Approve once" in scr and "Approve for this session" in scr):
            sig = f"kimi_appr:{hash(scr.strip()[-400:])}"
            if sig not in session._seen_tui_prompt_signatures:
                session._seen_tui_prompt_signatures.add(sig)
                return await self.register_pending_interaction(
                    session=session,
                    kind="approval_request",
                    title="Kimi TUI Approval Panel",
                    prompt=scr.strip()[-600:],
                    options=[
                        "Approve once",
                        "Approve for this session",
                        "Reject",
                        "Reject with feedback",
                    ],
                    source="kimi_tui_screen_detector",
                    metadata={"command": kimi_panel_command(scr)},
                )
            return None

        # 4) OMP tool approval box ("Allow tool: <name>" + "Approve…" rows + "Deny").
        # With omp's approval events live, the box is registered from its event (see
        # _omp_box_left_to_events); the screen only stands in when the events stop.
        omp_prompt = parse_omp_approval_prompt(scr) if eng == "omp" else None
        if eng == "omp" and omp_prompt is None:
            session._omp_uncovered_box_since = 0.0
        if omp_prompt is not None:
            if self._omp_box_left_to_events(session):
                return None
            sig = f"omp_appr:{hash(scr.strip()[-400:])}"
            if sig not in session._seen_tui_prompt_signatures:
                session._seen_tui_prompt_signatures.add(sig)
                return await self._register_omp_screen_approval(session, omp_prompt)
            return None

        # 4b) OMP settings-change confirm ("Allow once" + "Always for this session" + "Deny").
        if eng == "omp" and ("Allow once" in scr and "Always for this session" in scr and "Deny" in scr):
            sig = f"omp_settings:{hash(scr.strip()[-400:])}"
            if sig not in session._seen_tui_prompt_signatures:
                session._seen_tui_prompt_signatures.add(sig)
                return await self.register_pending_interaction(
                    session=session,
                    kind="approval_request",
                    title="OMP Settings Change Confirm",
                    prompt=scr.strip()[-600:],
                    options=["Allow once", "Always for this session", "Deny"],
                    source="omp_tui_screen_detector",
                    metadata={"raw_options_count": 3, "omp_prompt": "settings"},
                )
            return None

        # 5) Claude Code TUI permission prompt fallback ("Do you want to proceed?" + numbered options).
        # Primary path is _drain_claude_hook_events above (native PermissionRequest hook); screen
        # parsing only runs if no hook log file exists for this session.
        hook_log = self._claude_hook_log_path(session)
        claude_prompt = (
            parse_claude_approval_prompt(scr)
            if (eng == "claude" and (hook_log is None or not hook_log.is_file()))
            else None
        )
        if claude_prompt is not None:
            sig = f"claude_appr:{hash(scr.strip()[-400:])}"
            if sig not in session._seen_tui_prompt_signatures:
                session._seen_tui_prompt_signatures.add(sig)
                return await self._register_claude_screen_approval(session, claude_prompt, scr)
            return None

        # 6) Doubao CLI Ink cards (confirm / ask). Identity is the card's own signature over its
        # title, command, options and actions, so moving the cursor never makes a new request.
        doubao_prompt = parse_doubao_prompt(scr) if eng == "doubao" else None
        if doubao_prompt is not None:
            sig = f"doubao_{doubao_prompt['kind']}:{doubao_prompt['signature']}"
            if sig not in session._seen_tui_prompt_signatures:
                session._seen_tui_prompt_signatures.add(sig)
                metadata = {
                    "doubao_prompt": doubao_prompt.get("doubao_prompt") or doubao_prompt["kind"],
                    "option_actions": list(doubao_prompt.get("option_actions") or []),
                    "raw_options_count": int(
                        doubao_prompt.get("raw_options_count") or len(doubao_prompt["options"])
                    ),
                    "prompt_signature": doubao_prompt["signature"],
                    "selected_index": doubao_prompt.get("selected_index"),
                    "command": doubao_prompt.get("command") or "",
                    "tool": doubao_prompt.get("tool") or "",
                    "actions": list(doubao_prompt.get("actions") or []),
                    "nav_rows": list(doubao_prompt.get("nav_rows") or []),
                    "other_option_index": doubao_prompt.get("other_option_index"),
                    "multi_select": bool(doubao_prompt.get("multi_select")),
                    "multi_question": bool(doubao_prompt.get("multi_question")),
                    "free_text_only": bool(doubao_prompt.get("free_text_only")),
                    "checked_indices": list(doubao_prompt.get("checked_indices") or []),
                    "esc_action": doubao_prompt.get("esc_action") or "",
                }
                # No raw command reached the screen: the card only shows a natural-language
                # summary. Flag it so the approval prompt can warn against a blind approval.
                if doubao_prompt["kind"] == "approval_request" and not str(
                    doubao_prompt.get("command") or ""
                ).strip():
                    metadata["opaque_command"] = True
                return await self.register_pending_interaction(
                    session=session,
                    kind=doubao_prompt["kind"],
                    title=doubao_prompt["title"],
                    prompt=doubao_prompt["prompt"],
                    options=list(doubao_prompt["options"]),
                    source="doubao_tui_screen_detector",
                    metadata=metadata,
                )
            return None

        # N1: when no interactive prompt is on screen anymore, clear seen signatures so a later
        # identical command prompt in the same or next turn is never suppressed.
        if session._seen_tui_prompt_signatures:
            session._seen_tui_prompt_signatures.clear()
        # A codex turn with no network draws no prompt and writes no rollout: the status line is
        # the only evidence that it is stuck, so the poll that already read the screen uses it.
        if eng == "codex":
            await self._watch_codex_network_stall(session, scr)
        return None

    async def _watch_tui_interactive_prompts(self, session: AgentSession):
        """
        Secondary TUI screen fallback detector for high-risk approval modals and multi-choice questions
        across Codex, Kimi, OMP, Claude, AGY and Doubao (catches prompts that only render in the TUI without a separate JSONL event).
        """
        # Round 3 live check: "completed" (the worker reported completion, the TUI is still alive)
        # keeps the watch going. Leaving the loop there stopped all prompt detection for the rest
        # of the session, so a follow-up turn's risky command sat at agy's prompt unseen.
        while session.status in LIVE_STATUSES:
            await asyncio.sleep(0.9)
            await self.poll_tui_screen_interactions_once(session)

    @staticmethod
    def _middle_level(levels) -> Optional[str]:
        """The middle of a level list, used when neither the profile nor the model names a default."""
        if not levels:
            return None
        return levels[len(levels) // 2]

    def hub_default_cwd(self) -> str:
        """B10: the hub's own working directory, absolute."""
        return os.path.abspath(os.getcwd())

    def resolve_launch(
        self,
        profile_id: str,
        model: Optional[str] = None,
        thinking_level: Optional[str] = None,
        cwd: Optional[str] = None,
        env: Optional[Any] = None,
        bypass_approvals: Optional[bool] = None,
        extra_args: Optional[List[str]] = None,
        mcp_servers: Optional[Dict[str, Any]] = None,
        disabled_mcp_servers: Optional[List[str]] = None,
        strict_mcp_config: bool = False,
        approval_mode: Optional[str] = None,
        compaction_threshold: Any = None,
        extra_roots: Any = None,
    ) -> Dict[str, Any]:
        """B6: the one place that turns (profile, model, thinking, cwd, env) into a real command line.

        Returns exactly what will run; raises a Chinese ValueError for invalid input. Spawns nothing.
        `extra_roots` (spawn_extra_roots) become one --add-dir=<folder> each, after the caller's argv;
        the snapshot keeps them in `args`, so a resume launches with them again.
        """
        pid = (profile_id or '').strip()
        prof = self.profiles.get(pid)
        enabled_ids = [k for k, v in self.profiles.items() if v.get('enabled', True)]
        if not prof or not prof.get('enabled', True):
            raise ValueError(
                f"Profile「{pid}」不存在或已停用。可用：{', '.join(enabled_ids) or '无'}"
            )

        eng = str(prof.get('engine') or 'generic').strip().lower()
        if not self.engine_enabled(eng):
            raise ValueError(f"引擎「{eng}」已停用，无法启动；请先在「引擎与模型」里启用它。")
        name = str(prof.get('name') or pid)
        kind = str(prof.get('kind') or 'tui')
        mcp_config = normalize_mcp_config(mcp_servers, disabled_mcp_servers, strict_mcp_config)
        validate_mcp_engine(eng, kind, mcp_config)
        command = str(prof.get('command') or '')
        base_args = strip_legacy_worker_bridge_args([str(a) for a in (prof.get('args') or [])], self.runtime_configs_dir)
        caller_args = normalize_extra_args(extra_args)
        if caller_args and kind != 'tui':
            raise ValueError(f"{name} 不通过 TUI 命令行启动，不支持 extra_args")
        base_args.extend(caller_args)
        roots = normalize_extra_roots(extra_roots, forbidden=(str(self.data_dir), str(self.runtime_configs_dir)))
        base_args.extend(extra_root_args(eng, kind, roots))
        notes = []  # Chinese notes, e.g. substitutions
        ignored_model = injected_flags_in_args(eng, caller_args)
        if ignored_model:
            notes.append(f"已忽略启动参数里的模型或思考等级参数（{'、'.join(ignored_model)}），请使用模型和思考等级字段")
        profile_env = normalize_env_map(prof.get('env'), field_label='Profile 环境变量（env）')
        caller_env = normalize_env_map(env, field_label='启动环境变量（env）')
        resolved_env: Dict[str, str] = dict(profile_env)
        compaction = normalize_compaction_threshold(compaction_threshold)
        if compaction:
            check_compaction_support(eng, kind, name, compaction)
            check_compaction_conflicts(eng, base_args, caller_env)

        # The desktop app can run the Hub under a restricted Windows token.  Several CLIs write
        # their first-run state before rendering a prompt and otherwise exit immediately when the
        # inherited user home is read-only (Kimi: ``storage write failed``; OMP: daemon state).
        # Keep normal installations on their existing home, while giving those two engines a
        # per-Hub writable home in the data directory when the inherited one cannot be written.
        if eng in ("omp", "kimi"):
            inherited_home = Path(os.environ.get("USERPROFILE") or os.path.expanduser("~"))
            if not _directory_is_writable(inherited_home):
                runtime_home = self.data_dir / ".agent_runtime" / eng
                runtime_home.mkdir(parents=True, exist_ok=True)
                resolved_env.setdefault("USERPROFILE", str(runtime_home))
                resolved_env.setdefault("HOME", str(runtime_home))
                resolved_env.setdefault("APPDATA", str(runtime_home / "AppData" / "Roaming"))
                resolved_env.setdefault("LOCALAPPDATA", str(runtime_home / "AppData" / "Local"))
                resolved_env.setdefault("TEMP", str(runtime_home / "Temp"))
                resolved_env.setdefault("TMP", str(runtime_home / "Temp"))
                if eng == "kimi":
                    resolved_env.setdefault("KIMI_CODE_HOME", str(runtime_home))
                notes.append(f"默认用户目录不可写，已为 {name} 切换到 Hub 运行目录")

        options = self.engine_model_options(eng)
        explicit_model = str(model).strip() if model and str(model).strip() else None
        explicit_level = str(thinking_level).strip() if thinking_level and str(thinking_level).strip() else None

        resolved_model: Optional[str] = None
        model_source: Optional[str] = None
        resolved_level: Optional[str] = None
        thinking_source: Optional[str] = None
        cli_model: Optional[str] = None

        # R13: the profile's own disabled_models apply on top of the engine policy. For agy a disabled
        # suffixed id removes just that level from the base id; a disabled base removes the whole model.
        profile_disabled = {str(x) for x in (prof.get('disabled_models') or [])}
        enabled_options: List[Dict[str, Any]] = []
        for catalog_entry in options:
            if not catalog_entry.get('enabled'):
                continue
            entry_id = str(catalog_entry.get('id'))
            entry = dict(catalog_entry)
            if eng == 'agy':
                blocked_levels = set()
                blocked_entirely = False
                for blocked in profile_disabled:
                    blocked_base, blocked_level = split_agy_model_id(blocked)
                    if blocked_base != entry_id:
                        continue
                    if blocked_level:
                        blocked_levels.add(blocked_level)
                    else:
                        blocked_entirely = True
                if blocked_entirely:
                    continue
                remaining = [str(x) for x in (entry.get('thinking_levels') or []) if str(x) not in blocked_levels]
                if not remaining:
                    continue
                entry['thinking_levels'] = remaining
                if entry.get('default_thinking_level') not in remaining:
                    entry['default_thinking_level'] = None
            elif entry_id in profile_disabled:
                continue
            enabled_options.append(entry)

        option: Optional[Dict[str, Any]] = None
        if not options:
            if self.engines_catalog.get(eng) is not None and (
                prof.get('default_model') or prof.get('default_thinking_level') or explicit_model or explicit_level
            ):
                # R4: discovery found the engine but zero models (a discovery gap). Launching with the
                # profile's own defaults, unvalidated, beats silently injecting nothing.
                resolved_model = explicit_model or (str(prof.get('default_model') or '').strip() or None)
                resolved_level = explicit_level or (str(prof.get('default_thinking_level') or '').strip() or None)
                if eng == 'agy' and resolved_model:
                    base_model, suffix_level = split_agy_model_id(resolved_model)
                    resolved_model = base_model
                    if not resolved_level and suffix_level:
                        resolved_level = suffix_level
                    cli_model = f'{resolved_model}-{resolved_level}' if resolved_level else resolved_model
                model_source = 'explicit' if explicit_model else ('profile' if resolved_model else None)
                thinking_source = 'explicit' if explicit_level else ('profile' if resolved_level else None)
                notes.append(
                    '未能探测到模型列表，按启动时指定的模型与思考等级启动'
                    if (explicit_model or explicit_level)
                    else '未能探测到模型列表，按 Profile 默认值启动'
                )
            else:
                # pwsh and engines without a catalog skip model and thinking entirely.
                explicit_model = None
                explicit_level = None
        elif not enabled_options:
            # R4: the engine has models, but every one is disabled by policy or by this profile.
            raise ValueError(f'{eng} 的模型都已停用，请先在「引擎与模型」里启用一个。')
        else:
            enabled_option_ids = [str(m.get('id')) for m in enabled_options]
            by_id = {str(m.get('id')): m for m in enabled_options}
            if explicit_model:
                option = by_id.get(explicit_model)
                if option is None and eng == 'agy':
                    # agy also accepts a suffixed id: the suffix counts as explicit thinking,
                    # unless an explicit thinking_level was given too, in which case that wins.
                    agy_base, agy_suffix = split_agy_model_id(explicit_model)
                    option = by_id.get(agy_base)
                    if option is not None and agy_suffix and explicit_level is None:
                        explicit_level = agy_suffix
                if option is None:
                    raise ValueError(
                        f"模型「{explicit_model}」不可用（可能已停用或不存在）。可用："
                        f"{', '.join(enabled_option_ids) or '无'}"
                    )
                resolved_model = str(option.get('id'))
                model_source = 'explicit'
            else:
                default_model = str(prof.get('default_model') or '').strip() or None
                if default_model:
                    default_source = 'profile' if prof.get('default_model_source') != 'engine' else 'engine'
                    candidate = by_id.get(default_model)
                    if eng == 'agy' and candidate is None:
                        candidate = by_id.get(split_agy_model_id(default_model)[0])
                    if candidate is not None:
                        resolved_model = str(candidate.get('id'))
                        model_source = default_source
                        option = candidate
                if option is None and enabled_options:
                    option = enabled_options[0]
                    resolved_model = str(option.get('id'))
                    model_source = 'substituted'
                    notes.append(
                        f"默认模型 {default_model or '（未设置）'} 已停用，改用 {resolved_model}"
                    )

            if option is not None:
                raw_opt_levels = option.get('thinking_levels')
                levels = [str(x) for x in (raw_opt_levels or [])]
                levels = self._sorted_levels_by_engine_order(eng, levels)
                if True:
                    if explicit_level:
                        if explicit_level not in levels:
                            raise ValueError(
                                f"{resolved_model} 支持的思考等级：{', '.join(levels) or '无'}"
                            )
                        resolved_level = explicit_level
                        thinking_source = 'explicit'
                    else:
                        profile_level = str(prof.get('default_thinking_level') or '').strip() or None
                        if profile_level and profile_level in levels:
                            resolved_level = profile_level
                            thinking_source = 'profile'
                        elif profile_level:
                            model_default = option.get('default_thinking_level')
                            if model_default in levels:
                                resolved_level = str(model_default)
                                thinking_source = 'model'
                            else:
                                resolved_level = self._middle_level(levels)
                                thinking_source = 'model' if resolved_level else None
                            if resolved_level:
                                notes.append(
                                    f"Profile 默认思考等级 {profile_level} 不被 {resolved_model} 支持，改用 {resolved_level}"
                                )
                            else:
                                notes.append(
                                    f"Profile 默认思考等级 {profile_level} 不被 {resolved_model} 支持，该模型无思考等级"
                                )
                        else:
                            model_default = option.get('default_thinking_level')
                            if model_default and str(model_default) in levels:
                                resolved_level = str(model_default)
                                thinking_source = 'model'
                            elif levels:
                                resolved_level = self._middle_level(levels)
                                thinking_source = 'model'
                            elif isinstance(raw_opt_levels, list):
                                resolved_level = None
                                thinking_source = None
                            else:
                                engine_levels = self._sorted_levels_by_engine_order(
                                    eng, [str(x) for x in ((self.engines_catalog.get(eng) or {}).get('available_thinking_levels') or [])]
                                )
                                resolved_level = engine_levels[0] if engine_levels else None
                                thinking_source = 'engine' if resolved_level else None

        # Rule 4: start from the stored args, strip injected flags (old files still work), inject at the front.
        args = strip_injected_flags(eng, base_args)

        if eng == 'omp':
            injected = []
            if resolved_model:
                injected.append(f'--model={resolved_model}')
            if resolved_level:
                injected.append(f'--thinking={resolved_level}')
            args = injected + args
        elif eng == 'kimi':
            if resolved_model:
                args = ['-m', resolved_model] + args
            if resolved_level:
                # Only this child process; never the hub's own environment.
                resolved_env['KIMI_MODEL_THINKING_EFFORT'] = resolved_level
        elif eng == 'agy':
            if resolved_model:
                if resolved_level:
                    cli_model = f'{resolved_model}-{resolved_level}'
                else:
                    cli_model = resolved_model
                args = ['--model', cli_model] + args
        elif eng == 'codex':
            injected = []
            if resolved_model:
                injected.extend(['-m', resolved_model])
            if resolved_level:
                injected.extend(['-c', f'model_reasoning_effort="{resolved_level}"'])
            if compaction:
                injected.extend(['-c', f'{CODEX_TOKEN_LIMIT_KEY}={compaction["value"]}'])
            args = injected + args
        elif eng == 'claude':
            if command:
                command = os.path.expandvars(os.path.expanduser(command))
            raw_cfg_dir = str(prof.get('config_dir') or '').strip()
            if raw_cfg_dir:
                resolved_env['CLAUDE_CONFIG_DIR'] = os.path.abspath(
                    os.path.expandvars(os.path.expanduser(raw_cfg_dir))
                )
            injected = []
            if resolved_model:
                injected.extend(['--model', resolved_model])
            if resolved_level:
                injected.extend(['--effort', resolved_level])
            args = injected + args
        elif eng == 'doubao':
            injected = []
            if resolved_model:
                injected.extend(['--model', resolved_model])
            if resolved_level:
                injected.extend(['--effort', resolved_level])
            args = injected + args

        # Caller-supplied env vars override both profile defaults and engine-computed defaults.
        if caller_env:
            resolved_env.update(caller_env)
        if eng == 'doubao':
            # The npm wrapper's update check stalls a launch; an explicit caller value still wins.
            resolved_env.setdefault("DOUBAO_CLI_NO_UPDATE_CHECK", "1")
        if compaction:
            if eng == 'claude':
                # The session's own value beats a profile default; a caller env copy was rejected above.
                resolved_env[CLAUDE_PCT_ENV] = str(compaction['value'])
            notes.append(
                f"自动压缩阈值 {format_compaction_threshold(compaction)}："
                + {
                    'omp': '启动时为本会话生成 OMP 配置覆盖文件（--config）',
                    'claude': f'通过 {CLAUDE_PCT_ENV} 传入；Claude 只会因此提前压缩，不会晚于其默认阈值',
                    'codex': f'通过 -c {CODEX_TOKEN_LIMIT_KEY} 传入',
                }[eng]
            )
        if eng == 'claude' and resolved_env.get('CLAUDE_CONFIG_DIR'):
            resolved_env['CLAUDE_CONFIG_DIR'] = os.path.abspath(
                os.path.expandvars(os.path.expanduser(str(resolved_env['CLAUDE_CONFIG_DIR']).strip()))
            )

        # D1/D13: every approval engine starts in the session's approval mode: the engine's own
        # auto-approval reviewer by default, ask (high-risk operations go to the main agent) or
        # bypass on request. The profile's own bypass/mode flags (old files still carry
        # --auto-approve, --auto, ...) are stripped either way; the hub injects what the mode says.
        policy = resolve_session_approval(eng, prof, bypass_approvals, approval_mode)
        mode = policy["approval_mode"]
        bypass = policy["bypass_approvals"]
        high_risk_approval = high_risk_approval_state(eng, bypass)
        ignored_approval = [
            label for label in approval_flags_in_args(eng, base_args)
            if label not in ("--settings", "--settings=")
        ]
        args = apply_approval_flags(eng, args, mode=mode)
        if ignored_approval:
            notes.append(
                f"已忽略启动参数里的审批相关参数（{'、'.join(ignored_approval)}）："
                f"审批模式由 approval_mode 决定，本次为 {mode}"
            )
        if eng in APPROVAL_ENGINES:
            notes.extend(approval_mode_notes(eng, policy))
        elif bypass_approvals is not None or approval_mode is not None or profile_bypasses_approvals(prof):
            notes.append(BYPASS_NO_EFFECT_NOTE.format(engine=eng))

        # Rule 5: cwd.
        if cwd is None or str(cwd).strip() == '':
            work_dir = self.hub_default_cwd()
        else:
            candidate_cwd = str(cwd).strip()
            expanded = os.path.expandvars(os.path.expanduser(candidate_cwd))
            resolved_cwd = os.path.abspath(expanded)
            if not os.path.isdir(resolved_cwd):
                raise ValueError(f'工作目录不存在：{candidate_cwd}')
            work_dir = resolved_cwd

        if eng == 'doubao':
            # Native pre-flag rule: `-C <cwd>` must lead every business argument, so the typed
            # task, --resume, --model, --effort and the permission flags all follow it.
            args = doubao_launch_args(eng, args, work_dir)

        if eng == 'agy' and cli_model is None and resolved_model:
            cli_model = f'{resolved_model}-{resolved_level}' if resolved_level else resolved_model

        mcp_settings = {}
        if mcp_config_active(mcp_config):
            check_mcp_arg_conflicts(eng, base_args, work_dir)
            args.extend(build_mcp_args(eng, mcp_config))
            if eng == 'claude':
                args, settings_base = merge_claude_settings(
                    args, work_dir, approval_path=claude_overlay_path(mode),
                    disabled=mcp_config['disabled_mcp_servers'])
                mcp_settings['mcp_settings_base'] = settings_base
            if eng == 'doubao':
                # No MCP flag reaches doubao.exe: the Hub opens the connections and hands the
                # worker a bridge note, so say that instead of implying a native connection.
                notes.append('本次豆包 MCP 配置将由 Hub 会话级连接池代理提供；连接、认证与工具发现按需执行')
            else:
                notes.append('本次 MCP 配置已生成；连接、认证和工具发现由 Agent 启动后执行')

        return {
            'profile_id': pid,
            'profile_name': name,
            'engine': eng,
            'kind': kind,
            'command': command,
            'config_dir': resolved_env.get('CLAUDE_CONFIG_DIR') if eng == 'claude' else None,
            'args': args,
            'extra_args': caller_args,
            **mcp_config,
            **mcp_settings,
            'extra_roots': roots,
            'env': resolved_env,
            'cwd': work_dir,
            'model': resolved_model,
            'model_source': model_source,
            'thinking_level': resolved_level,
            'thinking_source': thinking_source,
            'cli_model': cli_model,
            'compaction_threshold': compaction,
            'bypass_approvals': bypass,
            **policy,
            'high_risk_approval': high_risk_approval,
            'notes': notes,
        }

    async def create_session(
        self,
        profile_id: str,
        task: Optional[str] = None,
        cwd: Optional[str] = None,
        title: Optional[str] = None,
        model: Optional[str] = None,
        thinking_level: Optional[str] = None,
        env: Optional[Any] = None,
        launch_source: str = "user",
        bypass_approvals: Optional[bool] = None,
        extra_args: Optional[List[str]] = None,
        mcp_servers: Optional[Dict[str, Any]] = None,
        disabled_mcp_servers: Optional[List[str]] = None,
        strict_mcp_config: bool = False,
        auto_approval_rules: Any = None,
        auto_approve_once_prefixes: Any = None,
        brief_markdown: Any = None,
        approval_mode: Optional[str] = None,
        compaction_threshold: Any = None,
        leaf_worker: bool = False,
        spawned_by: Optional[Dict[str, Any]] = None,
        extra_roots: Any = None,
    ) -> AgentSession:
        """`spawned_by` is the MCP caller the server found (mcp_caller_identity), kept in the snapshot.

        `extra_roots` are folders beyond cwd the worker may read and write (spawn_extra_roots).
        """
        if launch_source not in ("user", "agent"):
            raise ValueError("launch_source must be user or agent")
        if bypass_approvals is not None and type(bypass_approvals) is not bool:
            raise ValueError("bypass_approvals 只能是 true、false 或 null")
        if type(leaf_worker) is not bool:
            raise ValueError("leaf_worker must be true or false")
        approval_mode = normalize_approval_mode(approval_mode)
        extra_args = normalize_extra_args(extra_args)
        mcp_config = normalize_mcp_config(mcp_servers, disabled_mcp_servers, strict_mcp_config)
        auto_approval_rules = normalize_auto_approval_rules(auto_approval_rules)
        auto_approve_once_prefixes = normalize_auto_approve_once_prefixes(auto_approve_once_prefixes)
        brief_text = normalize_brief_markdown(brief_markdown)
        # The leaf note goes in front of the first text the worker reads: the task, or the brief's
        # pointer line when only a brief is given. With neither, nothing is delivered to carry it.
        if leaf_worker and not (task or "").strip() and brief_text is None:
            raise ValueError(
                "leaf_worker=true needs a task or a brief_markdown: the leaf note is put in front of "
                "the first text the worker reads"
            )
        loop = asyncio.get_running_loop()

        launch = self.resolve_launch(profile_id, model=model, thinking_level=thinking_level, cwd=cwd, env=env,
                                     bypass_approvals=bypass_approvals, approval_mode=approval_mode,
                                     extra_args=extra_args, compaction_threshold=compaction_threshold,
                                     extra_roots=extra_roots, **mcp_config)

        prof = self.profiles[profile_id]
        engine = launch['engine']
        # Other engines never read the prefixes; refusing them keeps a parent from expecting
        # approvals that will still come to it.
        if auto_approve_once_prefixes and engine not in AUTO_APPROVE_ONCE_ENGINES:
            raise ValueError(AUTO_APPROVE_ONCE_ENGINE_ERROR.format(engine=engine))
        # Q7: one reading of `kind` for the whole launch path; a stored null means tui, never None.
        kind = str(prof.get("kind") or "tui")
        work_dir = launch['cwd']
        effective_model = launch['model']
        effective_thinking = launch['thinking_level']
        args = list(launch['args'])
        env_overrides: Dict[str, str] = dict(launch.get('env') or {})
        if engine == 'agy' and launch.get('cli_model'):
            effective_model = launch['cli_model']

        # Q12: 8 hex characters, wide enough that a reused profile prefix never collides.
        session_id = f'{profile_id}-{uuid.uuid4().hex[:8]}'
        compaction = launch.get('compaction_threshold')
        if compaction and engine == 'omp':
            # Before the snapshot copy below, so a resume passes the same overlay again.
            overlay = write_omp_compaction_overlay(self.runtime_configs_dir, session_id, compaction)
            args.append(f'--config={overlay}')
        # Archive spec §3: the resolved launch, as it will really run. The task itself is added below
        # by the task mode and is deliberately NOT part of the snapshot (a resume adds its own message).
        launch_args = list(args)
        task_mode = str(prof.get("task_mode") or "pty_input")
        # R1: everything that can raise runs before the PTY starts and before the session is stored,
        # so a bad profile value leaves no orphan session behind.
        try:
            startup_delay = float(prof.get("startup_delay_sec") or 2.5)
        except (TypeError, ValueError):
            raise ValueError(
                f"Profile「{profile_id}」的启动等待（startup_delay_sec）不是数字：{prof.get('startup_delay_sec')!r}"
            )
        if startup_delay < 0:
            startup_delay = 0.0
        submit_key = str(prof.get("submit_key") or "\r")
        omp_sess_dir: Optional[Path] = None
        claude_session_uuid: Optional[str] = None
        brief_path = self._brief_path(session_id) if brief_text is not None else None
        # What the worker receives; the title, last_task and activity keep the parent's own task.
        # A brief is written under the hub's data dir, so the worktree stays clean; the task carries
        # one pointer line in front of it.
        task_text = task
        if brief_path is not None:
            pointer = f"{BRIEF_POINTER_LINE}{brief_path.absolute()}"
            task_text = f"{pointer}\n\n{task}" if task else pointer
        delivered_task = with_leaf_worker_note(task_text) if leaf_worker else task_text

        # Scheme B: the Hub mounts the session's MCP servers itself and the worker is told how to
        # reach them. This runs before any task is handed over and before the PTY starts, so nothing
        # is typed into a terminal that has no pool behind it yet.
        mcp_note = ""
        mcp_note_pending = False
        bridge_created = False
        try:
            # From the bridge to the registration the launch may still fail: a DB/scrollback
            # read, a broken snapshot, a brief that cannot be written, a spawn that raises.
            # Any of those must undo the pool, its bridge folder and the brief file, exactly
            # as a refused spawn did before -- and a cancelled launch does it too.
            if uses_mcp_bridge(engine, kind, mcp_config):
                bridge_created = True
                mcp_note = await self._setup_mcp_bridge(
                    session_id, engine, kind, mcp_config, work_dir, env_overrides)
                if delivered_task:
                    delivered_task = with_mcp_bridge_note(delivered_task, mcp_note)
                else:
                    # No initial task: an interactive session would only get the note typed at it, so it
                    # rides in front of the first parent message instead.
                    mcp_note_pending = True

            if task_mode == "omp_positional":
                omp_sess_dir = self.runtime_configs_dir / f"omp_sess_{session_id}"
                omp_sess_dir.mkdir(exist_ok=True)
                args.extend([
                    f"--session-dir={omp_sess_dir}",
                ])
                if delivered_task:
                    args.append(self._task_with_session_marker(session_id, delivered_task))
            elif task_mode == "claude_positional":
                claude_session_uuid = str(uuid.uuid4())
                args.extend([
                    "--session-id",
                    claude_session_uuid,
                ])
                if delivered_task:
                    args.append(self._task_with_session_marker(session_id, delivered_task))
            elif task_mode == "agy_interactive_flag":
                if delivered_task:
                    args.extend(["-i", self._task_with_session_marker(session_id, delivered_task)])
            elif task_mode == "codex_positional":
                if delivered_task:
                    args.append(self._task_with_session_marker(session_id, delivered_task))

            prof_name = str(prof.get("name", profile_id))
            # Archive spec §3 + Doubao auto-recovery: the EXACT first text is computed and stored
            # BEFORE the PTY starts (and before the first persist), so a Doubao CLI that dies while
            # its welcome banner is still drawing can replay the original task verbatim -- marker
            # included, and no second marker later. A resume adds its own message and never this.
            prompt_to_send: Optional[str] = None
            if delivered_task and task_mode == "pty_input":
                prompt_to_send = self._task_with_session_marker(session_id, delivered_task)
            sess = AgentSession(
                session_id=session_id,
                profile_id=profile_id,
                profile_name=prof_name,
                kind=kind,
                title=derive_readable_session_title(title, task, prof_name, session_id),
                cwd=work_dir,
                command=launch["command"],
                args=args,
                cols=self.default_cols,
                rows=self.default_rows,
                core=self._ensure_core(),
                on_exit_cb=self._exit_callback,
                on_tui_tool_cb=self._tool_callback,
            )
            sess.effective_model = effective_model
            sess.effective_thinking_level = effective_thinking
            sess.engine = engine
            if claude_session_uuid:
                sess.conversation_ref = {"session_id": claude_session_uuid}
            sess.profile_snapshot = {
                "launch_source": launch_source,
                "profile_id": profile_id,
                "engine": engine,
                "kind": kind,
                "command": launch["command"],
                "config_dir": launch.get("config_dir"),
                "args": launch_args,
                "extra_args": list(launch.get("extra_args") or []),
                # Folders beyond cwd the worker may read and write (their --add-dir flags are in args).
                "extra_roots": list(launch.get("extra_roots") or []),
                **{key: launch[key] for key in ("mcp_servers", "disabled_mcp_servers", "strict_mcp_config")},
                **({"mcp_settings_base": launch["mcp_settings_base"]} if "mcp_settings_base" in launch else {}),
                "env": dict(launch.get("env") or {}),
                "model": launch.get("model"),
                "thinking_level": launch.get("thinking_level"),
                "cli_model": launch.get("cli_model"),
                "cwd": work_dir,
                "task_mode": task_mode,
                "startup_delay_sec": startup_delay,
                "submit_key": submit_key,
                "compaction_threshold": compaction,
                "auto_approval_rules": auto_approval_rules,
                # Spawn-time approve-once prefixes and their per-session use count (a resume keeps both).
                "auto_approve_once_prefixes": auto_approve_once_prefixes,
                "auto_approve_once_uses": 0,
                # Where the brief file lives, so a close/archive deletes the right one.
                "brief_path": str(brief_path) if brief_path is not None else None,
                # The exact first text, marker and notes included (Doubao auto-recovery replays it
                # raw after an early crash; a resume never reuses it as its own message).
                "initial_prompt": prompt_to_send,
                # Whether the first task carried the leaf-worker note (a resume adds no note of its own).
                "leaf_worker": leaf_worker,
                # Who spawned it: {"pid", "process", "hub_session_id", "hub_session_title"} or None.
                "spawned_by": dict(spawned_by) if isinstance(spawned_by, dict) else None,
                # Round 2: whether this launch had the profile's approval off switch on (a resume
                # re-reads the profile's current value and overwrites this).
                "bypass_approvals": bool(launch.get("bypass_approvals")),
                **resolve_session_approval_fields(launch),
            }
            sess.launch_notes = list(launch.get("notes") or [])
            if mcp_note_pending:
                sess._pending_mcp_bridge_note = mcp_note

            if delivered_task:
                # B9: last_task is the initial task and is never overwritten afterwards. A brief-only
                # spawn shows the brief's first line, not the hub's pointer to it.
                shown_task = task or brief_first_line(brief_text) or delivered_task
                sess.last_task = shown_task
                sess.current_activity = f"Running initial task: {shown_task[:80]}"
                if task_mode in ("claude_positional", "omp_positional", "agy_interactive_flag", "codex_positional"):
                    sess.last_injection = {
                        "at": round(time.time(), 3),
                        "ok": True,
                        "reason": "argv_positional",
                        "attempts": 1,
                        "mode": "startup_task",
                        "label": "成功",
                    }

            self._ensure_session_context_tracker(sess)
            if brief_path is not None:
                # Written only now: every validation above has passed, so a refused spawn leaves no file.
                self._write_session_brief(session_id, brief_text)
            if engine == "claude":
                hook_log = self._claude_hook_log_path(sess)
                if hook_log is not None:
                    env_overrides.setdefault("HUB_CLAUDE_HOOK_LOG", str(hook_log))
                    try:
                        sess._claude_hook_offset = hook_log.stat().st_size if hook_log.is_file() else 0
                    except OSError:
                        sess._claude_hook_offset = 0
            elif engine == "omp":
                self._prime_omp_approval_log(sess, env_overrides)

            sess.start_pty(loop, env_overrides=env_overrides or None)
            self.sessions[session_id] = sess
        except BaseException:
            # Nothing exists yet, so the brief must not outlive the refused launch, and the MCP
            # pool and its bridge file go with it (the worker would have nothing to talk to).
            if bridge_created:
                await self._release_mcp_bridge(session_id)
            if brief_path is not None:
                self._delete_session_brief(session_id)
            raise
        await self.persist_session(sess)

        if engine == "codex":
            self._schedule(self._watch_codex_rollout(sess))
        elif omp_sess_dir is not None:
            self._schedule(self._watch_omp_session(sess, omp_sess_dir))
        elif engine == "kimi":
            self._schedule(self._watch_kimi_session(sess))
        elif engine == "agy":
            self._schedule(self._watch_agy_transcript(sess))
        elif engine == "claude":
            self._schedule(self._watch_claude_session(sess))
        elif engine == "doubao":
            self._schedule(self._watch_doubao_session(sess))

        if kind == "tui":
            self._schedule(self._watch_tui_interactive_prompts(sess))
            sess._startup_watch_active = True
            sess._startup_watch_until = time.time() + TUI_STARTUP_WINDOW_SEC
            sess._startup_inject_pending = True
            self._schedule(
                self._auto_handle_tui_startup_and_trust(
                    sess,
                    task_to_inject=prompt_to_send,
                    startup_delay=startup_delay,
                    submit_key=submit_key,
                )
            )

        return sess

    async def wait_for_output_settle(
        self,
        session: AgentSession,
        timeout_sec: float = 25.0,
        quiet_window_sec: float = 2.5,
        progress_cb: Optional[Callable[[float, str], Any]] = None,
    ) -> Dict[str, Any]:
        start = time.time()
        initial_output_at = session.last_output_time()
        has_seen_new_output = False

        while (time.time() - start) < timeout_sec:
            await asyncio.sleep(0.5)
            now = time.time()
            elapsed = now - start

            if session.last_output_time() > initial_output_at:
                has_seen_new_output = True

            if progress_cb and int(elapsed * 2) % 6 == 0:
                try:
                    res = progress_cb(elapsed, session.read_screen(max_lines=15).text)
                    if asyncio.iscoroutine(res):
                        await res
                except PersistenceUnavailable:
                    raise
                except Exception:
                    pass

            # K6 (fix 9c): a live message still being typed and proved in the background is not a
            # settled screen: the K5 settle and the proof can leave the output quiet for a while
            # before the Enter has even been pressed.
            submitting = self._tui_writer_queue(session).busy("parent_message")
            if not submitting and session.status in ("completed", "waiting_parent", "exited", "terminated"):
                await self.persist_session(session)
                return {"settled": True, "reason": f"status_{session.status}", "elapsed_sec": round(elapsed, 1)}

            if (has_seen_new_output and not submitting
                    and (now - session.last_output_time()) >= quiet_window_sec and elapsed >= 3.0):
                try:
                    await self.summarize_transcript(session.session_id)
                except PersistenceUnavailable:
                    raise
                except Exception:
                    pass
                await self.persist_session(session)
                return {"settled": True, "reason": "output_settled", "elapsed_sec": round(elapsed, 1)}

        await self.persist_session(session)
        return {
            "settled": False,
            "reason": "timeout_still_running_in_console",
            "elapsed_sec": round(time.time() - start, 1),
        }
