"""Per-user CLI homes. Only the native clients handle login secrets."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import random
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import tomllib
import uuid

from account_usage import AGY_INFLIGHT_TOKEN_STEP, CODEX_INFLIGHT_PCT_STEP
from codex_daemon_client import strip_extended_path_prefix
from routing_critic_env import child_env
from session_mcp_config import codex_home_dir
from subprocess_no_window import hidden_window_kwargs

logger = logging.getLogger(__name__)

ENGINES = ("agy", "codex")
# The system default login, which joins an engine's pool only when the user adds it there.
DEFAULT_POOL_MEMBER = "default"
POLICIES = ("round_robin", "weighted_random", "usage_balanced")
POOL_LIMIT = 64
# Member weights for weighted_random. An unset weight is 1; 0 leaves the member out of that draw only.
DEFAULT_WEIGHT = 1
MAX_WEIGHT = 100
ROUTING_RULE_VERSION = 1
# Duplicate submits of one request reuse their first pick instead of moving the cursor again.
_RECENT_SELECTIONS = 512
_INDEX_ERROR = "账号索引损坏或无法读取，未回退到系统账号。"
_POOL_EMPTY_ERROR = "该引擎的轮询账号池当前没有可用账号，请在设置中检查登录账号和账号池。"
_WEIGHTED_EMPTY_ERROR = "该引擎的账号池当前没有权重大于 0 的可用账号，请在设置中检查登录账号、账号池和权重。"
_COOLDOWN_ERROR = ("该引擎账号池中的可用账号均因额度用尽处于冷却中，最早 {when} 恢复，未改用其他账号。"
                   "可稍后重试，或在设置中解除冷却。")
# Loads closer than this are a tie, which the round-robin cursor breaks so equal members rotate.
_LOAD_TIE = 1e-9
AGY_HOME = Path(".gemini/antigravity-cli")
AGY_FILE_MODE = "AGY_CLI_FORCE_FILE_TOKEN_STORAGE"
# Token file names under AGY_HOME, primary first. The session companion is empty, never a login.
AGY_TOKENS = ("antigravity-oauth-token-unified", "antigravity-oauth-token")
AGY_TOKEN_SESSION = "antigravity-oauth-token-unified-session"
_ID = re.compile(r"[0-9a-f]{20}")
# Win32 verbatim paths Codex hands back from fs::canonicalize. Only the exact backslash drive and
# UNC forms name a file; every other device, volume or NT namespace spelling is refused.
_VERBATIM_DRIVE = re.compile(r"\\\\\?\\([A-Za-z]:\\.*)", re.DOTALL)
_VERBATIM_UNC = re.compile(r"\\\\\?\\UNC\\([^\\]+\\[^\\]+(?:\\.*)?)", re.DOTALL)
_DEVICE_PREFIX = re.compile(r"(?:[\\/]{2}[?.][\\/]|[\\/]\?\?[\\/])")
# Identifier-shaped onboarding flag names only: a key can never carry an email or account id.
_ONBOARDING_KEY = re.compile(r"[A-Za-z0-9_]*onboarding[A-Za-z0-9_]*", re.IGNORECASE)
# Windows briefly refuses to replace a file another handle (scanner, indexer, a reader) still holds.
_REPLACE_DELAYS = (0.005, 0.01, 0.02, 0.03, 0.04, 0.06, 0.08)  # 8 attempts, 0.245 s of waiting at most
_REPLACE_BUSY = (5, 32)  # ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION
_RMTREE_BUSY = (5, 32, 145)  # + ERROR_DIR_NOT_EMPTY
# Version-independent capability probe settings for agy executable isolation checks.
_AGY_BINARY_MARKER = AGY_FILE_MODE.encode("ascii")
_AGY_SCAN_CHUNK_BYTES = 4 * 1024 * 1024
_AGY_PROBE_TIMEOUT_SEC = 15
_AGY_PROBE_SENTINEL = b"hub-isolation-probe\n"
_AGY_STATUS_PROBE_ARGS = ("--no-server", "login", "--status")
_AGY_HELP_NO_SERVER_RE = re.compile(r"(?<!\S)--no-server(?=\s|=|$)")
_AGY_HELP_LOGIN_RE = re.compile(r"(?m)^\s*login(?:\s|:|$)")
_AGY_CLI_USAGE_RE = re.compile(r"(?m)^\s*usage(?:\s+of\b|:.*\[flags?\])")
_AGY_CLI_SYNTAX_MARKERS = (
    "flag provided but not defined",
    "flags provided but not defined",
    "unknown flag",
    "unknown shorthand flag",
    "flag needs an argument",
)
_AGY_SERVER_ARTIFACTS = frozenset({"cli-server.lock", "cli-server.json"})
_AGY_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:z|[+-]\d{2}:?\d{2})?\b"
)
_AGY_TIME_RE = re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:z|[+-]\d{2}:?\d{2})?\b")
_AGY_PID_RE = re.compile(r"\bpid\s*[=:]\s*\d+\b")
_AGY_UUID_RE = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b")
_AGY_HEX_RE = re.compile(r"\b[0-9a-f]{8,}\b")
_AGY_BLOCKED_FLAGS = frozenset({
    "server", "remote-agent", "remote-control", "hub", "hub-port",
    # Hidden root flags that relocate data/auth or trigger background update, plus hyphen/underscore aliases.
    "gemini_dir", "gemini-dir",
    "app_data_dir", "app-data-dir",
    "use_host_auth", "use-host-auth",
    "host_bridge_url", "host-bridge-url",
    "csrf_token", "csrf-token",
    "release_base_url", "release-base-url",
    "bg-updater", "bg_updater",
    "cli_dir_name", "cli-dir-name",
})
_AGY_VALUE_FLAGS = frozenset({
    "add-dir", "agent", "conversation", "r", "resume", "effort", "hub-port",
    "input-format", "json-schema", "log-file", "mode", "model", "output-format",
    "p", "print", "prompt", "print-timeout", "project", "i", "prompt-interactive",
    "settings",
})
_AGY_BLOCKED_SUBCOMMANDS = frozenset({
    "server", "remote-control", "install", "update", "mic-serve", "login", "logout",
})
# Cache only verified-PASS executable fingerprints (normcase path, size, mtime_ns).
_AGY_CAPABILITY_LOCK = threading.Lock()
_AGY_VERIFIED_EXECUTABLES: set[tuple[str, int, int]] = set()
# The native file login wins even if the Hub itself was started from an authenticated shell.
AUTH_ENV = {
    "codex": frozenset({"OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "CODEX_AUTH_TOKEN"}),
    "agy": frozenset({
        # Native auth, API key, account, shared-server, remote-agent, and CDE overrides.
        "AGY_ADC_AUTH",
        "AGY_CLI_TOKEN_SEEDED",
        "AGY_ACCOUNT",
        "AGY_UNIFIED_LOGINS",
        "AGY_ENABLE_SHARED_SERVER",
        "AGY_REMOTE_AGENT_BACKEND",
        "AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP",
        "AGY_CDE_SEAMLESS_AUTH",
        "AGY_CDE_ENTERPRISE_AUTH",
        "AGY_CLI_CDE_AUTH_ACTION",
        "AGY_ACP_ENABLE_GATEWAY_AUTH",
        "AGY_DEV_UI_URL",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "ANTIGRAVITY_CREDENTIAL_SCOPE",
        # LLM gateway overrides.
        "AGY_LLM_GATEWAY_API_KEY",
        "AGY_LLM_GATEWAY_URL",
        "AGY_LLM_GATEWAY_HEADERS",
        "AGY_LLM_GATEWAY_CLIENT_CERT",
        "AGY_LLM_GATEWAY_CLIENT_KEY",
        "AGY_LLM_GATEWAY_CA_CERT",
        "AGY_LLM_GATEWAY_PROXY_URL",
        "AGY_LLM_GATEWAY_WIRE_PROTOCOL",
        "AGY_LLM_GATEWAY_MODELS",
        "AGY_LLM_GATEWAY_EXTRA_MODELS",
        "AGY_LLM_GATEWAY_TIER_PRO",
        "AGY_LLM_GATEWAY_TIER_FLASH",
        "AGY_LLM_GATEWAY_TIER_FLASH_LITE",
        "AGY_LLM_GATEWAY_BUSINESS_PAYGO_TIER",
        # Plugin, sidecar, and CSRF auth overrides.
        "ANTIGRAVITY_PLUGIN_CLI_TOKEN",
        "ANTIGRAVITY_PLUGIN_CLI_CONFIG_DIR",
        "ANTIGRAVITY_SIDECAR_UI_TOKEN",
        "ANTIGRAVITY_USE_REMOTE_PLUGIN_OAUTH",
        "ANTIGRAVITY_DISABLE_LEGACY_PLUGIN_OAUTH_FALLBACK",
        "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_SERVER_CSRF_TOKEN",
        # Cloud project overrides.
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_QUOTA_PROJECT",
        "GEMINI_DEFAULT_PROJECT",
        "ANTIGRAVITY_PROJECT_ID",
        # App-data and config directory overrides that would escape USERPROFILE isolation.
        "ANTIGRAVITY_APP_DATA_DIR",
        "ANTIGRAVITY_GEMINI_DIR",
        "ANTIGRAVITY_CONFIG_REL_DIR",
        "ANTIGRAVITY_SIDECAR_APP_DATA_DIR",
        "ANTIGRAVITY_EXECUTABLE_DATA_DIR",
        "ANTIGRAVITY_MEDIA_CAS_DIR",
    }),
}
_FILES = {
    "agy": (".gemini/config/mcp_config.json", ".gemini/config/AGENTS.md", ".gemini/GEMINI.md",
            ".gemini/antigravity-cli/settings.json", ".gemini/antigravity-cli/mcp_config.json",
            ".gemini/antigravity-cli/hooks.json",
            ".gemini/antigravity/GEMINI.md", ".gemini/antigravity/mcp_config.json"),
    "codex": ("config.toml", "AGENTS.md", "AGENTS.override.md", "instructions.md", "hooks.json"),
}
# Link only named configuration trees, never the whole parent, token store or history.
_DIRS = {
    "agy": (".agents/skills", ".gemini/skills", ".gemini/config/skills", ".gemini/config/rules",
            ".gemini/antigravity/skills", ".gemini/antigravity-cli/skills",
            ".gemini/antigravity/workflows", ".gemini/antigravity-cli/workflows",
            ".gemini/antigravity-cli/agents"),
    "codex": ("skills", "agents", "rules", "prompts", "themes"),
}
# agy keeps first-run wizard state here and `agy login` resets it to false, which leaves every
# isolated session waiting at the color-scheme screen. Only boolean onboarding flags cross over.
AGY_ONBOARDING = AGY_HOME / "cache" / "onboarding.json"


def _atomic(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            _unlink_quiet(tmp)
            raise
    replaced = False
    try:
        _replace(tmp, path)
        replaced = True
    finally:
        if not replaced:
            _unlink_quiet(tmp)


def _unlink_quiet(path: Path) -> None:
    """Best-effort temp cleanup that never hides the error being raised."""
    for delay in (*_REPLACE_DELAYS[:4], None):
        try:
            path.unlink(missing_ok=True)
            return
        except OSError as error:
            if delay is None or os.name != "nt" or getattr(error, "winerror", None) not in _REPLACE_BUSY:
                return
        time.sleep(delay)


def _rmtree_quiet(path: Path) -> None:
    """Best-effort temp directory cleanup with Windows busy-handle retries."""
    for delay in (*_REPLACE_DELAYS[:4], None):
        try:
            if path.exists():
                shutil.rmtree(path)
            return
        except OSError as error:
            if delay is None or os.name != "nt" or getattr(error, "winerror", None) not in _RMTREE_BUSY:
                return
        time.sleep(delay)


def _replace(tmp: Path, path: Path) -> None:
    for delay in (*_REPLACE_DELAYS, None):
        try:
            os.replace(tmp, path)
            return
        except OSError as error:
            if delay is None or os.name != "nt" or getattr(error, "winerror", None) not in _REPLACE_BUSY:
                raise
        time.sleep(delay)


def _plain(path: Path):
    """The path's own metadata, None if absent; a link or reparse point is refused."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("账号目录中存在意外的链接，已停止操作。")
    return info


def _ensure(root: Path, folder: Path) -> None:
    _plain(root)
    current = root
    for name in folder.relative_to(root).parts:
        current /= name
        _plain(current)
        current.mkdir(mode=0o700, exist_ok=True)


def _mcp_defaults(data: bytes, system: Path) -> bytes:
    """Resolve user-relative program paths before handing this config to an isolated CLI."""
    try:
        doc = json.loads(data.decode("utf-8-sig"))
    except (ValueError, UnicodeError):
        return data  # Leave native extensions such as comments to agy.
    servers = doc.get("mcpServers") if isinstance(doc, dict) else None
    if not isinstance(servers, dict):
        return data
    changed = False

    def expand(value):
        nonlocal changed
        if isinstance(value, str) and value.startswith(("~/", "~\\")):
            changed = True
            return str(system / value[2:])
        return value

    for server in servers.values():
        if not isinstance(server, dict) or not server.get("command"):
            continue
        for key in ("command", "cwd"):
            if key in server:
                server[key] = expand(server[key])
        if isinstance(server.get("args"), list):
            server["args"] = [expand(arg) for arg in server["args"]]
    return json.dumps(doc, ensure_ascii=False).encode() if changed else data


def _sync(engine: str, home: Path, system: Path) -> None:
    """Refresh allowlisted files on launch. Links keep large skill collections current."""
    if system == home or system.is_relative_to(home) or home.is_relative_to(system / 'skills'):
        raise ValueError("系统配置目录和独立账号目录冲突。")
    names = set(_FILES[engine])
    if engine == "codex":
        names.update(p.name for p in system.glob("*.config.toml"))
        names.update(p.name for p in home.glob("*.config.toml"))
    for name in sorted(names):
        src, dst = system / name, home / name
        _ensure(home, dst.parent)
        _plain(dst)
        if not src.is_file():
            # These are managed mirrors in a dedicated CLI home.
            if dst.is_file():
                dst.unlink()
            continue
        data = src.read_bytes()
        if engine == "agy" and name.endswith("/mcp_config.json"):
            data = _mcp_defaults(data, system)
        if engine == "codex" and name.endswith(".toml"):
            try:
                config = tomllib.loads(data.decode("utf-8-sig"))
            except (UnicodeError, ValueError):
                raise ValueError("系统 Codex 配置无法解析，请先检查 TOML。") from None
            if config.get("cli_auth_credentials_store", "file") != "file":
                raise ValueError("独立 Codex 账号需要文件登录模式，系统配置使用了其他凭据库。")
        if not dst.is_file() or dst.read_bytes() != data:
            _atomic(dst, data)
    for name in _DIRS[engine]:
        src, dst = system / name, home / name
        if not src.is_dir():
            continue
        _ensure(home, dst.parent)
        if os.path.lexists(dst):
            if not dst.samefile(src):
                raise ValueError(f"独立目录中已有不同的 {name}，未覆盖。")
            continue
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(src), str(dst))
        else:
            dst.symlink_to(src, target_is_directory=True)
    if engine == "agy":
        _sync_onboarding(home, system)


def _onboarding_flags(data: bytes) -> dict:
    try:
        doc = json.loads(data.decode("utf-8-sig"))
    except (ValueError, UnicodeError):
        return {}
    if not isinstance(doc, dict):
        return {}
    return {k: v for k, v in doc.items() if isinstance(v, bool) and _ONBOARDING_KEY.fullmatch(k)}


def _sync_onboarding(home: Path, system: Path) -> None:
    """Carry the system's finished first-run wizard into an isolated agy home.

    Unlike the mirrors above, a missing or unreadable system file leaves the account's own file alone,
    and a flag the account already finished is never turned back off.
    """
    src, dst = system / AGY_ONBOARDING, home / AGY_ONBOARDING
    _plain(dst.parent)
    _plain(dst)
    try:
        flags = _onboarding_flags(src.read_bytes()) if src.is_file() else {}
    except OSError:
        return  # The system agy may be rewriting it right now.
    if not any(flags.values()):
        return
    _ensure(home, dst.parent)
    current = dst.read_bytes() if dst.is_file() else b""
    doc = {}
    if current:
        try:
            doc = json.loads(current.decode("utf-8-sig"))
        except (ValueError, UnicodeError):
            doc = {}
        if not isinstance(doc, dict):
            doc = {}
    merged = {**doc, **{k: v for k, v in flags.items() if v or doc.get(k) is not True}}
    if merged != doc or not current:
        _atomic(dst, json.dumps(merged, ensure_ascii=False).encode())


def path_inside(source, root: Path) -> bool:
    """Whether a recorded native path lies strictly below root, after links and `..` are resolved.

    Only the backslash ``\\\\?\\C:\\`` and ``\\\\?\\UNC\\`` verbatim forms are unwrapped. Every other
    device or volume spelling, a NUL (which makes resolve() skip links), quotes, padding, and a
    ``.``/``..`` segment inside a verbatim path (which Win32 would not collapse) are refused.
    """
    if not isinstance(source, (str, os.PathLike)):
        return False
    text = os.fspath(source)
    if (not isinstance(text, str) or not text or "\x00" in text or text != text.strip()
            or text[0] in "'\"" or text[-1] in "'\""):
        return False
    verbatim = True
    if match := _VERBATIM_DRIVE.fullmatch(text):
        text = match.group(1)
    elif match := _VERBATIM_UNC.fullmatch(text):
        text = "\\\\" + match.group(1)
    elif _DEVICE_PREFIX.match(text):
        return False
    else:
        verbatim = False
    if verbatim and any(part in (".", "..") for part in re.split(r"[\\/]", text)):
        return False
    path = Path(text)
    if not path.is_absolute() or _DEVICE_PREFIX.match(str(path)):
        return False
    try:
        base = Path(strip_extended_path_prefix(root.resolve()))
        # Never reach out to a network share just to learn it is not under a local account root.
        if path.drive.startswith("\\\\") and not base.drive.startswith("\\\\"):
            return False
        resolved = Path(strip_extended_path_prefix(path.resolve()))
    except (OSError, ValueError):
        return False
    return resolved != base and resolved.is_relative_to(base)


def _auth_paths(engine: str, home: Path) -> tuple[Path, ...]:
    """Native token files, primary first. Modern agy writes the unified file; the plain name is legacy."""
    if engine == "agy":
        return tuple(home / AGY_HOME / name for name in AGY_TOKENS)
    return (home / "auth.json",)


def _auth_path(engine: str, home: Path) -> Path:
    return _auth_paths(engine, home)[0]


def _login_files(engine: str, home: Path) -> tuple[Path, ...]:
    """Every native login file that must stay a plain file, including non-token companions."""
    extra = (home / AGY_HOME / AGY_TOKEN_SESSION,) if engine == "agy" else ()
    return _auth_paths(engine, home) + extra


def _login_dirs(engine: str, home: Path) -> tuple[Path, ...]:
    """The account home and every folder below it down to the token files, outermost first."""
    folders, current = [home], home
    for name in _auth_path(engine, home).parent.relative_to(home).parts:
        current /= name
        folders.append(current)
    return tuple(folders)


def _login_stamp(engine: str, home: Path):
    """Compare only filesystem metadata, never read the native login.

    Every token file present is part of the stamp, empty ones too, so a renewal that leaves an
    empty primary file beside an old legacy one still counts as changed. None unless at least one
    token file is non-empty. The agy session companion is guarded but never counts as a login.
    The home and each folder on the way are checked first: a link there raises instead of reading
    as a missing login, so a pool never quietly skips a tampered account.
    """
    for folder in _login_dirs(engine, home):
        if _plain(folder) is None:
            return None
    infos = {path: _plain(path) for path in _login_files(engine, home)}
    stamp = tuple((path.name, info.st_ino, info.st_size, info.st_mtime_ns)
                  for path in _auth_paths(engine, home)
                  if (info := infos[path]) is not None and stat.S_ISREG(info.st_mode))
    return stamp if any(entry[2] for entry in stamp) else None


def _env(engine: str, home: Path) -> dict:
    if engine == "codex":
        return {"CODEX_HOME": str(home)}
    # Windows agy reads USERPROFILE. Preserve explicit tool locations without
    # mounting the whole system profile or copying credentials into the new one.
    user = Path.home()
    env = {"USERPROFILE": str(home), AGY_FILE_MODE: "true"}
    for key, path in (("HOME", user), ("CARGO_HOME", user / ".cargo"),
                      ("RUSTUP_HOME", user / ".rustup"), ("NPM_CONFIG_USERCONFIG", user / ".npmrc"),
                      ("GOPATH", user / "go")):
        if key not in os.environ and (path.is_dir() or path.is_file()):
            env[key] = str(path)
    return env


def clear_agy_capability_cache() -> None:
    """Drop verified agy executable fingerprints so the next check re-verifies."""
    with _AGY_CAPABILITY_LOCK:
        _AGY_VERIFIED_EXECUTABLES.clear()


def _agy_exe_fingerprint(exe: str) -> tuple[Path, tuple[str, int, int]]:
    if not isinstance(exe, str) or not exe.strip():
        raise ValueError("无法读取 agy 可执行文件，未启动独立账号（系统默认不受影响）。")
    try:
        exe_path = Path(exe).resolve(strict=True)
        info = exe_path.stat()
    except OSError:
        raise ValueError("无法读取 agy 可执行文件，未启动独立账号（系统默认不受影响）。") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("无法读取 agy 可执行文件，未启动独立账号（系统默认不受影响）。")
    return exe_path, (os.path.normcase(str(exe_path)), info.st_size, info.st_mtime_ns)


def _binary_contains_marker(path: Path, marker: bytes = _AGY_BINARY_MARKER,
                            chunk_size: int = _AGY_SCAN_CHUNK_BYTES) -> bool:
    """Stream-scan an executable in bounded chunks without loading the whole file into RAM."""
    overlap = len(marker) - 1
    tail = b""
    with path.open("rb") as stream:
        while chunk := stream.read(chunk_size):
            window = tail + chunk
            if marker in window:
                return True
            tail = window[-overlap:] if overlap else b""
    return False


def _probe_output(result: subprocess.CompletedProcess) -> bytes:
    parts: list[bytes] = []
    for stream in (result.stdout, result.stderr):
        if isinstance(stream, bytes):
            if stream:
                parts.append(stream)
        elif isinstance(stream, str) and stream:
            parts.append(stream.encode("utf-8", errors="replace"))
    return b"\n".join(parts)


def _has_cli_syntax_error(output: bytes) -> bool:
    lowered = output.decode("utf-8", errors="replace").lower()
    if any(marker in lowered for marker in _AGY_CLI_SYNTAX_MARKERS):
        return True
    return _AGY_CLI_USAGE_RE.search(lowered) is not None


def _has_cli_server_artifacts(root: Path) -> bool:
    for candidate in root.rglob("*"):
        if candidate.name.lower() in _AGY_SERVER_ARTIFACTS:
            return True
    return False


def _normalize_probe_output(raw: bytes, probe_home: Path, exe_path: Path) -> str:
    text = raw.decode("utf-8", errors="replace").lower()
    resolved_home = probe_home.resolve()
    for needle in sorted({
        str(probe_home).lower(),
        str(probe_home).replace("\\", "\\\\").lower(),
        str(resolved_home).lower(),
        str(resolved_home).replace("\\", "\\\\").lower(),
        probe_home.as_posix().lower(),
        resolved_home.as_posix().lower(),
        str(exe_path).lower(),
        exe_path.name.lower(),
    }, key=len, reverse=True):
        if needle:
            text = text.replace(needle, "<path>")
    text = _AGY_ISO_TS_RE.sub("<ts>", text)
    text = _AGY_TIME_RE.sub("<time>", text)
    text = _AGY_PID_RE.sub("pid=<num>", text)
    text = _AGY_UUID_RE.sub("<uuid>", text)
    text = _AGY_HEX_RE.sub("<hex>", text)
    return re.sub(r"\s+", " ", text).strip()


def _session_path(env: dict[str, str]) -> str:
    """Resolve the session search PATH identically to conpty_session::command_line::session_path."""
    merged = os.environ.copy()
    merged.update(env)
    if "PATH" in merged:
        return merged["PATH"]
    variants = sorted(k for k in merged if isinstance(k, str) and k.isascii() and k.lower() == "path")
    if variants:
        return merged[variants[0]]
    return os.defpath


def _run_agy_probe(exe_path: Path, argv: tuple[str, ...], *, env: dict[str, str],
                   cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(exe_path), *argv],
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=_AGY_PROBE_TIMEOUT_SEC,
        **hidden_window_kwargs(),
    )


def _validate_agy_args(args: list[str]) -> None:
    """Validate agy argv for an isolated account, rejecting shared-state/relocation flags and subcommands."""
    after_double_dash = False
    i = 0
    while i < len(args):
        arg = args[i]
        if after_double_dash:
            if arg.lower() in _AGY_BLOCKED_SUBCOMMANDS:
                raise ValueError("独立账号不能运行共享服务或账号管理子命令。")
            i += 1
            continue
        if arg == "--":
            after_double_dash = True
            i += 1
            continue
        if arg.startswith("-") and arg != "-":
            raw_name, has_eq, _ = arg.partition("=")
            name = raw_name[2:] if raw_name.startswith("--") else raw_name[1:]
            if name in _AGY_BLOCKED_FLAGS or (name == "no-server" and has_eq):
                raise ValueError("独立账号不能连接共享或远程 agy 服务。")
            if name in _AGY_VALUE_FLAGS and not has_eq:
                i += 2
                continue
            i += 1
            continue
        if arg.lower() in _AGY_BLOCKED_SUBCOMMANDS:
            raise ValueError("独立账号不能运行共享服务或账号管理子命令。")
        i += 1


def _check_agy(exe: str, home: Path) -> None:
    """Verify the installed agy binary enforces USERPROFILE file-token isolation (version-independent)."""
    del home  # Probing always uses a fresh ephemeral temp profile, never an account or user home.
    exe_path, fingerprint = _agy_exe_fingerprint(exe)
    with _AGY_CAPABILITY_LOCK:
        if fingerprint in _AGY_VERIFIED_EXECUTABLES:
            return

    # Gate 1: Binary contract marker (streaming chunk read; never loads the binary into RAM).
    try:
        has_marker = _binary_contains_marker(exe_path)
    except OSError:
        raise ValueError("无法读取 agy 可执行文件，未启动独立账号（系统默认不受影响）。") from None
    if not has_marker:
        raise ValueError(
            "此版本的 agy 未包含独立文件凭据存储支持（缺少 AGY_CLI_FORCE_FILE_TOKEN_STORAGE），"
            "已拒绝启动独立账号（系统默认不受影响）。"
        )

    try:
        probe_root = Path(tempfile.mkdtemp(prefix="agy-iso-probe-"))
    except OSError:
        raise ValueError("无法创建 agy 隔离探针临时目录，未启动独立账号（系统默认不受影响）。") from None
    try:
        probe_home = probe_root / "profile"
        other_home = probe_root / "home"
        probe_home.mkdir()
        other_home.mkdir()
        # Keep HOME separate from USERPROFILE (and never pointing at the real user profile) so
        # a runtime that stops isolating by USERPROFILE fails Probe B without touching real files.
        probe_env = child_env(
            {
                "USERPROFILE": str(probe_home),
                "HOME": str(other_home),
                AGY_FILE_MODE: "true",
                "AGY_CLI_DISABLE_AUTO_UPDATE": "1",
            },
            additional=AUTH_ENV["agy"],
        )

        # Gate 2: CLI surface check (--help exposes --no-server and login subcommand).
        try:
            help_result = _run_agy_probe(exe_path, ("--help",), env=probe_env, cwd=probe_home)
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("无法执行 agy 隔离能力检查，未启动独立账号（系统默认不受影响）。") from None
        if _has_cli_server_artifacts(probe_root):
            raise ValueError("此版本的 agy 在隔离检查期间创建了共享服务文件，已拒绝启动独立账号（系统默认不受影响）。")
        help_text = _probe_output(help_result).decode("utf-8", errors="replace")
        if (help_result.returncode != 0
                or _AGY_HELP_NO_SERVER_RE.search(help_text) is None
                or _AGY_HELP_LOGIN_RE.search(help_text) is None):
            raise ValueError("此版本的 agy 缺少 --no-server 或 login 命令，无法保证独立账号隔离（系统默认不受影响）。")

        # Gate 3: Probe A1 — empty isolated USERPROFILE must report unauthenticated without CLI errors.
        def run_empty_baseline() -> str:
            try:
                empty_result = _run_agy_probe(exe_path, _AGY_STATUS_PROBE_ARGS, env=probe_env, cwd=probe_home)
            except (OSError, subprocess.TimeoutExpired):
                raise ValueError("执行 agy 独立凭据隔离探针失败，未启动独立账号（系统默认不受影响）。") from None
            if _has_cli_server_artifacts(probe_root):
                raise ValueError("此版本的 agy 在 --no-server 模式下仍创建了共享服务文件，已拒绝启动独立账号（系统默认不受影响）。")
            if empty_result.returncode == 0:
                raise ValueError("此版本的 agy 在空隔离目录中仍读取了外部登录凭据，已拒绝启动独立账号（系统默认不受影响）。")
            empty_output = _probe_output(empty_result)
            if _has_cli_syntax_error(empty_output):
                raise ValueError("此版本的 agy 不支持隔离状态检查命令（--no-server login --status），已拒绝启动独立账号（系统默认不受影响）。")
            empty_norm = _normalize_probe_output(empty_output, probe_home, exe_path)
            if not empty_norm:
                raise ValueError("此版本的 agy 隔离探针未返回有效诊断信息，已拒绝启动独立账号（系统默认不受影响）。")
            return empty_norm

        empty_norm = run_empty_baseline()

        # Gate 4: Probe B — sentinel token file under isolated USERPROFILE must be actively read.
        token_dir = probe_home / AGY_HOME
        token_dir.mkdir(parents=True, exist_ok=True)

        def probe_sentinel(files: tuple[tuple[str, bytes], ...]) -> str | None:
            for rel_name, payload in files:
                (token_dir / rel_name).write_bytes(payload)
            try:
                sentinel_result = _run_agy_probe(exe_path, _AGY_STATUS_PROBE_ARGS, env=probe_env, cwd=probe_home)
            except (OSError, subprocess.TimeoutExpired):
                raise ValueError("执行 agy 独立凭据隔离探针失败，未启动独立账号（系统默认不受影响）。") from None
            if _has_cli_server_artifacts(probe_root):
                raise ValueError("此版本的 agy 在 --no-server 模式下仍创建了共享服务文件，已拒绝启动独立账号（系统默认不受影响）。")
            if sentinel_result.returncode == 0:
                raise ValueError("此版本的 agy 隔离探针返回异常的已登录状态，已拒绝启动独立账号（系统默认不受影响）。")
            sentinel_output = _probe_output(sentinel_result)
            if _has_cli_syntax_error(sentinel_output):
                raise ValueError("此版本的 agy 不支持隔离状态检查命令（--no-server login --status），已拒绝启动独立账号（系统默认不受影响）。")
            sentinel_norm = _normalize_probe_output(sentinel_output, probe_home, exe_path)
            return sentinel_norm if sentinel_norm and sentinel_norm != empty_norm else None

        sentinel_files: tuple[tuple[str, bytes], ...] = (
            (AGY_TOKENS[0], _AGY_PROBE_SENTINEL),
            (AGY_TOKEN_SESSION, b""),
        )
        sentinel_norm = probe_sentinel(sentinel_files)
        if sentinel_norm is None:
            for rel_name, _ in sentinel_files:
                _unlink_quiet(token_dir / rel_name)
            sentinel_files = ((AGY_TOKENS[1], _AGY_PROBE_SENTINEL),)
            sentinel_norm = probe_sentinel(sentinel_files)
        if sentinel_norm is None:
            raise ValueError("此版本的 agy 未从独立账号目录读取凭据文件，已拒绝启动独立账号（系统默认不受影响）。")

        # Anti-non-determinism verification baseline (Probe A2): after removing sentinel files, the
        # empty profile must reproduce A1 (and remain distinct from Probe B), rejecting per-run random
        # request IDs or non-deterministic errors that never actually read the token file.
        for rel_name, _ in sentinel_files:
            _unlink_quiet(token_dir / rel_name)
        verify_empty_norm = run_empty_baseline()
        if verify_empty_norm != empty_norm or sentinel_norm == verify_empty_norm:
            raise ValueError("此版本的 agy 隔离探针输出不稳定，无法确认独立凭据隔离（系统默认不受影响）。")
    finally:
        _rmtree_quiet(probe_root)

    with _AGY_CAPABILITY_LOCK:
        _AGY_VERIFIED_EXECUTABLES.add(fingerprint)


def _start_login(engine: str, home: Path):
    if os.name != "nt":
        raise ValueError("当前仅支持在本机 Windows 桌面打开官方登录终端。")
    # Resolve an installed CLI, never run a shell command or path supplied by the web client.
    exe = shutil.which(engine + ".exe") if engine == "agy" else shutil.which("codex.cmd")
    if engine == "codex":
        npm = Path(exe).parent / "node_modules/@openai/codex/node_modules/@openai" if exe else None
        binaries = list(npm.glob("codex-win32-*/vendor/*/bin/codex.exe")) if npm else []
        exe = str(binaries[0]) if len(binaries) == 1 else shutil.which("codex.exe")
    if not exe or not Path(exe).is_absolute():
        raise ValueError(f"找不到已安装的 {engine} 命令。")
    env = child_env(_env(engine, home), additional=AUTH_ENV[engine] | {
        "HUB_API_V2_TOKENS", "HUB_DESKTOP_APP_BRIDGE_ID", "HUB_DESKTOP_APP_DIR",
    })
    if engine == "agy":
        _check_agy(exe, home)
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
    else:
        from codex_daemon_client import retire_private_login_daemon
        cli_env = {"CODEX_HOME": str(home), **dict.fromkeys(AUTH_ENV["codex"])}
        retire_private_login_daemon(exe, home=home, env=cli_env)
    return subprocess.Popen([exe, "login"], cwd=home, env=env, creationflags=subprocess.CREATE_NEW_CONSOLE)


@dataclass(frozen=True)
class AccountSelection:
    """Which login a new launch uses and why. Only ids and counts, never a path or token."""

    account_id: str  # "" for the system default, else an extra account's id
    strategy: str  # "fixed", "round_robin", "weighted_random", "usage_balanced" or "default"
    # "model_binding", "pool_round_robin", "pool_weighted_random", "pool_usage_balanced",
    # "usage_stale_fallback_rr" or "system_default"
    reason: str
    rule_version: int
    selected: str  # DEFAULT_POOL_MEMBER or the account id
    pool_size: int = 0
    eligible_count: int = 0
    weight: int | None = None  # weighted_random only: the pick's weight and the draw's total
    total_weight: int | None = None
    # usage_balanced only. A measured pick names its metric, load and the pick's in-flight count;
    # a pick made without fresh data for every candidate names the fallback and the stale members.
    metric: str | None = None
    effective_load: float | None = None
    inflight: int | None = None
    fallback_strategy: str | None = None
    stale_members: tuple[str, ...] = ()
    cooled_count: int = 0  # pool members skipped because their quota is cooling down

    def to_snapshot_routing(self) -> dict:
        routing = {"strategy": self.strategy, "reason": self.reason, "rule_version": self.rule_version,
                   "selected": self.selected, "pool_size": self.pool_size,
                   "eligible_count": self.eligible_count}
        if self.weight is not None:
            routing.update(weight=self.weight, total_weight=self.total_weight)
        if self.metric is not None:
            routing.update(metric=self.metric, effective_load=self.effective_load, inflight=self.inflight)
        if self.fallback_strategy is not None:
            routing.update(fallback_strategy=self.fallback_strategy, stale_members=list(self.stale_members))
        if self.cooled_count:
            routing["cooled_count"] = self.cooled_count
        return routing


_DEFAULT_SELECTION = AccountSelection("", "default", "system_default", ROUTING_RULE_VERSION,
                                      DEFAULT_POOL_MEMBER)


def _valid_model(model) -> bool:
    return isinstance(model, str) and 0 < len(model) <= 250 and model.isprintable()


def _valid_weight(weight) -> bool:
    """A plain int in 0..MAX_WEIGHT. bool is an int subclass and is refused."""
    return type(weight) is int and 0 <= weight <= MAX_WEIGHT


def _check_routing(value: dict) -> None:
    """Fill the additive pool fields of a version 1 index, refusing any malformed one.

    Absent fields mean an empty pool and no policy, so accounts from an older index never join one.
    Absent weights mean every member weighs DEFAULT_WEIGHT; a weight for a non-member is corrupt.
    """
    accounts = value["accounts"]
    pools = value.setdefault("pools", {})
    policies = value.setdefault("policies", {})
    cursors = value.setdefault("cursors", {})
    weights = value.setdefault("weights", {})
    if not all(isinstance(x, dict) for x in (pools, policies, cursors, weights)):
        raise ValueError
    if any(set(x) - set(ENGINES) for x in (pools, policies, cursors, weights)):
        raise ValueError
    for engine in ENGINES:
        members = pools.setdefault(engine, [])
        if not isinstance(members, list) or not all(isinstance(m, str) for m in members):
            raise ValueError
        if len(set(members)) != len(members) or len(members) > POOL_LIMIT:
            raise ValueError
        for member in members:
            if member != DEFAULT_POOL_MEMBER and (
                    not _ID.fullmatch(member) or accounts[member]["engine"] != engine):
                raise ValueError
        sizes = weights.setdefault(engine, {})  # An explicit null is corrupt, not absent.
        if not isinstance(sizes, dict) or set(sizes) - set(members):
            raise ValueError
        if not all(_valid_weight(w) for w in sizes.values()):
            raise ValueError
        rules = policies.setdefault(engine, {})
        if not isinstance(rules, dict):
            raise ValueError
        for model, policy in rules.items():
            if not _valid_model(model) or policy not in POLICIES:
                raise ValueError
        if engine not in cursors:
            continue
        cursor = cursors[engine]  # An explicit null is corrupt, not absent.
        if not isinstance(cursor, dict) or set(cursor) - {"index", "last"}:
            raise ValueError
        index, last = cursor.get("index", 0), cursor.get("last", "")
        if type(index) is not int or index < 0 or not isinstance(last, str):
            raise ValueError
        if last not in ("", DEFAULT_POOL_MEMBER) and not _ID.fullmatch(last):
            raise ValueError


class EngineAccounts:
    """A single Hub owns the index. No token data goes into this file or HTTP responses."""

    def __init__(self, data_dir: Path, *, root=None, launch_login=_start_login, rng=None, usage_store=None):
        self.index = data_dir / "engine_accounts.json"
        # Passive usage telemetry and quota cooldowns (account_usage.AccountUsageStore). Without one,
        # nothing cools down and usage_balanced always falls back to round-robin.
        self.usage_store = usage_store
        # Windows AF_UNIX has just 107 bytes for the complete daemon socket path.
        self.root = Path(root) if root else Path.home() / ".hub-accounts"
        self.launch_login = launch_login
        self.lock = threading.RLock()
        self.pending = {}
        self._recent_selections: OrderedDict = OrderedDict()
        # Only .random() is used, so tests can inject random.Random(seed) or a scripted stub.
        self._rng = rng if rng is not None else random.SystemRandom()

    def _read(self):
        try:
            value = json.loads(self.index.read_text("utf-8"))
            if value["version"] != 1 or not isinstance(value["accounts"], dict):
                raise ValueError
            for key, row in value["accounts"].items():
                if (not _ID.fullmatch(key) or row["engine"] not in ENGINES
                        or not isinstance(row["name"], str)
                        or type(row["enabled"]) is not bool or type(row["verified"]) is not bool):
                    raise ValueError
            for engine in ENGINES:
                for model, key in value["bindings"][engine].items():
                    if not model or value["accounts"][key]["engine"] != engine:
                        raise ValueError
            _check_routing(value)
            return value
        except FileNotFoundError:
            return {"version": 1, "accounts": {}, "bindings": {e: {} for e in ENGINES},
                    "pools": {e: [] for e in ENGINES}, "policies": {e: {} for e in ENGINES},
                    "cursors": {}, "weights": {e: {} for e in ENGINES}}
        except (ValueError, KeyError, AttributeError, TypeError, OSError):
            raise ValueError(_INDEX_ERROR) from None

    def _save(self, doc):
        _atomic(self.index, json.dumps(doc, ensure_ascii=False, indent=2).encode())

    def _status(self, key, row):
        if not row["enabled"]:
            return "disabled"
        if key in self.pending:
            return "pending"
        if row.get("failed"):
            return "failed"
        if row["verified"]:
            if _login_stamp(row["engine"], self.root / key) is not None:
                return "ready"
            return "missing"
        return "new"

    def view(self, inflight=None):
        """The settings view, plus each member's usage summary when a usage store is attached.

        ``inflight`` is {engine: {member: running or queued sessions}}, as the Hub counts them.
        """
        with self.lock:
            doc = self._read()
            result = self._view(doc)
            if self.usage_store is not None:
                result["usage"] = self._usage(doc, inflight)
            return result

    def usage_view(self, inflight=None) -> dict:
        """Only the usage summaries the settings view carries ({} without a usage store)."""
        if self.usage_store is None:
            return {}
        with self.lock:
            return self._usage(self._read(), inflight)

    def _usage(self, doc, inflight) -> dict:
        """Read-only telemetry per engine and member: ids, counts, percentages and times only."""
        usage, store = {}, self.usage_store
        if store is None:
            return usage
        for engine in ENGINES:
            members = [DEFAULT_POOL_MEMBER] + [k for k, r in doc["accounts"].items() if r["engine"] == engine]
            counts = (inflight or {}).get(engine) if isinstance(inflight, dict) else None
            snapshot = store.snapshot_for_engine(engine, members, inflight=counts)
            usage[engine] = {m: {k: v for k, v in info.items() if k not in ("fresh_rate", "fresh_tokens")}
                             for m, info in snapshot.items()}
        return usage

    def _view(self, doc):
        """The settings view of an index document. Every account's status is read, so a planted
        link anywhere raises here; change() builds it before saving so a refusal persists nothing."""
        return {"accounts": [
            {"id": key, "name": row["name"], "engine": row["engine"], "status": self._status(key, row)}
            for key, row in doc["accounts"].items()
        ], "bindings": doc["bindings"], "pools": doc["pools"], "policies": doc["policies"],
            "weights": {engine: {m: doc["weights"][engine].get(m, DEFAULT_WEIGHT) for m in doc["pools"][engine]}
                        for engine in ENGINES}}

    def _watch(self, key, process, before):
        try:
            ok = process.wait() == 0
        except OSError:
            ok = False
        with self.lock:
            self.pending.pop(key, None)
            try:
                doc = self._read()
                row = doc["accounts"][key]
                after = _login_stamp(row["engine"], self.root / key)
                # Cancelling an unchanged, previously verified login keeps it usable.
                # A partially replaced login stays blocked, including after Hub restart.
                if after is not None and (ok or before == after):
                    row["verified"] = True
                    row.pop("failed", None)
                    self._save(doc)
            except (ValueError, OSError) as exc:
                # The row was saved as failed before the login started, so it stays blocked.
                logger.warning("Account login %s left blocked: %s", key, exc)

    def _prepare(self, engine, key):
        home = self.root / key
        if not home.is_absolute():
            raise ValueError("需要绝对路径的本机账号目录。")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        _ensure(self.root, _auth_path(engine, home).parent)
        for path in _login_files(engine, home):
            _plain(path)
        _plain(home / ("sessions" if engine == "codex" else AGY_HOME / "brain"))
        if engine == "codex":
            _plain(home / "app-server-control")
            _plain(home / "app-server-daemon")
        system = codex_home_dir() if engine == "codex" else Path.home()
        _sync(engine, home, system.resolve())
        return home

    def _eligible(self, doc, engine):
        """Pool members a pool pick may use now. A planted link raises, never skips."""
        return [m for m in doc["pools"][engine]
                if m == DEFAULT_POOL_MEMBER or self._status(m, doc["accounts"][m]) == "ready"]

    def _weighted(self, doc, engine):
        """Eligible members with a positive weight, in pool order, as (member, weight) pairs.

        Every member's status is still read first, so a tampered zero-weight member also fails closed.
        """
        weights = doc["weights"][engine]
        return [(m, w) for m in self._eligible(doc, engine) if (w := weights.get(m, DEFAULT_WEIGHT)) > 0]

    def _cooling(self, engine, members, model="") -> dict:
        """{member: cooldown} for the members whose quota is cooling down; {} without a usage store."""
        if self.usage_store is None or not members:
            return {}
        return self.usage_store.active_cooldowns(engine, members, model=model)

    @staticmethod
    def _cooldown_error(cooling: dict) -> ValueError:
        until = min(c["until_ts"] for c in cooling.values())
        local = time.localtime(until)
        when = time.strftime("%H:%M" if until - time.time() < 20 * 3600 else "%m-%d %H:%M", local)
        return ValueError(_COOLDOWN_ERROR.format(when=when))

    def _candidates(self, doc, engine, model=""):
        """Eligible pool members not cooling down, in pool order, and how many were cooling.

        Every member's status is read first, so a planted link fails closed even on a cooled member.
        An empty pool raises the pool error; a pool whose usable members all cool down raises the
        cooldown error with the earliest recovery time.
        """
        eligible = self._eligible(doc, engine)
        if not eligible:
            raise ValueError(_POOL_EMPTY_ERROR)
        cooling = self._cooling(engine, eligible, model=model)
        candidates = [m for m in eligible if m not in cooling]
        if not candidates:
            raise self._cooldown_error(cooling)
        return candidates, len(cooling)

    def _weighted_candidates(self, doc, engine, model=""):
        """Positive-weight eligible members not cooling down, as (member, weight) pairs, and the cooled count."""
        weighted = self._weighted(doc, engine)
        cooling = self._cooling(engine, [m for m, _ in weighted], model=model)
        candidates = [(m, w) for m, w in weighted if m not in cooling]
        if not candidates:
            if cooling:
                raise self._cooldown_error(cooling)
            raise ValueError(_WEIGHTED_EMPTY_ERROR)
        return candidates, len(cooling)

    def change(self, action, engine, *, account="", name="", model="", members=None, policy=None,
               member=None, weight=None):
        if (engine not in ENGINES or not all(isinstance(x, str) for x in (action, account, name, model))
                or (members is not None and action != "pool")
                or (policy is not None and (action != "policy" or not isinstance(policy, str)))
                or (weight is not None and action != "weight")
                or (member is not None and action not in ("weight", "clear_cooldown"))):
            raise ValueError("账号参数无效。")
        with self.lock:
            doc = self._read()
            rows = doc["accounts"]
            row = rows.get(account)
            if action not in ("add", "pool", "policy", "weight", "clear_cooldown") and not (
                    action == "bind" and not account):
                if row is None or row["engine"] != engine:
                    raise ValueError("找不到该引擎的账号。")
            if action in ("add", "rename"):
                name = name.strip()
                if not name or len(name) > 48 or not name.isprintable():
                    raise ValueError("请填写 1 至 48 个字符的账号名称。")
                if name in ("系统默认", "管理账号…", "读取账号…"):
                    raise ValueError("请选择与系统选项不同的名称。")
                if any((action == "add" or k != account) and r["engine"] == engine and r["name"].casefold() == name.casefold()
                       for k, r in rows.items()):
                    raise ValueError("该引擎已有同名账号。")
                if action == "add":
                    key = uuid.uuid4().hex[:20]
                    if key in rows or os.path.lexists(self.root / key):
                        raise ValueError("账号目录冲突，请重新添加。")
                    rows[key] = dict(engine=engine, name=name, enabled=True, verified=False)
                else:
                    row["name"] = name
            elif action == "bind":
                if not model or len(model) > 250 or not model.isprintable():
                    raise ValueError("模型名称无效。")
                if account:
                    if self._status(account, row) != "ready":
                        raise ValueError("请先完成该账号的登录。")
                    doc["bindings"][engine][model] = account
                else:
                    doc["bindings"][engine].pop(model, None)
                # One rule per model: a fixed account, or system default, replaces its pool policy.
                doc["policies"][engine].pop(model, None)
            elif action == "policy":
                policy = policy or ""
                if not _valid_model(model):
                    raise ValueError("模型名称无效。")
                if not policy:
                    doc["policies"][engine].pop(model, None)
                elif policy in POLICIES:
                    if policy == "weighted_random" and not self._weighted(doc, engine):
                        raise ValueError("请先在账号池中加入至少一个权重大于 0 的可用账号。")
                    elif not self._eligible(doc, engine):
                        raise ValueError("请先在账号池中加入至少一个可用账号。")
                    doc["policies"][engine][model] = policy
                    doc["bindings"][engine].pop(model, None)
                else:
                    raise ValueError("不支持的账号分配策略。")
            elif action == "pool":
                if (not isinstance(members, list) or len(members) > POOL_LIMIT
                        or not all(isinstance(m, str) for m in members) or len(set(members)) != len(members)):
                    raise ValueError("账号池成员无效。")
                current = doc["pools"][engine]
                for member in members:
                    if member == DEFAULT_POOL_MEMBER:
                        continue
                    if rows.get(member) is None or rows[member]["engine"] != engine:
                        raise ValueError("找不到该引擎的账号。")
                    # A paused member already in the pool keeps its place; only new ones must be ready.
                    if member not in current and self._status(member, rows[member]) != "ready":
                        raise ValueError("只有已登录的账号才能加入账号池。")
                if not members and doc["policies"][engine]:
                    raise ValueError("请先取消使用账号池策略的模型，再清空账号池。")
                doc["pools"][engine] = list(members)
                # Kept members keep their weight; a removed member's weight goes with it.
                doc["weights"][engine] = {m: w for m, w in doc["weights"][engine].items() if m in members}
            elif action == "weight":
                if (account or name or model or not isinstance(member, str) or not _valid_weight(weight)):
                    raise ValueError("账号权重无效，请填写 0 至 100 的整数。")
                if member not in doc["pools"][engine]:
                    raise ValueError("该账号不在账号池中。")
                doc["weights"][engine][member] = weight
            elif action == "clear_cooldown":
                # Ends one member's quota cooldown early. The index is read and every account's status
                # checked as for any change, but nothing in it is written.
                if account or name or model or not isinstance(member, str):
                    raise ValueError("账号参数无效。")
                if member != DEFAULT_POOL_MEMBER and (rows.get(member) is None or rows[member]["engine"] != engine):
                    raise ValueError("找不到该引擎的账号。")
                if self.usage_store is None:
                    raise ValueError("账号用量记录不可用。")
                result = self._view(doc)
                self.usage_store.clear_cooldown(engine, member)
                return result
            elif account in self.pending:
                raise ValueError("请先完成或取消已打开的登录。")
            elif action in ("disable", "enable"):
                if action == "disable" and account in doc["bindings"][engine].values():
                    raise ValueError("请先解除该账号的模型绑定。")
                row["enabled"] = action == "enable"
            elif action == "login":
                if not row["enabled"]:
                    raise ValueError("请先启用账号。")
                home = self._prepare(engine, account)
                before = _login_stamp(engine, home) if row["verified"] else None
                old = row.copy()
                # Fail closed even if Hub is restarted before the terminal exits.
                row.update(verified=False, failed=True)
                self._view(doc)  # A planted link elsewhere refuses before anything is written.
                self._save(doc)
                try:
                    process = self.launch_login(engine, home)
                except Exception:
                    rows[account] = old
                    self._save(doc)
                    raise
                self.pending[account] = process
                threading.Thread(target=self._watch, args=(account, process, before), daemon=True).start()
                return self._view(doc)
            else:
                raise ValueError("未知账号操作。")
            # Build the reply first: a refusal while reading any account leaves the index untouched.
            result = self._view(doc)
            self._save(doc)
            return result

    def lookup(self, engine, model):
        """The model's fixed account only; never consults or moves a pool."""
        if engine not in ENGINES:
            return ""
        with self.lock:
            return self._read()["bindings"][engine].get(model, "")

    def validate_selection(self, engine, model) -> None:
        """Pre-admission check that select() would succeed now, without moving the cursor."""
        if engine not in ENGINES:
            return
        with self.lock:
            doc = self._read()
            if doc["bindings"][engine].get(model):
                return
            policy = doc["policies"][engine].get(model)
            # Same checks as select(), never moving a cursor: an empty pool, a pool without a positive
            # weight, or one whose usable members all cool down refuses before admission.
            if policy in ("round_robin", "usage_balanced"):
                self._candidates(doc, engine, model)
            elif policy == "weighted_random":
                self._weighted_candidates(doc, engine, model)

    def select(self, engine, model, *, request_key: str = "", inflight=None) -> AccountSelection:
        """The account a newly admitted launch uses: fixed binding, then pool policy, then default.

        A fixed binding is used even while its account cools down: it never switches accounts on its
        own. Pool policies skip cooling members and fail closed when every usable member cools down.
        Only a round-robin pick (and a usage_balanced pick that falls back to it or breaks a tie with it)
        moves the persisted cursor; a weighted draw writes nothing. ``inflight`` is {member: running or
        queued sessions} for this engine. A repeated request_key returns its first pick unchanged, so a
        duplicate submit never counts, rolls or measures twice.
        """
        if engine not in ENGINES:
            return _DEFAULT_SELECTION
        with self.lock:
            # Read first: a corrupt index fails closed even for a replayed request.
            doc = self._read()
            cache_key = (engine, model, request_key)
            if request_key and cache_key in self._recent_selections:
                self._recent_selections.move_to_end(cache_key)
                return self._recent_selections[cache_key]
            key = doc["bindings"][engine].get(model, "")
            if key:
                return AccountSelection(key, "fixed", "model_binding", ROUTING_RULE_VERSION, key)
            policy = doc["policies"][engine].get(model)
            if policy == "weighted_random":
                return self._remember(cache_key, self._draw(doc, engine, model))
            if policy == "usage_balanced":
                return self._remember(cache_key, self._balance(doc, engine, inflight, model))
            if policy != "round_robin":
                return _DEFAULT_SELECTION
            pool = doc["pools"][engine]
            candidates, cooled = self._candidates(doc, engine, model)
            picked = self._rotate(doc, engine, candidates)
            return self._remember(cache_key, AccountSelection(
                "" if picked == DEFAULT_POOL_MEMBER else picked, "round_robin", "pool_round_robin",
                ROUTING_RULE_VERSION, picked, pool_size=len(pool), eligible_count=len(candidates),
                cooled_count=cooled))

    def _rotate(self, doc, engine, allowed) -> str:
        """The next member of ``allowed`` (pool order) after the cursor; moves and saves the cursor."""
        pool = doc["pools"][engine]
        cursor = doc["cursors"].get(engine) or {}
        last, index = cursor.get("last", ""), cursor.get("index", 0)
        if last in pool:
            # Continue after the previous pick, skipping paused members without losing their turn order.
            start = pool.index(last) + 1
            picked = next(m for i in range(len(pool)) if (m := pool[(start + i) % len(pool)]) in allowed)
        else:
            picked = allowed[index % len(allowed)]
        doc["cursors"][engine] = {"index": (pool.index(picked) + 1) % len(pool), "last": picked}
        self._save(doc)
        return picked

    def _balance(self, doc, engine, inflight, model="") -> AccountSelection:
        """usage_balanced: the least loaded candidate when every one has fresh data, else round-robin.

        Missing or stale data never reads as zero usage: one stale candidate sends the whole pick to the
        round-robin cursor, which also visits the unmeasured members so their telemetry heals.
        """
        pool = doc["pools"][engine]
        candidates, cooled = self._candidates(doc, engine, model)
        counts = inflight if isinstance(inflight, dict) else {}
        snapshot = None
        if self.usage_store is not None:
            snapshot = self.usage_store.snapshot_for_engine(engine, candidates, inflight=counts)
        loads, metric, stale = self._loads(engine, candidates, snapshot)
        if stale:
            picked = self._rotate(doc, engine, candidates)
            return AccountSelection(
                "" if picked == DEFAULT_POOL_MEMBER else picked, "usage_balanced", "usage_stale_fallback_rr",
                ROUTING_RULE_VERSION, picked, pool_size=len(pool), eligible_count=len(candidates),
                fallback_strategy="round_robin", stale_members=tuple(stale), cooled_count=cooled)
        best = min(loads.values())
        tied = [m for m in candidates if abs(loads[m] - best) <= _LOAD_TIE]
        picked = tied[0] if len(tied) == 1 else self._rotate(doc, engine, tied)
        return AccountSelection(
            "" if picked == DEFAULT_POOL_MEMBER else picked, "usage_balanced", "pool_usage_balanced",
            ROUTING_RULE_VERSION, picked, pool_size=len(pool), eligible_count=len(candidates),
            metric=metric, effective_load=round(loads[picked], 2),
            inflight=snapshot[picked]["inflight"] if snapshot else 0, cooled_count=cooled)

    @staticmethod
    def _loads(engine, candidates, snapshot):
        """({member: effective load}, metric, stale members). Stale members non-empty means no loads.

        Codex compares the bottleneck of its 5h/7d rate-limit windows plus a step per in-flight session.
        AGY compares the same percentages when every candidate has a fresh quota reading, else observed
        rolling-window tokens plus a conservative per-session estimate for each in-flight session.
        """
        if not snapshot:
            return {}, None, list(candidates)
        rate = engine == "codex" or all(snapshot[m]["fresh_rate"] for m in candidates)
        flag = "fresh_rate" if rate else "fresh_tokens"
        stale = [m for m in candidates if not snapshot[m][flag]]
        if stale:
            return {}, None, stale
        loads = {}
        for m in candidates:
            info = snapshot[m]
            if rate:
                peak = max(info["primary_used_pct"] or 0.0, info["secondary_used_pct"] or 0.0)
                loads[m] = peak + info["inflight"] * CODEX_INFLIGHT_PCT_STEP
            else:
                step = max(info["avg_session_tokens"], AGY_INFLIGHT_TOKEN_STEP)
                loads[m] = float(info["window_tokens"] + info["inflight"] * step)
        return loads, ("codex_rate_limit" if engine == "codex" else "rate_limit") if rate else "observed_tokens", []

    def _remember(self, cache_key, selection: AccountSelection) -> AccountSelection:
        if cache_key[2]:
            self._recent_selections[cache_key] = selection
            while len(self._recent_selections) > _RECENT_SELECTIONS:
                self._recent_selections.popitem(last=False)
        return selection

    def _draw(self, doc, engine, model="") -> AccountSelection:
        """One weighted draw over eligible positive-weight members not cooling down. Cursors stay put."""
        weighted, cooled = self._weighted_candidates(doc, engine, model)
        total = sum(w for _, w in weighted)
        if total <= 0:
            raise ValueError(_WEIGHTED_EMPTY_ERROR)
        pick = self._rng.random() * total
        # A stub returning 1.0 (or more) lands on the last member instead of falling off the end.
        chosen, chosen_weight = weighted[-1]
        upper = 0
        for member, weight in weighted:
            upper += weight
            if pick < upper:
                chosen, chosen_weight = member, weight
                break
        return AccountSelection(
            "" if chosen == DEFAULT_POOL_MEMBER else chosen, "weighted_random", "pool_weighted_random",
            ROUTING_RULE_VERSION, chosen, pool_size=len(doc["pools"][engine]), eligible_count=len(weighted),
            weight=chosen_weight, total_weight=total, cooled_count=cooled)

    def prepare(self, engine, key, args, env, ref=None, command=None):
        if not key:
            return
        with self.lock:
            row = self._read()["accounts"].get(key)
            if not row or row["engine"] != engine or self._status(key, row) != "ready":
                raise ValueError("会话绑定的账号不可用，已停止启动。请在设置中检查登录账号。")
            try:
                home = self._prepare(engine, key)
            except OSError:
                raise ValueError("无法同步系统配置到账号目录，已停止启动。") from None
            if ref:
                source = ref.get("brain_dir" if engine == "agy" else "rollout_path")
                root = home / AGY_HOME / "brain" if engine == "agy" else home / "sessions"
                if source and not path_inside(source, root):
                    raise ValueError("原会话记录不属于绑定账号，无法恢复。")
            protected = _env(engine, home)
            if engine == "agy":
                protected["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
            for name in list(env):
                if name.upper() in AUTH_ENV[engine] or (
                    name.upper() in protected and name.upper() in {
                        "CODEX_HOME", "USERPROFILE", AGY_FILE_MODE, "AGY_CLI_DISABLE_AUTO_UPDATE",
                    }
                ):
                    del env[name]
            for k, value in protected.items():
                env.setdefault(k, value)
            if engine == "agy":
                _validate_agy_args(args)
                if command is not None:
                    search_path = _session_path(env)
                    canonical = shutil.which("agy.exe", path=search_path)
                    resolved = (shutil.which(command, path=search_path)
                                if isinstance(command, str) and command.strip() else None)
                    try:
                        same_binary = (
                            bool(canonical and resolved)
                            and Path(canonical).is_absolute()
                            and Path(resolved).is_absolute()
                            and Path(resolved).samefile(canonical)
                        )
                    except OSError:
                        same_binary = False
                    if not same_binary:
                        raise ValueError("独立账号需要使用本机安装的 agy.exe。")
                    _check_agy(resolved, home)
                if args[:1] != ["--no-server"]:
                    args.insert(0, "--no-server")
            elif any(arg.split("=")[0] == "--remote" or "cli_auth_credentials_store" in arg for arg in args):
                raise ValueError("独立账号不能覆盖 Codex 后端或凭据库。")
