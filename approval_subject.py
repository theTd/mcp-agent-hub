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

import ast
import builtins
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import unicodedata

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
    delete = _DELETE_WORD_RE.search(lowered) is not None and not inert_delete_mentions(command)
    return network, delete


# ---- delete words that are only data -------------------------------------------------------
#
# `_exec_flags` flags a command as a delete when a delete word appears anywhere in its text, so
# `rg "rm -rf" src` or `python -c "print('rm -rf')"` used to reach the parent as an unproven
# mutation. `inert_delete_mentions` clears that flag only when it can *prove* every mention is
# data. It never tries to recognise every way to run a delete (an unknown wrapper - `xargs`,
# `find -exec`, `timeout`, `env -S`, a planted script - would slip past such a list); it is an
# allowlist of what cannot run anything, and every doubt keeps the delete flag.
#
# What the proof covers is the text of the command. What the program names resolve to (a shell
# function or alias defined earlier in a persistent shell, PATH, a planted `json.py` next to an
# inline `import json`, RIPGREP_CONFIG_PATH) is the same for the command with no delete word in it,
# and is the concern of whatever approved changing that environment.
_DELETE_WORD_RE = re.compile(
    "(?:^|[^a-z0-9])(?:" + "|".join(re.escape(word) for word in _DELETE_WORDS) + ")(?:[^a-z0-9]|$)",
    re.I)
# Programs that never execute their arguments: a delete word among them is a search pattern or
# text to print. `cd`/`pwd`/`ls` only make the common `cd x && rg ...` shapes count. `printf` is
# absent: bash's `printf -v NAME` assigns a variable (PROMPT_COMMAND, BASH_ENV, PATH).
_DATA_PROGRAMS = frozenset({"rg", "grep", "egrep", "fgrep", "findstr", "select-string", "sls",
                            "echo", "write-output", "write-host", "cat", "head", "tail", "wc",
                            "cd", "pwd", "ls"})
# Options that make a data program run another program: rg's `--pre COMMAND` runs a preprocessor
# on every file it searches, `-z` / `--search-zip` runs decompressors, and `--hostname-bin COMMAND`
# runs a program for hyperlinks. A long option is refused when its name is a prefix of one of these
# or extends one (abbreviations, `--pre-glob`); a short-option bundle containing `z` is refused.
_DATA_PROGRAM_EXEC_OPTIONS = {"rg": ("--pre", "--search-zip", "--hostname-bin")}
_DATA_PROGRAM_EXEC_SHORT = {"rg": "z"}
_PYTHON_PROGRAMS = frozenset({"python", "python3", "py"})
_PYTHON_SAFE_FLAG = re.compile(r"-[BIEsSuq]+|-3(?:\.[0-9]+)?(?:-(?:32|64))?\Z")
# The shells' own quoting: PowerShell also takes the typographic quotes as quotes, so a command
# using them cannot be segmented the same way by every shell.
_TYPOGRAPHIC_QUOTES = "\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f"
# Unicode classes no command needs and some shell or terminal reads differently: controls, format
# characters (bidi overrides, zero-width joiners), surrogates, private use, unassigned, and the
# line and paragraph separators.
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def _shell_segments_for(command: str, single_quotes: bool):
    """(segments, spans): segments of words, each word a list of (char, quoted) pairs, and for each
    segment the (start, end) offsets in `command` from its first word's first character to its
    last word's last; None when anything in the text could run, expand or re-split a part of it in
    some shell.

    `single_quotes=False` reads the text as cmd.exe and the C runtime's argv parser do (a `'` is
    an ordinary character); `True` as bash and PowerShell do. Rejected everywhere:

    - a backtick (bash substitution, PowerShell escape), `$` outside single quotes (expansion,
      `$(...)`), `%` (cmd expansion), two `!` (cmd delayed expansion), a line break, a control,
      format or other hidden character, and a typographic quote;
    - any non-ASCII character outside quotes: PowerShell splits words on Unicode spaces (NBSP,
      U+3000) and reads Unicode dashes as `-`, bash and cmd do neither;
    - an unquoted backslash (bash drops it, PowerShell and cmd keep it: `rg --\\pre=rm` is
      `--pre=rm` to bash only) and a backslash before a quote, a backslash or a metacharacter
      inside quotes (the C runtime's `\\"` and bash's escapes);
    - a quote that opens anywhere but at the start of a word, or closes anywhere but at its end:
      `""` inside "..." is an escaped quote to PowerShell and the C runtime but two quotes to bash,
      `''` inside '...' is one quote to PowerShell, and `a"b"` / `"a"b` are joined differently;
    - an empty quoted word (`""`, `''`): Windows PowerShell 5.1 drops it from a native command
      line, so `python -c "" "CODE"` runs CODE;
    - a `"` inside '...': bash and PowerShell read it as text, cmd.exe as a quote that hides the
      `&` / `|` after it, so the two readings would split in different places;
    - in the cmd reading, an unquoted `;`: cmd.exe does not split there (`rg a ; python -c x` is
      one `rg` with `;`, `python`, `-c`, `x` as arguments), bash and PowerShell do;
    - unquoted `( ) { } < > ^ @ # * ? [ ] ,` (subshells, script blocks, redirects, cmd escapes,
      splatting, comments, globs that could expand to a file named `--pre=rm`, PowerShell's array
      comma that passes `src,--pre=rm` as two arguments), PowerShell's
      `--%` stop-parsing token, and an unclosed quote.
    """
    if (any(ch in command for ch in "`%\n\r" + _TYPOGRAPHIC_QUOTES)
            or command.count("!") >= 2
            or any(ch != "\t" and unicodedata.category(ch) in _HIDDEN_CATEGORIES for ch in command)):
        return None
    segments, spans, words, word = [], [], [], []
    start = end = None  # the current segment's span
    quote = None
    i = 0
    while i < len(command):
        ch = command[i]
        nxt = command[i + 1] if i + 1 < len(command) else ""
        if quote is not None:
            if ch == quote:
                if nxt and nxt not in " \t;&|":
                    return None  # `""`, `''` or a quote glued to more text
                if word == [("", True)]:
                    return None  # an empty argument: Windows PowerShell 5.1 drops it
                quote = None
                end = i + 1
            elif quote == "'" and ch == '"':
                return None  # a quote to cmd.exe, text to bash and PowerShell
            elif quote == '"' and ch == "$" and single_quotes:
                return None
            elif ch == "\\" and (not nxt or nxt in "\"'\\$"):
                return None
            else:
                word.append((ch, True))
            i += 1
            continue
        if not ch.isascii():
            return None
        if ch == "$" and single_quotes:
            return None  # bash / PowerShell expansion; cmd.exe has no `$`
        if ch == "\\":
            return None
        if ch == '"' or ch == "'" and single_quotes:
            if word:
                return None  # a quote in the middle of a word
            quote = ch
            word.append(("", True))  # marks the word as quoted; an empty one is refused above
            if start is None:
                start = i
            i += 1
            continue
        if ch in "(){}<>^@#*?[],":
            return None
        if ch == ";" and not single_quotes:
            return None  # cmd.exe passes `;` on as an argument; bash and PowerShell split there
        if ch in " \t;&|":
            if word:
                words.append(word)
                word = []
            if ch in ";&|":
                if words:
                    segments.append(words)
                    spans.append((start, end))
                words = []
                start = None
            i += 1
            continue
        word.append((ch, False))
        if start is None:
            start = i
        end = i + 1
        i += 1
    if quote is not None:
        return None
    if word:
        words.append(word)
    if words:
        segments.append(words)
        spans.append((start, end))
    if any(_word_text(item) == "--%" for segment in segments for item in segment):
        return None
    return segments, spans


def _word_text(word) -> str:
    return "".join(ch for ch, _ in word)


# ---- inline Python: a structural allowlist ------------------------------------------------------
#
# A token denylist (`os`, `exec`, dunders, ...) cannot hold: Python reaches code from a string
# through generator frames (`g.gi_frame.f_builtins`), stdlib re-exports (`glob.operator`),
# `str.format` field paths, NFKC-folded identifiers (`ｅｘｅｃ` is `exec`), and writes files through
# any function that accepts an open file. So the code is parsed, and every node, name, call and
# attribute must be on the lists below, and every name bound before it is used (a module-level name
# that is not bound yet is looked up in the builtins); anything else - a definition, a lambda, a
# generator, a `with`, an unknown attribute, an unknown function - keeps the delete flag.
# Operators only; `**` and `<<` are left out (a one-token way to exhaust memory).
_PY_OPERATORS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.BitAnd,
                 ast.BitOr, ast.BitXor, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
                 ast.In, ast.NotIn, ast.Is, ast.IsNot, ast.And, ast.Or, ast.Not, ast.USub,
                 ast.UAdd, ast.Invert)
# Builtins that compute on their arguments and touch nothing else. Absent on purpose: open, eval,
# exec, compile, getattr, setattr, delattr, globals, locals, vars, dir, type, object, super,
# input, breakpoint, help, format, memoryview, __import__, exit, quit.
_PY_BUILTINS = frozenset({
    "print", "len", "str", "repr", "ascii", "int", "float", "bool", "list", "tuple", "dict",
    "set", "frozenset", "sorted", "reversed", "enumerate", "zip", "range", "sum", "min", "max",
    "any", "all", "abs", "round", "chr", "ord", "hex", "bin", "oct", "isinstance", "map",
    "filter", "None", "True", "False",
})
# Importable modules and, for each, the only functions (called) and constants (read) it may use.
# A module name may appear only as `module.function(...)` or `module.CONSTANT`: it cannot be
# stored, passed or walked (`glob.operator`, `re.enum`, `json.codecs` are all unreachable).
_PY_MODULE_FUNCTIONS = {
    "re": {"search", "match", "fullmatch", "findall", "finditer", "sub", "subn", "split",
           "compile", "escape"},
    "json": {"dumps", "loads"},
    "math": {"floor", "ceil", "sqrt", "log", "log2", "log10", "fabs", "gcd", "isclose", "trunc"},
    "itertools": {"islice", "chain", "groupby", "product", "permutations", "combinations",
                  "accumulate", "zip_longest"},
    "hashlib": {"sha256", "sha1", "md5", "sha512", "sha224", "sha384", "blake2b", "blake2s"},
    "difflib": {"unified_diff", "ndiff", "context_diff", "get_close_matches"},
    "textwrap": {"dedent", "indent", "shorten", "wrap", "fill"},
    "unicodedata": {"normalize", "category", "name", "east_asian_width"},
    "keyword": {"iskeyword"},
}
_PY_MODULE_CONSTANTS = {
    "re": {"I", "IGNORECASE", "M", "MULTILINE", "S", "DOTALL", "X", "VERBOSE", "A", "ASCII"},
    "math": {"pi", "e", "inf", "tau"},
}
# Methods that may be called on any value the allowed code can produce (str, bytes, numbers,
# list, tuple, dict, set, re.Pattern / re.Match, hash objects, iterators). None runs code named by
# a string or reaches a file: `format` / `format_map` (field paths walk attributes), `write`,
# `expand`, `mro` and every other name are absent.
_PY_METHODS = frozenset({
    "split", "rsplit", "splitlines", "join", "strip", "lstrip", "rstrip", "replace",
    "startswith", "endswith", "lower", "upper", "casefold", "title", "capitalize", "swapcase",
    "find", "rfind", "index", "rindex", "count", "partition", "rpartition", "zfill", "ljust",
    "rjust", "center", "isdigit", "isalpha", "isalnum", "isspace", "isupper", "islower",
    "isidentifier", "items", "keys", "values", "get", "append", "extend", "insert", "pop", "copy",
    "sort", "reverse", "add", "update", "setdefault", "union", "intersection", "difference",
    "issubset", "issuperset", "group", "groups", "groupdict", "span", "start", "end", "search",
    "match", "fullmatch", "findall", "finditer", "sub", "subn", "hexdigest", "digest",
    "encode", "decode",
})
# `str.encode` / `bytes.decode` look a codec up by name: only these names, as literals.
_PY_CODECS = frozenset({"utf-8", "utf8", "ascii", "latin-1", "latin1"})


# Every builtin the code may not name, under any role: not called, not loaded, not assigned, not
# an import alias, not a loop or comprehension variable. Python looks a module-level name up in
# the builtins whenever it is not bound *yet* (`exec(...); exec = 1` calls the real exec), so a
# name the code binds must never be one that also exists as a builtin. The fixed list covers
# builtins of other Python versions than the hub's own.
_PY_FORBIDDEN_NAMES = (frozenset(dir(builtins)) | frozenset({
    "exec", "eval", "compile", "open", "getattr", "setattr", "delattr", "hasattr", "globals",
    "locals", "vars", "dir", "input", "breakpoint", "help", "type", "object", "super", "format",
    "memoryview", "exit", "quit", "copyright", "credits", "license", "id", "hash", "iter", "next",
    "aiter", "anext", "callable", "classmethod", "staticmethod", "property", "issubclass",
    "bytearray", "bytes", "slice", "complex", "divmod", "pow",
})) - _PY_BUILTINS


class _InertPythonCheck:
    """Walks the code in execution order with the set of names definitely bound at each point.

    A name may be loaded only when it is an allowed builtin, an import that has already run, or a
    variable every path so far has assigned: an `if` binds what both branches bind, a `for` body's
    names stay in the body (it may run zero times), a comprehension's variables stay inside it,
    and an assignment's value is checked before its targets are bound. Python can therefore never
    fall back from an unbound name to a builtin.
    """

    def __init__(self):
        self.modules = {}       # name bound by an import that has run -> module
        self.functions = set()  # names bound by `from module import function`
        self.constants = set()  # names bound by `from module import CONSTANT`

    @staticmethod
    def identifier(name) -> bool:
        return (isinstance(name, str) and name.isascii() and name.isidentifier()
                and not name.startswith("_") and name not in _PY_FORBIDDEN_NAMES
                and not _DELETE_WORD_RE.search(name))

    def reserved(self) -> set:
        return set(self.modules) | self.functions | self.constants | _PY_BUILTINS

    def bindable(self, name) -> bool:
        """A variable name: never an import, an allowed builtin, or a forbidden one."""
        return self.identifier(name) and name not in self.reserved()

    def target_names(self, target):
        """The plain names an assignment, loop or comprehension binds; None for anything else
        (`x.attr = ...`, `x[0] = ...`, `*rest`, a name that may not be bound)."""
        names = target.elts if isinstance(target, (ast.Tuple, ast.List)) else [target]
        if not all(isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store)
                   and self.bindable(name.id) for name in names):
            return None
        return [name.id for name in names]

    # -- statements --------------------------------------------------------------------------

    def module(self, tree) -> bool:
        scope = set()
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if not self.import_(node, scope):
                    return False
            elif not self.statement(node, scope):
                return False
        return True

    def import_(self, node, scope) -> bool:
        """Bind an import at the point it runs; never twice, never over a variable."""
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in _PY_MODULE_FUNCTIONS:
                    return False  # also every dotted name: `json.tool`, `os.path`
                bound = alias.asname or alias.name
                if not self.bindable(bound) or bound in scope:
                    return False
                self.modules[bound] = alias.name
            return True
        if node.level or node.module not in _PY_MODULE_FUNCTIONS:
            return False
        for alias in node.names:
            bound = alias.asname or alias.name
            if not self.bindable(bound) or bound in scope:
                return False
            if alias.name in _PY_MODULE_FUNCTIONS[node.module]:
                self.functions.add(bound)
            elif alias.name in _PY_MODULE_CONSTANTS.get(node.module, ()):
                self.constants.add(bound)
            else:
                return False  # also `*`
        return True

    def statements(self, body, scope) -> bool:
        return all(self.statement(node, scope) for node in body)

    def statement(self, node, scope) -> bool:
        """Check one statement (never an import: those run only at the top) and add the names it
        definitely binds to `scope`."""
        if isinstance(node, ast.Pass):
            return True
        if isinstance(node, ast.Expr):
            return self.expr(node.value, scope)
        if isinstance(node, ast.Assign):
            if not self.expr(node.value, scope):  # the value runs before any target is bound
                return False
            bound = []
            for target in node.targets:
                names = self.target_names(target)
                if names is None:
                    return False
                bound.extend(names)
            scope.update(bound)
            return True
        if isinstance(node, ast.AugAssign):
            # `x += 1` loads x first: it must already be bound.
            return (isinstance(node.target, ast.Name) and node.target.id in scope
                    and self.bindable(node.target.id) and isinstance(node.op, _PY_OPERATORS)
                    and self.expr(node.value, scope))
        if isinstance(node, ast.For):
            names = self.target_names(node.target)
            if names is None or not self.expr(node.iter, scope):
                return False
            # The body may run zero times and the else may run after it: nothing they bind, nor
            # the loop variable, is bound after the loop.
            return (self.statements(node.body, scope | set(names))
                    and self.statements(node.orelse, set(scope)))
        if isinstance(node, ast.If):
            if not self.expr(node.test, scope):
                return False
            body, orelse = set(scope), set(scope)
            if not (self.statements(node.body, body) and self.statements(node.orelse, orelse)):
                return False
            scope.update(body & orelse)
            return True
        return False

    # -- expressions -------------------------------------------------------------------------

    def exprs(self, nodes, scope) -> bool:
        return all(self.expr(node, scope) for node in nodes)

    def loadable(self, name, scope) -> bool:
        return self.identifier(name) and (name in _PY_BUILTINS or name in self.functions
                                          or name in self.constants or name in scope)

    def expr(self, node, scope) -> bool:
        if isinstance(node, ast.Constant):
            return True
        if isinstance(node, ast.Name):
            return isinstance(node.ctx, ast.Load) and self.loadable(node.id, scope)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return (isinstance(getattr(node, "ctx", ast.Load()), ast.Load)
                    and self.exprs(node.elts, scope))
        if isinstance(node, ast.Dict):
            return (all(key is not None for key in node.keys)  # `{**x}`
                    and self.exprs(node.keys, scope) and self.exprs(node.values, scope))
        if isinstance(node, ast.Subscript):
            return (isinstance(node.ctx, ast.Load) and self.expr(node.value, scope)
                    and self.expr(node.slice, scope))
        if isinstance(node, ast.Slice):
            return self.exprs([part for part in (node.lower, node.upper, node.step) if part], scope)
        if isinstance(node, ast.BinOp):
            return (isinstance(node.op, _PY_OPERATORS) and self.expr(node.left, scope)
                    and self.expr(node.right, scope))
        if isinstance(node, ast.UnaryOp):
            return isinstance(node.op, _PY_OPERATORS) and self.expr(node.operand, scope)
        if isinstance(node, ast.BoolOp):
            return isinstance(node.op, _PY_OPERATORS) and self.exprs(node.values, scope)
        if isinstance(node, ast.Compare):
            return (all(isinstance(op, _PY_OPERATORS) for op in node.ops)
                    and self.expr(node.left, scope) and self.exprs(node.comparators, scope))
        if isinstance(node, ast.IfExp):
            return self.exprs([node.test, node.body, node.orelse], scope)
        if isinstance(node, ast.JoinedStr):
            return all(isinstance(part, (ast.Constant, ast.FormattedValue))
                       for part in node.values) and self.exprs(node.values, scope)
        if isinstance(node, ast.FormattedValue):
            return (node.conversion in (-1, ord("s"), ord("r"), ord("a"))
                    and self.expr(node.value, scope)
                    and (node.format_spec is None or self.expr(node.format_spec, scope)))
        if isinstance(node, (ast.ListComp, ast.SetComp)):
            return self.comprehension(node.generators, [node.elt], scope)
        if isinstance(node, ast.DictComp):
            return self.comprehension(node.generators, [node.key, node.value], scope)
        if isinstance(node, ast.Call):
            return self.call(node, scope)
        if isinstance(node, ast.Attribute):
            # Read without a call: only a module constant (`re.I`, `math.pi`).
            return (isinstance(node.ctx, ast.Load) and isinstance(node.value, ast.Name)
                    and node.value.id in self.modules
                    and node.attr in _PY_MODULE_CONSTANTS.get(self.modules[node.value.id], ()))
        return False

    def comprehension(self, generators, results, scope) -> bool:
        """The first iterable runs in the enclosing scope; every loop variable, later iterable,
        condition and result runs in the comprehension's own scope, which is then dropped."""
        inner = set(scope)
        for index, generator in enumerate(generators):
            if generator.is_async or not self.expr(generator.iter, scope if index == 0 else inner):
                return False
            names = self.target_names(generator.target)
            if names is None:
                return False
            inner.update(names)
            if not self.exprs(generator.ifs, inner):
                return False
        return self.exprs(results, inner)

    def call(self, node, scope) -> bool:
        func = node.func
        if isinstance(func, ast.Name):
            # An allowed builtin or an imported function; never a variable (it could hold
            # anything callable).
            if not self.identifier(func.id) or (func.id not in _PY_BUILTINS
                                                and func.id not in self.functions):
                return False
        elif isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name) and func.value.id in self.modules:
                # An exact entry of the imported module's own list. An attribute is never looked
                # up in the builtins, so `re.compile` is the module's function, not the builtin
                # `compile` (which stays refused as a name in every role).
                if func.attr not in _PY_MODULE_FUNCTIONS[self.modules[func.value.id]]:
                    return False
            elif (not self.identifier(func.attr) or func.attr not in _PY_METHODS
                  or not self.expr(func.value, scope)):
                return False
        else:
            return False  # a call of a subscript, of a call result, ...
        for keyword in node.keywords:
            if keyword.arg is None or not self.identifier(keyword.arg):
                return False  # `**kwargs`
            if keyword.arg in ("file", "cls"):
                # print(file=...) writes through the value; json's cls= calls a builtin with
                # every other keyword passed along.
                return False
        # A codec named by a string: only the plain text codecs, as literals.
        if isinstance(func, ast.Attribute) and func.attr in ("encode", "decode"):
            if node.keywords or not all(isinstance(arg, ast.Constant) and arg.value in _PY_CODECS
                                        for arg in node.args):
                return False
        if isinstance(func, ast.Name) and func.id == "str" and (len(node.args) > 1 or node.keywords):
            # str(bytes, encoding): the same codec rule as bytes.decode.
            if node.keywords or len(node.args) != 2 or not (
                    isinstance(node.args[1], ast.Constant) and node.args[1].value in _PY_CODECS):
                return False
        return (self.exprs(node.args, scope)
                and self.exprs([keyword.value for keyword in node.keywords], scope))


def _inert_python_code(code: str) -> bool:
    """Whether inline Python only computes and prints: ASCII source, every statement, call and
    attribute on the allowlists above, and every name bound before it is used. A delete word is
    then data wherever it is."""
    if not code.isascii() or "\x00" in code:
        return False
    try:
        tree = ast.parse(code, mode="exec")
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    if not tree.body:
        return False  # empty or comment-only: nothing that could be the code a shell passed on
    try:
        return _InertPythonCheck().module(tree)
    except RecursionError:
        return False


def _bare_program(head: str) -> str:
    """The program a bare head word names (`rg`, `python.exe` -> `python`); "" for a path."""
    if not head or any(sep in head for sep in "/\\:"):
        return ""  # only a bare program name: `./rg` or `tools\rg.exe` can be anything
    program = head.casefold()
    return program[:-4] if program.endswith(".exe") else program


def inline_python_code_index(words):
    """The index of CODE in `python [safe flags] -c CODE ...` (a list of word texts, the program
    named bare), or None for any other shape."""
    if not words or _bare_program(words[0]) not in _PYTHON_PROGRAMS:
        return None
    for index, arg in enumerate(words[1:], 1):
        if arg == "-c":
            return index + 1 if index + 1 < len(words) else None
        if not _PYTHON_SAFE_FLAG.fullmatch(arg):
            return None
    return None


def _inert_segment(words) -> bool:
    if any(quoted for _, quoted in words[0]):
        return False
    texts = [_word_text(word) for word in words]
    program = _bare_program(texts[0])
    if not program:
        return False
    args = texts[1:]
    if program in _DATA_PROGRAMS:
        blocked = _DATA_PROGRAM_EXEC_OPTIONS.get(program, ())
        short = _DATA_PROGRAM_EXEC_SHORT.get(program, "")
        for arg in args:
            folded = arg.casefold()
            name = folded.split("=", 1)[0]
            if blocked and name.startswith("--") and len(name) > 2 and any(
                    name.startswith(option) or option.startswith(name) for option in blocked):
                return False
            if short and folded.startswith("-") and not folded.startswith("--") and short in folded:
                return False
        return True
    if program in _PYTHON_PROGRAMS:
        code = inline_python_code_index(texts)
        # What follows the code is sys.argv: data, and `sys` is not reachable.
        return code is not None and _inert_python_code(texts[code])
    return False


def _proved_readings(command: str):
    """The command's segments under both quoting rules (bash/PowerShell, then cmd) when every
    segment of both readings is an allowlisted program and the two readings agree; None otherwise.

    Agreement means segments over exactly the same character spans of the text (so both readings
    split at the same separators, checked directly rather than inferred from a count), the same
    program at each position, and for a `python` segment the very same words.
    """
    text = str(command or "").strip(" \t")
    if not text:
        return None
    readings, boundaries = [], []
    for single_quotes in (True, False):
        split = _shell_segments_for(text, single_quotes)
        if split is None:
            return None
        segments, spans = split
        if not segments or not all(_inert_segment(words) for words in segments):
            return None
        readings.append([[_word_text(word) for word in words] for words in segments])
        boundaries.append(spans)
    if boundaries[0] != boundaries[1]:
        return None  # bash and cmd would run different commands from the same text
    first, second = readings
    for left, right in zip(first, second):
        program = _bare_program(left[0])
        if program != _bare_program(right[0]):
            return None
        if program in _PYTHON_PROGRAMS and left != right:
            return None  # Python would get different code or argv from bash and from cmd
    return first


def inert_inline_python_code_words(command: str) -> dict:
    """{segment index: (word index, code)} for every `python -c` whose code is proved inert.

    Empty unless the whole command passes the same proof as `inert_delete_mentions`: every
    segment an allowlisted program under both shells' quoting, nothing that could run, expand,
    redirect or re-split a part of it, and both readings agreeing segment by segment, with the
    very same words for each `python` segment. Such a code word only computes and prints
    (`_InertPythonCheck` admits no file, OS, environment, import-machinery or I/O primitive
    besides `print` to stdout), so the `/`, `:`, `..` or `*` inside it are data, not path
    operands. The positions bind the exemption to that one word of that one segment.
    """
    segments = _proved_readings(command)
    if segments is None:
        return {}
    found = {}
    for position, words in enumerate(segments):
        index = inline_python_code_index(words)
        if index is not None:
            found[position] = (index, words[index])
    return found


def inert_inline_python_codes(command: str) -> frozenset:
    """The proved-inert code texts of `inert_inline_python_code_words`, without positions."""
    return frozenset(code for _, code in inert_inline_python_code_words(command).values())


def inert_delete_mentions(command: str) -> bool:
    """True only when every delete word in `command` is provably data.

    The command must split into the same segments whether its shell is bash, PowerShell or cmd
    (both quoting rules are tried), use nothing that could run or expand a quoted part, and every
    segment must be a program named bare that never runs its arguments, or `python -c` whose code
    passes the structural allowlist (`_inert_python_code`). A delete word in a program position, a
    wrapper (`bash -c`, `cmd /c`, `sudo`, `xargs`), a pipe into an interpreter, or any unknown
    program keeps the delete flag.
    """
    return _proved_readings(command) is not None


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
