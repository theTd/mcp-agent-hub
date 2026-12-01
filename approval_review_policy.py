"""Deterministic gates for commands under review.

Each accepted command form identifies its literal filesystem operands for the
same boundary checks. Everything outside the grammar stays with the parent.
"""
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import unicodedata

from approval_reviewer_config import ENGINES
from approval_reviewer_secrets import FILENAME as SECRET_FILENAME, TEMP_PREFIX as SECRET_TEMP_PREFIX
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
)
WINDOWS_DEVICE = re.compile(r"^(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])(?:\.|$)", re.I)
ARGUMENT = re.compile(r'"([^"]*)"|\x27([^\x27]*)\x27|([^\s"\x27]+)')
UNSAFE = re.compile(
    r"(?:[,@#;&|<>`$%!*?\[\]{}()^‘’“”]|https?://|"
    r"\b(?:iex|invoke-expression|encodedcommand|base64|stop-process|taskkill|"
    r"curl|wget|invoke-webrequest|invoke-restmethod|printenv|publish|upload)\b|\benv:|"
    r"\b(?:git\s+push|(?:pip|npm|winget|choco|scoop)\s+install)\b)", re.I
)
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
    if windows_path_key(screen_path) != windows_path_key(target):
        # The prompt shows one file and the record names another.
        return Gate("path_boundary")
    gate = _workspace_write_target(target, cwd, extra_roots, forbidden,
                                  str(meta.get("approval_prompt_kind")))
    if gate.reason:
        return gate
    return Gate(paths=gate.paths, risk_tags=gate.risk_tags, auto_approve_once=True)


def check_request(engine, inter, cwd, extra_roots, forbidden, clipped):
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
