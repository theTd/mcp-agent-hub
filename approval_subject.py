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
from pathlib import Path
import re
import shlex

from approval_assets import PROTECTED_CLASSES, classify, classify_spellings, direction_of, strictest_asset
from windows_paths import (display_path_matches, is_display_truncated, lexical_under,
                           normalize_windows_tool_path, resolve_approval_path, windows_path_key)

SUBJECT_KINDS = ("exec", "file_write", "file_edit", "file_read", "file_delete",
                 "mcp_call", "eval", "other")
EFFECTS = ("read", "write", "delete", "execute", "network", "privilege", "unknown")
SCOPES = ("workspace", "extra_root", "engine_private", "outside", "protected", "system", "unknown",
          "unresolved")
REVERSIBLES = ("read", "create", "overwrite", "destructive", "remote", "unknown")
EVIDENCE_LEVELS = ("E0", "E1", "E2", "E3")
SOURCES = ("transcript", "trajectory", "hook", "rollout", "wire", "screen", "none")
FILE_KINDS = frozenset({"file_write", "file_edit", "file_read", "file_delete"})
NATIVE_SOURCES = frozenset({"transcript", "trajectory", "hook", "rollout", "wire"})

# The widest scope in a subject wins: a command that touches both the workspace and `C:\Windows`
# is judged by the system path, not by the workspace one.
_SCOPE_PRECEDENCE = ("protected", "unresolved", "system", "outside", "engine_private", "extra_root",
                    "workspace", "unknown")

# Names the Hub's own hard guard already refuses (design §6.3). A subject only has to report that
# its target is one of them; refusing is the gate's job.
_SENSITIVE_NAMES = frozenset({
    ".env", ".npmrc", ".netrc", "hub_state.db", "wait_inbox.db", "profiles.json",
    "agent_profiles.json", "approval_reviewer_secret.json", "credentials", "id_rsa", "id_ed25519",
    "known_hosts",
})

_SYSTEM_SEGMENTS = ("windows", "system32", "syswow64", "program files", "program files (x86)")
_SYSTEM_POSIX = ("/etc/", "/usr/", "/bin/", "/sbin/", "/private/etc/", "/system/", "/library/")

SCRIPT_SUFFIXES = (".py", ".pyw", ".js", ".mjs", ".cjs", ".ts", ".sh", ".ps1", ".bat", ".cmd",
                    ".rb", ".pl", ".lua", ".jar")
_LANGUAGE_BY_SUFFIX = {".py": "python", ".pyw": "python", ".js": "javascript", ".mjs": "javascript",
                       ".cjs": "javascript", ".ts": "typescript", ".sh": "bash", ".ps1": "powershell",
                       ".bat": "batch", ".cmd": "batch", ".rb": "ruby", ".pl": "perl", ".lua": "lua"}

# An `eval` tool's `language` argument arrives in several spellings: omp's own `eval` takes `py` /
# `js`, a prompt or payload may say `python3`, `Python` or `JavaScript`. The subject's identity is
# written in one spelling so a parent's permit or forbid reaches the same language however the
# engine spelled it (audit P2-5).
EVAL_LANGUAGE_ALIASES = {"py": "python", "python": "python", "python3": "python",
                         "js": "javascript", "javascript": "javascript",
                         "ts": "typescript", "typescript": "typescript"}
PYTHON_EVAL_LANGUAGE = "python"


def canonical_eval_language(value, default: str = PYTHON_EVAL_LANGUAGE) -> str:
    """The canonical spelling of an eval block's language (`py` / `python3` -> `python`)."""
    text = str(value or "").strip().casefold()
    return EVAL_LANGUAGE_ALIASES.get(text, text or default)


def canonical_family(family) -> str:
    """A subject family - from a subject or a stored principle row - with its language canonical.

    Rows written before the aliases were normalised hold `eval|py` while a new subject says
    `eval|python`; both name the same family, so both sides go through this before they compare.
    """
    text = str(family or "").strip()
    kind, sep, rest = text.partition("|")
    return f"eval|{canonical_eval_language(rest)}" if sep and kind == "eval" else text


def family_spellings(family) -> tuple:
    """Every spelling a stored row for this family may hold (`eval|py` beside `eval|python`).

    A parent's answer replaces the older one for the same family, and rows written before the
    spellings were canonicalised are still in the database. Revoking only the canonical one would
    leave a legacy forbid standing after the parent approved the family again.
    """
    family = canonical_family(family)
    kind, sep, language = family.partition("|")
    if not sep or kind != "eval":
        return (family,)
    spellings = tuple(f"eval|{spelling}" for spelling, target in EVAL_LANGUAGE_ALIASES.items()
                      if target == language)
    return spellings or (family,)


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
    "read": "file_read", "view": "file_read", "open_file": "file_read", "list_dir": "file_read",
    "read_multiple_files": "file_read", "delete_file": "file_delete", "delete_files": "file_delete",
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
    direction: str = ""
    raw_path: str = ""
    link_boundary: str = ""

    def to_dict(self):
        return {"kind": self.kind, "value": self.value, "scope": self.scope,
                "exists": self.exists, "is_dir": self.is_dir, "is_link": self.is_link,
                "direction": self.direction}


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
    # The asset class of the primary target (`approval_assets.classify`) and the stable
    # `kind|class` key a parent principle is recorded and matched against. `family` names the
    # exact thing (it carries a path key); `class_key` names the class of thing, which is what a
    # permit's scope is written for.
    asset_class: str = "work"
    class_key: str = ""
    execution_cwd: str = ""
    argv: tuple = ()
    script_path: str = ""
    content: dict = field(default_factory=dict, compare=False)

    def to_dict(self):
        paths = [target for target in self.targets if target.kind == "path"]
        other = [target for target in self.targets if target.kind != "path"]
        return {
            "kind": self.kind, "engine": self.engine, "tool": self.tool, "cwd": self.cwd,
            "targets": [target.to_dict() for target in (*other, *paths[:8])],
            "effect": self.effect, "scope": self.scope, "reversible": self.reversible,
            "evidence": self.evidence, "source": self.source,
            "sandbox_bypass": bool(self.sandbox_bypass),
            "outside_roots": bool(self.outside_roots),
            "family": self.family, "asset_class": self.asset_class, "class_key": self.class_key,
            "summary": self.summary,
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
    return [token[1:-1] if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'" else token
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


def scan_script_file(path, allowed_roots=(), *, asset_roots=None, allow_resolved_alias=False) -> dict | None:
    """The first 2KB of a regular file inside the allowed roots, or None when it is not one.

    Open the resolved file and verify its identity before reading the first block.
    An empty `allowed_roots` leaves containment to the caller's asset checks.
    """
    if not isinstance(path, str) or not path.strip():
        return None
    candidate = normalize_windows_tool_path(str(path).strip())
    try:
        real, linked = resolve_approval_path(candidate)
        if ((linked and not allow_resolved_alias)
                or classify(candidate, asset_roots) in PROTECTED_CLASSES
                or classify(real, asset_roots) in PROTECTED_CLASSES or not real.is_file()):
            return None
        if allowed_roots:
            # Containment is a filesystem fact, not a prefix of two spellings: a script reached
            # through a junction lies inside its root even when the drawn names differ.
            roots = [str(root).strip() for root in allowed_roots if str(root or "").strip()]
            if not any(lexical_under(real, resolve_approval_path(root)[0]) for root in roots):
                return None
        expected = real.stat()
        if expected.st_nlink > 1:
            return None
        with open(real, "rb") as handle:
            info = os.fstat(handle.fileno())
            if ((info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino)
                    or info.st_nlink > 1 or classify(real, asset_roots) in PROTECTED_CLASSES):
                return None
            chunk = handle.read(2048)
    except (OSError, ValueError, RuntimeError):
        return None
    text = chunk.decode("utf-8", "replace")
    scan = scan_eval_code(text, _language_of(real))
    return {
        "path": str(real),
        "size_bytes": int(info.st_size),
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
    credential, not a disposable debugging script. `brain/<id>/scratch` and
    `brain/<id>/.system_generated` are told apart by `approval_assets`, in one place.
    """
    if not isinstance(path, str) or not path.strip():
        return False
    text = str(path).strip()
    name = os.path.basename(text.replace("/", "\\").rstrip("\\"))
    if _sensitive_name(name):
        return False
    roots = {"engine_private": tuple(engine_private_roots or ())}
    return classify(text, roots) == "engine_scratch"


def _is_protected_path(path: str, roots=None) -> bool:
    return classify(path, roots) in PROTECTED_CLASSES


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
    """Classifies a path against the cwd, the extra roots and the engine's private roots.

    Scope uses canonical containment. Link boundaries additionally consider which roots the
    original path enters and whether resolution increases the asset's protection.
    """

    def __init__(self, cwd, extra_roots, engine_private_roots, forbidden=()):
        self.cwd = str(cwd or "")
        self.extra = tuple(str(root) for root in (extra_roots or ()) if str(root or "").strip())
        self.private = tuple(str(root) for root in (engine_private_roots or ())
                             if str(root or "").strip())
        self.forbidden = tuple(str(root) for root in (forbidden or ())
                               if str(root or "").strip())
        self.roots = {
            "workspace": tuple(root for root in (self.cwd, *self.extra) if root),
            "engine_private": self.private,
            "forbidden": self.forbidden,
        }

    def absolute(self, value):
        return _abs_path(value, self.cwd)

    def asset_class(self, value) -> str:
        absolute = self.absolute(value)
        return classify(absolute or value, self.roots)

    def scope_of(self, absolute, resolved) -> str:
        asset = self.asset_class(absolute)
        if asset in PROTECTED_CLASSES:
            return "protected"
        if resolved is None:
            return "unresolved"
        if any(_is_system_path(windows_path_key(path)) for path in (absolute, resolved)):
            return "system"
        if self._inside(resolved, self.cwd):
            return "workspace"
        if any(self._inside(resolved, root) for root in self.extra):
            return "extra_root"
        if asset == "engine_scratch" and classify(resolved, self.roots) == "engine_scratch":
            return "engine_private"
        return "outside"

    @staticmethod
    def _inside(resolved, root):
        if not root:
            return False
        try:
            base, _ = resolve_approval_path(root)
        except (OSError, ValueError, RuntimeError):
            return False
        return base.is_dir() and lexical_under(resolved, base)

    def _link_boundary(self, absolute, resolved, scope):
        roots = []
        for root in (*self.roots["workspace"], *self.private):
            try:
                base, _ = resolve_approval_path(root)
            except (OSError, ValueError, RuntimeError):
                if lexical_under(absolute, root):
                    raise
                continue
            roots.append((root, base))

        path = Path(absolute)
        entered = set()
        # Resolve each prefix so that a later junction back into a root cannot hide an exit.
        for prefix in (*reversed(path.parents), path):
            canonical = resolved if prefix == path else resolve_approval_path(prefix)[0]
            entered.update(base for root, base in roots
                           if lexical_under(prefix, root) or lexical_under(canonical, base))
            if any(not lexical_under(canonical, base) for base in entered):
                return "a symlink or junction leaves a declared root"

        lexical_asset, resolved_asset = classify_spellings(absolute, resolved, self.roots)
        if (lexical_asset != resolved_asset
                and (resolved_asset == "engine_code" or resolved_asset in PROTECTED_CLASSES)
                and strictest_asset((lexical_asset, resolved_asset)) == resolved_asset):
            return "a symlink or junction resolves to a more protected asset"
        if scope == "outside" and (lexical_asset, resolved_asset) != ("engine_code", "engine_code"):
            return "a symlink or junction leaves the session's roots"
        return ""

    def target(self, value, kind: str = "path", direction: str = "", *, cwd=None) -> Target:
        """A path target with the file facts the lane needs (existence, directory, link)."""
        absolute = _abs_path(value, self.cwd if cwd is None else cwd)
        if not absolute:
            return Target(kind, str(value or ""), "unknown")
        resolved = None
        exists = is_dir = None
        link = False
        try:
            resolved, link = resolve_approval_path(absolute)
            exists = resolved.exists()
            is_dir = resolved.is_dir()
        except (OSError, ValueError, RuntimeError):
            pass
        scope = self.scope_of(absolute, resolved)
        boundary = ""
        if link:
            try:
                boundary = self._link_boundary(absolute, resolved, scope)
            except (OSError, ValueError, RuntimeError):
                boundary = "link containment could not be established"
        return Target(kind, absolute, scope, exists, is_dir, link, direction, str(value), boundary)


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
        return f"eval|{canonical_eval_language(content.get('language'))}"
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


def class_key(subject: Subject) -> str:
    """The class of thing this subject asks about: what a permit's scope is written for.

    Unlike `family_key`, nothing here is a path spelling: `file_read|work` stays the same when a
    workspace is renamed, relocated or reached through a junction, and `exec|python` stays the same
    for a different script of the same program.
    """
    kind = subject.kind
    content = subject.content or {}
    if kind == "eval":
        return f"eval|{canonical_eval_language(content.get('language'))}"
    if kind == "mcp_call":
        server = str(content.get("mcp_server") or "").strip().casefold()
        tool = str(content.get("mcp_tool") or "").strip().casefold()
        return f"mcp_call|{server}|{tool}"
    if kind == "exec":
        return f"exec|{str(content.get('program') or '').strip().casefold()}"
    if kind in FILE_KINDS:
        return f"{kind}|{subject.asset_class}"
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
    if engine == "codex" and meta.get("codex_prompt") == "mcp":
        return str(meta.get("server") or "").strip(), str(meta.get("tool") or "").strip()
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
    for token in argv:
        if token.startswith("-"):
            continue
        suffix = os.path.splitext(token)[1].casefold()
        if suffix in SCRIPT_SUFFIXES:
            return os.path.basename(token), _abs_path(token, cwd)
    return "", ""


def _exec_flags(command: str) -> tuple[bool, bool]:
    lowered = str(command or "").casefold()
    network = any(re.search(rf"(?:^|[^a-z0-9]){re.escape(word)}(?:[^a-z0-9]|$)", lowered)
                  for word in _NETWORK_WORDS) or bool(re.search(r"\bgit\s+push\b", lowered))
    delete = any(re.search(rf"(?:^|[^a-z0-9]){re.escape(word)}(?:[^a-z0-9]|$)", lowered)
                 for word in _DELETE_WORDS)
    return network, delete


_SHELL_WORD = re.compile(r"""[0-9]*(?:>>|>\||>|<)(?:&[0-9]+)?|[;&|()]|"""
                         r"""(?:"[^"]*"|'[^']*'|[^\s"';&|<>()])+""")


def shell_words(text):
    """Keep quoted spaces and metacharacters inside their original word."""
    for match in _SHELL_WORD.finditer(str(text or "")):
        raw = match[0]
        yield raw, re.sub(r""""([^"]*)"|'([^']*)'""",
                          lambda quoted: quoted[1] if quoted[1] is not None else quoted[2], raw)


def execution_directory(cwd, meta, args):
    """Use the native execution directory, rejecting conflicting or relative declarations."""
    candidates = [meta.get("execution_cwd")]
    candidates.extend(value for name, value in args.items()
                      if str(name).casefold().replace("_", "") in
                      {"cwd", "workdir", "workingdirectory", "workingdir", "directory"})
    declared = [value for value in candidates if value not in (None, "")]
    if any(not isinstance(value, str) or not os.path.isabs(value) for value in declared):
        return ""
    if len({windows_path_key(value) for value in declared}) > 1:
        return ""
    return str(declared[0] if declared else cwd or "")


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
                             mcp_annotations=None, forbidden=(), shell_operands=None) -> Subject:
    """The subject one registered interaction asks about, from the metadata the Hub already has.

    `engine` names the adapter family (agy / omp / doubao / claude / codex / kimi); `inter` is the
    pending interaction (its `kind`, `title`, `prompt`, `source` and `metadata`); `cwd` is the
    worker's working directory. Path metadata is inspected without opening file contents.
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
    run_dir = execution_directory(cwd, meta, args)

    def make(kind, *, targets=(), effect="unknown", reversible="unknown", content=None,
             identity=False, complete=True, has_text=True, tool_name=None, argv=(), script_path=""):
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
        paths = [target.value for target in targets
                 if target.kind == "path" and str(target.value or "").strip()]
        asset = strictest_asset(classify(path if os.path.isabs(path) else judge.absolute(path),
                                         judge.roots) for path in paths)
        subject = Subject(kind=kind, engine=engine_name, tool=str(tool or ""), cwd=str(cwd or ""),
                          targets=tuple(targets), effect=effect, scope=scope,
                          reversible=reversible, evidence=evidence, source=source,
                          sandbox_bypass=bypass, outside_roots=outside, content=content,
                          summary=summary, asset_class=asset, execution_cwd=run_dir,
                          argv=tuple(argv), script_path=script_path)
        subject = Subject(**{**subject.__dict__, "family": family_key(subject),
                             "class_key": class_key(subject)})
        return subject

    # ---- MCP calls (agy `call_mcp_tool`, claude `mcp__srv__tool`, generic MCP events) --------
    server, mcp_tool = _mcp_identity(engine_name, tool, meta, args)
    codex_selector = engine_name == "codex" and meta.get("codex_prompt") == "mcp"
    if codex_selector or server or mcp_tool or tool_key == "call_mcp_tool" or tool_key.startswith(("mcp_", "mcp__")):
        annotations = mcp_annotations
        if annotations is None:
            annotations = meta.get("mcp_annotations")
        detail = classify_mcp_risk_detail(server, mcp_tool, annotations)
        arguments = meta.get("arguments") if codex_selector else _arg(args, "Arguments", "arguments", "args", "input")
        if isinstance(arguments, (dict, list)):
            arguments_text = json.dumps(arguments, ensure_ascii=False)
        elif arguments is not None:
            arguments_text = _as_text(arguments)
        else:
            arguments_text = json.dumps(args, ensure_ascii=False) if args else ""
        arguments_preview = redact_preview(arguments_text, 600)
        name = "/".join(part for part in (server, mcp_tool) if part) or tool
        targets = (Target("mcp_tool", name, "unknown"),)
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
        if engine_name == "omp" and tool_key == "eval":
            # omp's `eval` is JavaScript unless its arguments say otherwise; the default is spelled
            # out so the subject (and every principle written for it) names the language it ran.
            language = canonical_eval_language(args.get("language"), "javascript")
        else:
            language = canonical_eval_language(_arg(args, "language", "lang"), "python")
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
    # Record first: the recorded call's own argument is a real operand. The prompt's display
    # spelling is only used when the record is missing, and never when it was cut at the box's
    # edge (`…`/`...`): a head is not a path, and `_escape_problem` must not judge one.
    recorded_path = str(_arg(args, "Path", "file_path", "FilePath", "TargetFile", "target_file",
                             "target_path", "filename", "NotebookPath") or "").strip()
    path_value = recorded_path
    if not path_value:
        path_value = str(meta.get("target_path") or "").strip()
    if not path_value:
        display = str(meta.get("screen_path") or "").strip()
        if display and meta.get("screen_path_truncated") is not True \
                and not is_display_truncated(display):
            path_value = display
    if file_kind:
        return _file_subject(make, judge, file_kind, path_value, args, meta, recorded_path)
    if path_value and tool_key and any(word in tool_key for word in ("delete", "remove")):
        return _file_subject(make, judge, "file_delete", path_value, args, meta, recorded_path)

    # ---- exec ----------------------------------------------------------------------------
    shellish = (tool_key in _EXEC_TOOLS or tool_key.endswith(("_shell", "_command"))
                or bool(_arg(args, "command", "CommandLine", "cmd")) or bool(command))
    if shellish or (request_kind == "approval_request" and command and not file_kind
                    and not (server or mcp_tool)):
        argv = _argv(command)
        program = _program_of(command)
        script, script_path = _script_reference(argv, run_dir)
        network, delete = _exec_flags(command)
        operands = shell_operands(command, tool_key) if shell_operands else ()
        path_targets = []
        seen = set()
        if not shell_operands:
            operands = ((token, "delete" if delete else "exec") for token in argv[1:]
                        if re.search(r"[\\/]", token)
                        or os.path.splitext(token)[1].casefold() in SCRIPT_SUFFIXES)
        for token, direction in operands:
            if re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*://", token):
                continue
            target = judge.target(token, direction=direction, cwd=run_dir)
            key = (windows_path_key(target.value), direction)
            if not key or key in seen:
                continue
            seen.add(key)
            path_targets.append(target)
        path_targets.sort(key=lambda target: target.scope in ("workspace", "extra_root"))
        targets = ([Target("program", program, "unknown")] if program else []) + path_targets
        reversible = "destructive" if delete else ("remote" if network else "unknown")
        effect = "network" if network and not delete else ("delete" if delete else "execute")
        content = {"program": program, "argv": [token for token in argv[:8]],
                   "raw": redact_preview(command, 600), "network": network, "delete": delete,
                   "script": script or None,
                   "truncated": truncated,
                   "command_source": source}
        return make("exec", targets=targets, effect=effect, reversible=reversible,
                    content=content, identity=bool(meta.get("call_id")),
                    complete=bool(command) and not oversized(command),
                    has_text=bool(command), argv=argv, script_path=script_path)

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


def _file_subject(make, judge, kind: str, path_value: str, args: dict, meta: dict, recorded_path: str):
    paths = [path_value]
    extra_paths = _arg(args, "paths", "Paths", "files")
    if isinstance(extra_paths, (list, tuple)):
        paths.extend(str(item) for item in extra_paths if str(item or "").strip())
    # A relative spelling is ambiguous: the prompt's cwd and the worker's cwd need not be the same,
    # so the subject records it as an unclassified path (`_file_lane` sends that to the parent).
    targets = []
    for path in paths:
        text = str(path or "").strip()
        if not text:
            continue
        candidate = normalize_windows_tool_path(text)
        if os.path.isabs(candidate) or candidate.startswith("~"):
            targets.append(judge.target(text, direction=direction_of(kind)))
        else:
            targets.append(Target("path", text, "unknown"))
    primary = targets[0] if targets else Target("path", str(path_value or ""), "unknown")
    content = {"target_path": primary.value, "path_key": windows_path_key(primary.value),
               "exists": primary.exists, "is_dir": primary.is_dir, "is_link": primary.is_link,
               "screen_path": str(meta.get("screen_path") or "") or None,
               "screen_path_head": meta.get("screen_path_head")}
    effect = {"file_read": "read", "file_delete": "delete"}.get(kind, "write")
    reversible = {"file_read": "read", "file_delete": "destructive"}.get(
        kind, "overwrite" if primary.exists else "create")
    if kind == "file_write":
        body = _arg(args, "Content", "content", "new_string", "text", "data")
        content["bytes_written"] = len(_as_text(body).encode("utf-8", "replace")) if body is not None else None
        content["overwrite"] = bool(primary.exists)
    elif kind == "file_edit":
        content["overwrite"] = bool(primary.exists)
    elif kind == "file_delete":
        content["recursive"] = bool(_arg(args, "recursive", "Recursive", "recurse"))
        content["paths"] = [target.value for target in targets[:8]]
    elif kind == "file_read":
        content["paths"] = [target.value for target in targets[:8]]
    return make(kind, targets=targets, effect=effect, reversible=reversible, content=content,
                identity=len(targets) == 1 and _path_identity(primary, meta, recorded_path),
                complete=True, has_text=bool(primary.value))


def _path_identity(primary: Target, meta: dict, recorded_path: str) -> bool:
    """A file prompt is identified when it names a path and the screen agrees with the record."""
    if not primary.value:
        return False
    screen = str(meta.get("screen_path") or "").strip()
    return bool(meta.get("call_id") and recorded_path and os.path.isabs(primary.value)
                and not meta.get("screen_path_truncated") and not is_display_truncated(screen)
                and display_path_matches(screen, recorded_path))


def file_change_preview(kind, raw_args):
    """Build previews from the recorded edit only once its paths have cleared L0."""
    args = _mapping(raw_args)
    if kind == "file_write":
        body = _as_text(_arg(args, "Content", "new_string", "text", "data"))
        return {"content_preview": redact_preview(body, 600), "diff_preview": _diff_preview(None, body)}
    old = _as_text(_arg(args, "Target", "old_string", "search", "old_text"))
    new = _as_text(_arg(args, "Replacement", "new_string", "replace", "new_text"))
    return {"target_preview": redact_preview(old, 600), "replacement_preview": redact_preview(new, 600),
            "diff_preview": _diff_preview(old, new)}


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
        name = primary or "?"
        return _shorten(f"MCP {name} ({content.get('mcp_risk')})", 240)
    if kind == "eval":
        return _shorten(f"eval {content.get('language')}: {content.get('line_count')} lines, "
                        f"{len(content.get('eval_scan', {}).get('dangerous_calls') or [])} risky calls",
                        240)
    if kind in FILE_KINDS:
        name = os.path.basename(primary.replace("\\", "/")) if primary else "?"
        state = "dir" if content.get("is_dir") else ("overwrite" if content.get("overwrite") else "create")
        return _shorten(f"{kind} {name} in {scope} ({state})", 240)
    return _shorten(f"{kind} on {content.get('title') or tool or 'an unexplained request'}", 240)
