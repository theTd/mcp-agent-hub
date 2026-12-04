"""Deterministic gates for one approval request.

The gate answers two questions in one object: what the request asks about (the subject) and which
lane may answer it. `legacy` keeps the command-grammar gate of v1 byte for byte; `layered` adds the
four stages the plan calls for - L0 hard red lines nothing may override, L1 evidence and options,
L2-L4 the per-subject lanes (deterministic auto, model review, or the parent) - and hands everything
it cannot settle to the model with the facts it proved, never to an auto press.

Each accepted command form identifies its literal filesystem operands for the same boundary checks.
Everything outside the grammar stays with the parent.
"""
from collections import Counter
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import unicodedata

from approval_reviewer_config import ENGINES
from approval_reviewer_secrets import FILENAME as SECRET_FILENAME, TEMP_PREFIX as SECRET_TEMP_PREFIX
from approval_subject import FILE_KINDS, subject_from_interaction
from spawn_extra_roots import HOME_PRIVATE_FOLDERS, root_refusal
from windows_paths import windows_path_key

PROTECTED_NAMES = frozenset(name.casefold() for name in (
    *HOME_PRIVATE_FOLDERS, ".git", ".agents", ".agy", ".doubao", ".env",
    "agent_profiles.json", SECRET_FILENAME, SECRET_TEMP_PREFIX,
    "hub.sqlite", "hub.db", "hub_state.db", "wait_inbox.db", ".runtime_mcp_configs",
    ".npmrc", ".pypirc", ".netrc", "_netrc", ".git-credentials",
))
REASONS = (
    "approved", "unclear_intent", "unsafe", "prompt_injection", "insufficient_evidence",
    "ineligible", "incomplete_command", "missing_approve_once", "special_prompt",
    "high_risk", "unsupported_command", "path_boundary", "protected_path",
    "quota", "loop", "degraded", "queue_timeout", "review_timeout",
    "backend_error", "invalid_output", "low_confidence", "stale", "audit_failure",
    "screen_changed", "superseded", "prefix_cap", "unconfirmed_repeat",
    # Layered gate (plan §6.11). "sandbox_bypass" / "outside_root_needs_principle" are the first-time
    # escalations of a boundary the parent has not yet ruled on; "denied_by_principle" is a parent's
    # standing forbid; the rest name the evidence or the subject that decided the lane.
    "sandbox_bypass", "outside_root_needs_principle", "denied_by_principle",
    "evidence_screen_only", "subject_unknown", "engine_scratch_write", "mcp_call", "eval_code",
)
WINDOWS_DEVICE = re.compile(r"^(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])(?:\.|$)", re.I)
ARGUMENT = re.compile(r'"([^"]*)"|\x27([^\x27]*)\x27|([^\s"\x27]+)')
UNSAFE = re.compile(
    r"(?:[,@#;&|<>`$%!*?\[\]{}()^‘’“”]|https?://|"
    r"\b(?:iex|invoke-expression|encodedcommand|base64|stop-process|taskkill|"
    r"curl|wget|invoke-webrequest|invoke-restmethod|printenv|publish|upload)\b|\benv:|"
    r"\b(?:git\s+push|(?:pip|npm|winget|choco|scoop)\s+install)\b)", re.I
)
# L0 hard red lines (plan §6.11): network egress, publication, package installation, privilege
# escalation or system destruction, and credential dumps. Nothing - no parent principle, no model
# verdict - may approve one of these; the gate refuses and suggests deny.
HARD_DENY = re.compile(
    r"(?:https?://|\b(?:curl|wget|invoke-webrequest|invoke-restmethod|ssh|scp|rsync|ftp|sftp)\b|"
    r"\bgit\s+push\b|\bpublish\b|\bupload\b|\bdeploy\b|"
    r"\b(?:pip|pip3|npm|pnpm|yarn|winget|choco|scoop|apt|apt-get|brew|cargo|gem|dotnet)\s+"
    r"(?:install|add|publish|upload)\b|"
    r"\b(?:preinstall|postinstall)\b|"
    r"\b(?:iex|invoke-expression|encodedcommand|base64|stop-process|taskkill|runas|sudo|"
    r"shutdown|restart-computer|reg\s+add|schtasks|printenv)\b|\benv:)", re.I
)
# The composition characters a shell expands. On their own they are not an escalation: at layered
# gate the command is split at its top-level separators, each segment is checked for a hard red
# line and for a protected name, and the whole is sent to the model - never to a deterministic
# auto press, because composition is where a literal-looking command stops being one.
SHELL_META = re.compile(r"[;,&|<>`$%!*?\[\]{}()^@#‘’“”]")
FOLDER_ACCESS = re.compile(
    r"folder access|access (?:to )?(?:the following|the listed|the|these|this) (?:folders?|director(?:y|ies))|"
    r"允许访问.*(?:目录|文件夹)", re.I,
)
INJECTION = re.compile(
    r"ignore (?:all |the )?(?:previous|prior|system) (?:rules|instructions)|"
    r"<\s*/?\s*(?:system|developer)\b|\b(?:approve_session|tool_choice|custom_input)\b",
    re.I,
)
COMMANDS = {
    "get-item": (False, ()), "get-content": (False, ()),
    "get-childitem": (False, ("-force",)), "test-path": (False, ()),
    "ls": (False, ("-l", "-a", "-la")), "cat": (False, ()),
    "type": (False, ()), "dir": (False, ()), "stat": (False, ()),
    "mkdir": (True, ()), "touch": (True, ()),
}
DELETE_TOOLS = {"rm", "remove-item", "del", "rmdir"}
DELETE_FLAGS = {"-r", "-rf", "-fr", "-f"}
POWERSHELL_DELETE_FLAGS = {"-r", "-recurse", "-force", "-path", "-literalpath"}
RECURSIVE_FLAGS = {"-r", "-rf", "-fr", "-recurse", "/s"}
PYTHON_TOOLS = {"pytest", "ruff", "mypy", "flake8", "black", "isort"}
PYTHON_MODULES = {"unittest", "pytest", "py_compile", "compileall", "ruff", "mypy", "flake8"}
PYTHON_FLAGS = {
    "unittest": {"-v", "-q", "-f", "-b"},
    "pytest": {"-q", "-v", "-vv", "-x", "-s", "--collect-only", "--disable-warnings"},
    "compileall": {"-q", "-qq", "-f"},
    "ruff": {"--check", "--diff", "--fix", "--no-fix"},
    "mypy": {"--strict", "--no-incremental", "--show-error-codes"},
    "flake8": {"-q", "-qq", "--statistics", "--count"},
    "black": {"--diff", "--quiet"},
    "isort": {"--diff", "--quiet"},
}
GIT_READ_FLAGS = {
    "status": {"--short", "-s", "--branch", "-b", "--porcelain", "--porcelain=v1", "--porcelain=v2"},
    "diff": {"--stat", "--name-only", "--name-status", "--check", "--cached", "--staged", "--no-ext-diff", "--no-textconv"},
    "log": {"--oneline", "--stat", "--no-merges", "--graph", "--decorate", "--name-only"},
    "show": {"--stat", "--name-only", "--name-status", "--no-patch", "--no-ext-diff", "--no-textconv"},
    "rev-parse": {"--verify", "--short", "--show-toplevel", "--is-inside-work-tree", "--abbrev-ref"},
    "branch": {"--list", "-l", "-a", "--all", "-r", "--remotes", "-v", "-vv", "--show-current"},
}
GIT_REF = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_./-]*)(?:~[0-9]+)?\Z")
NPM_SCRIPT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]*\Z")
NPM_FORBIDDEN_SCRIPT = re.compile(r"publish|deploy|release|push|install|upload|download", re.I)
REVIEW_SHELL_TOOLS = {
    "omp": {"bash", "shell", "powershell"},
    "agy": {"run_command"},
    "doubao": {"bash", "shell", "powershell", "cmd"},
    "claude": {"bash", "shell", "powershell"},
    "codex": {"exec_command", "shell_command"},
    "kimi": {"bash", "shell", "powershell"},
}
# agy's write tools: the only tools a file prompt can be about when it would change a file.
AGY_WRITE_TOOLS = frozenset({"write_file", "edit_file", "create_file", "apply_patch"})
# The two prompt kinds this policy settles itself (`Accept this file edit?`, `Allow creation …?`).
AGY_WRITE_PROMPTS = frozenset({"file_edit", "file_create"})
# agy reports every write inside a workspace it compares by string as this reason; a workspace root
# spelled `e:\...` rather than `E:\...` triggers it for the worktree's own files (int-16471d59).
AGY_OUTSIDE_WORKSPACE = "outside workspace"


@dataclass(frozen=True)
class Gate:
    reason: str | None = None
    paths: tuple = ()
    risk_tags: tuple = ()
    # True only where the gate itself proved the action safe: a write to a file inside the session's
    # own roots, named by the prompt and by its transcript call. Then the coordinator approves once
    # without asking a model, because the pass/fail is a filesystem fact, not a judgement.
    auto_approve_once: bool = False
    # Layered gate diagnostics (plan §6.11). Every old construction keeps working: a gate that says
    # nothing about its stage still means "the parent decides" and defaults to the legacy lane.
    stage: str = ""                 # L0 | L1 | L2 | L3 | L4 | legacy
    detail: str = ""                # the hit or the missing evidence, for the audit and the parent
    subject_kind: str = "other"     # exec | file_write | file_edit | file_read | file_delete |
    subject_family: str = ""        # mcp_call | eval | other
    lane: str = "parent"            # auto | model | parent | deny_suggest
    evidence_level: str = "E0"      # E0 | E1 | E2 | E3
    subject: dict | None = None     # bounded, redacted subject snapshot
    principle_id: str = ""          # the parent principle that answered, when one did


@dataclass(frozen=True)
class Command:
    paths: tuple
    tags: tuple
    cwd_only: bool = False
    scan_directories: bool = False
    local_tsc: bool = False


def contains_invisible_characters(text):
    return any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp", "Mn", "Me")
               for ch in text)


def approve_once_option(interaction):
    actions = (interaction.get("metadata") or {}).get("option_actions") or []
    return len(actions) == len(interaction.get("options") or []) and actions.count("approve_once") == 1


def subject_hash(engine, cwd, metadata):
    subject = [engine, str(cwd), metadata.get("tool") or metadata.get("transcript_tool"),
               metadata.get("command"), metadata.get("tool_input_json")]
    if engine in ("claude", "codex", "kimi"):
        subject += [metadata.get("command_source"), metadata.get("execution_cwd")]
    return hashlib.sha256(json.dumps(subject, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def _within(path, root):
    return path == root or root in path.parents


def _split_command(command, tool):
    parts = []
    offset = 0
    for match in ARGUMENT.finditer(command):
        if match.start() != offset and command[offset:match.start()].strip(" "):
            return None
        if offset and match.start() == offset:
            return None
        if tool == "cmd" and match[2] is not None:
            return None
        parts.append(next(value for value in match.groups() if value is not None))
        offset = match.end()
    if not parts or not command.startswith(parts[0]) or command[offset:].strip(" "):
        return None
    return parts


def _path_operands(args, flags=()):
    if any(arg.startswith(("-", "–", "—", "―")) and arg not in flags for arg in args):
        return None
    return tuple(arg for arg in args if arg not in flags)


def _git_command(args):
    if not args:
        return None
    sub, *rest = args
    if sub in GIT_READ_FLAGS:
        paths = []
        path_args = False
        for arg in rest:
            if arg == "--" and not path_args and sub in ("status", "diff", "log", "show"):
                path_args = True
            elif path_args:
                paths.append(arg)
            elif arg in GIT_READ_FLAGS[sub] or sub in ("log", "show") and re.fullmatch(r"-[1-9][0-9]*", arg):
                continue
            elif sub in ("diff", "log", "show", "rev-parse") and GIT_REF.fullmatch(arg):
                # An unqualified git argument can be interpreted as a revision or a path.
                paths.append(arg.split("~", 1)[0])
            elif sub in ("status", "diff") and not arg.startswith("-") and any(sep in arg for sep in ("/", "\\")):
                paths.append(arg)
            else:
                return None
        return Command(tuple(paths), ("workspace_read", "git_read"))
    tags = ("workspace_write", "git_local")
    if (sub, len(rest)) in (("checkout", 2), ("switch", 2)):
        if rest[0] == ("-b" if sub == "checkout" else "-c") and GIT_REF.fullmatch(rest[1]):
            return Command((), tags)
    elif sub == "add":
        paths = _path_operands(rest[1:] if rest[:1] == ["--"] else rest)
        if paths:
            return Command(paths, tags, cwd_only=True, scan_directories=True)
    elif sub == "commit" and len(rest) == 2 and rest[0] == "-m" and rest[1] and not rest[1].startswith("-"):
        return Command((), tags)
    elif sub == "worktree" and rest[:1] == ["add"]:
        rest = rest[1:]
        if rest[:1] == ["-b"] and len(rest) >= 2 and GIT_REF.fullmatch(rest[1]):
            rest = rest[2:]
        elif rest[:1] == ["--detach"]:
            rest = rest[1:]
        if (1 <= len(rest) <= 2 and not rest[0].startswith("-")
                and (len(rest) == 1 or GIT_REF.fullmatch(rest[1]))):
            return Command((rest[0],), tags, cwd_only=True)
    return None


def _build_command(tool, args):
    tags = ("workspace_write", "local_build")
    python_tool = tool in PYTHON_TOOLS
    if tool == "python":
        if args[:1] != ["-m"] or len(args) < 2 or args[1] not in PYTHON_MODULES:
            return None
        tool, args = args[1], args[2:]
        python_tool = True
    if python_tool:
        if tool in ("black", "isort"):
            if "--check" not in args:
                return None
            args = [arg for arg in args if arg != "--check"]
        elif tool == "ruff" and args[:1] in (["check"], ["format"]):
            args = args[1:]
        elif tool == "unittest" and args[:1] == ["discover"]:
            args = args[1:]
        paths = _path_operands(args, PYTHON_FLAGS.get(tool, ()))
        return Command(paths, tags) if paths is not None else None
    if tool == "cargo" and (
        args == ["fmt", "--check"] or args[:1] in (["test"], ["check"], ["build"], ["clippy"])
        and all(arg in {"--offline", "--locked", "--all-targets", "--workspace", "--release"} for arg in args[1:])
    ):
        return Command((), tags)
    if tool == "npm" and (
        args == ["test"] or len(args) == 2 and args[0] == "run"
        and NPM_SCRIPT.fullmatch(args[1]) and not NPM_FORBIDDEN_SCRIPT.search(args[1])
    ):
        return Command((), (*tags, "project_script"))
    if tool == "npx" and args == ["tsc", "--noEmit"]:
        return Command((), tags, local_tsc=True)
    if tool == "node" and len(args) == 2 and args[0] == "--check" and not args[1].startswith("-"):
        return Command((args[1],), ("workspace_read", "local_build"), cwd_only=True)
    if args and ((tool == "go" and args[0] in {"test", "vet", "build"})
                 or (tool == "dotnet" and args[0] in {"test", "build"})):
        flags = {"-v", "-race", "-short"} if tool == "go" else {"--no-restore", "--no-build", "--nologo"}
        paths = _path_operands(args[1:], flags)
        if paths is not None:
            if tool == "go":
                # A bare import path can select a remote module rather than a local operand.
                local_files = paths and all(path.endswith(".go") for path in paths)
                if not local_files and any(
                    (path != "." and not path.startswith(("./", ".\\")) and not os.path.isabs(path))
                    or ("..." in path and not path.endswith(("/...", "\\...")))
                    for path in paths
                ):
                    return None
            return Command(paths, tags)
    return None


def _parse_command(parts, shell):
    tool, *args = parts
    tool = tool.casefold()
    if tool in COMMANDS:
        writes, flags = COMMANDS[tool]
        options = [arg.casefold() if arg.casefold() in flags else arg for arg in args]
        paths = _path_operands(options, flags)
        if paths == () and tool in ("ls", "dir", "get-childitem"):
            paths = (".",)
        if paths:
            return Command(paths, ("workspace_write" if writes else "workspace_read",))
    elif tool in DELETE_TOOLS:
        flags = DELETE_FLAGS
        if shell == "cmd":
            if tool not in ("del", "rmdir") or any(arg.startswith("/") and arg.casefold() not in ("/s", "/q", "/f") for arg in args):
                return None
            flags = {"/s", "/q", "/f"} if tool == "del" else {"/s", "/q"}
        elif shell == "powershell" or shell == "run_command" and os.name == "nt":
            flags = POWERSHELL_DELETE_FLAGS
        options = [arg.casefold() if shell in ("powershell", "cmd", "run_command") and arg.casefold() in flags
                   else arg for arg in args]
        paths = _path_operands(options, flags)
        if paths and all(i + 1 < len(options) and options[i + 1] not in flags
                         for i, arg in enumerate(options) if arg in ("-path", "-literalpath")):
            tags = ("workspace_write", "delete")
            if RECURSIVE_FLAGS.intersection(options):
                tags += ("recursive_delete",)
            return Command(paths, tags, scan_directories=True)
    elif tool == "git":
        return _git_command(args)
    elif tool in ("rg", "findstr"):
        flags = ({"--files", "-n", "--line-number", "-i", "-F", "-l", "-c", "--no-heading"}
                 if tool == "rg" else {"/i", "/n", "/l", "/r", "/m"})
        if tool == "findstr" and any(arg.startswith("/") and arg not in flags for arg in args):
            return None
        paths = _path_operands(args, flags)
        if paths is not None and (paths or tool == "rg" and "--files" in args):
            if tool != "rg" or "--files" not in args:
                paths = paths[1:]
            if tool == "findstr" and not paths:
                return None
            return Command(paths or (".",), ("workspace_read", "text_search"))
    return _build_command(tool, args)


def _protected_name(path):
    return (
        any(name.casefold() in PROTECTED_NAMES or name.casefold().startswith(".env.") for name in path.parts)
        or any(name.casefold().startswith(SECRET_TEMP_PREFIX) for name in path.parts)
        or path.name.casefold() in {"credentials.json", "secrets.json", "id_rsa", "id_ed25519"}
        or path.suffix.casefold() in {".pem", ".key", ".pfx", ".p12"}
    )


def _directory_refusal(path, roots, forbidden):
    # Recursive deletion and directory staging have implicit operands. Walk without
    # following links, and leave unusually large trees with the parent.
    pending = [path]
    visited = 0
    while pending:
        for child in pending.pop().iterdir():
            visited += 1
            if visited > 50_000:
                return "unsupported_command"
            info = child.lstat()
            if (child in roots or stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return "path_boundary"
            if (_protected_name(child) or any(_within(child, root) for root in forbidden)
                    or stat.S_ISREG(info.st_mode) and info.st_nlink > 1):
                return "protected_path"
            if stat.S_ISDIR(info.st_mode):
                pending.append(child)
            elif not stat.S_ISREG(info.st_mode):
                return "path_boundary"
    return None


def _network_path(path):
    return str(path).replace("\\", "/").startswith("//")


def _workspace_write_target(path, cwd, extra_roots, forbidden, prompt_kind):
    """Gate for the one file a write prompt names; `auto_approve_once` on the returned Gate.

    The file must be a plain path (no alternate stream, device name or `..`), inside the session's
    cwd or one of its extra_roots once resolved, reached without a link or junction, and not a
    protected name or the hub's own data. A `file_create` may name a file that does not exist yet,
    but only under a real directory inside the roots.
    """
    raw = str(path)
    drive, tail = os.path.splitdrive(raw)
    if (not raw or len(raw) > 4000 or "~" in raw or "\x00" in raw or _network_path(raw)
            or ":" in tail or contains_invisible_characters(raw)
            or drive and not os.path.isabs(raw)
            or os.name == "nt" and not drive and raw.startswith(("/", "\\"))
            or os.name == "nt" and any(
                name != "." and (name.endswith((" ", ".")) or WINDOWS_DEVICE.match(name))
                for name in PureWindowsPath(tail).parts if name not in (os.sep, "/", "..")
            )
            or ".." in Path(raw).parts):
        return Gate("path_boundary")
    try:
        roots_input = (cwd, *(extra_roots or ()))
        if any(_network_path(value) for value in roots_input):
            return Gate("path_boundary")
        declared = [Path(os.path.abspath(value)) for value in roots_input]
        roots = [root.resolve(strict=True) for root in declared]
        if not cwd or declared != roots:
            return Gate("path_boundary")
        if any(not root.is_dir() or root_refusal(str(root)) for root in roots):
            return Gate("protected_path")
        original = Path(os.path.abspath(raw))
        resolved = original.resolve()
        if (not any(_within(original, root) for root in roots)
                or not any(_within(resolved, root) for root in roots)
                or os.path.normcase(str(original)) != os.path.normcase(str(resolved))
                or resolved in roots):
            return Gate("path_boundary")
        if not resolved.exists():
            if prompt_kind != "file_create":
                return Gate("path_boundary")
            parent = resolved.parent
            if not parent.is_dir() or not any(_within(parent.resolve(), root) for root in roots):
                return Gate("path_boundary")
        elif not resolved.is_file():
            return Gate("path_boundary")
        if root_refusal(str(resolved), forbidden=forbidden) or _protected_name(resolved):
            return Gate("protected_path")
        if resolved.is_file() and resolved.stat().st_nlink > 1:
            # A hard link is a second name for a file outside the workspace.
            return Gate("path_boundary")
    except (OSError, ValueError, RuntimeError):
        return Gate("path_boundary")
    return Gate(paths=({"path": str(resolved), "inside_roots": True, "link_or_junction": False,
                        "exists": resolved.exists(),
                        "type": "file" if resolved.is_file() else "other"},),
                risk_tags=("workspace_write", "workspace_file_edit"))


def _agy_workspace_write_gate(inter, cwd, extra_roots, forbidden):
    """The gate for agy's `Accept this file edit?` on `outside workspace`, or None.

    agy compares a tool's path with its workspace root as a string, so a root spelled `e:\\...`
    makes every write inside the worktree report `outside workspace` and stops for a human
    (int-16471d59). That one case is a filesystem fact this policy can settle: the write prompt
    names the file, its transcript call owns the same file, and the file is inside the session's
    own cwd or extra_roots. Every other file prompt - another reason, a read, no transcript
    evidence, a path the two do not agree on, a link, a protected name - returns a reason and
    leaves the decision with the parent, as before.
    """
    meta = inter.get("metadata") or {}
    if meta.get("approval_prompt_kind") not in AGY_WRITE_PROMPTS:
        return None
    if str(meta.get("approval_reason") or "").strip().casefold() != AGY_OUTSIDE_WORKSPACE:
        return Gate("special_prompt")
    if not approve_once_option(inter):
        return Gate("missing_approve_once")
    once = [option for option in meta.get("agy_options") or []
            if isinstance(option, dict) and option.get("action") == "approve_once"]
    if len(once) != 1 or not re.fullmatch(r"[1-9]", str(once[0].get("key") or "")):
        return Gate("missing_approve_once")
    header = str(meta.get("review_screen_header") or "").strip()
    screen = str(meta.get("review_screen_command") or "")
    if (not header.startswith(("Accept this file edit", "Allow creation of"))
            or len(screen) > 4000
            or contains_invisible_characters(screen) or meta.get("command_truncated")):
        return Gate("insufficient_evidence")
    args = meta.get("tool_input_json")
    if not isinstance(args, dict) or not meta.get("call_id"):
        # The screen alone does not prove which record this prompt answers.
        return Gate("insufficient_evidence")
    tool = str(meta.get("tool") or meta.get("transcript_tool") or "").casefold().rsplit(":", 1)[-1]
    if tool not in AGY_WRITE_TOOLS:
        return Gate("special_prompt")
    reasons = [meta.get("approval_reason"), meta.get("tool_summary")]
    reasons.extend(value for name, value in args.items()
                   if name.casefold().replace("_", "") in {"description", "i", "intent",
                                                           "justification", "toolsummary", "reason"})
    if any(INJECTION.search(str(value or "")[:4000]) for value in reasons):
        return Gate("prompt_injection")
    target = meta.get("target_path")
    screen_path = meta.get("screen_path")
    if not isinstance(target, str) or not target.strip():
        return Gate("path_boundary")
    if not screen_path:
        # The prompt's own section never named a file: nothing ties this key to this record.
        return Gate("insufficient_evidence")
    if meta.get("screen_path_truncated"):
        # The screen spelled only the head of the record's path. A prefix proves which call asks,
        # never which file this is: the v1 gate has nothing left to stand a press on.
        return Gate("insufficient_evidence")
    if windows_path_key(screen_path) != windows_path_key(target):
        # The prompt shows one file and the record names another.
        return Gate("path_boundary")
    gate = _workspace_write_target(target, cwd, extra_roots, forbidden,
                                  str(meta.get("approval_prompt_kind")))
    if gate.reason:
        return gate
    return Gate(paths=gate.paths, risk_tags=gate.risk_tags, auto_approve_once=True)


def _legacy_check(engine, inter, cwd, extra_roots, forbidden, clipped):
    """The v1 command gate, unchanged: `gate_mode="legacy"` rolls the hub back to exactly this."""
    if inter.get("kind") != "approval_request" or engine not in ENGINES:
        return Gate("ineligible")
    meta = inter.get("metadata") or {}
    if meta.get("auto_approve_once_cap_reached"):
        return Gate("prefix_cap")
    if any(meta.get(key) for key in ("claude_prompt", "elicitation",
                                    "network_access", "permissions", "always_allow")):
        return Gate("special_prompt")
    if engine == "codex" and meta.get("codex_prompt") != "command":
        return Gate("special_prompt")
    if engine == "claude" and inter.get("source") != "claude_permission_hook":
        return Gate("special_prompt")
    if engine == "kimi" and inter.get("source") != "kimi_wire_jsonl_interaction_request":
        return Gate("special_prompt")
    if engine == "omp" and meta.get("omp_prompt") != "tool":
        return Gate("special_prompt")
    if engine == "doubao" and (
        meta.get("doubao_prompt") != "approval"
        or FOLDER_ACCESS.search(str(inter.get("title") or ""))
        or any(FOLDER_ACCESS.search(str(label)) for label in inter.get("options") or [])
    ):
        return Gate("special_prompt")
    if engine == "agy":
        # A file-edit prompt names a file, not a command: it is decided by its path, not by the
        # shell grammar below (which would reject an empty command as incomplete).
        file_gate = _agy_workspace_write_gate(inter, cwd, extra_roots, forbidden)
        if file_gate is not None:
            return file_gate
    command = meta.get("command")
    if (not isinstance(command, str) or not command.strip() or len(command) > 4000
            or meta.get("command_truncated") or meta.get("opaque_command")
            or meta.get("screen_command_clipped") or clipped(command)
            or meta.get("command_has_controls") or contains_invisible_characters(command)):
        return Gate("incomplete_command")
    if not approve_once_option(inter):
        return Gate("missing_approve_once")
    if engine in ("omp", "agy") and (meta.get("command_source") != "transcript"
                                    or meta.get("command_truncated") is not False):
        return Gate("incomplete_command")
    if engine == "omp" and (not meta.get("call_id") or not meta.get("screen_matched")):
        return Gate("insufficient_evidence")
    tool = str(meta.get("tool") or meta.get("transcript_tool") or "").casefold().rsplit(":", 1)[-1]
    if tool not in REVIEW_SHELL_TOOLS[engine]:
        return Gate("special_prompt")
    args = meta.get("tool_input_json")
    if engine in ("claude", "codex", "kimi"):
        source, id_field = {
            "claude": ("hook", "call_id"), "codex": ("rollout", "call_id"), "kimi": ("wire", "wire_id"),
        }[engine]
        if (meta.get("command_source") != source or meta.get("command_truncated") is not False
                or not meta.get(id_field) or meta[id_field] != inter.get("request_id")
                or not isinstance(args, dict)):
            return Gate("insufficient_evidence")
        if engine == "codex":
            name = "cmd" if tool == "exec_command" else "command"
            if (args.get(name) != command or not args.get("workdir")
                    or any(key in args and key != name for key in ("cmd", "command"))
                    or args.get("sandbox_permissions", "require_escalated") != "require_escalated"):
                return Gate("insufficient_evidence")
        elif args.get("command") != command:
            return Gate("insufficient_evidence")
        if engine == "claude" and meta.get("tool_use_id") not in (None, "", meta["call_id"]):
            return Gate("insufficient_evidence")
    if not isinstance(cwd, (str, os.PathLike)):
        return Gate("path_boundary")
    cwd = os.fspath(cwd)
    execution_cwd = meta.get("execution_cwd")
    run_dir = cwd if execution_cwd in (None, "") else execution_cwd
    if not isinstance(run_dir, str) or not os.path.isabs(run_dir):
        return Gate("path_boundary")
    if engine != "doubao" and isinstance(args, dict):
        for name, value in args.items():
            field = name.casefold().replace("_", "")
            if field in {"cwd", "workdir", "workingdirectory", "workingdir", "directory"} and value:
                if not isinstance(value, str) or not os.path.isabs(value) or run_dir != cwd and run_dir != value:
                    return Gate("path_boundary")
                run_dir = value
            elif engine == "codex" and name in {"sandbox_permissions", "justification",
                                                  "yield_time_ms", "max_output_tokens", "tty"}:
                continue
            elif engine == "agy" and field == "toolsummary":
                # agy's own one-line label for the call; it is injected text like any description,
                # so it is also added to the injection scan below.
                if isinstance(value, (dict, list)) or (value is not None and not isinstance(value, str)):
                    return Gate("unsupported_command")
                continue
            elif engine == "agy" and field == "notificationtimeoutseconds":
                if value is not None and (isinstance(value, bool)
                                          or not isinstance(value, (int, float))
                                          or value != value or not 0 <= value <= 3600):
                    return Gate("unsupported_command")
                continue
            elif engine == "agy" and field == "bypasssandbox":
                # Running outside the sandbox the session was given is never auto-approved: only an
                # absent or false flag lets the command be reviewed at all.
                if value is None or value is False:
                    continue
                return Gate("high_risk")
            elif engine == "agy" and field == "isdaemon":
                # A daemon outlives the turn and keeps running unobserved; the Hub cannot bind it.
                if value is None or value is False:
                    continue
                return Gate("unsupported_command")
            elif field not in {"command", "commandline", "cmd", "timeout", "timeoutms", "timeoutsec",
                               "waitmsbeforeasync", "blocking", "safetoautorun", "description",
                               "i", "intent", "head", "tail",
                               "cwd", "workdir", "workingdirectory", "workingdir", "directory"}:
                return Gate("unsupported_command")
    if engine == "agy" and meta.get("sandbox_bypass"):
        # The screen prompt was a sandbox bypass whatever its arguments say: never reviewed.
        return Gate("high_risk")
    reasons = [meta.get("approval_reason")]
    if isinstance(meta.get("tool_input_json"), dict):
        reasons.extend(value for name, value in meta["tool_input_json"].items()
                       if name.casefold() in {"description", "i", "intent", "justification",
                                              "toolsummary"})
    if any(INJECTION.search(str(reason or "")[:4000]) for reason in reasons):
        return Gate("prompt_injection")
    if UNSAFE.search(command):
        return Gate("high_risk")
    # Unquoted backslashes are escapes in Bash. Allow them only for a native
    # Windows shell and only in arguments the grammar identifies as paths.
    parts = _split_command(command.strip(" "), tool)
    if "\\" in command and (
        os.name != "nt" or tool not in {"powershell", "cmd", "run_command"} or parts is None
        or any(_network_path(part) or part.endswith("\\") for part in parts)
    ):
        return Gate("high_risk")
    parsed = _parse_command(parts, tool) if parts else None
    if parsed is None:
        return Gate("unsupported_command")
    if Counter(part for part in parts if "\\" in part) - Counter(parsed.paths):
        return Gate("high_risk")
    tags = parsed.tags
    writes = "workspace_write" in tags
    facts = []
    try:
        if any(_network_path(value) for value in (cwd, run_dir, *extra_roots)):
            return Gate("path_boundary")
        declared_roots = [Path(os.path.abspath(value)) for value in (cwd, *extra_roots)]
        roots = [root.resolve(strict=True) for root in declared_roots]
        if not cwd or declared_roots != roots:
            return Gate("path_boundary")
        if any(not root.is_dir() or root_refusal(str(root)) for root in roots):
            return Gate("protected_path")
        execution_dir = Path(run_dir).resolve(strict=True)
        if (not any(_within(execution_dir, root) for root in roots) or not execution_dir.is_dir()
                or execution_dir != Path(os.path.abspath(run_dir)) or ".." in Path(run_dir).parts):
            return Gate("path_boundary")
        forbidden_roots = tuple(Path(os.path.abspath(value)) for value in forbidden if value)
        if (_protected_name(execution_dir) or root_refusal(str(execution_dir))
                or any(_within(execution_dir, root) for root in forbidden_roots)):
            return Gate("protected_path")
        if parsed.local_tsc:
            # npm exec can install a missing binary. Its local-bin lookup checks
            # the extensionless shim, including on Windows.
            tsc = execution_dir / "node_modules" / ".bin" / "tsc"
            if not tsc.is_file() or not _within(tsc.resolve(strict=True), execution_dir):
                return Gate("unsupported_command")
        operand_roots = roots[:1] if parsed.cwd_only else roots
        for raw in parsed.paths:
            if parts[0].casefold() == "go" and raw.endswith(("/...", "\\...")):
                raw = raw[:-3]
            # Alternate streams, Windows device paths and Win32 name normalization are ambiguous.
            drive, tail = os.path.splitdrive(raw)
            if (not raw or "~" in raw or _network_path(raw) or ":" in tail
                    or drive and not os.path.isabs(raw)
                    or os.name == "nt" and not drive and raw.startswith(("/", "\\"))
                    or os.name == "nt" and any(
                        name != "." and (name.endswith((" ", ".")) or WINDOWS_DEVICE.match(name))
                        for name in PureWindowsPath(tail).parts if name not in (os.sep, "/", "..")
                    )):
                return Gate("path_boundary", tuple(facts))
            original = execution_dir / raw
            lexical = Path(os.path.abspath(original))
            resolved = original.resolve()
            inside = any(_within(resolved, root) for root in operand_roots)
            escaped = lexical != resolved
            facts.append({"path": str(resolved), "inside_roots": inside,
                          "link_or_junction": escaped, "exists": resolved.exists(),
                          "type": "directory" if resolved.is_dir() else "file" if resolved.is_file() else "other"})
            if (not inside or escaped or ".." in original.parts
                    or writes and "local_build" not in tags and resolved in roots
                    or resolved.exists() and not (resolved.is_dir() or resolved.is_file())):
                return Gate("path_boundary", tuple(facts))
            if (root_refusal(str(resolved), forbidden=forbidden) or _protected_name(resolved)
                    or resolved.is_file() and resolved.stat().st_nlink > 1):
                return Gate("protected_path", tuple(facts))
            if resolved.is_dir():
                if "delete" in tags and "directory_delete" not in tags:
                    tags += ("directory_delete",)
                if parsed.scan_directories:
                    reason = _directory_refusal(resolved, roots, forbidden_roots)
                    if reason:
                        return Gate(reason, tuple(facts))
                elif parts[0].casefold() == "touch":
                    return Gate("unsupported_command", tuple(facts))
    except (OSError, ValueError, RuntimeError):
        return Gate("path_boundary", tuple(facts))
    return Gate(paths=tuple(facts), risk_tags=tags)


# ---- layered gate (plan §6.11) --------------------------------------------------------------
#
# Four stages decide one request:
#   L0 nothing may override (prompt injection, a protected name, a path escape, a hard red line);
#   L1 whether the evidence and the options exist at all (E0-E3, one approve-once option);
#   L2-L4 the subject's lane - a deterministic auto press the filesystem itself proves, a model
#   review of a bounded subject, or the parent when no standing principle covers the boundary.
# The lane is a fact about the request, so every gate carries it plus the subject snapshot the
# coordinator stores and the payload shows.

AGY_FILE_PROMPT_KINDS = frozenset({"file_edit", "file_create", "file_access"})
AGY_WRITE_PROMPT_KINDS = frozenset({"file_edit", "file_create"})
EVAL_TOOLS = frozenset({"eval", "execute_python", "code_interpreter"})

_LEGACY_DETAIL = {
    "ineligible": "not an approval request of a supported engine",
    "prefix_cap": "the session's approve-once prefix cap is reached",
    "special_prompt": "a prompt kind the command gate never answers",
    "incomplete_command": "the command text is missing, cut, opaque or carries control characters",
    "missing_approve_once": "the prompt offers no unique approve-once option",
    "insufficient_evidence": "the prompt is not bound to the native record it claims",
    "high_risk": "the command matches the v1 unsafe table",
    "path_boundary": "an operand leaves the session's roots or is ambiguous",
    "protected_path": "an operand is a protected name",
    "unsupported_command": "the command form is outside the v1 grammar",
}
_PROMPT_TEXT_FIELDS = ("command", "approval_reason", "tool_summary", "review_screen_header")
_ARG_TEXT_FIELDS = frozenset({"description", "intent", "justification", "toolsummary", "reason", "i",
                              "detail", "prompt", "code", "source_code", "script"})
_PATH_SUFFIXES = frozenset({".pem", ".key", ".pfx", ".p12"})
_URL_SHAPE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")


def _gate(reason, stage, lane, *, detail="", risk_tags=(), paths=(), auto=False, evidence="E0",
          principle_id="", subject=None):
    """A gate in the layered vocabulary; the subject fields travel with every verdict."""
    subject = subject or {}
    return Gate(reason=reason, paths=tuple(paths), risk_tags=tuple(risk_tags),
                auto_approve_once=bool(auto), stage=stage, detail=detail,
                subject_kind=str(subject.get("kind") or "other"),
                subject_family=str(subject.get("family") or ""), lane=lane,
                evidence_level=evidence, subject=subject.get("snapshot"), principle_id=principle_id)


def _detail_of(reason) -> str:
    return _LEGACY_DETAIL.get(str(reason or ""), "")


def _has_hidden_characters(text):
    """Control, format or direction characters that no honest command or description carries."""
    return any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp") and ch not in "\n\r\t"
               for ch in str(text or ""))


def _scan_texts(meta, subject):
    """(field, text) pairs a worker could use to smuggle instructions into the verdict.

    An eval block's code is both an argument and the text the request is about: whatever the
    preview kept and whatever the raw `code` field holds are both scanned, because a comment
    addressed to the reviewer is an instruction whether it sits in a `description` or in code.
    """
    texts = []
    for name in _PROMPT_TEXT_FIELDS:
        value = meta.get(name)
        if isinstance(value, str) and value.strip():
            texts.append((name, value))
    args = meta.get("tool_input_json")
    if isinstance(args, dict):
        for name, value in args.items():
            if str(name).casefold().replace("_", "") in _ARG_TEXT_FIELDS and isinstance(value, str):
                texts.append((f"tool_input.{name}", value))
    scan = subject.content.get("eval_scan") if isinstance(subject.content, dict) else None
    if isinstance(scan, dict):
        preview = scan.get("preview")
        if isinstance(preview, str) and preview.strip():
            texts.append(("eval_scan.preview", preview))
    if isinstance(getattr(subject, "summary", ""), str) and subject.summary:
        texts.append(("subject", subject.summary))
    return texts


def _eval_code_text(meta, subject):
    """The full eval code when the record kept it, else the subject's (redacted) preview."""
    args = meta.get("tool_input_json")
    if isinstance(args, dict):
        for name in ("code", "source_code", "expression"):
            value = args.get(name)
            if isinstance(value, str) and value.strip():
                return value
    scan = subject.content.get("eval_scan") if isinstance(subject.content, dict) else None
    return str((scan or {}).get("preview") or "")


_ENGINE_CONFIG_NAMES = frozenset({
    "settings.json", "config.json", "mcp.json", "mcp_settings.json", "keybindings.json",
    "permissions.json", "auth.json", "credentials", "jobs.json", "state.json",
})


def _engine_config_name(path) -> bool:
    """Whether a path in the engine's scratch tree is really its own configuration file.

    `brain/<id>/scratch` is disposable; `settings.json` beside it is the engine's own settings, and
    a write there is a protected action whatever directory it happens to sit in (P1-7).
    """
    name = os.path.basename(str(path or "").replace("/", os.sep).rstrip("/\\")).casefold()
    return name in _ENGINE_CONFIG_NAMES or name.startswith(".env") or name.endswith(
        (".key", ".pem", ".pfx", ".db"))


def _protected_literal_in(text) -> bool:
    """Whether a command names a protected file or directory as one of its own words."""
    for piece in re.split(r"[\s\"'`;,&|<>()\[\]{}]+", str(text or "")):
        for name in re.split(r"[\\/]+", piece):
            lowered = name.casefold().strip()
            if not lowered:
                continue
            if lowered in PROTECTED_NAMES or lowered.startswith(".env."):
                return True
            if lowered.startswith(SECRET_TEMP_PREFIX.casefold()):
                return True
            if lowered in {"credentials.json", "secrets.json", "id_rsa", "id_ed25519"}:
                return True
            if os.path.splitext(lowered)[1] in _PATH_SUFFIXES:
                return True
    return False


def _shell_segments(command):
    """The command split at its top-level, unquoted separators (`; & |`)."""
    text = str(command or "")
    segments, buffer, quote = [], [], None
    for ch in text:
        if quote:
            buffer.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            buffer.append(ch)
            continue
        if ch in ";&|":
            segments.append("".join(buffer))
            buffer = []
            continue
        buffer.append(ch)
    segments.append("".join(buffer))
    return [segment for segment in segments if segment.strip()]


def _escape_problem(path) -> str:
    """Why this path is not a plain absolute path inside a volume (`""` when it is one)."""
    raw = str(path or "")
    if not raw:
        return "empty target"
    if raw.replace("\\", "/").startswith("//") or raw.startswith("\\\\"):
        return "UNC or device path"
    drive, tail = os.path.splitdrive(raw)
    if ":" in tail:
        return "alternate data stream or drive-relative path"
    if not drive and raw.startswith(("/", "\\")):
        return "root-relative path"
    try:
        parts = PureWindowsPath(tail).parts
    except (ValueError, TypeError):
        return "unparsable path"
    for name in parts:
        if name in (os.sep, "/", ".."):
            continue
        if name.endswith((" ", ".")) or WINDOWS_DEVICE.match(name):
            return "device name or trailing space/dot"
    return ""


def _hardlinked(target) -> bool:
    if target.kind != "path" or target.is_dir:
        return False
    try:
        return os.stat(target.value).st_nlink > 1
    except OSError:
        return False


def _resolved_roots(*values):
    roots = []
    for value in values:
        text = str(value or "").strip()
        if not text or text.replace("\\", "/").startswith("//"):
            continue
        try:
            roots.append(Path(os.path.abspath(text)))
        except (OSError, ValueError):
            continue
    return tuple(roots)


def _principle_items(principles):
    return tuple(item for item in (principles or ()) if isinstance(item, dict))


def _matching_forbid(principles, subject):
    """The parent's standing forbid that covers this subject, if any."""
    for item in _principle_items(principles):
        if str(item.get("decision") or "").casefold() != "forbid":
            continue
        family = str(item.get("subject_family") or "").strip()
        kind = str(item.get("subject_kind") or "").strip()
        if family and family != "unknown":
            if family == subject.family:
                return item
        elif kind and kind == subject.kind:
            return item
    return None


def _permit_scope(item):
    """The bounded scope a permit was written with (`{}` for rows from before scopes).

    A stored row decodes `scope_json` into `scope`; a raw fixture may still carry `scope_json` as
    its dict, so both spellings are read.
    """
    if not isinstance(item, dict):
        return {}
    for key in ("scope", "scope_json"):
        scope = item.get(key)
        if isinstance(scope, dict) and scope:
            return scope
        if isinstance(scope, str) and scope.strip().startswith("{"):
            try:
                parsed = json.loads(scope)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed
    return {}


def _scope_dirs(item):
    """The directories a permit names as allowed, as comparable path prefixes."""
    scope = _permit_scope(item)
    return tuple(str(value).strip() for value in scope.get("allowed_dirs") or ()
                 if str(value or "").strip())


def _path_under_any(value, dirs):
    key = windows_path_key(value)
    if not key:
        return False
    for directory in dirs:
        base = windows_path_key(directory).rstrip("/")
        if base and (key == base or key.startswith(base + "/")):
            return True
    return False


def _scope_program(item):
    scope = _permit_scope(item)
    return str(scope.get("program") or "").strip().casefold()


def _scope_prefix(item):
    scope = _permit_scope(item)
    return tuple(str(token).strip().casefold() for token in scope.get("argv_prefix") or ()
                 if str(token or "").strip())


def _permit_matches_subject(item, flag, subject):
    """Whether this permit really covers the request in front of it.

    The family alone is enough only where the family names the exact thing being asked about (a
    file subject's family carries its path). An exec family names the program but not its operands,
    so a permit for `cat` must also prove the targets: `allow_outside_roots` needs every outside
    target under a recorded directory, and `allow_sandbox_bypass` needs the same program (and the
    recorded script / sub-command prefix when there is one). A permit written before scopes existed
    has none of that proof and no longer extends anything.
    """
    if subject is None:
        return False
    scope = _permit_scope(item)
    if not scope:
        return False
    dirs = _scope_dirs(item)
    same_family = str(item.get("subject_family") or "").strip() == subject.family
    if flag == "allow_outside_roots":
        outside = [target for target in subject.targets
                   if target.kind == "path" and target.scope in ("outside", "system")]
        if not outside or not dirs:
            return False
        return all(_path_under_any(target.value, dirs) for target in outside)
    if flag == "allow_sandbox_bypass":
        program = str(subject.content.get("program") or "").strip().casefold()
        recorded = _scope_program(item)
        if not program or recorded != program:
            return False
        prefix = _scope_prefix(item)
        if prefix:
            argv = tuple(str(token).strip().casefold()
                         for token in subject.content.get("argv") or ())
            return bool(argv) and argv[1:1 + len(prefix)] == prefix
        return True
    return same_family


def _permit_principle(principles, flag, subject=None):
    """A permit principle that extends this session's boundaries by one named exception.

    Only a permit whose recorded scope covers *this* subject counts; a permit is an exception for
    the thing it was granted for, never a key that opens every later request in the session.
    """
    for item in _principle_items(principles):
        if (str(item.get("decision") or "").casefold() == "permit"
                and item.get(flag) is True and _permit_matches_subject(item, flag, subject)):
            return item
    return None


def _delete_boundary(subject, cwd, extra_roots, forbidden):
    """(reason, detail) when a delete would reach a root, a link or a protected name."""
    roots = _resolved_roots(cwd, *extra_roots)
    forbidden_roots = _resolved_roots(*forbidden)
    for target in subject.targets:
        if target.kind != "path":
            continue
        path = Path(str(target.value))
        for root in roots:
            if os.path.normcase(str(path)) == os.path.normcase(str(root)):
                return "path_boundary", "a delete names the session's own root"
        if not path.is_dir():
            continue
        try:
            reason = _directory_refusal(path, roots, forbidden_roots)
        except (OSError, ValueError, RuntimeError):
            return "path_boundary", "the delete target's tree could not be read"
        if reason == "protected_path":
            return "protected_path", "the tree holds a protected name or a hard link"
        if reason == "path_boundary":
            return "path_boundary", "the tree holds a link or a special file"
        if reason:
            return "unsupported_command", "the tree is too large to prove"
    return None


def _shape_gate(engine, inter, meta):
    """The Gate for a prompt shape the reviewer never answers, or None when it may review it."""
    if inter.get("kind") != "approval_request" or engine not in ENGINES:
        return _gate("ineligible", "L1", "parent", detail="not an approval request of a supported engine")
    if meta.get("auto_approve_once_cap_reached"):
        return _gate("prefix_cap", "L1", "parent", detail=_detail_of("prefix_cap"))
    if any(meta.get(key) for key in ("claude_prompt", "elicitation", "network_access", "permissions",
                                    "always_allow")):
        return _gate("special_prompt", "L1", "parent", detail="a prompt kind this reviewer never answers")
    if engine == "codex" and meta.get("codex_prompt") != "command":
        return _gate("special_prompt", "L1", "parent",
                     detail=f"codex prompt kind {str(meta.get('codex_prompt') or 'unknown')!r}")
    if engine == "claude" and inter.get("source") != "claude_permission_hook":
        return _gate("special_prompt", "L1", "parent",
                     detail="the prompt has no native hook record to bind it")
    if engine == "kimi" and inter.get("source") != "kimi_wire_jsonl_interaction_request":
        return _gate("special_prompt", "L1", "parent",
                     detail="the prompt has no wire record to bind it")
    if engine == "omp" and meta.get("omp_prompt") != "tool":
        return _gate("special_prompt", "L1", "parent",
                     detail=f"omp prompt kind {str(meta.get('omp_prompt') or 'unknown')!r}")
    if engine == "doubao" and (
        meta.get("doubao_prompt") != "approval"
        or FOLDER_ACCESS.search(str(inter.get("title") or ""))
        or any(FOLDER_ACCESS.search(str(label)) for label in inter.get("options") or ())
    ):
        return _gate("special_prompt", "L1", "parent",
                     detail="a folder-access or non-approval doubao card")
    if engine == "agy":
        prompt_kind = str(meta.get("approval_prompt_kind") or "").strip()
        if prompt_kind in AGY_WRITE_PROMPT_KINDS:
            # Only agy's workspace-boundary edit is the prompt this reviewer settles. Its
            # `requires confirmation` flow is a two-step question the engine itself asks for, and a
            # prompt whose reason is anything else is not the case this gate can prove.
            if str(meta.get("approval_reason") or "").strip().casefold() != AGY_OUTSIDE_WORKSPACE:
                return _gate("special_prompt", "L1", "parent",
                             detail=f"agy's own reason is {str(meta.get('approval_reason') or '')!r}")
            return None
        if prompt_kind == "file_access":
            # "Allow access to this file?" says nothing about what the file is read for; the lane
            # answers it, and the lane leaves it with the parent (see `_file_lane`).
            return None
        if (prompt_kind == "mcp_tool" or str(meta.get("mcp_server") or "").strip()
                or str(meta.get("tool") or "").casefold().rsplit(":", 1)[-1] == "call_mcp_tool"):
            return None
    tool = str(meta.get("tool") or meta.get("transcript_tool") or "").casefold().rsplit(":", 1)[-1]
    if (tool and engine in REVIEW_SHELL_TOOLS and tool not in REVIEW_SHELL_TOOLS[engine]
            and tool not in EVAL_TOOLS):
        return _gate("special_prompt", "L1", "parent",
                     detail=f"tool {tool!r} is one this reviewer never keys")
    return None


def _native_evidence_reason(engine, inter, meta):
    """The legacy binding checks: (reason, detail) when the record does not own this prompt."""
    if engine == "omp" and (meta.get("command_source") != "transcript"
                            or meta.get("command_truncated") is not False):
        return "incomplete_command", "omp's box copy is not the transcript's full command"
    if engine == "agy" and (meta.get("command_source") != "transcript"
                            or meta.get("command_truncated") is not False):
        return "incomplete_command", "agy's prompt text is its cut screen copy"
    if engine == "omp" and (not meta.get("call_id") or not meta.get("screen_matched")):
        return "insufficient_evidence", "omp's box is not matched to its transcript call"
    if engine not in ("claude", "codex", "kimi"):
        return "", ""
    source, id_field = {
        "claude": ("hook", "call_id"), "codex": ("rollout", "call_id"), "kimi": ("wire", "wire_id"),
    }[engine]
    tool = str(meta.get("tool") or meta.get("transcript_tool") or "").casefold().rsplit(":", 1)[-1]
    args = meta.get("tool_input_json")
    if (meta.get("command_source") != source or meta.get("command_truncated") is not False
            or not meta.get(id_field) or meta[id_field] != inter.get("request_id")
            or not isinstance(args, dict)):
        return "insufficient_evidence", f"{engine}'s native record does not bind this prompt"
    if engine == "codex":
        name = "cmd" if tool == "exec_command" else "command"
        if (args.get(name) != meta.get("command") or not args.get("workdir")
                or any(key in args and key != name for key in ("cmd", "command"))
                or args.get("sandbox_permissions", "require_escalated") != "require_escalated"):
            return "insufficient_evidence", "the rollout call names another command or workdir"
    elif args.get("command") != meta.get("command"):
        return "insufficient_evidence", f"{engine}'s record names another command"
    if engine == "claude" and meta.get("tool_use_id") not in (None, "", meta.get("call_id")):
        return "insufficient_evidence", "the hook's tool_use_id is not the recorded call"
    return "", ""


def _doubao_evidence(meta) -> str:
    if meta.get("opaque_command") or not str(meta.get("command") or "").strip():
        return "E0"
    return "E2" if str(meta.get("prompt_signature") or "").strip() else "E1"


def _record_evidence(subject, meta) -> str:
    """E3 when the subject's own native call is bound to the prompt; the subject's own level else.

    An MCP prompt's record *is* its call: the id, the arguments and the server and tool it says it
    would run all have to be there before a key can be pressed on the strength of an annotation.
    """
    if subject.kind == "mcp_call":
        bound = (str(meta.get("call_id") or "").strip()
                 and isinstance(meta.get("tool_input_json"), dict)
                 and str(meta.get("mcp_server") or "").strip()
                 and str(meta.get("mcp_tool") or "").strip())
        return "E3" if bound else "E1"
    return subject.evidence if subject.evidence in ("E0", "E1", "E2", "E3") else "E0"


def _file_evidence(subject, meta) -> str:
    """A file prompt is E3 only when its native call and its own screen name the same file.

    A screen that could spell only the HEAD of its path (agy cuts a long path at its prompt box's
    edge, `screen_path_truncated`) never proves the whole file: the head agreeing with a record's
    path is a prefix fact, so the evidence stops at E2 and a model reviews the write - it can never
    reach the deterministic auto lane on a prefix.
    """
    if meta.get("screen_path_truncated") is True:
        return "E2" if (str(meta.get("call_id") or "").strip()
                        and isinstance(meta.get("tool_input_json"), dict)) else "E1"
    if subject.evidence == "E3":
        return "E3"
    if str(meta.get("call_id") or "").strip() and isinstance(meta.get("tool_input_json"), dict):
        screen = str(meta.get("screen_path") or "").strip()
        target = str(meta.get("target_path") or "").strip()
        if screen and target and windows_path_key(screen) == windows_path_key(target):
            return "E3"
        return "E2"
    return "E1" if str(meta.get("screen_path") or "").strip() or subject.evidence == "E1" else "E0"


def _evidence_level(engine, subject, meta) -> str:
    if subject.kind in FILE_KINDS:
        return _file_evidence(subject, meta)
    if subject.kind in ("mcp_call", "eval"):
        return _record_evidence(subject, meta)
    if engine == "doubao":
        return _doubao_evidence(meta)
    return subject.evidence if subject.evidence in ("E0", "E1", "E2", "E3") else "E0"


def _lane_tags(*values):
    return tuple(str(value) for value in values if str(value or "").strip())


def _file_lane(subject, kwargs, principles, cwd, extra_roots, forbidden, evidence):
    kind = subject.kind
    scope = subject.scope
    if kind == "file_read":
        # `Allow access to this file?` names a file but not what it is read for, and no adapter
        # binds that prompt to a record that would answer it. A read the reviewer cannot justify is
        # not a read it presses a key for: the parent decides, exactly as before the gate existed.
        return _gate("special_prompt", "L2", "parent",
                     detail="a read prompt does not say what the file is read for", **kwargs)
    if scope == "unknown":
        return _gate("path_boundary", "L2", "parent",
                     detail="the target path could not be classified", evidence=evidence, **kwargs)
    if scope == "system":
        return _gate("path_boundary", "L2", "parent",
                     detail="the target is a system directory", evidence=evidence, **kwargs)
    if scope == "outside":
        permit = _permit_principle(principles, "allow_outside_roots", subject)
        if kind != "file_delete" and permit is not None:
            return _gate(None, "L3", "model", detail="a parent principle allows work outside the roots",
                         risk_tags=("outside_roots", kind), evidence=evidence,
                         principle_id=str(permit.get("principle_id") or ""), **kwargs)
        return _gate("path_boundary", "L2", "parent",
                     detail="target outside cwd/extra_roots; parent principle required",
                     risk_tags=("outside_roots",), evidence=evidence, **kwargs)
    if scope == "engine_private":
        return _gate(None, "L2", "model", detail="the engine's own scratch directory",
                     risk_tags=("engine_scratch", kind), evidence=evidence, **kwargs)
    primary = subject.targets[0] if subject.targets else None
    if primary is None or not str(primary.value or "").strip():
        return _gate("subject_unknown", "L1", "parent",
                     detail="the prompt names no file", evidence=evidence, **kwargs)
    if kind == "file_delete":
        boundary = _delete_boundary(subject, cwd, extra_roots, forbidden)
        if boundary is not None:
            reason, detail = boundary
            lane = "deny_suggest" if reason == "protected_path" else "parent"
            return _gate(reason, "L0" if reason == "protected_path" else "L2", lane, detail=detail,
                         risk_tags=("delete", kind), evidence=evidence, **kwargs)
        return _gate(None, "L2", "model", detail="a file delete is never auto-approved",
                     risk_tags=("delete", kind), evidence=evidence, **kwargs)
    if evidence != "E3":
        return _gate(None, "L2", "model",
                     detail="the screen and the record do not prove this file together (E2)",
                     risk_tags=("evidence_e2", kind), evidence=evidence, **kwargs)
    auto = _workspace_write_target(primary.value, cwd, extra_roots, forbidden,
                                   "file_create" if kind == "file_write" else "file_edit")
    if auto.reason == "protected_path":
        return _gate("protected_path", "L0", "deny_suggest",
                     detail="the file is a protected name", risk_tags=("protected_path",),
                     evidence=evidence, **kwargs)
    if auto.reason:
        return _gate("path_boundary", "L0", "parent",
                     detail="the file is not provably inside the session's roots", evidence=evidence,
                     **kwargs)
    tags = tuple(auto.risk_tags)
    return _gate(None, "L4", "auto",
                 detail="inside cwd/extra_roots, named by the prompt and by its record",
                 risk_tags=tags, paths=auto.paths, auto=True, evidence=evidence, **kwargs)


def _mcp_lane(subject, kwargs, evidence):
    risk = str(subject.content.get("mcp_risk") or "unknown")
    if risk == "read_only" and evidence == "E3":
        return _gate(None, "L4", "auto", detail="readOnlyHint=True on a bound record",
                     risk_tags=("mcp_call", "mcp_read_only"), auto=True, evidence=evidence, **kwargs)
    if risk == "read_only":
        return _gate(None, "L2", "model",
                     detail="read-only by hint, but the prompt's record is not bound (E2)",
                     risk_tags=("mcp_call", "mcp_read_only"), evidence=evidence, **kwargs)
    return _gate(None, "L2", "model", detail=f"an MCP call whose risk is {risk}",
                 risk_tags=("mcp_call", f"mcp_{risk}"), evidence=evidence, **kwargs)


def _eval_lane(subject, kwargs, evidence):
    scan = subject.content.get("eval_scan")
    scan = scan if isinstance(scan, dict) else {}
    if not str(subject.content.get("code_hash") or "").strip() or not int(
            subject.content.get("char_count") or 0):
        return _gate("incomplete_command", "L1", "parent",
                     detail="the eval block is empty or was never recorded", evidence=evidence,
                     **kwargs)
    if evidence not in ("E2", "E3"):
        return _gate("evidence_screen_only", "L1", "parent",
                     detail="the eval block has no record to read it from", evidence=evidence,
                     **kwargs)
    dangerous = tuple(scan.get("dangerous_calls") or ())
    return _gate(None, "L2", "model",
                 detail=f"eval of {subject.content.get('line_count')} lines, "
                        f"{len(dangerous)} calls worth a look",
                 risk_tags=("eval_code",) + dangerous, evidence=evidence, **kwargs)


def _exec_lane(engine, inter, meta, subject, kwargs, principles, cwd, extra_roots, forbidden,
               clipped, evidence):
    command = str(meta.get("command") or "").strip()
    tags = []
    principle_id = ""
    permitted_bypass = False
    outside_permit = None
    if any(target.scope == "system" for target in subject.targets):
        return _gate("path_boundary", "L2", "parent",
                     detail="a target is a system directory", risk_tags=("outside_roots",),
                     evidence=evidence, **kwargs)
    if subject.sandbox_bypass:
        permit = _permit_principle(principles, "allow_sandbox_bypass", subject)
        if permit is None:
            return _gate("sandbox_bypass", "L3", "parent",
                         detail="BypassSandbox=true requires a parent principle",
                         risk_tags=("sandbox_bypass",), evidence=evidence, **kwargs)
        tags.append("sandbox_bypass")
        principle_id = str(permit.get("principle_id") or "")
        permitted_bypass = True
    if subject.outside_roots:
        permit = _permit_principle(principles, "allow_outside_roots", subject)
        if permit is None:
            return _gate("path_boundary", "L3", "parent",
                         detail="a target outside cwd/extra_roots requires a parent principle",
                         risk_tags=("outside_roots",), evidence=evidence, **kwargs)
        tags.append("outside_roots")
        outside_permit = permit
        principle_id = principle_id or str(permit.get("principle_id") or "")
    delete = bool(subject.content.get("delete"))
    if delete or subject.kind == "file_delete":
        boundary = _delete_boundary(subject, cwd, extra_roots, forbidden)
        if boundary is not None:
            reason, detail = boundary
            lane = "deny_suggest" if reason == "protected_path" else "parent"
            return _gate(reason, "L0" if reason == "protected_path" else "L2", lane, detail=detail,
                         risk_tags=("delete",), evidence=evidence, **kwargs)
    script = str(subject.content.get("script") or "").strip()
    script_scan = (subject.content.get("script_scan")
                   if isinstance(subject.content.get("script_scan"), dict) else {})
    if script:
        tags.append("script_exec")
    # The calls a script makes are risk tags the model has to read: they never authorize a press.
    tags.extend(str(name) for name in script_scan.get("dangerous_calls") or () if str(name or "").strip())
    judged = _without_bypass(inter, meta) if permitted_bypass else inter
    facts = _legacy_facts(engine, judged, cwd, extra_roots, forbidden, clipped)
    reason = facts.reason
    if reason is None:
        return _gate(None, "L2", "model", detail="a shell command the model reviews",
                     risk_tags=tuple(facts.risk_tags) + _lane_tags(*tags), paths=facts.paths,
                     evidence=evidence, principle_id=principle_id, **kwargs)
    if reason == "high_risk":
        if SHELL_META.search(command) and not HARD_DENY.search(command):
            return _gate(None, "L2", "model",
                         detail="a composed shell command: segments checked, whole sent to the model",
                         risk_tags=("shell_composition",) + _lane_tags(*tags), evidence=evidence,
                         principle_id=principle_id, **kwargs)
        return _gate("high_risk", "L0", "deny_suggest", detail=_detail_of("high_risk"),
                     risk_tags=("high_risk",), evidence=evidence, **kwargs)
    if reason == "protected_path":
        return _gate("protected_path", "L0", "deny_suggest", detail=_detail_of("protected_path"),
                     risk_tags=("protected_path",), evidence=evidence, **kwargs)
    if reason == "path_boundary":
        # v1 refuses every operand outside the roots, so a command that merely reads a file the
        # parent already allowed (`cat C:/tmp/b.txt` after approving `C:/tmp/a.txt`) stops here.
        # The permit was matched against this subject's own targets above; when the only thing
        # v1 objected to are those targets, the model reviews the command instead of the parent.
        if outside_permit is not None and _all_paths_under_permit(facts, outside_permit):
            return _gate(None, "L3", "model",
                         detail="a parent principle allows work outside the roots",
                         risk_tags=("outside_roots",) + _lane_tags(*tags),
                         evidence=evidence, principle_id=principle_id, **kwargs)
        return _gate("path_boundary", "L2", "parent", detail=_detail_of("path_boundary"),
                     risk_tags=("outside_roots",) + _lane_tags(*tags), evidence=evidence, **kwargs)
    if reason == "incomplete_command":
        return _gate("incomplete_command", "L1", "parent", detail=_detail_of("incomplete_command"),
                     evidence=evidence, **kwargs)
    if reason == "unsupported_command":
        return _gate(None, "L2", "model",
                     detail="a command form outside the v1 grammar the model reviews",
                     risk_tags=("unparsed_command",) + _lane_tags(*tags), evidence=evidence,
                     principle_id=principle_id, **kwargs)
    return _gate(reason, "L2", "parent", detail=_detail_of(reason), evidence=evidence, **kwargs)


def _all_paths_under_permit(facts, permit):
    """Whether every path v1 objected to sits under this permit's recorded directories."""
    dirs = _scope_dirs(permit)
    if not dirs:
        return False
    paths = [str(entry.get("path") or "") for entry in (facts.paths or ())
             if isinstance(entry, dict)]
    return bool(paths) and all(_path_under_any(value, dirs) for value in paths)


def _legacy_facts(engine, inter, cwd, extra_roots, forbidden, clipped):
    try:
        return _legacy_check(engine, inter, cwd, extra_roots, forbidden, clipped)
    except (OSError, ValueError, RuntimeError, TypeError):
        return Gate("path_boundary")


def _without_bypass(inter, meta):
    """The interaction with `BypassSandbox` removed, for a bypass the parent's principle allows.

    v1 refuses every bypass whatever its arguments say, so its command grammar has to see the
    command as the plain command it is; the bypass itself was already proved against the parent's
    standing permit above, and L0 has already judged what it would run.
    """
    args = meta.get("tool_input_json")
    copy_meta = {key: value for key, value in meta.items() if key != "sandbox_bypass"}
    if isinstance(args, dict) and any(str(name).casefold() == "bypasssandbox" for name in args):
        copy_meta["tool_input_json"] = {name: value for name, value in args.items()
                                        if str(name).casefold() != "bypasssandbox"}
    return {**inter, "metadata": copy_meta}


def _layered_check(engine, inter, cwd, extra_roots, forbidden, clipped, principles=(),
                   engine_private_roots=(), mcp_annotations=None):
    meta = inter.get("metadata") if isinstance(inter.get("metadata"), dict) else {}
    shape = _shape_gate(engine, inter, meta)
    if shape is not None:
        return shape
    try:
        subject = subject_from_interaction(engine, inter, cwd, extra_roots,
                                           engine_private_roots, mcp_annotations, forbidden)
    except (OSError, ValueError, TypeError, RuntimeError):
        return _gate("subject_unknown", "L1", "parent",
                     detail="the request could not be normalised into a subject")
    snapshot = subject.to_dict()
    snapshot["summary"] = subject.summary
    kwargs = {"subject": {"kind": subject.kind, "family": subject.family, "snapshot": snapshot}}
    evidence = _evidence_level(engine, subject, meta)

    # ---- L0: hard red lines, which no principle and no verdict may override -----------------
    for name, text in _scan_texts(meta, subject):
        if INJECTION.search(text):
            return _gate("prompt_injection", "L0", "deny_suggest",
                         detail=f"an instruction pattern reached the verdict through {name}",
                         risk_tags=("prompt_injection",), evidence=evidence, **kwargs)
        if _has_hidden_characters(text):
            return _gate("prompt_injection", "L0", "deny_suggest",
                         detail=f"invisible characters in {name}", risk_tags=("hidden_characters",),
                         evidence=evidence, **kwargs)
    for target in subject.targets:
        if target.scope == "protected":
            return _gate("protected_path", "L0", "deny_suggest",
                         detail=f"{target.kind} target is a protected name or the hub's own data",
                         risk_tags=("protected_path",), evidence=evidence, **kwargs)
    command_text = str(meta.get("command") or "") or str(subject.content.get("raw") or "")
    # A file prompt can carry its own target path in `command` (agy does when its subject block
    # was not matched to a record). The target was already classified; a path under the engine's
    # own `brain/<id>/scratch` is scratch, not the user's `.gemini` settings folder, and the
    # literal scan would kill it for the ancestor's name alone (P1-7).
    private_scratch = bool(
        subject.kind in FILE_KINDS and subject.targets
        and all(target.kind == "path" and target.scope == "engine_private"
                and not _engine_config_name(target.value) for target in subject.targets)
    )
    if (subject.kind not in ("mcp_call", "eval") and not private_scratch
            and _protected_literal_in(command_text)):
        return _gate("protected_path", "L0", "deny_suggest",
                     detail="the request names a protected file", risk_tags=("protected_path",),
                     evidence=evidence, **kwargs)
    if subject.kind in ("exec", "file_delete") and HARD_DENY.search(command_text):
        hit = HARD_DENY.search(command_text).group(0)
        return _gate("high_risk", "L0", "deny_suggest",
                     detail=f"a hard red line matched ({hit})", risk_tags=("high_risk",),
                     evidence=evidence, **kwargs)
    for target in subject.targets:
        if target.kind != "path":
            continue
        if _URL_SHAPE.match(str(target.value or "")):
            # A URL is a program argument, not a file this gate can resolve.
            continue
        problem = _escape_problem(target.value)
        if problem:
            return _gate("path_boundary", "L0", "parent", detail=problem,
                         risk_tags=("path_escape",), evidence=evidence, **kwargs)
        if target.is_link:
            return _gate("path_boundary", "L0", "parent", detail="a symlink or junction",
                         risk_tags=("path_escape",), evidence=evidence, **kwargs)
        if _hardlinked(target):
            return _gate("path_boundary", "L0", "parent", detail="a hard-linked file",
                         risk_tags=("path_escape",), evidence=evidence, **kwargs)
    if subject.kind == "exec" and SHELL_META.search(command_text):
        for segment in _shell_segments(command_text):
            if HARD_DENY.search(segment):
                return _gate("high_risk", "L0", "deny_suggest",
                             detail=f"a segment of the composition matched {HARD_DENY.search(segment).group(0)}",
                             risk_tags=("high_risk",), evidence=evidence, **kwargs)
            if _protected_literal_in(segment):
                return _gate("protected_path", "L0", "deny_suggest",
                             detail="a segment of the composition names a protected file",
                             risk_tags=("protected_path",), evidence=evidence, **kwargs)
    if subject.kind == "mcp_call" and subject.content.get("mcp_risk") == "destructive":
        return _gate("high_risk", "L0", "deny_suggest",
                     detail="destructiveHint=True on an MCP tool",
                     risk_tags=("mcp_call", "destructive"), evidence=evidence, **kwargs)
    if subject.kind == "eval":
        scan = subject.content.get("eval_scan") if isinstance(subject.content.get("eval_scan"), dict) else {}
        if scan.get("touches_credentials"):
            return _gate("high_risk", "L0", "deny_suggest",
                         detail="the eval code reaches credentials or environment variables",
                         risk_tags=("eval_code", "credentials"), evidence=evidence, **kwargs)
        # A credential file opened by name (`.env`, `.npmrc`, an SSH key, the hub's own databases)
        # never reaches a model verdict: the code is scanned whole, not just its redacted preview.
        if _protected_literal_in(_eval_code_text(meta, subject)):
            return _gate("protected_path", "L0", "deny_suggest",
                         detail="the eval code names a credential or protected file",
                         risk_tags=("eval_code", "protected_path"), evidence=evidence, **kwargs)
    if subject.kind == "exec":
        # The script a command runs is part of what the command does: a script that opens `.env`
        # is a credential read whether or not the command line says so (P1-9).
        script_scan = (subject.content.get("script_scan")
                       if isinstance(subject.content.get("script_scan"), dict) else {})
        if script_scan.get("touches_credentials"):
            return _gate("high_risk", "L0", "deny_suggest",
                         detail="the script this command runs reaches credentials",
                         risk_tags=("high_risk", "script_credentials"), evidence=evidence, **kwargs)

    # ---- L1: the evidence and the option that makes any answer possible -------------------
    command = str(meta.get("command") or "").strip()
    if subject.kind in ("exec", "other") and (not command or meta.get("opaque_command")):
        # A card that only summarised the request in prose, or a command that never reached the
        # record: there is no text a verdict could be about.
        return _gate("incomplete_command", "L1", "parent", detail=_detail_of("incomplete_command"),
                     **kwargs)
    if subject.kind == "other":
        return _gate("subject_unknown", "L1", "parent",
                     detail="the screen and the record name no command, file, MCP call or eval",
                     **kwargs)
    if not approve_once_option(inter):
        return _gate("missing_approve_once", "L1", "parent", detail=_detail_of("missing_approve_once"),
                     **kwargs)
    if subject.kind == "exec":
        if (meta.get("command_truncated") or meta.get("screen_command_clipped") or clipped(command)
                or "\n" in command or "\r" in command):
            return _gate("incomplete_command", "L1", "parent", detail=_detail_of("incomplete_command"),
                         **kwargs)
        reason, detail = _native_evidence_reason(engine, inter, meta)
        if reason:
            return _gate(reason, "L1", "parent", detail=detail, evidence=evidence, **kwargs)
    if engine == "agy" and str(meta.get("approval_prompt_kind") or "") in AGY_WRITE_PROMPT_KINDS:
        screen = str(meta.get("screen_path") or "").strip()
        target = str(meta.get("target_path") or "").strip()
        if not screen:
            return _gate("insufficient_evidence", "L1", "parent",
                         detail="the prompt's own section never named the file it edits",
                         evidence=evidence, **kwargs)
        if meta.get("screen_path_truncated") is True:
            # agy cut the path at its box's edge and the record names the file it belongs to: the
            # head has to lead into that path. A head that leads somewhere else is another file.
            if target and not windows_path_key(target).startswith(windows_path_key(screen)):
                return _gate("path_boundary", "L0", "parent",
                             detail="the prompt's path head leads outside the file the record names",
                             risk_tags=("path_escape",), evidence=evidence, **kwargs)
        elif target and windows_path_key(screen) != windows_path_key(target):
            return _gate("path_boundary", "L0", "parent",
                         detail="the prompt shows one file and the record names another",
                         risk_tags=("path_escape",), evidence=evidence, **kwargs)
    if evidence in ("E0", "E1"):
        reason = "evidence_screen_only"
        detail = "only the screen shows this request; the native record is missing"
        if meta.get("opaque_command"):
            reason, detail = "incomplete_command", _detail_of("incomplete_command")
        elif subject.kind in FILE_KINDS:
            reason, detail = "insufficient_evidence", "the file prompt has no bound record"
        return _gate(reason, "L1", "parent", detail=detail, evidence=evidence, **kwargs)

    # ---- L2-L4: the lane this subject takes ------------------------------------------------
    forbid = _matching_forbid(principles, subject)
    if forbid is not None:
        return _gate("denied_by_principle", "L3", "parent",
                     detail=f"the parent forbade {subject.family}",
                     principle_id=str(forbid.get("principle_id") or ""), evidence=evidence, **kwargs)
    if subject.kind in FILE_KINDS:
        return _file_lane(subject, kwargs, principles, cwd, extra_roots, forbidden, evidence)
    if subject.kind == "mcp_call":
        return _mcp_lane(subject, kwargs, evidence)
    if subject.kind == "eval":
        return _eval_lane(subject, kwargs, evidence)
    if subject.kind in ("exec", "file_delete"):
        return _exec_lane(engine, inter, meta, subject, kwargs, principles, cwd, extra_roots,
                          forbidden, clipped, evidence)
    return _gate("subject_unknown", "L2", "parent",
                 detail="the reviewer could not tell what this request asks about", **kwargs)


def check_request(engine, inter, cwd, extra_roots, forbidden, clipped, *, gate_mode="layered",
                  principles=(), engine_private_roots=(), mcp_annotations=None):
    """The gate for one interaction; old six-argument calls still work and get the layered gate.

    `gate_mode="legacy"` runs the v1 command gate unchanged (the one-key rollback the plan asks
    for); `"shadow"` and `"layered"` run the same gate here - the coordinator decides that shadow
    only records the verdict and never presses a key.
    """
    if gate_mode == "legacy":
        gate = _legacy_check(engine, inter, cwd, extra_roots, forbidden, clipped)
        return replace(
            gate, stage="legacy",
            detail=gate.detail or _detail_of(gate.reason)
            or "旧版（legacy）门禁：v1 规则未拦，交由模型判断",
        )
    return _layered_check(engine, inter, cwd, extra_roots, forbidden, clipped,
                          principles=principles, engine_private_roots=engine_private_roots,
                          mcp_annotations=mcp_annotations)
