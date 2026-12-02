"""One approval request normalised into the subject it asks about (design §6.5, §8.1).

The gate used to judge a `command` string; what a prompt really asks about is one of seven
subjects - an exec, a file write / edit / read / delete, an MCP call, an eval, or something the
engine never exposed. This module turns the interaction the Hub already registered (its tool
name, `tool_input_json`, target path, command and source) into that subject, with the facts a
lane decision needs: which paths, whether the file already exists, whether the write lands in the
workspace or outside it, whether a script or an eval block hides dangerous calls, how much of it
was read from a native record.

It imports nothing from `session_manager` on purpose: `session_manager` imports this module, and
the engine adapters below only read the metadata contract `session_manager` already fills.

Nothing here decides anything. `approval_review_policy` owns the lanes; this module only says what
the request *is*, and everything it exposes is bounded and redacted for storage.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
import re
import shlex

from windows_paths import normalize_windows_tool_path, windows_path_key

SUBJECT_KINDS = ("exec", "file_write", "file_edit", "file_read", "file_delete",
                 "mcp_call", "eval", "other")
EFFECTS = ("read", "write", "delete", "execute", "network", "privilege", "unknown")
SCOPES = ("workspace", "extra_root", "engine_private", "outside", "protected", "system", "unknown")
REVERSIBLES = ("read", "create", "overwrite", "destructive", "remote", "unknown")
EVIDENCE_LEVELS = ("E0", "E1", "E2", "E3")
SOURCES = ("transcript", "trajectory", "hook", "rollout", "wire", "screen", "none")
FILE_KINDS = frozenset({"file_write", "file_edit", "file_read", "file_delete"})
NATIVE_SOURCES = frozenset({"transcript", "trajectory", "hook", "rollout", "wire"})

# The widest scope in a subject wins: a command that touches both the workspace and `C:\Windows`
# is judged by the system path, not by the workspace one.
_SCOPE_PRECEDENCE = ("protected", "system", "outside", "engine_private", "extra_root",
                    "workspace", "unknown")

# Names the Hub's own hard guard already refuses (design §6.3). A subject only has to report that
# its target is one of them; refusing is the gate's job.
PROTECTED_NAMES = frozenset({
    ".env", ".npmrc", ".netrc", "hub_state.db", "wait_inbox.db", "agent_profiles.json",
    "profiles.json", "approval_reviewer_secret.json", "id_rsa", "id_ed25519", "credentials",
})
PROTECTED_DIRS = frozenset({".git", ".agents", ".runtime_mcp_configs"})

_SYSTEM_SEGMENTS = ("windows", "system32", "syswow64", "program files", "program files (x86)")
_SYSTEM_POSIX = ("/etc/", "/usr/", "/bin/", "/sbin/", "/private/etc/", "/system/", "/library/")

_SCRIPT_SUFFIXES = (".py", ".pyw", ".js", ".mjs", ".cjs", ".ts", ".sh", ".ps1", ".bat", ".cmd",
                    ".rb", ".pl", ".lua", ".jar")
_LANGUAGE_BY_SUFFIX = {".py": "python", ".pyw": "python", ".js": "javascript", ".mjs": "javascript",
                       ".cjs": "javascript", ".ts": "typescript", ".sh": "bash", ".ps1": "powershell",
                       ".bat": "batch", ".cmd": "batch", ".rb": "ruby", ".pl": "perl", ".lua": "lua"}

_PROGRAM_ALIASES = {"py": "python", "python3": "python", "pythonw": "python", "nodejs": "node",
                    "pwsh": "powershell", "sh": "bash", "zsh": "bash"}

_EXEC_TOOLS = frozenset({"bash", "shell", "powershell", "pwsh", "localshell", "exec_command",
                         "run_command", "terminal", "cmd", "zsh", "sh", "execute", "run_shell"})

_FILE_TOOL_KINDS = {
    "write_file": "file_write", "create_file": "file_write", "writefile": "file_write",
    "write": "file_write", "create": "file_write", "save_file": "file_write",
    "edit_file": "file_edit", "editfile": "file_edit", "edit": "file_edit",
    "apply_patch": "file_edit", "patch_file": "file_edit", "notebookedit": "file_edit",
    "read_file": "file_read", "read_files": "file_read", "readfile": "file_read",
    "read": "file_read", "view": "file_read", "open_file": "file_read",
}
_AGY_PROMPT_KINDS = {"file_edit": "file_edit", "file_create": "file_write",
                     "file_access": "file_read", "file_read": "file_read"}

_DELETE_WORDS = ("delete", "del", "erase", "remove", "remove-item", "rm", "rd", "rmdir",
                 "rmtree", "rimraf", "unlink", "purge", "erase-item")
_NETWORK_WORDS = ("curl", "wget", "invoke-webrequest", "invoke-restmethod", "ssh", "scp", "rsync",
                  "ftp", "sftp", "nc", "netcat", "telnet", "pip", "npm", "pnpm", "yarn", "winget",
                  "choco", "scoop")

_MCP_DESTRUCTIVE_VERBS = ("delete", "remove", "drop", "purge", "destroy", "kill", "terminate",
                          "wipe", "reset", "truncate", "format", "uninstall")
_MCP_READ_PREFIXES = ("get_", "list_", "read_", "search_", "find_", "lookup_", "inspect_",
                      "status", "describe_", "show_", "view_", "fetch_")

_SCRATCH_BRAIN_RE = re.compile(r"(?:^|[\\/])brain[\\/][^\\/]+[\\/]scratch(?:[\\/]|$)", re.I)
_SCRATCH_ANTIGRAVITY_RE = re.compile(
    r"(?:^|[\\/])\.gemini[\\/][^\\/]+[\\/]brain[\\/][^\\/]+[\\/]scratch(?:[\\/]|$)", re.I)

_SENSITIVE_NAMES = frozenset({
    ".env", ".npmrc", ".netrc", "hub_state.db", "wait_inbox.db", "profiles.json",
    "agent_profiles.json", "approval_reviewer_secret.json", "credentials", "id_rsa", "id_ed25519",
    "known_hosts",
})
_SENSITIVE_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".db", ".kdbx", ".ppk", ".keystore", ".jks")
_SENSITIVE_WORDS = ("secret", "credential", "password", "passwd", "apikey", "api_key",
                    "access_key", "private_key", "token_key")

_REDACTED = "***"

# Credential shapes worth redacting before anything reaches a model or a database row. The order
# matters: a URL query is redacted first so `?token=...` never survives the assignment rule's `\b`.
_REDACT_PATTERNS = (
    (re.compile(r"(?i)([?&](?:key|token|secret|password|passwd|sig|signature|auth|apikey|"
                r"api_key|access_token|access_key)=)[^&\s\"'<>]+"), r"\1" + _REDACTED),
    (re.compile(r"(?i)\b(Authorization|Proxy-Authorization)(\s*[:=]\s*)"
                r"(?:[A-Za-z]+\s+)?[^\s\"',;]{4,}"), r"\1\2" + _REDACTED),
    (re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + _REDACTED),
    (re.compile(r"(?i)\b(api[_-]?key|apikey|token|secret|password|passwd|access[_-]?key|"
                r"client[_-]?secret|private[_-]?key)\b([\"']?)(\s*[:=]\s*)"
                r"(\"[^\"]{0,200}\"|'[^']{0,200}'|[^\s,;&\"'}\]]+)"), r"\1\2\3" + _REDACTED),
)

_EVAL_CHECKS = (
    ("subprocess", re.compile(r"\bsubprocess\b")),
    ("os.system", re.compile(r"\bos\.system\s*\(")),
    ("os.popen", re.compile(r"\bos\.popen\s*\(")),
    ("socket", re.compile(r"\bsocket\.|^\s*import\s+[^\n]*\bsocket\b|\bfrom\s+socket\s+import\b",
                          re.M)),
    ("network", re.compile(r"\b(requests|urllib|urllib2|httpx|aiohttp|ftplib|smtplib|paramiko|"
                           r"websocket|websockets)\.?\w*")),
    ("shutil.rmtree", re.compile(r"\bshutil\.rmtree\b")),
    ("credentials", re.compile(r"\bos\.environ\b|\bgetenv\s*\(|\bkeyring\b")),
    ("dynamic_exec", re.compile(r"\b(eval|exec|compile|__import__)\s*\(")),
    ("native_api", re.compile(r"\b(ctypes|winreg|_winapi)\b")),
    ("file_write", re.compile(r"\bopen\s*\([^)\n]*?['\"](?:w|a|x|w\+|a\+|r\+|wb|ab|xb|wb\+|ab\+)['\"]")),
)
_CREDENTIAL_WORDS_RE = re.compile(
    r"\b(api[_-]?key|apikey|token|secret|password|passwd|credential)s?\b", re.I)
# Credential files named as literals: an eval block (or a script it runs) that opens `.env`,
# `.npmrc`, an SSH private key or the hub's own databases is reading credentials even when it
# never mentions the word. `open('.env')` has no "credential" in it, so the words above miss it.
_CREDENTIAL_LITERAL_RE = re.compile(
    r"(?i)(?<![\\/\w.-])(?:\.env(?:\.(?:\w[\w.-]*))?|\.npmrc|\.netrc|_netrc|\.pypirc"
    r"|\.git-credentials|id_rsa|id_ed25519|known_hosts|hub_state\.db|wait_inbox\.db"
    r"|agent_profiles\.json|profiles\.json|approval_reviewer_secret\.json"
    r"|credentials(?:\.json)?|secrets\.json)(?![\\/\w.-])"
    r"|\.aws[\\/]+credentials|\.ssh[\\/]|\.gnupg[\\/]|\.kube[\\/]config"
)

_PREVIEW_LIMIT = 2000


@dataclass(frozen=True)
class Target:
    """One thing a subject names: a path, a program, an MCP server/tool, or a code block."""
    kind: str
    value: str
    scope: str = "unknown"
    exists: bool | None = None
    is_dir: bool | None = None
    is_link: bool = False

    def to_dict(self):
        return {"kind": self.kind, "value": self.value, "scope": self.scope,
                "exists": self.exists, "is_dir": self.is_dir, "is_link": self.is_link}


@dataclass(frozen=True)
class Subject:
    """A normalised approval subject; `to_dict` is the bounded, JSON-safe form."""
    kind: str
    engine: str
    tool: str
    cwd: str
    targets: tuple = ()
    effect: str = "unknown"
    scope: str = "unknown"
    reversible: str = "unknown"
    evidence: str = "E0"
    source: str = "none"
    sandbox_bypass: bool = False
    outside_roots: bool = False
    family: str = ""
    summary: str = ""
    content: dict = field(default_factory=dict, compare=False)

    def to_dict(self):
        return {
            "kind": self.kind, "engine": self.engine, "tool": self.tool, "cwd": self.cwd,
            "targets": [target.to_dict() for target in self.targets],
            "effect": self.effect, "scope": self.scope, "reversible": self.reversible,
            "evidence": self.evidence, "source": self.source,
            "sandbox_bypass": bool(self.sandbox_bypass),
            "outside_roots": bool(self.outside_roots),
            "family": self.family, "summary": self.summary,
            "content": _bounded_json(self.content),
        }


# ---- text handling -------------------------------------------------------------------------

def redact_preview(text, limit: int = _PREVIEW_LIMIT) -> str:
    """The text with credential shapes replaced by `***`, cut to `limit` characters."""
    value = text if isinstance(text, str) else str(text or "")
    for pattern, replacement in _REDACT_PATTERNS:
        value = pattern.sub(replacement, value)
    try:
        limit = max(0, int(limit))
    except (TypeError, ValueError):
        limit = _PREVIEW_LIMIT
    return value[:limit]


def _bounded_json(value, limit: int = 24000):
    """A JSON-safe copy of `value` no bigger than `limit` characters; `{}` if it cannot be one."""
    try:
        encoded = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return {}
    if len(encoded) > limit:
        return {"truncated": True, "size": len(encoded)}
    try:
        decoded = json.loads(encoded)
    except ValueError:
        return {}
    return decoded


def _mapping(raw):
    """`tool_input_json` as a dict: the engines hand it over as an object or as a JSON string."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("{") and text.endswith("}"):
            try:
                value = json.loads(text)
            except ValueError:
                return {}
            if isinstance(value, dict):
                return value
    return {}


def _arg(args, *names):
    """A tool argument by any of its spellings (agy `Path`, claude `file_path`, omp `path`)."""
    if not isinstance(args, dict):
        return None
    for name in names:
        if name in args:
            return args[name]
    lowered = {str(key).lower(): value for key, value in args.items()}
    for name in names:
        key = name.lower()
        if key in lowered:
            return lowered[key]
    return None


def _as_text(value) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "\n".join(str(item) for item in value)
    return str(value)


def _argv(command: str):
    """A rough argv of a command line, keeping Windows backslashes (`posix=False`)."""
    if not command:
        return []
    try:
        tokens = shlex.split(command, posix=False)
    except ValueError:
        tokens = command.split()
    return [token[1:-1] if len(token) >= 2 and token[0] == token[-1] == '"' else token
            for token in tokens]


def _program_of(command: str) -> str:
    argv = _argv(command)
    if not argv:
        return ""
    raw = os.path.basename(argv[0].strip('"').strip("'")).casefold()
    if raw.endswith(".exe"):
        raw = raw[:-4]
    return _PROGRAM_ALIASES.get(raw, raw)


# ---- eval / script scanning ----------------------------------------------------------------

def scan_eval_code(code, language: str = "python") -> dict:
    """Facts about a block of code: hash, size, redacted preview and the calls worth a look."""
    text = _as_text(code)
    dangerous = []
    for name, pattern in _EVAL_CHECKS:
        if pattern.search(text):
            dangerous.append(name)
    return {
        "code_hash": hashlib.sha256(text.encode("utf-8", "replace")).hexdigest(),
        "language": str(language or "python"),
        "line_count": len(text.splitlines()),
        "char_count": len(text),
        "preview": redact_preview(text, _PREVIEW_LIMIT),
        "dangerous_calls": tuple(dangerous),
        "touches_credentials": bool(_CREDENTIAL_WORDS_RE.search(text)
                                    or _CREDENTIAL_LITERAL_RE.search(text)
                                    or "credentials" in dangerous),
    }


def _language_of(path: str, default: str = "python") -> str:
    return _LANGUAGE_BY_SUFFIX.get(os.path.splitext(str(path or ""))[1].casefold(), default)


def scan_script_file(path, allowed_roots=()) -> dict | None:
    """The first 2KB of a regular file inside the allowed roots, or None when it is not one.

    The file is never followed through a link and never read past the first block; an empty
    `allowed_roots` means the caller has no roots to enforce (the gate passes the workspace).
    """
    if not isinstance(path, str) or not path.strip():
        return None
    candidate = normalize_windows_tool_path(str(path).strip())
    try:
        real = os.path.abspath(candidate)
        if os.path.islink(real) or not os.path.isfile(real):
            return None
        if allowed_roots:
            key = windows_path_key(real)
            roots = [str(root).strip() for root in allowed_roots if str(root or "").strip()]
            if not any(_within(key, windows_path_key(os.path.abspath(root)) if root else "")
                       for root in roots):
                return None
        size = os.path.getsize(real)
        with open(real, "rb") as handle:
            chunk = handle.read(2048)
    except OSError:
        return None
    text = chunk.decode("utf-8", "replace")
    scan = scan_eval_code(text, _language_of(real))
    return {
        "path": real,
        "size_bytes": int(size),
        "preview": scan["preview"],
        "dangerous_calls": scan["dangerous_calls"],
        "touches_credentials": scan["touches_credentials"],
        "code_hash": scan["code_hash"],
    }


# ---- paths ---------------------------------------------------------------------------------

def _sensitive_name(name: str) -> bool:
    lowered = str(name or "").strip().casefold()
    if not lowered:
        return False
    if lowered in _SENSITIVE_NAMES or lowered.startswith(".env."):
        return True
    if lowered.endswith(_SENSITIVE_SUFFIXES):
        return True
    if lowered.endswith(("secret.json", "credentials.json", "secrets.json")):
        return True
    return any(word in lowered for word in _SENSITIVE_WORDS)


def is_engine_private_scratch(path, engine_private_roots=()) -> bool:
    """Whether this path is engine scratch (`brain/<id>/scratch/` or an explicit private root).

    A sensitive name is never scratch, whatever directory it sits in: `.env`, a key file, a
    database or a credentials JSON that happens to land under a scratch root is still a
    credential, not a disposable debugging script.
    """
    if not isinstance(path, str) or not path.strip():
        return False
    text = str(path).strip()
    name = os.path.basename(text.replace("/", "\\").rstrip("\\"))
    if _sensitive_name(name):
        return False
    if _SCRATCH_ANTIGRAVITY_RE.search(text) or _SCRATCH_BRAIN_RE.search(text):
        return True
    if not engine_private_roots:
        return False
    key = windows_path_key(text)
    for root in engine_private_roots:
        root_key = windows_path_key(str(root or ""))
        if root_key and _within(key, root_key) and key != root_key:
            return True
    return False


def _within(key: str, root_key: str) -> bool:
    if not key or not root_key:
        return False
    root_key = root_key.rstrip("/")
    return key == root_key or key.startswith(root_key + "/")


def _is_protected_path(path: str) -> bool:
    parts = [part for part in re.split(r"[\\/]+", str(path or "").casefold()) if part]
    if not parts:
        return False
    if any(part in PROTECTED_DIRS for part in parts[:-1]):
        return True
    return _sensitive_name(parts[-1])


def _is_system_path(key: str) -> bool:
    text = str(key or "")
    if text.startswith("/"):
        return any(text.startswith(marker) for marker in _SYSTEM_POSIX)
    parts = [part for part in text.split("/") if part]
    if len(parts) <= 1:
        return True  # a bare drive letter is the root of a volume
    if len(parts) >= 2 and parts[0].endswith(":"):
        return parts[1] in _SYSTEM_SEGMENTS
    return False


def _abs_path(value, cwd: str) -> str:
    text = normalize_windows_tool_path(str(value or "").strip())
    if not text:
        return ""
    try:
        text = os.path.expanduser(text)
        if not os.path.isabs(text) and cwd:
            text = os.path.join(str(cwd), text)
        return os.path.normpath(text)
    except (OSError, ValueError):
        return text


class _ScopeJudge:
    """Classifies a path against the cwd, the extra roots and the engine's private roots."""

    def __init__(self, cwd, extra_roots, engine_private_roots, forbidden=()):
        self.cwd = str(cwd or "")
        self.extra = tuple(str(root) for root in (extra_roots or ()) if str(root or "").strip())
        self.private = tuple(str(root) for root in (engine_private_roots or ())
                             if str(root or "").strip())
        self.forbidden = tuple(str(root) for root in (forbidden or ())
                               if str(root or "").strip())

    def absolute(self, value):
        return _abs_path(value, self.cwd)

    def scope_of(self, value) -> str:
        absolute = self.absolute(value)
        if not absolute:
            return "unknown"
        key = windows_path_key(absolute)
        if _is_protected_path(absolute):
            return "protected"
        if any(_within(key, windows_path_key(os.path.abspath(root)))
               for root in self.forbidden if root):
            return "protected"
        if is_engine_private_scratch(absolute, self.private):
            return "engine_private"
        if _is_system_path(key):
            return "system"
        if self.cwd and _within(key, windows_path_key(os.path.abspath(self.cwd))):
            return "workspace"
        if any(_within(key, windows_path_key(os.path.abspath(root))) for root in self.extra):
            return "extra_root"
        return "outside"

    def target(self, value, kind: str = "path") -> Target:
        """A path target with the file facts the lane needs (existence, directory, link)."""
        absolute = self.absolute(value)
        if not absolute:
            return Target(kind, str(value or ""), "unknown")
        scope = self.scope_of(absolute)
        exists = is_dir = None
        link = False
        try:
            link = os.path.islink(absolute)
            exists = os.path.exists(absolute)
            is_dir = os.path.isdir(absolute)
        except OSError:
            pass
        return Target(kind, absolute, scope, exists, is_dir, link)


def _worst_scope(scopes) -> str:
    for scope in _SCOPE_PRECEDENCE:
        if scope in scopes:
            return scope
    return "unknown"


# ---- MCP ------------------------------------------------------------------------------------

def _annotation_flag(annotations, name: str):
    """`readOnlyHint` / `destructiveHint`, whether nested under `annotations` or not."""
    if not isinstance(annotations, dict):
        return None
    for bucket in (annotations, annotations.get("annotations")):
        if isinstance(bucket, dict) and type(bucket.get(name)) is bool:
            return bucket[name]
    return None


def _mentions_destructive(tool: str) -> bool:
    name = str(tool or "").strip().casefold()
    return any(re.search(rf"(?:^|[_\-.]){verb}(?:$|[_\-. ])", name) for verb in _MCP_DESTRUCTIVE_VERBS)


def mcp_name_hint(tool) -> str:
    """What the tool's own name suggests - never a verdict, only a hint for the model."""
    name = str(tool or "").strip().casefold()
    if _mentions_destructive(name):
        return "destructive_like"
    if name.startswith(_MCP_READ_PREFIXES) or name.endswith(("_info", "_status", "_list")):
        return "read_like"
    return "mutating_like"


def classify_mcp_risk(server, tool, annotations=None) -> str:
    """`read_only`, `destructive`, `mutating` or `unknown` from hints and the tool's name.

    Only an explicit annotation makes a tool read-only. A read-like name without one is `unknown`
    on purpose: the design forbids letting a name pattern alone auto-approve a call.
    """
    destructive = _annotation_flag(annotations, "destructiveHint")
    read_only = _annotation_flag(annotations, "readOnlyHint")
    if destructive is True:
        return "destructive"
    if read_only is True:
        return "read_only"
    if _mentions_destructive(tool):
        return "destructive"
    if read_only is False:
        return "mutating"
    return "unknown"


def classify_mcp_risk_detail(server, tool, annotations=None) -> dict:
    """The risk plus the name hint and the annotation flags, as one JSON-safe record."""
    return {
        "server": str(server or ""),
        "tool": str(tool or ""),
        "risk": classify_mcp_risk(server, tool, annotations),
        "name_hint": mcp_name_hint(tool),
        "destructive_hint": _annotation_flag(annotations, "destructiveHint"),
        "read_only_hint": _annotation_flag(annotations, "readOnlyHint"),
    }


# ---- family ---------------------------------------------------------------------------------

def family_key(subject: Subject) -> str:
    """A stable key that names this class of subject without any volatile content hash."""
    kind = subject.kind
    content = subject.content or {}
    if kind == "eval":
        return f"eval|{content.get('language') or 'python'}"
    if kind == "mcp_call":
        server = str(content.get("mcp_server") or "").strip().casefold()
        tool = str(content.get("mcp_tool") or "").strip().casefold()
        return f"mcp_call|{server}|{tool}"
    if kind == "exec":
        program = str(content.get("program") or "").strip().casefold()
        script = str(content.get("script") or "").strip().casefold()
        return "exec|" + program + (f"|{script}" if script else "")
    if kind in FILE_KINDS:
        paths = [target for target in subject.targets if target.kind == "path"]
        leaf = windows_path_key(paths[0].value) if paths else ""
        return f"{kind}|{subject.scope}|{leaf}"
    return f"other|{subject.scope}"


# ---- adapters -------------------------------------------------------------------------------

def _tool_name(meta: dict, inter: dict) -> str:
    for key in ("tool", "transcript_tool", "tool_name", "claude_tool"):
        value = str(meta.get(key) or "").strip()
        if value:
            return value
    title = str(inter.get("title") or "")
    match = re.search(r"\(([^()]+)\)\s*$", title)
    return match.group(1).strip() if match else ""


def _source_of(inter: dict, meta: dict) -> str:
    explicit = str(meta.get("command_source") or "").strip().casefold()
    if explicit in SOURCES:
        return explicit
    hint = str(inter.get("source") or "").strip().casefold()
    for name in ("trajectory", "transcript", "rollout", "wire", "hook"):
        if name in hint:
            return name
    if "screen" in hint or hint.endswith("_detector"):
        return "screen"
    return "none"


def _mcp_identity(engine: str, tool: str, meta: dict, args: dict):
    server = str(meta.get("mcp_server") or "").strip()
    tool_name = str(meta.get("mcp_tool") or "").strip()
    if not server:
        server = str(_arg(args, "ServerName", "server", "server_name") or "").strip()
    if not tool_name:
        tool_name = str(_arg(args, "ToolName", "tool", "tool_name") or "").strip()
    if not server and str(tool or "").startswith("mcp__"):
        parts = str(tool).split("__")
        if len(parts) >= 3:
            server, tool_name = parts[1], "__".join(parts[2:])
    if not server and str(tool or "").startswith("mcp_"):
        parts = str(tool).split("_", 2)
        if len(parts) == 3:
            server, tool_name = parts[1], parts[2]
    return server, tool_name


def _script_reference(argv, cwd: str):
    """The first argv token that names a local script file, and its absolute path."""
    for token in argv[1:6]:
        if token.startswith("-"):
            continue
        suffix = os.path.splitext(token)[1].casefold()
        if suffix in _SCRIPT_SUFFIXES:
            return os.path.basename(token), _abs_path(token, cwd)
    return "", ""


def _exec_flags(command: str) -> tuple[bool, bool]:
    lowered = str(command or "").casefold()
    network = any(re.search(rf"(?:^|[^a-z0-9]){re.escape(word)}(?:[^a-z0-9]|$)", lowered)
                  for word in _NETWORK_WORDS) or bool(re.search(r"\bgit\s+push\b", lowered))
    delete = any(re.search(rf"(?:^|[^a-z0-9]){re.escape(word)}(?:[^a-z0-9]|$)", lowered)
                 for word in _DELETE_WORDS)
    return network, delete


# A shell redirect names a path the command writes to (or reads from) without putting it in argv:
# `echo x > C:\Windows\System32\evil.dll` has no operand that looks like a path. Every form counts
# (`>`, `>>`, `2>`, `2>&1` excluded, `<`), anywhere in the line, because the target can sit after
# any number of arguments.
_REDIRECT_RE = re.compile(r"(?:[0-9]*(?:>>|>\||>|<))\s*([^\s|&;<>()]+)")


def _redirect_targets(command: str):
    """The paths a command redirects to or from, in the order they appear."""
    targets = []
    for match in _REDIRECT_RE.finditer(str(command or "")):
        value = match.group(1).strip().strip('"').strip("'")
        if value and value not in ("&1", "&2", "/dev/null", "nul", "NUL"):
            targets.append(value)
    return targets


def _evidence(source: str, *, complete: bool, identity: bool, has_text: bool) -> str:
    """E3: a native record, complete text and a bound identity; E1: screen text only; E0: nothing."""
    native = source in NATIVE_SOURCES
    if native:
        return "E3" if complete and identity else "E2"
    if source == "screen":
        return "E1" if has_text else "E0"
    return "E0"


def _shorten(text, limit: int) -> str:
    value = str(text or "").replace("\n", " ").strip()
    return value if len(value) <= limit else value[:limit - 1] + "…"


def subject_from_interaction(engine, inter, cwd, extra_roots=(), engine_private_roots=(),
                             mcp_annotations=None, forbidden=()) -> Subject:
    """The subject one registered interaction asks about, from the metadata the Hub already has.

    `engine` names the adapter family (agy / omp / doubao / claude / codex / kimi); `inter` is the
    pending interaction (its `kind`, `title`, `prompt`, `source` and `metadata`); `cwd` is the
    worker's working directory. Nothing is read from disk except the 2KB of a script the command
    names, and only inside the workspace.
    """
    interaction = inter if isinstance(inter, dict) else {}
    meta = interaction.get("metadata") if isinstance(interaction.get("metadata"), dict) else {}
    engine_name = str(engine or interaction.get("engine") or "").strip().casefold()
    judge = _ScopeJudge(cwd, extra_roots, engine_private_roots, forbidden)
    tool = _tool_name(meta, interaction)
    args = _mapping(meta.get("tool_input_json"))
    command = (str(meta.get("command") or "").strip()
               or str(_arg(args, "command", "CommandLine", "cmd") or "").strip())
    source = _source_of(interaction, meta)
    truncated = bool(meta.get("command_truncated"))
    controls = bool(meta.get("command_has_controls"))
    bypass = bool(meta.get("sandbox_bypass")) or bool(_arg(args, "BypassSandbox"))
    prompt_kind = str(meta.get("approval_prompt_kind") or "").strip().casefold()
    tool_key = str(tool or "").strip().casefold()
    opaque = bool(meta.get("opaque_command"))
    request_kind = str(interaction.get("kind") or "").strip()

    def make(kind, *, targets=(), effect="unknown", reversible="unknown", content=None,
             identity=False, complete=True, has_text=True, tool_name=None):
        content = dict(content or {})
        complete = bool(complete) and not truncated and not controls
        evidence = _evidence(source, complete=complete, identity=identity, has_text=has_text)
        if opaque and kind == "other":
            evidence = "E0"
        target_scopes = [target.scope for target in targets if target.scope != "unknown"]
        scope = _worst_scope(target_scopes) if target_scopes else "unknown"
        outside = any(target.scope in ("outside", "system") for target in targets)
        summary = _subject_summary(kind, tool_name if tool_name is not None else tool, targets,
                                  scope, content)
        subject = Subject(kind=kind, engine=engine_name, tool=str(tool or ""), cwd=str(cwd or ""),
                          targets=tuple(targets), effect=effect, scope=scope,
                          reversible=reversible, evidence=evidence, source=source,
                          sandbox_bypass=bypass, outside_roots=outside, content=content,
                          summary=summary)
        return Subject(**{**subject.__dict__, "family": family_key(subject)})

    # ---- MCP calls (agy `call_mcp_tool`, claude `mcp__srv__tool`, generic MCP events) --------
    server, mcp_tool = _mcp_identity(engine_name, tool, meta, args)
    if server or mcp_tool or tool_key == "call_mcp_tool" or tool_key.startswith(("mcp_", "mcp__")):
        annotations = mcp_annotations
        if annotations is None:
            annotations = meta.get("mcp_annotations")
        detail = classify_mcp_risk_detail(server, mcp_tool, annotations)
        arguments = _arg(args, "Arguments", "arguments", "args", "input")
        if isinstance(arguments, (dict, list)):
            arguments_text = json.dumps(arguments, ensure_ascii=False)
        elif arguments is not None:
            arguments_text = _as_text(arguments)
        else:
            arguments_text = json.dumps(args, ensure_ascii=False) if args else ""
        arguments_preview = redact_preview(arguments_text, 600)
        targets = (Target("mcp_tool", f"{server}/{mcp_tool}" if server or mcp_tool else tool,
                          "unknown"),)
        effect = {"read_only": "read", "destructive": "delete"}.get(detail["risk"], "network")
        reversible = "destructive" if detail["risk"] == "destructive" else "remote"
        return make("mcp_call", targets=targets, effect=effect, reversible=reversible,
                    content={"mcp_server": server, "mcp_tool": mcp_tool,
                             "mcp_risk": detail["risk"], "mcp_name_hint": detail["name_hint"],
                             "mcp_read_only_hint": detail["read_only_hint"],
                             "mcp_destructive_hint": detail["destructive_hint"],
                             "arguments_preview": arguments_preview,
                             "tool_summary": str(meta.get("tool_summary") or "")[:240]},
                    identity=bool(server and mcp_tool) and bool(meta.get("call_id")),
                    complete=not truncated)

    # ---- eval blocks (omp assistant `toolCall.arguments.code`) ----------------------------
    code = _arg(args, "code", "expression", "source_code")
    is_eval = tool_key == "eval" or (tool_key in ("execute_python", "code_interpreter")
                                     and code is not None)
    if is_eval:
        language = str(_arg(args, "language", "lang") or "python")
        scan = scan_eval_code(_as_text(code), language)
        targets = (Target("code", scan["code_hash"], "unknown"),)
        complete = scan["char_count"] > 0 and not oversized(scan["preview"])
        return make("eval", targets=targets, effect="execute",
                    reversible="destructive" if "shutil.rmtree" in scan["dangerous_calls"]
                    else "unknown",
                    content={"language": scan["language"], "code_hash": scan["code_hash"],
                             "line_count": scan["line_count"], "char_count": scan["char_count"],
                             "eval_scan": {"preview": scan["preview"],
                                           "dangerous_calls": list(scan["dangerous_calls"]),
                                           "touches_credentials": scan["touches_credentials"]}},
                    identity=bool(meta.get("call_id")), complete=complete, has_text=True)

    # ---- file subjects (agy write/edit/read prompts, claude Write/Edit/Read, codex patch) ----
    file_kind = _FILE_TOOL_KINDS.get(tool_key) or _AGY_PROMPT_KINDS.get(prompt_kind)
    path_value = str(_arg(args, "Path", "path", "file_path", "TargetFile", "target_path",
                          "filename") or "").strip()
    if not path_value:
        path_value = str(meta.get("target_path") or meta.get("screen_path") or "").strip()
    if file_kind:
        return _file_subject(make, judge, file_kind, path_value, args, meta, tool)
    if path_value and tool_key and any(word in tool_key for word in ("delete", "remove")):
        return _file_subject(make, judge, "file_delete", path_value, args, meta, tool)

    # ---- exec ----------------------------------------------------------------------------
    shellish = (tool_key in _EXEC_TOOLS or tool_key.endswith(("_shell", "_command"))
                or bool(_arg(args, "command", "CommandLine", "cmd")) or bool(command))
    if shellish or (request_kind == "approval_request" and command and not file_kind
                    and not (server or mcp_tool)):
        argv = _argv(command)
        program = _program_of(command)
        script, script_path = _script_reference(argv, str(cwd or ""))
        network, delete = _exec_flags(command)
        script_scan = None
        if script_path:
            roots = (str(cwd or ""),) + tuple(str(root) for root in (extra_roots or ()))
            script_scan = scan_script_file(script_path, roots)
        path_targets = []
        seen = set()
        # Every operand is a candidate, not just the first few: a path that sits past `argv[8]`
        # (`echo a b c d e f g h > C:\Windows\System32\evil.dll`) still leaves the roots. Redirect
        # targets are added because the shell never puts them in argv at all (P1-6).
        candidates = list(argv[1:]) + _redirect_targets(command)
        for token in candidates:
            if token.startswith("-") or (token and token[0] in ("|", "&", ";")):
                continue
            if not re.search(r"[\\/]", token) and os.path.splitext(token)[1].casefold() not in _SCRIPT_SUFFIXES:
                continue
            target = judge.target(token)
            key = windows_path_key(target.value)
            if not key or key in seen:
                continue
            seen.add(key)
            path_targets.append(target)
        # Bound the snapshot, never at the cost of the fact that matters: a target outside the
        # roots is kept ahead of in-workspace operands, so a long command cannot push the one
        # escaping path out of the gate's view.
        risky = [target for target in path_targets
                 if target.scope not in ("workspace", "extra_root")]
        others = [target for target in path_targets if target not in risky]
        ordered = (risky + others)[:8]
        targets = ([Target("program", program, "unknown")] if program else []) + ordered
        reversible = "destructive" if delete else ("remote" if network else "unknown")
        effect = "network" if network and not delete else ("delete" if delete else "execute")
        content = {"program": program, "argv": [token for token in argv[:8]],
                   "raw": redact_preview(command, 600), "network": network, "delete": delete,
                   "script": script or None,
                   "truncated": truncated,
                   "script_scan": script_scan,
                   "command_source": source}
        return make("exec", targets=targets, effect=effect, reversible=reversible,
                    content=content, identity=bool(meta.get("call_id")),
                    complete=bool(command) and not oversized(command),
                    has_text=bool(command))

    # ---- nothing the engine exposed: only a summary ---------------------------------------
    title = str(interaction.get("title") or "").strip()
    prompt = str(interaction.get("prompt") or "").strip()
    return make("other", targets=(), effect="unknown", reversible="unknown",
                content={"title": _shorten(title, 240), "prompt_preview": redact_preview(prompt, 600),
                         "opaque": opaque, "has_command": bool(command)},
                identity=False, complete=False, has_text=bool(title or prompt))


def oversized(value, limit: int = 65536) -> bool:
    try:
        return len(str(value)) > limit
    except Exception:
        return True


def _file_subject(make, judge, kind: str, path_value: str, args: dict, meta: dict, tool: str):
    paths = [path_value]
    extra_paths = _arg(args, "paths", "Paths", "files")
    if isinstance(extra_paths, (list, tuple)):
        paths.extend(str(item) for item in extra_paths if str(item or "").strip())
    targets = [judge.target(path) for path in paths if str(path or "").strip()]
    primary = targets[0] if targets else Target("path", str(path_value or ""), "unknown")
    content = {"target_path": primary.value, "path_key": windows_path_key(primary.value),
               "exists": primary.exists, "is_dir": primary.is_dir, "is_link": primary.is_link,
               "screen_path": str(meta.get("screen_path") or "") or None}
    effect = {"file_read": "read", "file_delete": "delete"}.get(kind, "write")
    reversible = {"file_read": "read", "file_delete": "destructive"}.get(
        kind, "overwrite" if primary.exists else "create")
    if kind == "file_write":
        body = _arg(args, "Content", "content", "new_string", "text", "data")
        content["content_preview"] = redact_preview(_as_text(body), 600)
        content["bytes_written"] = len(_as_text(body).encode("utf-8", "replace")) if body is not None else None
        content["overwrite"] = bool(primary.exists)
        content["diff_preview"] = _diff_preview(None, _as_text(body))
    elif kind == "file_edit":
        old = _as_text(_arg(args, "Target", "old_string", "target", "search", "old_text"))
        new = _as_text(_arg(args, "Replacement", "new_string", "replacement", "replace", "new_text"))
        content["target_preview"] = redact_preview(old, 600)
        content["replacement_preview"] = redact_preview(new, 600)
        content["diff_preview"] = _diff_preview(old, new)
        content["overwrite"] = bool(primary.exists)
    elif kind == "file_delete":
        content["recursive"] = bool(_arg(args, "recursive", "Recursive", "recurse"))
        content["paths"] = [target.value for target in targets]
    elif kind == "file_read":
        content["paths"] = [target.value for target in targets]
    return make(kind, targets=targets, effect=effect, reversible=reversible, content=content,
                identity=_path_identity(primary, meta),
                complete=True, has_text=bool(primary.value))


def _path_identity(primary: Target, meta: dict) -> bool:
    """A file prompt is identified when it names a path and the screen agrees with the record."""
    if not primary.value:
        return False
    screen = str(meta.get("screen_path") or "").strip()
    target = str(meta.get("target_path") or "").strip()
    if screen and target and windows_path_key(screen) != windows_path_key(target):
        return False
    return True


def _diff_preview(old: str | None, new: str) -> str:
    """A bounded `- old / + new` preview; never the whole file."""
    lines = []
    if old:
        lines.extend("- " + line for line in old.splitlines()[:8])
    if new:
        lines.extend("+ " + line for line in new.splitlines()[:8])
    return redact_preview("\n".join(lines), 600)


def _subject_summary(kind: str, tool, targets, scope: str, content: dict) -> str:
    primary = targets[0].value if targets else ""
    if kind == "exec":
        program = content.get("program") or "?"
        detail = content.get("raw") or ""
        return _shorten(f"exec {program} in {scope}: {detail}", 240)
    if kind == "mcp_call":
        return _shorten(f"MCP {content.get('mcp_server') or '?'}/"
                        f"{content.get('mcp_tool') or '?'} ({content.get('mcp_risk')})", 240)
    if kind == "eval":
        return _shorten(f"eval {content.get('language')}: {content.get('line_count')} lines, "
                        f"{len(content.get('eval_scan', {}).get('dangerous_calls') or [])} risky calls",
                        240)
    if kind in FILE_KINDS:
        name = os.path.basename(primary.replace("\\", "/")) if primary else "?"
        state = "dir" if content.get("is_dir") else ("overwrite" if content.get("overwrite") else "create")
        return _shorten(f"{kind} {name} in {scope} ({state})", 240)
    return _shorten(f"{kind} on {content.get('title') or tool or 'an unexplained request'}", 240)
