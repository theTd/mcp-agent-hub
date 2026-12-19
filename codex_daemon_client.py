"""The hub's client for the machine-wide Codex app-server daemon (Codex 0.172.0).

One `codex app-server daemon` serves every Codex window on the box, and it speaks RFC 6455
WebSocket carrying JSON-RPC over a Unix-domain socket
(``<CODEX_HOME>/app-server-control/app-server-control.sock``). The hub attaches to that daemon
instead of starting a per-session app-server, so threads started here stay resumable from an
external TUI and the per-thread ``mcp_servers`` config the hub pushes survives that hand-off.

Two facts shape this module:

* Windows Python has no ``socket.AF_UNIX`` we can rely on, so the socket is opened through
  ``ws2_32``'s ``socket``/``connect`` with a hand-packed ``sockaddr_un``; POSIX falls back to the
  standard library. Either way it is a blocking socket with send/receive timeouts, so the frame
  loop lives on a background thread and hands messages to the event loop with
  ``call_soon_threadsafe``.
* The daemon is shared, so nothing here may be exclusive: subscribers come and go
  (``thread/unsubscribe``), and a session's history is never archived 鈥?closing a hub session only
  drops the hub's subscription, leaving the user's rollout restorable.

Failures are fail-closed: a missing daemon, an unreachable socket, a ``codexHome`` that is not the
one we expect, or an RPC error all raise :class:`CodexDaemonError` rather than quietly degrading
into "no session". Headers travel inside per-thread ``config`` (an ``X-Agent-Hub-Caller-Token``
among them), so nothing in this module logs or embeds a request payload in an exception message:
secrets seen on the wire are remembered and redacted out of any text we emit.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import inspect
import json
import logging
import ntpath
import os
import posixpath
import re
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from routing_critic_env import child_env
from session_mcp_config import omit_codex_config_nulls
from subprocess_no_window import hidden_window_kwargs

_LOG = logging.getLogger(__name__)

CLIENT_NAME = "mcp-agent-hub"
CLIENT_VERSION = "0.1.0"
CLIENT_INFO = {"name": CLIENT_NAME, "version": CLIENT_VERSION}

DAEMON_VERSION_ARGS = ("app-server", "daemon", "version")
DAEMON_START_ARGS = ("app-server", "daemon", "start")

DAEMON_DIR_NAME = "app-server-daemon"
PID_FILES = (("daemon.pid", "daemon"), ("daemon-updater.pid", "daemon-updater"))

WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OPCODE_CONTINUATION = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA
MAX_MESSAGE_BYTES = 8 * 1024 * 1024

# A message frame is what the daemon sends: opcode text (or binary) that may be fragmented.
TERMINAL_TURN_STATUSES = frozenset(
    {"completed", "complete", "failed", "interrupted", "canceled", "cancelled", "error", "stopped"}
)
ACTIVE_TURN_STATUSES = frozenset(
    {"inprogress", "in_progress", "active", "running", "working", "streaming", "pending", "queued"}
)
IDLE_THREAD_TYPES = frozenset({"idle", "notloaded"})

# Keys whose values are secrets and must never appear in a log line or an error message.
_SENSITIVE_KEYS = frozenset(
    {
        "http_headers",
        "env_http_headers",
        "headers",
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "apikey",
        "secret",
        "client_secret",
    }
)
_SENSITIVE_SUBSTRINGS = ("token", "authorization", "api-key", "api_key", "apikey", "secret", "cookie")
_MIN_SECRET_CHARS = 8
_THREAD_CONFIG_METHODS = frozenset({"thread/start", "thread/resume"})
_KNOWN_RPC_ERROR_CODES = frozenset({-32700, -32600, -32601, -32602, -32603, -32000})
_MCP_CONFIG_ERROR_PATH = re.compile(
    r"^in `mcp_servers\.([A-Za-z0-9_-]+)\."
    r"(tool_timeout_sec|startup_timeout_sec|environment_id|enabled|url|command|args|"
    r"http_headers|env_http_headers|env)(?:\.[^`\r\n]*)?`\r?$",
    re.MULTILINE,
)

# A `daemon version` probe that dies talking to the control socket is not a broken CLI: the socket
# file is stale (the daemon is gone) and `daemon start` replaces it. Only a *connect* attempt
# against the control socket plus a refused/unreachable/missing-socket error counts; everything
# else (unknown subcommand, permission denied, corrupt or empty output) stays fail-closed.
_CONNECT_ATTEMPT_MARKERS = (
    "failed to connect",
    "could not connect",
    "cannot connect",
    "error connecting",
    "app-server-control",
)
_UNREACHABLE_SOCKET_MARKERS = (
    (re.compile(r"os error 10061(?!\d)"), "connection refused (os error 10061)"),
    (re.compile(r"os error 111(?!\d)"), "connection refused (os error 111)"),
    (re.compile(r"os error 10054(?!\d)"), "connection reset (os error 10054)"),
    (re.compile(r"os error 61(?!\d)"), "connection refused (os error 61)"),
    (re.compile(r"cannot find the file"), "socket file missing"),
    (re.compile(r"no such file or directory"), "socket file missing"),
    (re.compile(r"os error 2(?!\d)"), "socket file missing (os error 2)"),
    # A fresh private CODEX_HOME has no app-server-control folder yet: Windows then reports the
    # missing directory, or WSAENETDOWN from the AF_UNIX connect, instead of a missing file.
    (re.compile(r"os error 3(?!\d)"), "socket folder missing (os error 3)"),
    (re.compile(r"cannot find the path"), "socket folder missing"),
    (re.compile(r"os error 10050(?!\d)"), "socket not created yet (os error 10050)"),
    (re.compile(r"dead network"), "socket not created yet"),
    (re.compile(r"actively refused"), "connection refused"),
    (re.compile(r"connection refused"), "connection refused"),
    (re.compile(r"connection reset"), "connection reset"),
    (re.compile(r"broken pipe"), "broken pipe"),
    (re.compile(r"unreachable"), "network unreachable"),
)

# Daemon and CLI text is never trusted: it can echo an Authorization header, an API key or a
# caller token. These shapes are replaced before any of it reaches a log line or a user-facing
# message; the detail is also bounded, so one bad line cannot flood the hub log.
_DETAIL_SECRET_PATTERNS = (
    (
        re.compile(r"(?i)\b(authorization|cookie|set-cookie|x-api-key)\s*[:=]\s*(?:bearer\s+)?\S+"),
        r"\1: <redacted>",
    ),
    (re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._~+/=-]{6,})"), r"\1<redacted>"),
    (
        re.compile(
            r"(?i)\b(token|api[-_]?key|apikey|secret|client_secret|access_token|refresh_token)"
            r"\b\s*[:=]\s*('[^'\r\n]*'|\"[^\"\r\n]*\"|\S+)"
        ),
        r"\1=<redacted>",
    ),
    (re.compile(r"(?i)\b(?:sk|pk|ghp|gho|ghs|glpat|xox[abp])[-_][A-Za-z0-9_-]{8,}"), "<redacted>"),
    (re.compile(r"\b[A-Fa-f0-9]{32,}\b"), "<redacted>"),
    (re.compile(r"\b[A-Za-z0-9+/_-]{48,}={0,2}\b"), "<redacted>"),
)


class CodexDaemonError(RuntimeError):
    """A fail-closed daemon failure, tagged with a stable ``code`` the caller can branch on."""

    def __init__(self, code: str, detail: str = "", *, payload: Any = None,
                 rpc_summary: Optional[str] = None) -> None:
        self.code = str(code)
        self.detail = str(detail or "")
        self.payload = payload
        self.rpc_summary = rpc_summary
        super().__init__(f"{self.code}: {self.detail}" if self.detail else self.code)

    def as_dict(self) -> Dict[str, Any]:
        return {"code": self.code, "detail": self.detail}


class DaemonTransportClosed(RuntimeError):
    """The control socket is gone: the peer closed it, or the socket was closed under us."""


class WebSocketProtocolError(RuntimeError):
    """The peer sent something RFC 6455 does not allow."""


class IncompleteWebSocketFrame(RuntimeError):
    """A frame's bytes are not all here yet; feed more and try again."""


# --------------------------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------------------------


_EXTENDED_PREFIX = "\\\\?\\"
_EXTENDED_UNC_PREFIX = "\\\\?\\UNC\\"


def strip_extended_path_prefix(path: Any) -> str:
    """The same path without Windows' ``\\\\?\\`` / ``\\\\?\\UNC\\`` prefixes.

    Codex hands out rollout paths and, in some installs, the socket path with the prefix attached.
    ``\\\\?\\C:\\x`` is ``C:\\x`` and ``\\\\?\\UNC\\server\\share`` is ``\\\\server\\share``; anything
    else is returned stripped of surrounding quotes only.
    """
    text = str(path or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    if text.startswith(_EXTENDED_UNC_PREFIX):
        return "\\\\" + text[len(_EXTENDED_UNC_PREFIX):]
    if text.startswith(_EXTENDED_PREFIX):
        return text[len(_EXTENDED_PREFIX):]
    return text


def _path_module(path: str) -> Any:
    """ntpath for anything that looks like a Windows path, else posixpath."""
    if os.name == "nt" or ("\\" in path and not path.startswith("/")):
        return ntpath
    return posixpath


def normalize_codex_path(path: Any) -> str:
    """A comparison key for a Codex path: prefix stripped, ``~`` expanded, separators fixed.

    On Windows the key is also case-folded, because the daemon reports ``C:\\Users\\alice\\.codex``
    while a caller may hold ``c:\\users\\alice\\.codex``. Use it to compare homes, never to open a
    file 鈥?it can lower-case the name.
    """
    text = strip_extended_path_prefix(path)
    if not text:
        return ""
    module = _path_module(text)
    try:
        text = module.expanduser(text)
    except (TypeError, ValueError):  # pragma: no cover - expanduser is lenient in practice
        pass
    text = module.normpath(text)
    if module is ntpath or os.name == "nt":
        text = module.normcase(text)
    return text


def codex_paths_equal(left: Any, right: Any) -> bool:
    """Whether two Codex paths name the same place (case-insensitively on Windows)."""
    if not left or not right:
        return False
    return normalize_codex_path(left) == normalize_codex_path(right)


def describe_codex_home(codex_home: Any = None) -> str:
    """The codex home in use: an explicit one, else ``$CODEX_HOME``, else ``~/.codex``."""
    if codex_home:
        return strip_extended_path_prefix(codex_home)
    env_home = os.environ.get("CODEX_HOME")
    if env_home:
        return strip_extended_path_prefix(env_home)
    return os.path.join(os.path.expanduser("~"), ".codex")


def format_codex_remote_unix_url(socket_path: Any) -> str:
    """The ``--remote`` value a Codex CLI accepts for this daemon socket.

    ``codex --remote unix://C:\\Users\\alice\\.codex\\app-server-control\\app-server-control.sock``
    is what a hand-off needs on Windows; the CLI reads everything after ``unix://`` as the
    filesystem path of the socket, so the path keeps its native separators and only the extended
    prefix is dropped (the CLI cannot resolve ``\\\\?\\`` inside a URL).
    """
    text = strip_extended_path_prefix(socket_path)
    if not text:
        raise CodexDaemonError("socket_path_missing", "the daemon reported no socket path")
    text = text.strip()
    if text.startswith("unix://"):
        return text
    if any(character in text for character in ("\r", "\n")):
        raise CodexDaemonError("socket_path_invalid", "the daemon socket path contains a line break")
    module = _path_module(text)
    try:
        text = module.expanduser(text)
    except (TypeError, ValueError):  # pragma: no cover
        pass
    return f"unix://{text}"


# --------------------------------------------------------------------------------------------
# Daemon lifecycle: `codex app-server daemon version` / `start`
# --------------------------------------------------------------------------------------------


@dataclass
class DaemonEndpointInfo:
    """What the lifecycle CLI says about the running daemon."""

    socket_path: str
    cli_version: str = ""
    app_server_version: str = ""
    managed_codex_path: str = ""
    backend: str = ""
    managed_codex_version: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "socket_path": self.socket_path,
            "cli_version": self.cli_version,
            "app_server_version": self.app_server_version,
            "managed_codex_path": self.managed_codex_path,
            "managed_codex_version": self.managed_codex_version,
            "backend": self.backend,
        }


def _merged_env(env: Optional[Mapping[str, str]]) -> Dict[str, str]:
    # Explicit None means remove an inherited variable (e.g. for isolated browser logins).
    omitted = frozenset(str(key) for key, value in (env or {}).items() if value is None)
    return child_env({str(key): str(value) for key, value in (env or {}).items() if value is not None},
                     additional=omitted)


def _subprocess_kwargs() -> Dict[str, Any]:
    """Child process options: never a prompt on stdin; the console window comes from the helper."""
    return {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }


def _run_daemon_cli(
    codex_exe: Any,
    args: Sequence[str],
    *,
    env: Optional[Mapping[str, str]] = None,
    timeout_sec: float = 8.0,
) -> subprocess.CompletedProcess:
    """Run one ``codex app-server daemon ...`` sub-command to completion."""
    if not codex_exe:
        raise CodexDaemonError("codex_exe_missing", "no codex executable was configured for the daemon")
    command = [str(codex_exe), *[str(part) for part in args]]
    try:
        return subprocess.run(
            command,
            env=_merged_env(env),
            timeout=max(float(timeout_sec), 0.1),
            **_subprocess_kwargs(),
            **hidden_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        raise CodexDaemonError(
            "daemon_cli_timeout",
            f"`codex {' '.join(args)}` did not finish within {timeout_sec}s",
        )
    except OSError as exc:
        raise CodexDaemonError("daemon_cli_unavailable", f"cannot run {codex_exe}: {exc}")


_CAUSED_BY_HEADER = re.compile(r"^\s*Caused by:\s*$", re.IGNORECASE)
_CAUSE_NUMBER_PREFIX = re.compile(r"^\s*\d+\s*:\s+(.*)$")
_BACKTRACE_HEADERS = ("stack backtrace:", "backtrace (most recent call last):")
_CAUSED_BY_SEPARATOR = " | Caused by: "


def _summarize_cli_error(text: Any, *, limit: int = 320) -> str:
    """A CLI failure's headline plus its ``anyhow`` ``Caused by:`` chain, bounded to ``limit``.

    Rust binaries print ``Error: <headline>``, a blank line and then ``Caused by:`` with indented
    (sometimes numbered) cause lines. Keeping only the first line drops the root cause, which is
    usually the actionable part. Cause lines are un-numbered, de-duplicated and joined with
    `` | ``; backtrace frames after them are ignored. When the headline is long, the cause chain
    keeps its place and the headline is clipped instead.
    """
    lines = str(text or "").splitlines()
    head = ""
    head_index = 0
    for index, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if stripped:
            head = stripped
            head_index = index
            break
    if not head:
        return ""
    causes: List[str] = []
    for header_index in range(head_index + 1, len(lines)):
        if _CAUSED_BY_HEADER.match(lines[header_index]):
            for raw_line in lines[header_index + 1 :]:
                stripped = raw_line.strip()
                if not stripped:
                    if causes:
                        break
                    continue
                if stripped.lower().startswith(_BACKTRACE_HEADERS):
                    break
                if _CAUSED_BY_HEADER.match(stripped):
                    continue
                numbered = _CAUSE_NUMBER_PREFIX.match(stripped)
                if numbered:
                    stripped = numbered.group(1).strip()
                    if not stripped:
                        continue
                if stripped != head and stripped not in causes:
                    causes.append(stripped)
            break
    tail = f"{_CAUSED_BY_SEPARATOR}{' | '.join(causes)}" if causes else ""
    if len(head) + len(tail) <= limit:
        return head + tail
    if tail and len(tail) < limit - 24:
        room = limit - len(tail)
        clipped = head[: max(room - 3, 1)].rstrip()
        return f"{clipped}...{tail}"
    return (head + tail)[:limit]


def _parse_json_output(text: Any) -> Optional[Any]:
    """The JSON payload of a CLI's stdout: last clean line first, then the outermost object."""
    raw = str(text or "")
    for line in reversed([chunk.strip() for chunk in raw.splitlines() if chunk.strip()]):
        try:
            return json.loads(line)
        except ValueError:
            continue
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(raw[start : end + 1])
        except ValueError:
            return None
    return None


def _unreachable_control_socket_reason(completed: Any) -> Optional[str]:
    """Why the probe could not reach the control socket, or ``None`` when that is not the story.

    A daemon that died can leave ``app-server-control.sock`` behind; every later ``daemon version``
    then fails while *connecting* and prints a transport error, not JSON. That is "not running",
    which lets the caller start a new daemon over the stale file. A non-zero exit alone is not
    enough: the output must show a connect attempt and a refused/unreachable/missing-socket error,
    so an unknown subcommand, a permission failure or plain garbage stays unreadable.
    """
    if completed.returncode in (0, None):
        return None
    text = f"{completed.stdout or ''}\n{completed.stderr or ''}".lower()
    if not any(marker in text for marker in _CONNECT_ATTEMPT_MARKERS):
        return None
    for marker, reason in _UNREACHABLE_SOCKET_MARKERS:
        if marker.search(text):
            return reason
    return None


def sanitize_daemon_detail(detail: Any, *, limit: int = 200) -> str:
    """A daemon error's detail with credential-shaped text removed and the length bounded.

    Only the shape of the message survives, so :meth:`CodexDaemonError.detail` can be logged and
    shown without trusting a CLI's or a daemon's echo of a header, an API key or a caller token.
    """
    text = " ".join(str(detail or "").split())
    for pattern, replacement in _DETAIL_SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text[:limit]


# Codex refuses to use a daemon state/control directory that other Windows users can reach (a
# DACL that is not "private to the current user", e.g. after a cross-volume move or junction).
# The CLI prints that root cause only in the `Caused by:` tail; these helpers lift it into a
# dedicated, sanitized error with a concrete repair hint. The hub never edits ACLs itself.
CONTROL_DIR_NAME = "app-server-control"
_DAEMON_DIR_NOT_PRIVATE_MARKERS = (
    "socket directory is not private",
    "untrusted socket directory",
)
_DAEMON_DIR_NOT_PRIVATE_DEFAULT_CAUSE = "socket directory is not private to the current user"
_DAEMON_DIR_ACL_PATH_RE = re.compile(
    r"""((?:[A-Za-z]:[\\/]|/)[^\r\n"'<>|]*?[\\/](?:app-server-daemon|app-server-control))"""
)
_DAEMON_DIR_ANY_PATH_RE = re.compile(r"""(?:[A-Za-z]:[\\/]|/)[^\s"'<>|,;)]+""")
_DAEMON_DIR_NAMED_PATH_RE = re.compile(
    r"""(?i)(?:directory|path)\s+["']?((?:[A-Za-z]:[\\/]|/)[^\s"'<>|]+)"""
)
_DAEMON_DIR_NOT_PRIVATE_DETAIL_LIMIT = 400
_DAEMON_DIR_QUOTED_CAUSE_PREFIX = re.compile(r"(?i)^caused by\s*:\s*")


def _daemon_dir_not_private_cause(text: Any) -> Optional[str]:
    """The matched ACL root-cause line when ``text`` reports a non-private daemon directory."""
    raw = str(text or "")
    lowered = raw.lower()
    for marker in _DAEMON_DIR_NOT_PRIVATE_MARKERS:
        if marker not in lowered:
            continue
        for line in raw.splitlines():
            cleaned = " ".join(line.split())
            if marker not in cleaned.lower():
                continue
            cleaned = _DAEMON_DIR_QUOTED_CAUSE_PREFIX.sub("", cleaned).strip()
            numbered = _CAUSE_NUMBER_PREFIX.match(cleaned)
            if numbered:
                cleaned = numbered.group(1).strip()
            if cleaned:
                return cleaned
        return _DAEMON_DIR_NOT_PRIVATE_DEFAULT_CAUSE
    return None


def _extract_daemon_dir_from_error(text: Any) -> str:
    """The offending ``app-server-daemon`` / ``app-server-control`` directory named by an error."""
    raw = str(text or "")
    match = _DAEMON_DIR_ACL_PATH_RE.search(raw)
    if match:
        return strip_extended_path_prefix(match.group(1).rstrip(".,;:"))
    for line in raw.splitlines():
        if any(marker in line.lower() for marker in _DAEMON_DIR_NOT_PRIVATE_MARKERS):
            named = _DAEMON_DIR_ANY_PATH_RE.search(line)
            if named:
                return strip_extended_path_prefix(named.group(0).rstrip(".,;:"))
    named = _DAEMON_DIR_NAMED_PATH_RE.search(raw)
    if named:
        return strip_extended_path_prefix(named.group(1).rstrip(".,;:"))
    return ""


def _fallback_daemon_dir(codex_home: Any, env: Optional[Mapping[str, str]]) -> str:
    """``<codex_home>\\app-server-daemon`` when the home is known, else a readable placeholder."""
    home = strip_extended_path_prefix(codex_home) if codex_home else ""
    if not home:
        home = strip_extended_path_prefix((env or {}).get("CODEX_HOME"))
    if not home:
        home = strip_extended_path_prefix(os.environ.get("CODEX_HOME"))
    if not home:
        home = "<codex_home>"
    return os.path.join(home, DAEMON_DIR_NAME)


def _daemon_dir_repair_hint(directory: str) -> str:
    both = f"{DAEMON_DIR_NAME} and {CONTROL_DIR_NAME}"
    if os.name == "nt":
        return (
            f'repair: icacls "{directory}" /inheritance:r /grant:r "%USERNAME%:(OI)(CI)F" '
            f"(apply to both {both}), or delete both runtime dirs so Codex recreates them"
        )
    return (
        f'repair: chmod 700 "{directory}" '
        f"(apply to both {both}), or delete the runtime dirs so Codex recreates them"
    )


def _daemon_dir_not_private_detail(
    text: Any, *, codex_home: Any = None, env: Optional[Mapping[str, str]] = None
) -> str:
    """Sanitized detail for ``daemon_dir_not_private``: path, root cause and repair hint."""
    cause = _daemon_dir_not_private_cause(text) or _DAEMON_DIR_NOT_PRIVATE_DEFAULT_CAUSE
    directory = _extract_daemon_dir_from_error(text) or _fallback_daemon_dir(codex_home, env)
    if len(directory) > 100:
        directory = directory[:97] + "..."
    cause = " ".join(cause.split())
    if directory and directory in cause:
        cause = " ".join(cause.replace(directory, "").split()).strip(" :;,-")
    if len(cause) > 120:
        cause = cause[:117] + "..."
    hint = _daemon_dir_repair_hint(directory)
    head = f"{cause}: {directory}" if cause else directory
    # Keep the repair hint intact even for pathologically long paths/causes.
    budget = _DAEMON_DIR_NOT_PRIVATE_DETAIL_LIMIT - 20
    if len(head) + 2 + len(hint) > budget:
        head = head[: max(budget - len(hint) - 2, 24)].rstrip()
    detail = f"{head}; {hint}"
    return sanitize_daemon_detail(detail, limit=_DAEMON_DIR_NOT_PRIVATE_DETAIL_LIMIT)


def inspect_daemon_status(
    codex_exe: Any,
    *,
    env: Optional[Mapping[str, str]] = None,
    timeout_sec: float = 8.0,
    require_socket_file: bool = True,
) -> DaemonEndpointInfo:
    """``codex app-server daemon version`` as a :class:`DaemonEndpointInfo`, or a hard error.

    Not running, unreadable output and a missing socket file are all errors: a client that
    connects to a socket nobody serves would hang until its own timeout instead of saying why.
    """
    completed = _run_daemon_cli(codex_exe, DAEMON_VERSION_ARGS, env=env, timeout_sec=timeout_sec)
    payload = _parse_json_output(completed.stdout)
    if not isinstance(payload, Mapping):
        unreachable = _unreachable_control_socket_reason(completed)
        if unreachable:
            # The socket file outlived the daemon: report "not running" so a caller may start one.
            raise CodexDaemonError(
                "daemon_not_running",
                f"the app-server control socket is unreachable ({unreachable}); "
                "a stale socket is replaced by `codex app-server daemon start`",
            )
        detail = _summarize_cli_error(completed.stderr) or _summarize_cli_error(completed.stdout)
        raise CodexDaemonError(
            "daemon_status_unreadable",
            f"`codex app-server daemon version` did not print JSON:"
            f" {sanitize_daemon_detail(detail, limit=320) or 'no output'}",
        )
    status = str(payload.get("status") or "").strip().lower()
    if status != "running":
        detail = _summarize_cli_error(completed.stderr)
        raise CodexDaemonError(
            "daemon_not_running",
            f"the global app-server daemon is not running (status={status or 'missing'}"
            + (f", {sanitize_daemon_detail(detail, limit=240)}" if detail else "")
            + ")",
        )
    if completed.returncode not in (0, None) and not payload.get("socketPath"):
        raise CodexDaemonError(
            "daemon_status_failed",
            f"`codex app-server daemon version` exited {completed.returncode}:"
            f" {sanitize_daemon_detail(_summarize_cli_error(completed.stderr), limit=320)}",
        )
    socket_path = strip_extended_path_prefix(payload.get("socketPath"))
    if not socket_path:
        raise CodexDaemonError("daemon_socket_missing", "the running daemon reported no socketPath")
    if require_socket_file and not os.path.exists(socket_path):
        raise CodexDaemonError(
            "daemon_socket_missing", f"the daemon socket file does not exist: {socket_path}"
        )
    managed_codex_path = strip_extended_path_prefix(payload.get("managedCodexPath"))
    if managed_codex_path:
        managed_codex_path = _path_module(managed_codex_path).normpath(managed_codex_path)
    return DaemonEndpointInfo(
        socket_path=socket_path,
        cli_version=str(payload.get("cliVersion") or ""),
        app_server_version=str(payload.get("appServerVersion") or ""),
        managed_codex_path=managed_codex_path,
        backend=str(payload.get("backend") or ""),
        managed_codex_version=str(payload.get("managedCodexVersion") or ""),
        raw=dict(payload),
    )


def _lexical_path_under_home(path: str, codex_home: str, *, max_depth: int = 12) -> bool:
    module = _path_module(path)
    home_key = normalize_codex_path(codex_home)
    if not home_key:
        return False
    current = module.dirname(module.normpath(path))
    for _ in range(max_depth):
        if not current:
            return False
        if normalize_codex_path(current) == home_key:
            return True
        parent = module.dirname(current)
        if parent == current:
            return False
        current = parent
    return False


def path_belongs_to_codex_home(
    path: Any, codex_home: Any, *, max_depth: int = 12, verify_realpath: bool = False
) -> bool:
    """Whether ``path`` sits under the expected codex home (and stays under it after symlink resolution)."""
    root = strip_extended_path_prefix(path)
    home = strip_extended_path_prefix(codex_home)
    if not root or not home:
        return False
    if not _lexical_path_under_home(root, home, max_depth=max_depth):
        return False
    if verify_realpath and os.path.exists(root):
        resolved_path = strip_extended_path_prefix(os.path.realpath(root))
        resolved_home = strip_extended_path_prefix(os.path.realpath(home))
        if not _lexical_path_under_home(resolved_path, resolved_home, max_depth=max_depth):
            return False
    return True


def socket_belongs_to_codex_home(socket_path: Any, codex_home: Any) -> bool:
    """Whether the control socket sits under the expected codex home.

    The layout is ``<CODEX_HOME>/app-server-control/app-server-control.sock``; a socket elsewhere
    belongs to a different install (another ``CODEX_HOME``, another user), and attaching to it
    would run the hub's threads against the wrong config.
    """
    return path_belongs_to_codex_home(socket_path, codex_home, max_depth=8)


def resolve_daemon_tui_command(
    endpoint: DaemonEndpointInfo,
    configured_command: Any,
    *,
    codex_home: Any = None,
) -> str:
    """The CLI executable to run for the TUI, following the daemon's managed binary across auto-updates.

    Codex's background ``daemon-updater`` upgrades ``<CODEX_HOME>/packages/app-server-daemon`` ahead
    of any global npm CLI install. When ``cliVersion`` and ``appServerVersion`` drift, switch the
    session TUI to ``managedCodexPath`` only when that file exists inside ``codex_home`` (including
    after symlink/junction resolution) and matches ``appServerVersion``; otherwise fail closed.
    """
    cli_version = str(endpoint.cli_version or "").strip()
    app_version = str(endpoint.app_server_version or "").strip()
    if not cli_version or not app_version or cli_version == app_version:
        return str(configured_command)

    managed_raw = strip_extended_path_prefix(endpoint.managed_codex_path)
    managed_version = str(endpoint.managed_codex_version or "").strip()
    if managed_raw and managed_version == app_version:
        managed_path = _path_module(managed_raw).normpath(managed_raw)
        if os.path.isfile(managed_path) and (
            not codex_home or path_belongs_to_codex_home(managed_path, codex_home, verify_realpath=True)
        ):
            return managed_path

    raise CodexDaemonError("version_incompatible", f"CLI {cli_version} != daemon {app_version}")


def retire_private_login_daemon(codex_exe, *, home, env) -> None:
    """Only for an idle, Hub-owned account before interactive reauthentication."""
    from pathlib import Path
    from session_mcp_config import codex_home_dir

    home = Path(home)
    if (not home.is_absolute() or home.resolve() == codex_home_dir().resolve()
            or not codex_paths_equal(env.get("CODEX_HOME"), home)
            or not re.fullmatch(r"[0-9a-f]{20}", home.name)
            or home.parent != Path.home() / ".hub-accounts"):
        raise ValueError("无法确认独立 Codex 账号目录。")
    control = home / "app-server-control"
    if not control.is_dir():
        return
    try:
        endpoint = inspect_daemon_status(codex_exe, env=env)
    except CodexDaemonError as exc:
        if exc.code == "daemon_not_running":
            return
        raise ValueError("无法确认独立 Codex 服务状态，未开始重新登录。") from None
    if (not codex_paths_equal(endpoint.socket_path, control / "app-server-control.sock")
            or not path_belongs_to_codex_home(endpoint.socket_path, home, verify_realpath=True)):
        raise ValueError("后台服务不属于该 Codex 账号，未开始重新登录。")
    # An existing app-server may keep using the previous login after auth.json changes.
    try:
        stopped = _run_daemon_cli(codex_exe, ("app-server", "daemon", "stop"), env=env, timeout_sec=15)
        if stopped.returncode == 0:
            try:
                inspect_daemon_status(codex_exe, env=env)
            except CodexDaemonError as exc:
                if exc.code == "daemon_not_running":
                    return
    except CodexDaemonError:
        pass
    raise ValueError("无法确认此账号的旧 Codex 服务已退出，请稍后重试。")


# `daemon start` normally returns in a second or two, but the first start in a fresh CODEX_HOME
# stages the daemon package first (~17 s seen live). Callers that expect that may wait this long.
MAX_DAEMON_START_SEC = 45.0
DAEMON_READY_SEC = 15.0


def _start_daemon(
    codex_exe: Any,
    *,
    env: Optional[Mapping[str, str]] = None,
    timeout_sec: float = 15.0,
    codex_home: Any = None,
) -> None:
    completed = _run_daemon_cli(codex_exe, DAEMON_START_ARGS, env=env, timeout_sec=timeout_sec)
    output = f"{completed.stderr or ''}\n{completed.stdout or ''}"
    if _daemon_dir_not_private_cause(output):
        raise CodexDaemonError(
            "daemon_dir_not_private",
            _daemon_dir_not_private_detail(output, codex_home=codex_home, env=env),
        )
    if completed.returncode not in (0, None):
        summary = _summarize_cli_error(completed.stderr) or _summarize_cli_error(completed.stdout)
        raise CodexDaemonError(
            "daemon_start_failed",
            f"`codex app-server daemon start` exited {completed.returncode}: "
            f"{sanitize_daemon_detail(summary, limit=320)}",
        )


def ensure_daemon_ready(
    codex_exe: Any,
    *,
    env: Optional[Mapping[str, str]] = None,
    codex_home: Any = None,
    timeout_sec: float = DAEMON_READY_SEC,
    expected_app_server_version: Optional[str] = None,
) -> DaemonEndpointInfo:
    """The running daemon's endpoint, starting it once if it is not up yet.

    The version probe is the readiness check: it both reports ``socketPath`` and proves a socket
    exists to connect to. A daemon already running is reused, never restarted (other windows may
    be mid-turn on it). A socket file left behind by a daemon that exited is reported as
    ``daemon_not_running`` (:func:`inspect_daemon_status`), so ``daemon start`` — which replaces
    the stale file — is what runs next; the polling loop keeps tolerating that same refusal until
    the new daemon binds or the deadline expires.
    """
    deadline = time.monotonic() + max(float(timeout_sec), 0.1)
    info: Optional[DaemonEndpointInfo] = None
    try:
        info = inspect_daemon_status(codex_exe, env=env, timeout_sec=_bounded(timeout_sec, 8.0))
    except CodexDaemonError as exc:
        if exc.code != "daemon_not_running":
            raise
    if info is None:
        # The start shares the caller's deadline; a start that succeeds right at the end still gets
        # one readiness probe below instead of a timeout with nothing tried.
        _start_daemon(
            codex_exe, env=env, timeout_sec=_bounded(deadline - time.monotonic(), MAX_DAEMON_START_SEC),
            codex_home=codex_home,
        )
        last_error: Optional[CodexDaemonError] = None
        probed = False
        while not probed or time.monotonic() < deadline:
            probed = True
            try:
                remaining = _bounded(deadline - time.monotonic(), 8.0)
                info = inspect_daemon_status(codex_exe, env=env, timeout_sec=remaining)
                break
            except CodexDaemonError as exc:
                last_error = exc
                if exc.code not in ("daemon_not_running", "daemon_socket_missing"):
                    raise
                time.sleep(0.2)
        if info is None:
            raise CodexDaemonError(
                "daemon_start_timeout",
                "the app-server daemon did not report a socket within "
                f"{timeout_sec}s"
                + (
                    f" (last: {last_error.code}: "
                    f"{sanitize_daemon_detail(last_error.detail, limit=120)})"
                    if last_error
                    else ""
                ),
            )
    if codex_home and not socket_belongs_to_codex_home(info.socket_path, codex_home):
        raise CodexDaemonError(
            "codex_home_mismatch",
            "the running daemon's control socket is outside the expected codex home",
            payload={"socket_path": info.socket_path, "codex_home": strip_extended_path_prefix(codex_home)},
        )
    if (
        expected_app_server_version
        and info.app_server_version
        and info.app_server_version.strip() != str(expected_app_server_version).strip()
    ):
        raise CodexDaemonError(
            "version_incompatible",
            f"the daemon app-server is {info.app_server_version}, expected {expected_app_server_version}",
        )
    return info


def _bounded(value: float, ceiling: float) -> float:
    return max(min(float(value), ceiling), 0.1)


# --------------------------------------------------------------------------------------------
# PID files: which processes are the shared daemon (and must not be blamed on a session)
# --------------------------------------------------------------------------------------------


def read_daemon_pid_identities(codex_home: Any = None) -> List[Dict[str, Any]]:
    """The daemon's own PID records, from ``app-server-daemon\\daemon.pid`` and its updater.

    A missing file is normal (the daemon writes it on start); a corrupt one is skipped rather than
    fatal, because this only ever feeds the "is this process the shared daemon" check.
    """
    home = describe_codex_home(codex_home)
    root = os.path.join(home, DAEMON_DIR_NAME)
    identities: List[Dict[str, Any]] = []
    for file_name, role in PID_FILES:
        path = os.path.join(root, file_name)
        try:
            with open(path, "r", encoding="utf-8-sig") as handle:
                record = json.load(handle)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            _LOG.debug("ignoring unreadable daemon pid file %s: %s", path, type(exc).__name__)
            continue
        if not isinstance(record, Mapping):
            _LOG.debug("ignoring daemon pid file %s: not a JSON object", path)
            continue
        try:
            pid = int(record.get("pid"))
        except (TypeError, ValueError):
            _LOG.debug("ignoring daemon pid file %s: no usable pid", path)
            continue
        start = record.get("processStartTime")
        if start is None:
            start = record.get("process_start_time")
        identities.append(
            {
                "pid": pid,
                "process_start_time": None if start is None else str(start).strip(),
                "role": role,
                "pid_file": path,
                "codex_home": home,
            }
        )
    return identities


def _windows_process_start_time(pid: int) -> Optional[int]:
    """A Windows process's creation time as FILETIME ticks (100 ns since 1601), or None.

    Windows recycles PIDs, so a PID alone is not an identity: the recorded creation time is what
    proves the process we see is the one the pid file meant.
    """
    if sys.platform != "win32":
        return None
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.c_void_p] * 4
        kernel.GetProcessTimes.restype = ctypes.c_int
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.restype = ctypes.c_int
        handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
        if not handle:
            return None
        try:
            created = ctypes.c_uint64()
            exited = ctypes.c_uint64()
            kernel_time = ctypes.c_uint64()
            user_time = ctypes.c_uint64()
            if not kernel.GetProcessTimes(
                handle,
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(kernel_time),
                ctypes.byref(user_time),
            ):
                return None
            return int(created.value)
        finally:
            kernel.CloseHandle(handle)
    except (OSError, AttributeError, ValueError):  # pragma: no cover - platform dependent
        return None


def daemon_protected_pids(
    codex_home: Any = None,
    *,
    start_time_probe: Optional[Callable[[int], Optional[int]]] = None,
) -> Set[int]:
    """PIDs confirmed to be the shared daemon (or its updater) right now.

    Only a record whose live creation time equals the pid file's ``processStartTime`` counts, so a
    recycled PID never gets protected. ``mcp_caller_identity`` subtracts this set (and its
    descendants, when walking parents) from "which session made this call": the daemon is shared
    by the whole machine and is nobody's session process.

    ``start_time_probe`` exists for tests; the default needs the Windows API, and elsewhere the
    result is empty because there is no equivalent identity check.
    """
    probe = start_time_probe or _windows_process_start_time
    if start_time_probe is None and sys.platform != "win32":
        return set()
    protected: Set[int] = set()
    for identity in read_daemon_pid_identities(codex_home):
        recorded = identity.get("process_start_time")
        if not recorded:
            continue
        try:
            actual = probe(int(identity["pid"]))
        except OSError:  # pragma: no cover - probe failing is "not confirmed"
            continue
        if actual is None:
            continue
        if str(actual).strip() == str(recorded).strip():
            protected.add(int(identity["pid"]))
    return protected


# --------------------------------------------------------------------------------------------
# RFC 6455 framing
# --------------------------------------------------------------------------------------------


@dataclass
class WebSocketFrame:
    """One decoded frame: control frames are always ``fin``, data frames may not be."""

    opcode: int
    payload: bytes = b""
    fin: bool = True


def ws_mask(payload: bytes, key: bytes) -> bytes:
    """XOR a payload with the 4-byte masking key (the same call masks and unmasks)."""
    if not key:
        return bytes(payload)
    return bytes(byte ^ key[index % 4] for index, byte in enumerate(payload))


def encode_ws_frame(
    payload: bytes = b"",
    *,
    opcode: int = OPCODE_TEXT,
    fin: bool = True,
    mask: bool = True,
    mask_key: Optional[bytes] = None,
) -> bytes:
    """One RFC 6455 frame, with 7/16/64-bit length and an optional client mask."""
    body = bytes(payload)
    header = bytearray()
    header.append((0x80 if fin else 0x00) | (opcode & 0x0F))
    mask_bit = 0x80 if mask else 0x00
    length = len(body)
    if length < 126:
        header.append(mask_bit | length)
    elif length <= 0xFFFF:
        header.append(mask_bit | 126)
        header.extend(struct.pack(">H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack(">Q", length))
    if not mask:
        return bytes(header) + body
    key = mask_key if mask_key is not None else os.urandom(4)
    key = bytes(key)[:4].ljust(4, b"\x00")
    header.extend(key)
    return bytes(header) + ws_mask(body, key)


def decode_ws_frame(buffer: bytes) -> Tuple[WebSocketFrame, int]:
    """``(frame, bytes_consumed)`` for the frame at the front of ``buffer``.

    Raises :class:`IncompleteWebSocketFrame` when the frame is not fully buffered, and
    :class:`WebSocketProtocolError` for a frame that is longer than we will accept.
    """
    total = len(buffer)
    if total < 2:
        raise IncompleteWebSocketFrame("frame header is not complete")
    first, second = buffer[0], buffer[1]
    if isinstance(first, str):  # pragma: no cover - defensive
        raise WebSocketProtocolError("frame bytes expected")
    fin = bool(first & 0x80)
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length = second & 0x7F
    offset = 2
    if length == 126:
        if total < offset + 2:
            raise IncompleteWebSocketFrame("extended length is not complete")
        length = struct.unpack_from(">H", buffer, offset)[0]
        offset += 2
    elif length == 127:
        if total < offset + 8:
            raise IncompleteWebSocketFrame("extended length is not complete")
        length = struct.unpack_from(">Q", buffer, offset)[0]
        offset += 8
    if length > MAX_MESSAGE_BYTES:
        raise WebSocketProtocolError(f"frame payload of {length} bytes is too large")
    key = b""
    if masked:
        if total < offset + 4:
            raise IncompleteWebSocketFrame("masking key is not complete")
        key = bytes(buffer[offset : offset + 4])
        offset += 4
    if total < offset + length:
        raise IncompleteWebSocketFrame("frame payload is not complete")
    payload = bytes(buffer[offset : offset + length])
    if masked:
        payload = ws_mask(payload, key)
    return WebSocketFrame(opcode=opcode, payload=payload, fin=fin), offset + length


class WebSocketFrameBuffer:
    """Incremental frame reader that reassembles fragmented data messages.

    Pings are collected rather than returned 鈥?the caller answers them, because a pong must not
    be mistaken for a reply 鈥?and a close sets :attr:`closed` with the peer's close payload.
    """

    def __init__(self, *, max_message_bytes: int = MAX_MESSAGE_BYTES) -> None:
        self._buffer = bytearray()
        self._fragment: Optional[Tuple[int, bytearray]] = None
        self._max_message_bytes = int(max_message_bytes)
        self._pings: List[bytes] = []
        self._closed = False
        self._close_payload = b""

    def feed(self, data: bytes) -> None:
        if data:
            self._buffer.extend(data)

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def close_payload(self) -> bytes:
        return self._close_payload

    @property
    def buffered_bytes(self) -> int:
        return len(self._buffer)

    def take_pings(self) -> List[bytes]:
        pings, self._pings = self._pings, []
        return pings

    def next_message(self) -> Optional[WebSocketFrame]:
        """The next complete data message, a close frame, or None when more bytes are needed."""
        while True:
            try:
                frame, consumed = decode_ws_frame(bytes(self._buffer))
            except IncompleteWebSocketFrame:
                return None
            del self._buffer[:consumed]
            if frame.opcode == OPCODE_PING:
                self._pings.append(frame.payload)
                continue
            if frame.opcode == OPCODE_PONG:
                continue
            if frame.opcode == OPCODE_CLOSE:
                self._closed = True
                self._close_payload = frame.payload
                return frame
            if frame.opcode == OPCODE_CONTINUATION:
                if self._fragment is None:
                    raise WebSocketProtocolError("continuation frame without a start frame")
                start_opcode, body = self._fragment
                body.extend(frame.payload)
                if len(body) > self._max_message_bytes:
                    self._fragment = None
                    raise WebSocketProtocolError("fragmented message is too large")
                if not frame.fin:
                    continue
                self._fragment = None
                return WebSocketFrame(opcode=start_opcode, payload=bytes(body), fin=True)
            if frame.opcode in (OPCODE_TEXT, OPCODE_BINARY):
                if not frame.fin:
                    self._fragment = (frame.opcode, bytearray(frame.payload))
                    continue
                return frame
            raise WebSocketProtocolError(f"unexpected opcode {frame.opcode}")


# --------------------------------------------------------------------------------------------
# Blocking AF_UNIX socket (ws2_32 on Windows) + WebSocket transport
# --------------------------------------------------------------------------------------------


class _WinSocketAdapter:
    """A WinSock handle exposed with the ``sendall``/``recv``/``close`` shape we need."""

    SO_SNDTIMEO = 0x1005

    def __init__(self, handle: int, ws2: Any) -> None:
        self._handle = int(handle)
        self._ws2 = ws2
        self._closed = False
        self._read_poll_sec: Optional[float] = None
        ws2.send.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
        ws2.send.restype = ctypes.c_int
        ws2.recv.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
        ws2.recv.restype = ctypes.c_int
        ws2.setsockopt.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        ws2.setsockopt.restype = ctypes.c_int
        ws2.closesocket.argtypes = [ctypes.c_void_p]
        ws2.closesocket.restype = ctypes.c_int

    def settimeout(self, seconds: float) -> None:
        self._read_poll_sec = max(float(seconds), 0.0)
        milliseconds = int(self._read_poll_sec * 1000)
        packed = struct.pack("<I", milliseconds)
        self._ws2.setsockopt(self._handle, 0xFFFF, self.SO_SNDTIMEO, packed, len(packed))

    def sendall(self, data: bytes) -> None:
        body = bytes(data)
        view = memoryview(body)
        sent = 0
        while sent < len(body):
            chunk = bytes(view[sent:])
            written = self._ws2.send(self._handle, chunk, len(chunk), 0)
            if written <= 0:
                raise DaemonTransportClosed("the control socket refused a write")
            sent += int(written)

    def recv(self, size: int) -> bytes:
        # A WinSock receive timeout reports an error on the socket. Poll readiness first
        # so a quiet daemon remains connected between requests and notifications.
        ready, _, _ = select.select([self._handle], [], [], self._read_poll_sec)
        if not ready:
            raise TimeoutError("no data from the Codex control socket")
        buffer = ctypes.create_string_buffer(max(int(size), 1))
        got = self._ws2.recv(self._handle, buffer, int(size), 0)
        if got == 0:
            return b""
        if got < 0:
            raise DaemonTransportClosed("the control socket refused a read")
        return buffer.raw[: int(got)]

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._ws2.closesocket(self._handle)
        except (OSError, AttributeError):  # pragma: no cover - best effort
            pass


def _open_winsock_unix_socket(path: str, timeout_sec: float) -> _WinSocketAdapter:
    """A connected AF_UNIX stream socket on Windows, through ``ws2_32``."""
    ws2 = ctypes.WinDLL("ws2_32")
    AF_UNIX, SOCK_STREAM = 1, 1
    ws2.socket.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
    ws2.socket.restype = ctypes.c_void_p
    ws2.connect.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    ws2.connect.restype = ctypes.c_int
    handle = ws2.socket(AF_UNIX, SOCK_STREAM, 0)
    invalid = ctypes.c_void_p(-1).value
    if not handle or handle == invalid:
        raise CodexDaemonError("socket_open_failed", f"ws2_32 could not create an AF_UNIX socket: {path}")
    address_bytes = path.encode("utf-8")
    if len(address_bytes) >= 108:
        raise CodexDaemonError(
            "socket_path_too_long",
            f"the daemon socket path is {len(address_bytes)} bytes; Windows accepts at most 107",
        )
    address = struct.pack("<H", AF_UNIX) + address_bytes + b"\x00" * (108 - len(address_bytes))
    if ws2.connect(handle, address, len(address)) != 0:
        ws2.closesocket(ctypes.c_void_p(handle))
        raise CodexDaemonError(
            "socket_connect_failed", f"cannot connect to the daemon socket: {path}"
        )
    adapter = _WinSocketAdapter(handle, ws2)
    adapter.settimeout(timeout_sec)
    return adapter


def open_unix_socket(socket_path: Any, *, timeout_sec: float = 10.0) -> Any:
    """A connected blocking AF_UNIX stream socket to the daemon control socket."""
    path = strip_extended_path_prefix(socket_path)
    if not path:
        raise CodexDaemonError("socket_path_missing", "no daemon socket path to connect to")
    if sys.platform == "win32":
        return _open_winsock_unix_socket(path, timeout_sec)
    if not hasattr(socket, "AF_UNIX"):  # pragma: no cover - platform dependent
        raise CodexDaemonError("af_unix_unavailable", "this Python cannot open Unix-domain sockets")
    handle = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    handle.settimeout(timeout_sec)
    try:
        handle.connect(path)
    except OSError as exc:
        handle.close()
        raise CodexDaemonError("socket_connect_failed", f"cannot connect to {path}: {exc}")
    return handle


class UnixWebSocketTransport:
    """A blocking RFC 6455 client over the daemon's control socket.

    One instance is one connection. ``send_json`` takes a lock so two coroutines cannot interleave
    halves of two frames; ``recv_json`` blocks (with a short socket timeout it simply retries)
    until a whole message arrives, a ping is answered, or the connection ends.
    """

    def __init__(
        self,
        socket_path: Any = "",
        *,
        timeout_sec: float = 10.0,
        recv_poll_sec: float = 0.25,
        sock: Any = None,
        perform_handshake: bool = True,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.socket_path = strip_extended_path_prefix(socket_path)
        self._timeout_sec = float(timeout_sec)
        self._recv_poll_sec = float(recv_poll_sec)
        self._sock = sock
        self._perform_handshake = perform_handshake
        self._frames = WebSocketFrameBuffer()
        self._write_lock = threading.Lock()
        self._closed = False
        self._log = logger or _LOG

    # -- lifecycle -------------------------------------------------------------------------

    def connect(self) -> "UnixWebSocketTransport":
        if self._sock is None:
            self._sock = open_unix_socket(self.socket_path, timeout_sec=self._timeout_sec)
            try:
                self._sock.settimeout(self._recv_poll_sec)
            except (OSError, AttributeError):  # pragma: no cover - fake sockets may not take it
                pass
        if self._perform_handshake:
            self._perform_http_upgrade()
        return self

    def _perform_http_upgrade(self) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            "GET / HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self._sock.sendall(request.encode("utf-8"))
        raw = bytearray()
        deadline = time.monotonic() + max(self._timeout_sec, 0.1)
        while b"\r\n\r\n" not in raw:
            if time.monotonic() > deadline:
                raise CodexDaemonError("handshake_timeout", "the daemon did not answer the WebSocket upgrade")
            try:
                chunk = self._recv_any(deadline)
            except TimeoutError:
                raise CodexDaemonError(
                    "handshake_timeout", "the daemon did not answer the WebSocket upgrade"
                )
            if not chunk:
                raise CodexDaemonError("handshake_closed", "the daemon closed the socket during the upgrade")
            raw.extend(chunk)
            if len(raw) > 65536:
                raise WebSocketProtocolError("the daemon's upgrade response is too large")
        head, _, remainder = bytes(raw).partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        status_line = lines[0] if lines else ""
        if "101" not in status_line:
            raise CodexDaemonError(
                "handshake_rejected", f"the daemon refused the WebSocket upgrade: {status_line}"
            )
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(
            __import__("hashlib").sha1((key + WEBSOCKET_GUID).encode("ascii")).digest()
        ).decode("ascii")
        accept = headers.get("sec-websocket-accept")
        if accept and accept != expected:
            raise CodexDaemonError("handshake_rejected", "the daemon's Sec-WebSocket-Accept does not match")
        if remainder:
            self._frames.feed(remainder)

    def _recv_any(self, deadline: Optional[float] = None) -> bytes:
        """One socket read; a read timeout means "nothing yet" and is retried.

        With a ``deadline`` (the upgrade handshake) the wait is bounded and a :class:`TimeoutError`
        is raised instead of polling forever; without one (the reader thread) it polls until data,
        a close, or :meth:`close` arrives.
        """
        while True:
            try:
                return self._sock.recv(65536)
            except (socket.timeout, TimeoutError):  # socket.timeout is TimeoutError on 3.10+
                if self._closed:
                    raise DaemonTransportClosed("the transport was closed")
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("timed out waiting for the peer")
                continue
            except OSError as exc:
                raise DaemonTransportClosed(f"the control socket failed: {type(exc).__name__}")

    def close(self) -> None:
        if self._closed:
            return
        sock = self._sock
        if sock is not None and not self._frames.closed:
            try:
                with self._write_lock:
                    sock.sendall(encode_ws_frame(b"", opcode=OPCODE_CLOSE))
            except (DaemonTransportClosed, OSError, AttributeError, ValueError):
                pass
        self._closed = True
        if sock is not None:
            try:
                sock.close()
            except (OSError, AttributeError):  # pragma: no cover - best effort
                pass

    @property
    def is_closed(self) -> bool:
        return self._closed or self._frames.closed

    # -- frames ---------------------------------------------------------------------------

    def _send_frame(self, frame_bytes: bytes) -> None:
        sock = self._sock
        if sock is None or self._closed:
            raise DaemonTransportClosed("the transport is not open")
        with self._write_lock:
            sock.sendall(frame_bytes)

    def send_json(self, payload: Mapping[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_frame(encode_ws_frame(body, opcode=OPCODE_TEXT))

    def send_control(self, opcode: int, payload: bytes = b"") -> None:
        self._send_frame(encode_ws_frame(bytes(payload), opcode=opcode))

    def recv_json(self) -> Optional[Mapping[str, Any]]:
        """The next JSON message, or raise :class:`DaemonTransportClosed` when the peer is gone."""
        while True:
            message = self._frames.next_message()
            for ping in self._frames.take_pings():
                try:
                    self.send_control(OPCODE_PONG, ping)
                except (OSError, DaemonTransportClosed):  # pragma: no cover - peer vanished
                    raise DaemonTransportClosed("the control socket failed while answering a ping")
            if message is not None:
                if self._frames.closed:
                    self._closed = True
                    raise DaemonTransportClosed("the daemon closed the control connection")
                try:
                    decoded = json.loads(message.payload.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    raise WebSocketProtocolError("the daemon sent a frame that is not JSON")
                if not isinstance(decoded, Mapping):
                    raise WebSocketProtocolError("the daemon sent a JSON value that is not an object")
                return decoded
            if self.is_closed:
                raise DaemonTransportClosed("the transport is closed")
            chunk = self._recv_any()
            if not chunk:
                self._closed = True
                raise DaemonTransportClosed("the daemon closed the control connection")
            self._frames.feed(chunk)


# --------------------------------------------------------------------------------------------
# Thread state tracked from notifications
# --------------------------------------------------------------------------------------------


def status_type(status: Any) -> str:
    """The lower-case ``type`` of a Codex status object, or "" when it is not one."""
    if isinstance(status, Mapping):
        return str(status.get("type") or "").strip().lower()
    if isinstance(status, str):
        return status.strip().lower()
    return ""


def turn_is_active(turn: Any) -> bool:
    """Whether a ``thread/turns/list`` entry describes a turn still running."""
    if not isinstance(turn, Mapping):
        return False
    if turn.get("inProgress") is True or turn.get("in_progress") is True:
        return True
    return status_type(turn.get("status")) in ACTIVE_TURN_STATUSES


def _roots_param(roots: Optional[Sequence[str]]) -> Optional[List[str]]:
    """``runtimeWorkspaceRoots`` as the wire wants it: a list of strings, or omitted entirely."""
    if roots is None:
        return None
    return [str(root) for root in roots]


@dataclass
class ThreadSnapshot:
    """Everything the hub knows about one thread from notifications and RPC results."""

    thread_id: str
    status: Optional[Dict[str, Any]] = None
    active_turn_id: Optional[str] = None
    last_completed_turn_id: Optional[str] = None
    last_completed_status: Any = None
    turn_seq: int = 0
    rollout_path: Optional[str] = None
    subscribers: Set[Callable[..., Any]] = field(default_factory=set)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "thread_id": self.thread_id,
            "active_turn_id": self.active_turn_id,
            "last_completed_turn_id": self.last_completed_turn_id,
            "last_completed_status": self.last_completed_status,
            "thread_status": self.status,
            "turn_seq": self.turn_seq,
        }


# --------------------------------------------------------------------------------------------
# Secrets: never echoed
# --------------------------------------------------------------------------------------------


def _is_sensitive_key(key: Any) -> bool:
    lowered = str(key or "").strip().lower()
    if lowered in _SENSITIVE_KEYS:
        return True
    return any(part in lowered for part in _SENSITIVE_SUBSTRINGS)


def collect_secrets(value: Any, into: Set[str], *, depth: int = 0) -> Set[str]:
    """Remember the header/token values inside a request so later text can redact them."""
    if depth > 6:
        return into
    if isinstance(value, Mapping):
        for key, item in value.items():
            if _is_sensitive_key(key):
                if isinstance(item, Mapping):
                    for inner in item.values():
                        if isinstance(inner, str) and len(inner) >= _MIN_SECRET_CHARS:
                            into.add(inner)
                elif isinstance(item, str) and len(item) >= _MIN_SECRET_CHARS:
                    into.add(item)
            else:
                collect_secrets(item, into, depth=depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            collect_secrets(item, into, depth=depth + 1)
    return into


# --------------------------------------------------------------------------------------------
# The client
# --------------------------------------------------------------------------------------------


class CodexDaemonClient:
    """One long-lived control connection to the shared daemon, with an async RPC surface.

    A reader thread owns ``recv_json`` and hands every message to the loop, which resolves the
    matching RPC future (by ``id``) or folds the notification into per-thread state and the
    subscribers' callbacks. A lost connection fails every pending future at once 鈥?a caller must
    never be left waiting on a socket that is already gone.
    """

    def __init__(
        self,
        *,
        codex_exe: Any = None,
        codex_home: Any = None,
        transport_factory: Optional[Callable[[str], Any]] = None,
        endpoint_resolver: Optional[Callable[[], Any]] = None,
        client_version: str = CLIENT_VERSION,
        poll_interval_sec: float = 0.25,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.codex_exe = codex_exe
        self.codex_home = strip_extended_path_prefix(codex_home) if codex_home else None
        self.client_version = client_version
        self._transport_factory = transport_factory
        self._endpoint_resolver = endpoint_resolver
        self._poll_interval_sec = max(float(poll_interval_sec), 0.01)
        self._log = logger or _LOG

        self.socket_path: Optional[str] = None
        self.server_codex_home: Optional[str] = None
        self.user_agent: Optional[str] = None
        self.initialized_info: Dict[str, Any] = {}

        self._transport: Any = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._reader: Optional[threading.Thread] = None
        self._request_seq = 0
        self._pending: Dict[Any, "asyncio.Future"] = {}
        self._pending_methods: Dict[Any, str] = {}
        self._turn_waiters: Dict[Tuple[str, Optional[str]], "asyncio.Future"] = {}
        self._threads: Dict[str, ThreadSnapshot] = {}
        self._listeners: List[Callable[..., Any]] = []
        self._secrets: Set[str] = set()
        self._disconnected = False
        self._closing = False
        self._connected = False

    # -- connection ---------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._connected and not self._disconnected and not self._closing

    def _redact(self, text: Any) -> str:
        """A message with every remembered header/token value replaced."""
        result = str(text)
        for secret in sorted(self._secrets, key=len, reverse=True):
            if secret and secret in result:
                result = result.replace(secret, "<redacted>")
        return result

    def _build_transport(self, socket_path: str) -> Any:
        if self._transport_factory is not None:
            return self._transport_factory(socket_path)
        return UnixWebSocketTransport(socket_path, logger=self._log)

    def _default_endpoint(self) -> Any:
        if self._endpoint_resolver is not None:
            return self._endpoint_resolver()
        return ensure_daemon_ready(self.codex_exe, codex_home=self.codex_home)

    async def _resolve_socket_path(self, socket_path: Any) -> str:
        if socket_path:
            return strip_extended_path_prefix(socket_path)
        info = self._default_endpoint()
        if inspect.isawaitable(info):
            info = await info
        path = None
        if isinstance(info, Mapping):
            path = info.get("socket_path")
        else:
            path = getattr(info, "socket_path", None)
        if not path:
            raise CodexDaemonError("endpoint_unknown", "the endpoint resolver returned no socket path")
        return strip_extended_path_prefix(path)

    async def connect(
        self,
        socket_path: Any = None,
        *,
        expected_codex_home: Any = None,
        timeout_sec: float = 10.0,
    ) -> Dict[str, Any]:
        """Attach to the daemon: WebSocket upgrade, ``initialize``, ``initialized``, home check."""
        if self._transport is not None and not self._disconnected:
            return {
                "socket_path": self.socket_path,
                "codex_home": self.server_codex_home,
                "user_agent": self.user_agent,
            }
        if self._transport is not None:
            # A previous connection died; drop its socket before opening another.
            await self._close_transport()
        path = await self._resolve_socket_path(socket_path)
        self._loop = asyncio.get_running_loop()
        self._disconnected = False
        self._closing = False
        transport = self._build_transport(path)
        self._transport = transport
        self.socket_path = path
        connect_callable = getattr(transport, "connect", None)
        try:
            if connect_callable is not None:
                if inspect.iscoroutinefunction(connect_callable):
                    await connect_callable()
                else:
                    await asyncio.to_thread(connect_callable)
            self._reader = threading.Thread(
                target=self._reader_loop,
                name=f"codex-daemon-reader-{id(self):x}",
                daemon=True,
            )
            self._reader.start()
            params = {
                "clientInfo": {"name": CLIENT_NAME, "version": self.client_version},
                "capabilities": {"experimentalApi": True},
            }
            result = await self._request("initialize", params, timeout_sec=timeout_sec)
        except BaseException:
            self._connected = False
            self._closing = True
            try:
                await self._close_transport()
            except Exception:  # pragma: no cover - closing must not mask the reason
                pass
            raise
        result_map = result if isinstance(result, Mapping) else {}
        server_home = strip_extended_path_prefix(result_map.get("codexHome"))
        expected = expected_codex_home or self.codex_home
        if expected and not (
            server_home and codex_paths_equal(expected, server_home)
        ):
            self._connected = False
            self._closing = True
            await self._close_transport()
            raise CodexDaemonError(
                "codex_home_mismatch",
                "the daemon serves a different codex home than this hub expects",
                payload={"expected": strip_extended_path_prefix(expected), "actual": server_home},
            )
        self.server_codex_home = server_home or None
        self.user_agent = result_map.get("userAgent")
        self.initialized_info = dict(result_map)
        try:
            self._send({"method": "initialized", "params": {}})
        except Exception as exc:
            await self._close_transport()
            raise CodexDaemonError("notification_failed", f"cannot send `initialized`: {self._redact(exc)}")
        self._connected = True
        self._log.debug("attached to the codex daemon at %s", path)
        return {
            "socket_path": path,
            "codex_home": self.server_codex_home,
            "user_agent": self.user_agent,
        }

    # -- transport plumbing ------------------------------------------------------------

    def _send(self, payload: Mapping[str, Any]) -> None:
        transport = self._transport
        if transport is None or self._disconnected:
            raise CodexDaemonError("not_connected", "the daemon control connection is not open")
        try:
            transport.send_json(payload)
        except DaemonTransportClosed as exc:
            raise CodexDaemonError(
                "disconnected", f"the daemon control connection closed: {self._redact(exc)}"
            )
        except (OSError, RuntimeError) as exc:
            raise CodexDaemonError("send_failed", f"cannot write to the daemon socket: {self._redact(exc)}")

    def _next_request_id(self) -> int:
        self._request_seq += 1
        return self._request_seq

    async def _request(
        self, method: str, params: Optional[Mapping[str, Any]] = None, *, timeout_sec: float = 8.0
    ) -> Any:
        """One JSON-RPC call: send, then await the reply with this request id."""
        loop = self._loop or asyncio.get_running_loop()
        self._loop = loop
        collect_secrets(params, self._secrets)
        request_id = self._next_request_id()
        future = loop.create_future()
        self._pending[request_id] = future
        self._pending_methods[request_id] = method
        payload: Dict[str, Any] = {"id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self._send(payload)
        except CodexDaemonError:
            self._pending.pop(request_id, None)
            self._pending_methods.pop(request_id, None)
            raise
        try:
            return await asyncio.wait_for(future, max(float(timeout_sec), 0.01))
        except asyncio.TimeoutError:
            raise CodexDaemonError("rpc_timeout", f"`{method}` got no reply within {timeout_sec}s")
        finally:
            self._pending.pop(request_id, None)
            self._pending_methods.pop(request_id, None)

    def _reader_loop(self) -> None:  # pragma: no cover - exercised through fakes
        reason = "the daemon control connection ended"
        try:
            while not self._closing:
                transport = self._transport
                if transport is None:
                    break
                message = transport.recv_json()
                if message is None:
                    break
                loop = self._loop
                if loop is None or loop.is_closed():
                    break
                loop.call_soon_threadsafe(self._dispatch, message)
        except BaseException as exc:  # noqa: BLE001 - any failure ends the connection
            reason = f"{type(exc).__name__}: {exc}"
        finally:
            loop = self._loop
            if loop is not None and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(self._on_connection_lost, reason)
                except RuntimeError:  # pragma: no cover - loop shut down first
                    pass

    def _dispatch(self, message: Mapping[str, Any]) -> None:
        """Route one daemon message on the event loop: a reply, or a notification."""
        if not isinstance(message, Mapping):
            return
        request_id = message.get("id")
        is_reply = "result" in message or "error" in message
        if request_id is not None and is_reply:
            future = self._pending.pop(request_id, None)
            method = self._pending_methods.pop(request_id, "")
            if future is None or future.done():
                return
            error = message.get("error")
            if error is not None:
                future.set_exception(self._rpc_error(method, error))
            else:
                future.set_result(message.get("result"))
            return
        method = message.get("method")
        if method:
            params = message.get("params")
            self._handle_notification(str(method), params if isinstance(params, Mapping) else {})

    def _rpc_error(self, method: str, error: Any) -> CodexDaemonError:
        """Report bounded diagnostics without copying daemon-controlled text or payloads."""
        code = error.get("code") if isinstance(error, Mapping) else None
        message = error.get("message") if isinstance(error, Mapping) else error
        reason = "server message <redacted>"
        if method in _THREAD_CONFIG_METHODS and isinstance(message, str):
            if message.startswith("failed to load configuration"):
                reason = "failed to load configuration"
                # Both the server name and any suffix may contain user-defined text.
                path = _MCP_CONFIG_ERROR_PATH.search(message[:2048])
                if path:
                    server = "agent-hub" if path[1] == "agent-hub" else "*"
                    reason += f" in mcp_servers.{server}.{path[2]}"
        if type(code) is int and code in _KNOWN_RPC_ERROR_CODES:
            reason += f" (code {code})"
        detail = f"`{method}` failed: {reason}"
        return CodexDaemonError("rpc_error", detail, rpc_summary=reason)

    def _handle_notification(self, method: str, params: Mapping[str, Any]) -> None:
        thread_id = params.get("threadId") or params.get("thread_id")
        thread_id = str(thread_id) if thread_id else None
        if thread_id and method in ("turn/started", "turn/completed", "thread/status/changed"):
            snapshot = self._ensure_thread(thread_id)
            self._apply_thread_notification(snapshot, method, params)
        if thread_id:
            self._notify_subscribers(thread_id, method, params)
        self._notify_listeners(thread_id, method, params)

    def _apply_thread_notification(
        self, snapshot: ThreadSnapshot, method: str, params: Mapping[str, Any]
    ) -> None:
        if method == "thread/status/changed":
            status = params.get("status")
            snapshot.status = dict(status) if isinstance(status, Mapping) else status
            if status_type(status) in IDLE_THREAD_TYPES:
                snapshot.active_turn_id = None
            return
        turn = params.get("turn")
        turn_id = turn.get("id") if isinstance(turn, Mapping) else None
        turn_id = str(turn_id) if turn_id else None
        snapshot.turn_seq += 1
        if method == "turn/started":
            snapshot.active_turn_id = turn_id
            return
        # turn/completed: an old turn finishing is not this thread going idle.
        snapshot.last_completed_turn_id = turn_id
        snapshot.last_completed_status = turn.get("status") if isinstance(turn, Mapping) else None
        if snapshot.active_turn_id == turn_id:
            snapshot.active_turn_id = None
        self._resolve_turn_waiters(snapshot.thread_id, turn_id, snapshot.last_completed_status)

    def _resolve_turn_waiters(self, thread_id: str, turn_id: Optional[str], status: Any) -> None:
        for key, future in list(self._turn_waiters.items()):
            if key[0] != thread_id:
                continue
            if key[1] is not None and key[1] != turn_id:
                continue
            self._turn_waiters.pop(key, None)
            if not future.done():
                future.set_result({"turn_id": turn_id, "status": status})

    def _on_connection_lost(self, reason: str) -> None:
        """Fail everything that was waiting; a dead socket must not look like a slow daemon."""
        if self._disconnected:
            return
        self._disconnected = True
        self._connected = False
        if self._closing:
            # A close we asked for: the reader notices the socket go away, and that is expected.
            return
        self._log.warning("codex daemon control connection lost: %s", self._redact(reason))
        for request_id, future in list(self._pending.items()):
            if not future.done():
                self._fail_future(future, self._connection_lost_error(reason))
        self._pending.clear()
        self._pending_methods.clear()
        for key, future in list(self._turn_waiters.items()):
            self._turn_waiters.pop(key, None)
            if not future.done():
                self._fail_future(future, self._connection_lost_error(reason))

    def _connection_lost_error(self, reason: str) -> CodexDaemonError:
        return CodexDaemonError(
            "disconnected", f"the daemon control connection was lost: {self._redact(reason)}"
        )

    @staticmethod
    def _fail_future(future: "asyncio.Future", error: Exception) -> None:
        """Set the exception, tolerating a loop that is already closed (a race during shutdown)."""
        try:
            future.set_exception(error)
        except (RuntimeError, asyncio.InvalidStateError):  # pragma: no cover - shutdown race
            pass

    # -- subscribers -------------------------------------------------------------------

    def add_notification_listener(self, callback: Callable[..., Any]) -> Callable[..., Any]:
        """Receive every notification: ``callback(thread_id, method, params)``."""
        self._listeners.append(callback)
        return callback

    def remove_notification_listener(self, callback: Callable[..., Any]) -> None:
        self._listeners = [item for item in self._listeners if item is not callback]

    def subscribe_thread_events(
        self, thread_id: str, callback: Callable[..., Any]
    ) -> Callable[..., Any]:
        """Receive this thread's notifications: ``callback(thread_id, method, params)``."""
        self._ensure_thread(str(thread_id)).subscribers.add(callback)
        return callback

    def unsubscribe_thread_events(
        self, thread_id: str, callback: Optional[Callable[..., Any]] = None
    ) -> None:
        snapshot = self._threads.get(str(thread_id))
        if snapshot is None:
            return
        if callback is None:
            snapshot.subscribers.clear()
        else:
            snapshot.subscribers.discard(callback)

    def _notify_subscribers(self, thread_id: str, method: str, params: Mapping[str, Any]) -> None:
        snapshot = self._threads.get(thread_id)
        if snapshot is None:
            return
        for callback in list(snapshot.subscribers):
            self._invoke(callback, thread_id, method, params)

    def _notify_listeners(
        self, thread_id: Optional[str], method: str, params: Mapping[str, Any]
    ) -> None:
        for callback in list(self._listeners):
            self._invoke(callback, thread_id, method, params)

    def _invoke(
        self,
        callback: Callable[..., Any],
        thread_id: Optional[str],
        method: str,
        params: Mapping[str, Any],
    ) -> None:
        try:
            result = callback(thread_id, method, params)
        except Exception:  # noqa: BLE001 - a subscriber must not break the reader
            self._log.warning("a codex daemon notification subscriber raised", exc_info=True)
            return
        if inspect.isawaitable(result) and self._loop is not None:
            task = self._loop.create_task(result)

            def _report(finished: "asyncio.Task") -> None:
                if finished.cancelled():
                    return
                error = finished.exception()
                if error is not None:
                    self._log.warning(
                        "an async codex daemon notification subscriber raised: %r",
                        type(error).__name__,
                    )

            task.add_done_callback(_report)

    def _ensure_thread(self, thread_id: str) -> ThreadSnapshot:
        snapshot = self._threads.get(thread_id)
        if snapshot is None:
            snapshot = ThreadSnapshot(thread_id=thread_id)
            self._threads[thread_id] = snapshot
        return snapshot

    def get_thread_state(self, thread_id: str) -> Dict[str, Any]:
        """The live snapshot of one thread, all keys present even for a thread we never saw."""
        thread_id = str(thread_id)
        snapshot = self._threads.get(thread_id)
        if snapshot is None:
            return ThreadSnapshot(thread_id=thread_id).as_dict()
        return snapshot.as_dict()

    # -- RPC surface -------------------------------------------------------------------

    async def config_read(self, cwd: Any, *, timeout_sec: float = 8.0) -> Dict[str, Any]:
        """``config/read``'s ``config``: the merged Codex config, ``mcp_servers`` included."""
        result = await self._request("config/read", {"cwd": str(cwd)}, timeout_sec=timeout_sec)
        config = result.get("config") if isinstance(result, Mapping) else None
        return dict(config) if isinstance(config, Mapping) else {}

    def _thread_params(self, **values: Any) -> Dict[str, Any]:
        params: Dict[str, Any] = {}
        for key, value in values.items():
            if value is not None:
                params[key] = omit_codex_config_nulls(value) if key == "config" else value
        return params

    def _record_thread(self, summary: Mapping[str, Any]) -> ThreadSnapshot:
        snapshot = self._ensure_thread(str(summary["thread_id"]))
        if summary.get("rollout_path"):
            snapshot.rollout_path = summary["rollout_path"]
        return snapshot

    @staticmethod
    def _thread_fields(result: Any, thread_id: str = "") -> Dict[str, Any]:
        result_map = result if isinstance(result, Mapping) else {}
        thread = result_map.get("thread")
        thread_map = thread if isinstance(thread, Mapping) else {}
        return {
            "thread_id": str(thread_map.get("id") or thread_id or ""),
            "rollout_path": thread_map.get("path"),
            "model": result_map.get("model"),
            "reasoning_effort": result_map.get("reasoningEffort"),
            "approval_policy": result_map.get("approvalPolicy"),
            "approvals_reviewer": result_map.get("approvalsReviewer"),
            "sandbox": result_map.get("sandbox"),
            "cwd": result_map.get("cwd"),
            "runtime_workspace_roots": result_map.get("runtimeWorkspaceRoots"),
        }

    async def thread_start(
        self,
        *,
        cwd: Any,
        model: Optional[str] = None,
        approval_policy: Optional[str] = None,
        approvals_reviewer: Optional[str] = None,
        sandbox: Optional[str] = None,
        runtime_workspace_roots: Optional[Sequence[str]] = None,
        config: Optional[Mapping[str, Any]] = None,
        title: Optional[str] = None,
        timeout_sec: float = 15.0,
    ) -> Dict[str, Any]:
        """Start a persisted thread and name it, which is also what flushes its rollout file.

        ``thread/name/set`` right after ``thread/start`` makes 0.172.0 write the rollout JSONL to
        disk immediately, so an external Codex CLI can resume the thread by path. A failed rename
        only costs that flush: the thread exists, so it is logged and kept.
        """
        params = self._thread_params(
            cwd=str(cwd),
            ephemeral=False,
            model=model,
            approvalPolicy=approval_policy,
            approvalsReviewer=approvals_reviewer,
            sandbox=sandbox,
            runtimeWorkspaceRoots=_roots_param(runtime_workspace_roots),
            config=config,
        )
        result = await self._request("thread/start", params, timeout_sec=timeout_sec)
        summary = self._thread_fields(result)
        thread_id = summary["thread_id"]
        if not thread_id:
            raise CodexDaemonError(
                "thread_start_unconfirmed", "`thread/start` returned no thread id"
            )
        self._record_thread(summary)
        name = str(title or thread_id)
        try:
            await self._request(
                "thread/name/set",
                {"threadId": thread_id, "name": name},
                timeout_sec=_bounded(timeout_sec, 8.0),
            )
        except asyncio.CancelledError:
            # The thread already exists if shutdown cancelled the name/flush request.
            try:
                await asyncio.wait_for(self.thread_unsubscribe(thread_id), timeout=0.25)
            except Exception:
                pass
            raise
        except CodexDaemonError as exc:
            self._log.warning(
                "`thread/name/set` failed for %s (%s); the rollout may not be on disk yet",
                thread_id,
                exc.code,
            )
        return summary

    async def thread_resume(
        self,
        thread_id: str,
        *,
        cwd: Any = None,
        path: Any = None,
        model: Optional[str] = None,
        approval_policy: Optional[str] = None,
        approvals_reviewer: Optional[str] = None,
        sandbox: Optional[str] = None,
        runtime_workspace_roots: Optional[Sequence[str]] = None,
        config: Optional[Mapping[str, Any]] = None,
        timeout_sec: float = 15.0,
    ) -> Dict[str, Any]:
        """Mount an existing thread (loaded or on disk) under this hub's config."""
        params = self._thread_params(
            threadId=str(thread_id),
            cwd=None if cwd is None else str(cwd),
            path=None if path is None else str(path),
            model=model,
            approvalPolicy=approval_policy,
            approvalsReviewer=approvals_reviewer,
            sandbox=sandbox,
            runtimeWorkspaceRoots=_roots_param(runtime_workspace_roots),
            config=config,
        )
        result = await self._request("thread/resume", params, timeout_sec=timeout_sec)
        summary = self._thread_fields(result)
        if not summary["thread_id"]:
            raise CodexDaemonError("thread_resume_unconfirmed", "thread/resume returned no thread id")
        self._record_thread(summary)
        return summary

    async def thread_read(self, thread_id: str, *, timeout_sec: float = 8.0) -> Dict[str, Any]:
        """``thread/read`` without turns: its status is the only cheap liveness probe we have.

        0.172.0 rejects ``includeTurns=True`` with ``-32601 list_turns is not supported yet``,
        which would turn a liveness check into an error.
        """
        result = await self._request(
            "thread/read",
            {"threadId": str(thread_id), "includeTurns": False},
            timeout_sec=timeout_sec,
        )
        result_map = result if isinstance(result, Mapping) else {}
        thread = result_map.get("thread")
        thread_map = thread if isinstance(thread, Mapping) else {}
        status = thread_map.get("status")
        path = thread_map.get("path")
        snapshot = self._ensure_thread(str(thread_id))
        if isinstance(status, Mapping):
            snapshot.status = dict(status)
            if status_type(status) in IDLE_THREAD_TYPES:
                snapshot.active_turn_id = None
        if path:
            snapshot.rollout_path = path
        return {
            "thread_id": str(thread_map.get("id") or thread_id),
            "status": dict(status) if isinstance(status, Mapping) else status,
            "path": path,
        }

    async def thread_unsubscribe(self, thread_id: str, *, timeout_sec: float = 5.0) -> Dict[str, Any]:
        """Drop the hub's subscription to a thread and forget its live state.

        ``thread/archive`` is never called: closing a hub session must leave the user's history
        intact and resumable from their own Codex window.
        """
        result = await self._request(
            "thread/unsubscribe", {"threadId": str(thread_id)}, timeout_sec=timeout_sec
        )
        self._threads.pop(str(thread_id), None)
        for key in [key for key in self._turn_waiters if key[0] == str(thread_id)]:
            waiter = self._turn_waiters.pop(key)
            if not waiter.done():
                waiter.cancel()
        return result if isinstance(result, Mapping) else {}

    async def interrupt_turn(
        self,
        thread_id: str,
        *,
        turn_id: Optional[str] = None,
        timeout_sec: float = 5.0,
        poll_interval_sec: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Stop a running turn, and only report ``stopped`` on real evidence.

        The ACK of ``turn/interrupt`` means "asked", not "stopped", so we wait for a
        ``turn/completed`` whose ``turn.id`` is the one we interrupted (an older turn finishing
        must not be read as ours), or for ``thread/read`` to say the thread is idle. When no turn
        id can be established, nothing is guessed: ``thread/turns/list`` is asked once and, failing
        that, the answer is ``unconfirmed``.
        """
        started = time.monotonic()
        thread_id = str(thread_id)
        poll = self._poll_interval_sec if poll_interval_sec is None else max(float(poll_interval_sec), 0.01)
        state = self.get_thread_state(thread_id)
        target_turn: Optional[str] = str(turn_id) if turn_id else state["active_turn_id"]

        if not target_turn:
            read, read_error = await self._safe_thread_read(thread_id, timeout_sec=min(timeout_sec, 8.0))
            if read_error is not None:
                return self._interrupt_result(
                    "disconnected" if read_error.code == "disconnected" else "error",
                    thread_id,
                    None,
                    "thread_read_failed" if read_error.code != "disconnected" else "connection_lost",
                    started,
                    detail=read_error.code,
                )
            current = status_type(read.get("status")) if read else ""
            if current in IDLE_THREAD_TYPES:
                return self._interrupt_result("not_needed", thread_id, None, "thread_idle", started)
            if current == "active":
                target_turn = await self._find_active_turn_id(
                    thread_id, timeout_sec=min(timeout_sec, 8.0)
                )
                if not target_turn:
                    return self._interrupt_result(
                        "unconfirmed", thread_id, None, "missing_turn_id", started
                    )
                self._ensure_thread(thread_id).active_turn_id = target_turn
            elif current == "":
                # A thread object without a status: nothing here says idle, so nothing is claimed.
                return self._interrupt_result(
                    "unconfirmed", thread_id, None, "missing_thread_status", started
                )
            else:
                return self._interrupt_result(
                    "error", thread_id, None, f"thread_status_{current}", started
                )

        waiter = self._loop.create_future() if self._loop else asyncio.get_running_loop().create_future()
        self._turn_waiters[(thread_id, target_turn)] = waiter
        ack_error: Optional[CodexDaemonError] = None
        result: Optional[Dict[str, Any]] = None
        try:
            try:
                await self._request(
                    "turn/interrupt",
                    {"threadId": thread_id, "turnId": target_turn},
                    timeout_sec=min(timeout_sec, 5.0),
                )
            except CodexDaemonError as exc:
                if exc.code == "disconnected":
                    return self._interrupt_result(
                        "disconnected", thread_id, target_turn, "connection_lost", started
                    )
                ack_error = exc

            deadline = started + max(float(timeout_sec), 0.01)
            while not waiter.done():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.wait({waiter}, timeout=min(poll, remaining))
                if waiter.done():
                    break
                poll_timeout = min(2.0, max(remaining, 0.1))
                read, read_error = await self._safe_thread_read(thread_id, timeout_sec=poll_timeout)
                if read_error is not None:
                    if read_error.code == "disconnected":
                        return self._interrupt_result(
                            "disconnected", thread_id, target_turn, "connection_lost", started
                        )
                    continue
                if status_type(read.get("status")) in IDLE_THREAD_TYPES:
                    return self._interrupt_result(
                        "stopped", thread_id, target_turn, "thread_idle", started
                    )

            if waiter.done():
                failure = waiter.exception()
                if failure is not None:
                    if isinstance(failure, CodexDaemonError) and failure.code == "disconnected":
                        result = self._interrupt_result(
                            "disconnected", thread_id, target_turn, "connection_lost", started
                        )
                    else:
                        result = self._interrupt_result(
                            "error", thread_id, target_turn, "interrupt_wait_failed", started
                        )
                else:
                    completed = waiter.result() or {}
                    evidence = "turn_completed"
                    completed_status = status_type(completed.get("status"))
                    if completed_status:
                        evidence = f"turn_completed:{completed_status}"
                    result = self._interrupt_result(
                        "stopped", thread_id, target_turn, evidence, started
                    )
            elif ack_error is not None:
                result = self._interrupt_result(
                    "error", thread_id, target_turn, "interrupt_rpc_error", started, detail=ack_error.code
                )
            else:
                result = self._interrupt_result(
                    "timeout", thread_id, target_turn, "turn_not_terminal", started
                )
            return result
        finally:
            self._turn_waiters.pop((thread_id, target_turn), None)
            if not waiter.done():
                waiter.cancel()
            else:
                waiter.exception()

    async def _safe_thread_read(
        self, thread_id: str, *, timeout_sec: float = 8.0
    ) -> Tuple[Optional[Dict[str, Any]], Optional[CodexDaemonError]]:
        try:
            return await self.thread_read(thread_id, timeout_sec=timeout_sec), None
        except CodexDaemonError as exc:
            return None, exc
        except asyncio.TimeoutError:  # pragma: no cover - thread_read wraps its own timeout
            return None, CodexDaemonError("rpc_timeout", "`thread/read` timed out")

    async def _find_active_turn_id(self, thread_id: str, *, timeout_sec: float = 8.0) -> Optional[str]:
        """The running turn id from ``thread/turns/list``, or None; never a guess."""
        try:
            result = await self._request(
                "thread/turns/list", {"threadId": thread_id}, timeout_sec=timeout_sec
            )
        except CodexDaemonError:
            return None
        turns = result.get("turns") if isinstance(result, Mapping) else None
        if not isinstance(turns, Sequence):
            return None
        for turn in turns:
            if turn_is_active(turn):
                turn_identifier = turn.get("id") or turn.get("turnId")
                if turn_identifier:
                    return str(turn_identifier)
        return None

    def _interrupt_result(
        self,
        state: str,
        thread_id: str,
        turn_id: Optional[str],
        evidence: str,
        started: float,
        *,
        detail: Optional[str] = None,
    ) -> Dict[str, Any]:
        result = {
            "state": state,
            "thread_id": thread_id,
            "turn_id": turn_id,
            "evidence": evidence,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
        if detail:
            result["detail"] = self._redact(detail)
        return result

    # -- shutdown -----------------------------------------------------------------------

    async def _close_transport(self) -> None:
        transport, self._transport = self._transport, None
        if transport is None:
            return
        try:
            closing = transport.close()
            if inspect.isawaitable(closing):
                await closing
        except Exception as exc:  # noqa: BLE001 - closing must not raise
            self._log.debug("closing the codex daemon transport failed: %s", type(exc).__name__)

    async def close(self, *, timeout_sec: float = 2.0) -> None:
        """Close the connection and join the reader thread, leaving the daemon itself untouched."""
        self._closing = True
        self._connected = False
        await self._close_transport()
        reader = self._reader
        self._reader = None
        if reader is not None and reader.is_alive() and reader is not threading.current_thread():
            try:
                await asyncio.to_thread(reader.join, max(float(timeout_sec), 0.1))
            except RuntimeError:  # pragma: no cover - no running loop to borrow
                reader.join(max(float(timeout_sec), 0.1))
        self._disconnected = True
        for future in list(self._pending.values()):
            if not future.done():
                future.cancel()
        self._pending.clear()
        self._pending_methods.clear()
        for key, future in list(self._turn_waiters.items()):
            self._turn_waiters.pop(key, None)
            if not future.done():
                future.cancel()

    async def __aenter__(self) -> "CodexDaemonClient":
        await self.connect()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.close()
