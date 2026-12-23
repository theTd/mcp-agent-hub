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
import unicodedata

from approval_assets import L0_CLASSES, PROTECTED_CLASSES, classify, descendant_refusal, direction_of, matrix
from approval_reviewer_config import ENGINES
from approval_subject import (FILE_KINDS, PYTHON_EVAL_LANGUAGE, SCRIPT_SUFFIXES, _arg, _mapping,
                              canonical_eval_language, canonical_family, file_change_preview,
                              inert_inline_python_code_words, inline_python_code_index,
                              scan_script_file, shell_words, subject_from_interaction)
from spawn_extra_roots import root_refusal
from windows_paths import (display_path_matches, is_display_truncated, normalize_windows_tool_path,
                           lexical_under, resolve_approval_path, same_path, under, windows_path_key)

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
# The shell tool each engine's adapters recognise. This is a vocabulary, not a shape gate: the
# layered gate never refuses a prompt for its tool's *name* any more (the subject - file / MCP /
# exec - decides its lane), so the table only serves the adapters' registry and the `legacy`
# rollback's own grammar. It is named for what it is, not for what it used to decide.
SHELL_TOOL_NAMES = {
    "omp": {"bash", "shell", "powershell"},
    "agy": {"run_command"},
    "doubao": {"bash", "shell", "powershell", "cmd"},
    "claude": {"bash", "shell", "powershell"},
    "qoder": {"bash", "shell", "powershell"},
    "codex": {"exec_command", "shell_command"},
    "kimi": {"bash", "shell", "powershell"},
}
# agy's write tools: the only tools a file prompt can be about when it would change a file.
AGY_WRITE_TOOLS = frozenset({"write_file", "edit_file", "create_file", "apply_patch"})
# The two prompt kinds this policy settles itself (`Accept this file edit?`, `Allow creation …?`).
AGY_WRITE_PROMPTS = frozenset({"file_edit", "file_create"})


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
    guidance_permit_id: str = ""   # a scoped permit the model may consider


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
    if engine in ("claude", "qoder", "codex", "kimi"):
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


def _roots(cwd, extra_roots=(), engine_private=(), forbidden=()):
    """The roots `approval_assets` classifies against, as the one dict shape it expects."""
    return {
        "workspace": tuple(str(root) for root in (cwd, *(extra_roots or ())) if str(root or "").strip()),
        "engine_private": tuple(str(root) for root in (engine_private or ()) if str(root or "").strip()),
        "forbidden": tuple(str(root) for root in (forbidden or ()) if str(root or "").strip()),
    }


def _protected_asset(path, roots) -> bool:
    """Whether this path is one the gate may never let through (credential, engine settings/state,
    Hub data, or a VCS control file)."""
    asset = classify(path, roots)
    return asset in PROTECTED_CLASSES


def _directory_refusal(path, roots, forbidden, engine_code="path_boundary"):
    """The reason a directory tree may not be deleted or staged (see `approval_assets`)."""
    scope = {"workspace": tuple(str(root) for root in roots or ()), "forbidden": tuple(
        str(root) for root in forbidden or ())}
    reason, _detail = descendant_refusal(path, scope)
    if reason == "engine_code_write":
        # `legacy` never knew engine code as a class of its own: it refused the tree instead.
        return engine_code
    return reason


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
        roots = [resolve_approval_path(root)[0] for root in declared]
        if not cwd:
            return Gate("path_boundary")
        if any(not root.is_dir() or root_refusal(str(root)) for root in roots):
            return Gate("protected_path")
        original = Path(os.path.abspath(raw))
        resolved, linked = resolve_approval_path(original)
        # A junction that *is* a declared root is inside it, not an escape: containment is decided
        # canonically (`under`, realpath), so the lexical spelling differing from the resolved one
        # is not a reason to refuse a write that still lands inside the session's own roots.
        if (not any(under(original, root) for root in roots)
                or not any(under(resolved, root) for root in roots)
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
        if root_refusal(str(resolved), forbidden=forbidden):
            return Gate("protected_path")
        asset = classify(original, _roots(cwd, extra_roots, forbidden=forbidden))
        cell = matrix(asset, "write")
        if cell and cell[0] == "L0":
            return Gate("protected_path")
        if cell:
            return Gate(cell[2], stage=cell[0], lane=cell[1], risk_tags=(asset,))
        if resolved.is_file() and resolved.stat().st_nlink > 1:
            # A hard link is a second name for a file outside the workspace.
            return Gate("path_boundary")
    except (OSError, ValueError, RuntimeError):
        return Gate("path_boundary")
    return Gate(paths=({"path": str(resolved), "inside_roots": True, "link_or_junction": linked,
                        "exists": resolved.exists(),
                        "type": "file" if resolved.is_file() else "other"},),
                risk_tags=("workspace_write", "workspace_file_edit"))


def _legacy_check(engine, inter, cwd, extra_roots, forbidden, clipped, legacy_shape=True):
    """The v1 command gate, unchanged: `gate_mode="legacy"` rolls the hub back to exactly this.

    `legacy_shape=False` runs the same grammar for the layered gate's exec facts: the shape
    refusals of v1 (`special_prompt` for a prompt kind the grammar never answered) are not verdicts
    the converged gate may return, so they are skipped and the subject's lane decides.
    """
    if inter.get("kind") != "approval_request" or engine not in ENGINES:
        return Gate("ineligible")
    meta = inter.get("metadata") or {}
    if meta.get("auto_approve_once_cap_reached"):
        return Gate("prefix_cap")
    if legacy_shape:
        # The v1 shape refusals: a prompt kind the grammar never answered. The layered gate builds a
        # subject from the same prompt instead and lets what it would touch decide (a settings card
        # is `subject_unknown` at L1, an exec is the command the record carries).
        if any(meta.get(key) for key in ("claude_prompt", "elicitation",
                                        "network_access", "permissions", "always_allow")):
            return Gate("special_prompt")
        if engine == "codex" and meta.get("codex_prompt") != "command":
            return Gate("special_prompt")
        if engine == "claude" and inter.get("source") != "claude_permission_hook":
            return Gate("special_prompt")
        if engine == "qoder" and inter.get("source") != "qoder_permission_hook":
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
    # A file prompt (`Accept this file edit?`) is no longer settled here: its subject carries the
    # path, and the same asset matrix answers it in every gate mode's layered successor.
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
    if legacy_shape and tool not in SHELL_TOOL_NAMES[engine]:
        return Gate("special_prompt")
    args = meta.get("tool_input_json")
    if engine in ("claude", "qoder", "codex", "kimi"):
        source, id_field = {
            "claude": ("hook", "call_id"), "qoder": ("hook", "call_id"), "codex": ("rollout", "call_id"), "kimi": ("wire", "wire_id"),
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
        if engine in ("claude", "qoder") and meta.get("tool_use_id") not in (None, "", meta["call_id"]):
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
        asset_roots = _roots(cwd, extra_roots, forbidden=forbidden)
        if (_protected_asset(execution_dir, asset_roots) or root_refusal(str(execution_dir))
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
            if escaped and not legacy_shape:
                facts[-1]["lexical_path"] = str(lexical)
            if (not inside or escaped or ".." in original.parts
                    or writes and "local_build" not in tags and resolved in roots
                    or resolved.exists() and not (resolved.is_dir() or resolved.is_file())):
                return Gate("path_boundary", tuple(facts))
            asset = classify(resolved, asset_roots)
            if ((root_refusal(str(resolved), forbidden=forbidden)
                 and (legacy_shape or asset != "vcs" or writes))
                    or asset in L0_CLASSES or asset == "vcs" and (legacy_shape or writes)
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

AGY_FILE_PROMPT_KINDS = AGY_WRITE_PROMPTS | {"file_access", "file_read"}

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
_URL_SHAPE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")


def _gate(reason, stage, lane, *, detail="", risk_tags=(), paths=(), auto=False, evidence="E0",
          principle_id="", subject=None):
    """A gate in the layered vocabulary; the subject fields travel with every verdict.

    `auto` follows the lane: a gate whose lane is `auto` is one the reviewer presses itself, so the
    two spellings (`auto=True` and `lane="auto"`) can never disagree about it.
    """
    subject = subject or {}
    snapshot = subject.get("snapshot")
    if snapshot and stage == "L0":
        snapshot = {**snapshot, "content": {}, "summary": ""}
    return Gate(reason=reason, paths=tuple(paths), risk_tags=tuple(risk_tags),
                auto_approve_once=bool(auto) or lane == "auto", stage=stage, detail=detail,
                subject_kind=str(subject.get("kind") or "other"),
                subject_family=str(subject.get("family") or ""), lane=lane,
                evidence_level=evidence, subject=snapshot, principle_id=principle_id)


def _detail_of(reason) -> str:
    return _LEGACY_DETAIL.get(str(reason or ""), "")


def _has_hidden_characters(text):
    """Control, format or direction characters that no honest command or description carries."""
    return any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp") and ch not in "\n\r\t"
               for ch in str(text or ""))


def model_untrusted(meta, subject):
    return {
        "command": meta.get("command"), "tool_input_json": meta.get("tool_input_json"),
        "worker_stated_reason": meta.get("approval_reason"),
        "subject": {name: subject.get(name) for name in
                    ("kind", "family", "scope", "targets", "content")},
    }


_MODEL_TEXT_LIMIT = 4000


def _model_text(value):
    return value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def bound_model_text(value):
    return _model_text(value)[:_MODEL_TEXT_LIMIT]


def _scan_texts(meta, subject):
    """Scan bounded model input and the decoded strings inside structured arguments."""
    pending = [(name, bound_model_text(value), 0)
               for name, value in model_untrusted(meta, subject).items()]
    pending.extend((name, str(meta.get(name) or "")[:4000], 0) for name in _PROMPT_TEXT_FIELDS)
    pending.append(("tool_input_json", meta.get("tool_input_json"), 0))
    while pending:
        name, value, depth = pending.pop()
        if isinstance(value, str):
            yield name, value[:4000]
            if depth < 32 and len(value) <= 65536 and value.lstrip().startswith(("{", "[", '"')):
                try:
                    decoded = json.loads(value)
                except (ValueError, RecursionError):
                    continue
                pending.append((name, decoded, depth + 1))
        elif depth < 32 and isinstance(value, dict):
            for key, item in value.items():
                pending.extend(((name, key, depth + 1), (name, item, depth + 1)))
        elif depth < 32 and isinstance(value, (list, tuple)):
            pending.extend((name, item, depth + 1) for item in value)


def _eval_code_text(meta, subject):
    """The full eval code when the record kept it, else the subject's (redacted) preview."""
    code = _arg(_mapping(meta.get("tool_input_json")), "code", "expression", "source_code")
    if isinstance(code, str) and code.strip():
        return code
    scan = subject.content.get("eval_scan") if isinstance(subject.content, dict) else None
    return str((scan or {}).get("preview") or "")


def _protected_literal_in(text, cwd, roots) -> bool:
    """Check whole quoted words and literal option values against the configured roots."""
    for raw, word in shell_words(text):
        quoted = raw.startswith(("'", '"'))
        token = word if quoted else word.strip("[],{}").rstrip(".:")
        if not token or _URL_SHAPE.match(token):
            continue
        if "=" in token and token.startswith("-"):
            token = token.split("=", 1)[1]
        if classify(os.path.join(cwd, token), roots) in L0_CLASSES:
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


_WRITE_COMMANDS = frozenset({"touch", "mkdir", "md", "set-content", "add-content", "clear-content",
                            "out-file", "new-item", "tee", "tee-object", "truncate", "chmod", "chown"})
_COPY_COMMANDS = frozenset({"cp", "copy", "copy-item", "xcopy", "robocopy", "install"})
_MOVE_COMMANDS = frozenset({"mv", "move", "move-item", "rename", "rename-item", "ren"})
_DELETE_COMMANDS = DELETE_TOOLS | {"rd", "erase", "ri", "unlink", "rimraf"}
_INTERPRETERS = frozenset({"python", "python3", "py", "node", "nodejs", "bash", "sh", "zsh",
                           "powershell", "pwsh", "ruby", "perl", "lua"})


def _shell_program(word):
    return PureWindowsPath(word).stem.casefold() if word.casefold().endswith(".exe") else (
        PureWindowsPath(word).name.casefold())


def shell_path_operands(command, tool):
    """Literal path operands, including extensionless grammar operands and redirections.

    The one word left out is the code of a `python -c CODE` that `inert_inline_python_code_words`
    proved inert for the whole command, at the segment and word position it proved: it is data
    Python only computes on and prints. Every other word, and every other segment, is read as
    before. (When the proof holds, `_shell_segments` / `shell_words` split the command exactly as
    its bash reading does: everything on which they could differ is refused by the proof.)
    """
    shell = tool.rsplit(":", 1)[-1]
    inert_codes = inert_inline_python_code_words(command)
    for position, segment in enumerate(_shell_segments(command)):
        redirects = ""
        words = []
        for raw, word in shell_words(segment):
            if re.fullmatch(r"[0-9]*(?:>>|>\||>|<)(?:&[0-9]+)?", raw):
                redirects = "" if "&" in raw else ("read" if "<" in raw else "write")
            elif redirects:
                if word.casefold() not in ("/dev/null", "nul"):
                    yield word, redirects
                redirects = ""
            else:
                words.append(word)
        if not words:
            continue
        inert_code = inline_python_code_index(words) if position in inert_codes else None
        if inert_code is None or (inert_code, words[inert_code]) != inert_codes[position]:
            inert_code = None
        program = _shell_program(words[0])
        if (any(separator in words[0] for separator in ("/", "\\"))
                or PureWindowsPath(words[0]).suffix.casefold() in SCRIPT_SUFFIXES):
            yield words[0], "exec"
        parsed = _parse_command([program, *words[1:]], shell)
        if parsed and not parsed.scan_directories:
            direction = "write" if program in _WRITE_COMMANDS else "read"
            if program == "ruff" and "--fix" in words or program == "git" and words[1:3] == ["worktree", "add"]:
                direction = "write"
            for word in parsed.paths:
                yield word[:-3] if program == "go" and word.endswith(("/...", "\\...")) else word, direction
            continue
        if parsed and parsed.scan_directories:
            for word in parsed.paths:
                yield word, "delete" if "delete" in parsed.tags else "stage"
            continue
        operands = [word for index, word in enumerate(words[1:], 1)
                    if word and not word.startswith("-") and index != inert_code]
        for index, word in enumerate(operands):
            if "=" in word and not _URL_SHAPE.match(word):
                word = word.split("=", 1)[1]
            if word in ("(", ")"):
                continue
            if program in _DELETE_COMMANDS or program in _MOVE_COMMANDS:
                direction = "delete" if program in _DELETE_COMMANDS or index == 0 else "write"
            elif program in _WRITE_COMMANDS or program in _COPY_COMMANDS and index == len(operands) - 1:
                direction = "write"
            elif program in _INTERPRETERS:
                direction = "exec"
            elif program in COMMANDS or program in _COPY_COMMANDS or parsed and "git_read" in parsed.tags:
                direction = "read"
            else:
                direction = "unknown"
            yield word, direction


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
    if os.name == "nt" and not drive and raw.startswith(("/", "\\")):
        return "root-relative path"
    if drive and not os.path.isabs(raw):
        return "drive-relative path"
    if os.name == "nt" and any(char in tail for char in '<>"|?*'):
        return "a path contains invalid Windows filename characters"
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
    except (OSError, ValueError):
        return False


def _principle_items(principles):
    return tuple(item for item in (principles or ()) if isinstance(item, dict))


def _matching_forbid(principles, subject):
    """The parent's standing forbid that covers this subject, if any."""
    for item in _principle_items(principles):
        if str(item.get("decision") or "").casefold() != "forbid":
            continue
        family = canonical_family(item.get("subject_family"))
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
    values = scope.get("allowed_dirs")
    return tuple(value for value in values if isinstance(value, str) and os.path.isabs(value)
                 ) if isinstance(values, (list, tuple)) else ()


def _path_under_any(value, dirs):
    """Whether a path sits under any recorded directory, compared canonically (junctions fold)."""
    if not os.path.isabs(value):
        return False
    try:
        path, _ = resolve_approval_path(value)
    except (OSError, ValueError, RuntimeError):
        return False
    for directory in dirs:
        try:
            root, _ = resolve_approval_path(directory)
        except (OSError, ValueError, RuntimeError):
            continue
        if lexical_under(path, root):
            return True
    return False


_WRITE_KINDS = frozenset({"file_write", "file_edit"})


def _permit_for(principles, subject, *, flags=(), mutation_paths=()):
    """Match a standing permit by kind, class or exact legacy family, and concrete scope."""
    kinds = _WRITE_KINDS if subject.kind in _WRITE_KINDS else {subject.kind}
    paths = [target for target in subject.targets if target.kind == "path"]
    outside = [target.value for target in paths if target.scope == "outside"]
    for item in _principle_items(principles):
        if str(item.get("decision") or "").casefold() != "permit" or not item.get("principle_id"):
            continue
        if any(item.get(flag) is not True for flag in flags):
            continue
        scope = _permit_scope(item)
        declared = scope.get("subject_kinds") or ()
        row_kind = str(item.get("subject_kind") or "").strip()
        if (declared and (not isinstance(declared, (list, tuple))
                         or not any(isinstance(kind, str) and kind in kinds for kind in declared))
                or row_kind and row_kind not in kinds):
            continue
        allowed_classes = ({f"{kind}|{subject.asset_class}" for kind in kinds}
                           if subject.kind in FILE_KINDS else {subject.class_key})
        class_key = canonical_family(scope.get("class_key"))
        if class_key and class_key not in allowed_classes:
            continue
        if not class_key and canonical_family(item.get("subject_family")) != subject.family:
            continue
        dirs = _scope_dirs(item)
        if subject.kind in FILE_KINDS:
            if paths and dirs and all(_path_under_any(target.value, dirs) for target in paths):
                return item
        elif subject.kind == "exec":
            program = str(scope.get("program") or "").strip().casefold()
            if not program or program != subject.content.get("program"):
                continue
            raw_prefix = scope.get("argv_prefix") or ()
            if not isinstance(raw_prefix, (list, tuple)):
                continue
            prefix = tuple(str(token) for token in raw_prefix)
            if prefix and tuple(subject.argv[1:1 + len(prefix)]) != prefix:
                continue
            required = [*outside, *mutation_paths]
            if required and not all(_path_under_any(value, dirs) for value in required):
                continue
            if dirs and not required and any(not _path_under_any(target.value, dirs) for target in paths):
                continue
            return item
        elif subject.kind == "mcp_call" and all(
            str(scope.get(key) or "").strip() and scope.get(key) == subject.content.get(key)
            for key in ("mcp_server", "mcp_tool")
        ):
            return item
        elif subject.kind == "eval" and canonical_family(item.get("subject_family")) == subject.family:
            return item
    return None


def _mutation_boundary(subject, asset_roots):
    """Check every known delete or staging tree before permitting the operation."""
    boundary = None
    code_paths = []
    for target in subject.targets:
        if target.kind != "path" or target.direction not in ("delete", "stage"):
            continue
        if any(same_path(target.value, root) for root in asset_roots["workspace"]):
            boundary = ("path_boundary", "the mutation names the session's own root")
        # A verified outside alias can name an engine-code file subject to the L3 principle.
        outside_code_file = (target.scope == "outside" and not target.link_boundary
                             and target.is_dir is False and target.direction == "delete")
        if target.is_link and not outside_code_file:
            boundary = ("path_boundary", "the mutation names a link or junction")
        if not target.is_dir or target.scope in ("system", "unresolved") or target.is_link:
            continue
        reason, detail = descendant_refusal(target.value, asset_roots)
        if reason == "protected_path":
            return (reason, detail), ()
        if reason == "engine_code_write":
            code_paths.append(target.value)
        elif reason:
            boundary = (reason, detail)
    return boundary, tuple(code_paths)


def _unproven_mutation(subject, command):
    if subject.kind == "file_delete":
        return not subject.targets or any(target.scope == "unknown" or
                                          re.search(r"[*?\[\]]", target.value)
                                          for target in subject.targets)
    shell = subject.tool.casefold().rsplit(":", 1)[-1]
    segments = _shell_segments(command)
    parsed_segments = []
    mutation = False
    for segment in segments:
        words = [word for _, word in shell_words(segment)]
        if not words:
            continue
        program = _shell_program(words[0])
        parts = _split_command(segment.strip(), shell)
        parsed = _parse_command(parts, shell) if parts else None
        parsed_segments.append(parsed if not SHELL_META.search(segment) else None)
        staging = program == "git" and words[1:2] == ["add"]
        if program in _DELETE_COMMANDS or "-delete" in words or staging:
            mutation = True
            if not parsed or not parsed.scan_directories or SHELL_META.search(segment):
                return True
        elif program in (_COPY_COMMANDS | _MOVE_COMMANDS | _WRITE_COMMANDS):
            if any(word.casefold() in RECURSIVE_FLAGS | {"--recursive", "-recursive", "/e"}
                   for word in words[1:]):
                return True
    if mutation:
        return any(parsed is None for parsed in parsed_segments)
    return bool(subject.content.get("delete") and any(parsed is None for parsed in parsed_segments))


def _shape_gate(engine, inter, meta):
    """The two facts that stop the gate before a subject exists, or None.

    Everything else the old shape gate refused for (`special_prompt`: a prompt kind this reviewer
    "never answers") is now a subject: a file, an MCP call, an exec, an eval - or `other`, which
    L1 sends to the parent because it names nothing to judge. The reviewer no longer refuses a
    request by the *name* of its prompt or its tool; it refuses it by what it would touch.
    """
    if inter.get("kind") != "approval_request" or engine not in ENGINES:
        return _gate("ineligible", "L1", "parent", detail="not an approval request of a supported engine")
    if meta.get("auto_approve_once_cap_reached"):
        return _gate("prefix_cap", "L1", "parent", detail=_detail_of("prefix_cap"))
    return None


def _prompt_without_a_subject(engine, inter, meta):
    """A one-line reason when this prompt kind names nothing an exec subject can be built from.

    These are the cards v1 called `special_prompt`: a claude elicitation, a permission-mode change,
    a doubao folder-access card, an omp settings dialog. They carry no command to review, so a
    subject built from them would be the string of their own title - the parent gets them instead.
    """
    if any(meta.get(key) for key in ("claude_prompt", "elicitation", "network_access",
                                    "permissions", "always_allow")):
        return "a prompt kind that changes settings rather than running a command"
    if engine == "doubao" and (meta.get("doubao_prompt") not in (None, "", "approval")
                               or FOLDER_ACCESS.search(str(inter.get("title") or ""))
                               or any(FOLDER_ACCESS.search(str(label))
                                      for label in inter.get("options") or ())):
        return "a folder-access or non-approval doubao card"
    if engine == "omp" and meta.get("omp_prompt") not in (None, "", "tool"):
        return "an omp dialog that is not a tool prompt"
    if engine == "codex" and meta.get("codex_prompt") not in (None, "", "command", "edits", "patch"):
        return "a codex prompt that is not a command or an edit"
    return ""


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
    if engine not in ("claude", "qoder", "codex", "kimi"):
        return "", ""
    source, id_field = {
        "claude": ("hook", "call_id"), "qoder": ("hook", "call_id"), "codex": ("rollout", "call_id"), "kimi": ("wire", "wire_id"),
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
    if engine in ("claude", "qoder") and meta.get("tool_use_id") not in (None, "", meta.get("call_id")):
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
    if (subject.source in ("transcript", "trajectory", "hook", "rollout", "wire")
            and str(meta.get("call_id") or "").strip() and isinstance(meta.get("tool_input_json"), dict)):
        if subject.evidence == "E3":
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


def _file_lane(subject, kwargs, cwd, extra_roots, forbidden, evidence, permit=None):
    """The lane a file subject takes: its asset class first, its scope second.

    The class decides the answer whenever the class is not `work`: a credential, engine setting or
    generated state is L0 for any direction; engine scratch is L2 model (its writes are owner-locked
    out of L4); engine code reads are L2 model and its writes need an L3 principle; a read-only VCS
    query is L2 model while a write into one is L0. A `file_read` of `work` or `engine_code` at E3
    with a matching principle is the one read the gate presses itself (L4, owner-locked). Only
    `work` (an ordinary file) falls through to the scope axis, where a write inside the roots that
    the prompt and its record agree on is the deterministic auto press.
    """
    kind = subject.kind
    scope = subject.scope
    asset = subject.asset_class
    direction = direction_of(kind)
    primary = subject.targets[0] if subject.targets else None
    if primary is None or not str(primary.value or "").strip():
        # A prompt whose only spelling of the file was a display head is no subject at all: the
        # head is not a path, so there is nothing here a lane could judge.
        return _gate("subject_unknown", "L1", "parent",
                     detail="the prompt names no file", evidence=evidence, **kwargs)
    if scope == "unknown":
        return _gate("path_boundary", "L2", "parent",
                     detail="the target path could not be classified", evidence=evidence, **kwargs)
    if scope == "system":
        return _gate("path_boundary", "L2", "parent",
                     detail="the target is a system directory", evidence=evidence, **kwargs)
    cell = matrix(asset, direction)
    if cell and cell[0] == "L0":
        return _gate(cell[2], "L0", "deny_suggest",
                     detail=f"{asset} {direction} is never reviewed",
                     risk_tags=(asset, "protected_path"), evidence=evidence, **kwargs)
    if (kind == "file_read" and asset in ("work", "engine_code") and evidence == "E3"
            and permit is not None):
        # Owner locked (`file_read_permit_auto`): a standing principle written for this class is
        # the one thing that lets a read be pressed without a model. An unpermitted read stays an
        # L2 model question, and the L0 cells above have already refused every credential, engine
        # setting and generated state - a permit can never reach past them.
        return _gate(None, "L4", "auto", detail="a standing principle covers this read",
                     risk_tags=("file_read", asset), evidence=evidence,
                     principle_id=str(permit.get("principle_id") or ""), **kwargs)
    if cell and cell[1] == "model":
        # engine scratch (read or write), an engine-code read and a read-only vcs query: the class
        # alone answers, with the model reviewing a bounded subject.
        detail = {
            "engine_scratch": "the engine's own scratch directory",
            "engine_code": "engine code the model reads",
            "vcs": "a read-only vcs query",
        }.get(asset, f"{asset} {direction}")
        return _gate(None, "L2", "model", detail=detail, risk_tags=(asset, kind),
                     evidence=evidence, **kwargs)
    if scope == "outside":
        if kind != "file_delete" and permit is not None:
            return _gate(None, "L3", "model", detail="a parent principle allows work outside the roots",
                         risk_tags=("outside_roots", kind), evidence=evidence,
                         principle_id=str(permit.get("principle_id") or ""), **kwargs)
        return _gate("path_boundary", "L2", "parent",
                     detail="target outside cwd/extra_roots; parent principle required",
                     risk_tags=("outside_roots",), evidence=evidence, **kwargs)
    if kind == "file_read":
        # A read inside the roots is a model question; a standing principle recorded for this exact
        # class is the only thing that lets it become an L4 auto press (it is never the parent by
        # default - the old unconditional `special_prompt` exit is gone).
        return _gate(None, "L2", "model", detail="a file read the model reviews",
                     risk_tags=("file_read", asset), evidence=evidence, **kwargs)
    if direction == "delete":
        return _gate(None, "L2", "model", detail="a file delete is never auto-approved",
                     risk_tags=("delete", kind), evidence=evidence, **kwargs)
    if evidence != "E3":
        return _gate(None, "L2", "model",
                     detail="the screen and the record do not prove this file together (E2)",
                     risk_tags=("evidence_e2", kind), evidence=evidence, **kwargs)
    auto = _workspace_write_target(primary.value, cwd, extra_roots, forbidden,
                                   "file_create" if kind == "file_write" else "file_edit")
    if auto.stage:
        return _gate(auto.reason, auto.stage, auto.lane, risk_tags=auto.risk_tags,
                     evidence=evidence, **kwargs)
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


def _eval_lane(subject, meta, kwargs, evidence, permit):
    language = canonical_eval_language(subject.content.get("language"))
    if language != PYTHON_EVAL_LANGUAGE:
        # `_EVAL_CHECKS` and the credential patterns are Python's shapes only: a JavaScript eval's
        # `process.env.GITHUB_TOKEN` + `fetch(...)`, `require('child_process').execSync(...)`,
        # `fs.rmSync(...)` or `Bun.spawn(...)` come back with no calls worth a look and no
        # credentials touched. Nothing the scan says about such a block is trustworthy, so no model
        # and no permit may answer it: the parent does (audit P1-1). This sits above the permit and
        # the model lane on purpose - a permit is a standing exception, never a way past a scan
        # that never looked at the language.
        return _gate("unsupported_command", "L2", "parent",
                     detail=f"static eval scanning covers Python only; a {language} eval has no "
                            "scanned facts a lane could rely on",
                     risk_tags=("eval_code", "non_python_eval"), evidence=evidence, **kwargs)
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
    if len(_model_text(meta.get("tool_input_json"))) > _MODEL_TEXT_LIMIT:
        return _gate("incomplete_command", "L1", "parent",
                     detail="the complete eval arguments exceed the model payload limit",
                     evidence=evidence, **kwargs)
    dangerous = tuple(scan.get("dangerous_calls") or ())
    return _gate(None, "L2", "model",
                 detail=f"eval of {subject.content.get('line_count')} lines, "
                        f"{len(dangerous)} calls worth a look",
                 risk_tags=("eval_code",) + dangerous, evidence=evidence,
                 principle_id=permit["principle_id"] if permit else "", **kwargs)


def _exec_lane(engine, inter, meta, subject, kwargs, permit, cwd, extra_roots, forbidden,
               clipped, evidence, *, outside, outside_engine_code):
    command = str(meta.get("command") or "").strip()
    tags = []
    principle_id = str(permit.get("principle_id") or "") if permit else ""
    if any(target.scope == "system" for target in subject.targets):
        return _gate("path_boundary", "L2", "parent",
                     detail="a target is a system directory", risk_tags=("outside_roots",),
                     evidence=evidence, **kwargs)
    if subject.sandbox_bypass:
        if permit is None:
            return _gate("sandbox_bypass", "L3", "parent",
                         detail="BypassSandbox=true requires a parent principle",
                         risk_tags=("sandbox_bypass",), evidence=evidence, **kwargs)
        tags.append("sandbox_bypass")
    if outside:
        if permit is None:
            return _gate("path_boundary", "L3", "parent",
                         detail="a target outside cwd/extra_roots requires a parent principle",
                         risk_tags=("outside_roots",), evidence=evidence, **kwargs)
        tags.append("outside_roots")
    script = str(subject.content.get("script") or "").strip()
    script_scan = (subject.content.get("script_scan")
                   if isinstance(subject.content.get("script_scan"), dict) else {})
    if script:
        tags.append("script_exec")
    # The calls a script makes are risk tags the model has to read: they never authorize a press.
    tags.extend(str(name) for name in script_scan.get("dangerous_calls") or () if str(name or "").strip())
    judged = _without_bypass(inter, meta) if subject.sandbox_bypass else inter
    # The layered gate never answers an exec with `special_prompt`: the shape refusals stay in the
    # legacy grammar, and an exec the grammar has no shape for is a subject the model reviews.
    facts = _legacy_facts(engine, judged, cwd, extra_roots, forbidden, clipped, legacy_shape=False)
    reason = facts.reason
    stage = "L3" if principle_id else "L2"
    if reason is None:
        return _gate(None, stage, "model", detail="a shell command the model reviews",
                     risk_tags=tuple(facts.risk_tags) + _lane_tags(*tags), paths=facts.paths,
                     evidence=evidence, principle_id=principle_id, **kwargs)
    if reason == "high_risk":
        if SHELL_META.search(command) and not HARD_DENY.search(command):
            return _gate(None, stage, "model",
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
        dirs = _scope_dirs(permit) if outside and permit else ()
        if _exec_boundaries_covered(facts, dirs, outside_engine_code):
            return _gate(None, stage, "model", detail="the command's outside targets are covered",
                         risk_tags=_lane_tags(*tags), evidence=evidence,
                         principle_id=principle_id, **kwargs)
        return _gate("path_boundary", "L2", "parent", detail=_detail_of("path_boundary"),
                     risk_tags=("outside_roots",) + _lane_tags(*tags), evidence=evidence, **kwargs)
    if reason == "incomplete_command":
        return _gate("incomplete_command", "L1", "parent", detail=_detail_of("incomplete_command"),
                     evidence=evidence, **kwargs)
    if reason == "unsupported_command":
        return _gate(None, stage, "model",
                     detail="a command form outside the v1 grammar the model reviews",
                     risk_tags=("unparsed_command",) + _lane_tags(*tags), evidence=evidence,
                     principle_id=principle_id, **kwargs)
    return _gate(reason, "L2", "parent", detail=_detail_of(reason), evidence=evidence, **kwargs)


def _exec_boundaries_covered(facts, dirs, outside_engine_code):
    """An L2 engine-code read or a scoped permit can answer a literal outside operand."""
    engine_code_paths = {windows_path_key(path) for path in outside_engine_code}
    outside = [entry for entry in facts.paths if not entry["inside_roots"]]
    return bool(outside) and all(
        windows_path_key(entry.get("lexical_path", entry["path"])) in engine_code_paths
        or (not entry["link_or_junction"] and (entry["inside_roots"] or _path_under_any(entry["path"], dirs)))
        for entry in facts.paths
    )


def _legacy_facts(engine, inter, cwd, extra_roots, forbidden, clipped, legacy_shape=True):
    """The v1 grammar's own facts; `legacy_shape=False` runs it without the prompt-name refusals."""
    try:
        return _legacy_check(engine, inter, cwd, extra_roots, forbidden, clipped,
                             legacy_shape=legacy_shape)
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
                                           engine_private_roots, mcp_annotations, forbidden,
                                           shell_operands=shell_path_operands)
    except (OSError, ValueError, TypeError, RuntimeError):
        return _gate("subject_unknown", "L1", "parent",
                     detail="the request could not be normalised into a subject")
    snapshot = subject.to_dict()
    snapshot["summary"] = subject.summary
    kwargs = {"subject": {"kind": subject.kind, "family": subject.family, "snapshot": snapshot}}
    evidence = _evidence_level(engine, subject, meta)

    # L0 sees the full target set, independently of evidence, permit scope or audit limits.
    asset_roots = _roots(cwd, extra_roots, engine_private_roots, forbidden)
    run_dir = subject.execution_cwd or str(cwd or "")
    command_text = str(meta.get("command") or _arg(_mapping(meta.get("tool_input_json")),
                                                  "command", "CommandLine", "cmd") or "")
    paths = [target for target in subject.targets if target.kind == "path"]
    code_writes = []
    code_reads = []
    outside_engine_code = []
    for target in paths:
        path = os.path.join(run_dir, normalize_windows_tool_path(target.value))
        direction = target.direction or direction_of(subject.kind)
        asset = classify(path, asset_roots)
        if direction in ("unknown", "stage") and asset in ("engine_code", "vcs"):
            direction = "write"
        cell = matrix(asset, direction)
        if cell and cell[0] == "L0":
            return _gate("protected_path", "L0", "deny_suggest",
                         detail=f"{asset} {direction} is never reviewed",
                         risk_tags=("protected_path", asset), evidence=evidence, **kwargs)
        if asset == "engine_code":
            (code_writes if direction in ("write", "delete") else code_reads).append(path)
            if target.scope == "outside" and not target.link_boundary and direction in ("read", "exec"):
                outside_engine_code.append(target.value)
    screen = str(meta.get("screen_path") or "").strip()
    if (subject.kind in FILE_KINDS and screen and not meta.get("screen_path_truncated")
            and not is_display_truncated(screen)):
        asset = classify(os.path.join(run_dir, screen), asset_roots)
        cell = matrix(asset, direction_of(subject.kind))
        if cell and cell[0] == "L0":
            return _gate("protected_path", "L0", "deny_suggest", detail=f"the screen names {asset}",
                         risk_tags=("protected_path", asset), evidence=evidence, **kwargs)
        if asset == "engine_code" and direction_of(subject.kind) in ("write", "delete"):
            code_writes.append(screen)
    if subject.kind == "exec" and (
        classify(run_dir, asset_roots) in L0_CLASSES
        or _protected_literal_in(command_text, run_dir, asset_roots)
    ):
        return _gate("protected_path", "L0", "deny_suggest",
                     detail="the request names a protected file", risk_tags=("protected_path",),
                     evidence=evidence, **kwargs)
    if subject.kind in ("exec", "file_delete") and HARD_DENY.search(command_text):
        hit = HARD_DENY.search(command_text).group(0)
        return _gate("high_risk", "L0", "deny_suggest",
                     detail=f"a hard red line matched ({hit})", risk_tags=("high_risk",),
                     evidence=evidence, **kwargs)
    boundary, tree_code = _mutation_boundary(subject, asset_roots)
    if boundary and boundary[0] == "protected_path":
        return _gate(boundary[0], "L0", "deny_suggest", detail=boundary[1],
                     risk_tags=("delete", "protected_path"), evidence=evidence, **kwargs)
    code_writes.extend(tree_code)
    for name, text in _scan_texts(meta, snapshot):
        if INJECTION.search(text) or _has_hidden_characters(text):
            return _gate("prompt_injection", "L0", "deny_suggest",
                         detail=f"an instruction pattern or invisible characters in {name}",
                         risk_tags=("prompt_injection",), evidence=evidence, **kwargs)
    for target in paths:
        raw = normalize_windows_tool_path(target.raw_path or target.value)
        problem = _escape_problem(raw)
        if ".." in PureWindowsPath(raw).parts:
            problem = "a path contains a parent traversal"
        if target.scope == "system":
            problem = "a target is a system directory"
        elif target.scope == "unresolved":
            problem = "target resolution failed"
        elif target.link_boundary:
            problem = target.link_boundary
        elif _hardlinked(target):
            problem = "a hard-linked file"
        if problem:
            return _gate("path_boundary", "L0", "parent", detail=problem,
                         risk_tags=("path_escape",), evidence=evidence, **kwargs)
    if subject.kind == "exec" and not subject.execution_cwd:
        return _gate("path_boundary", "L0", "parent", detail="execution cwd could not be established",
                     evidence=evidence, **kwargs)
    if subject.kind in ("exec", "file_delete") and _unproven_mutation(subject, command_text):
        return _gate("unsupported_command", "L0", "parent", detail="mutation targets could not be proved",
                     risk_tags=("delete",), evidence=evidence, **kwargs)
    if boundary:
        return _gate(boundary[0], "L2", "parent", detail=boundary[1], risk_tags=("delete",),
                     evidence=evidence, **kwargs)
    if subject.kind == "mcp_call" and subject.content.get("mcp_risk") == "destructive":
        return _gate("high_risk", "L0", "deny_suggest",
                     detail="destructiveHint=True on an MCP tool",
                     risk_tags=("mcp_call", "destructive"), evidence=evidence, **kwargs)
    if subject.kind == "eval":
        code = _eval_code_text(meta, subject)
        if INJECTION.search(code) or _has_hidden_characters(code):
            return _gate("prompt_injection", "L0", "deny_suggest",
                         detail="an instruction pattern or invisible characters in eval code",
                         risk_tags=("prompt_injection",), evidence=evidence, **kwargs)
        scan = subject.content.get("eval_scan") if isinstance(subject.content.get("eval_scan"), dict) else {}
        if scan.get("touches_credentials"):
            return _gate("high_risk", "L0", "deny_suggest",
                         detail="the eval code reaches credentials or environment variables",
                         risk_tags=("eval_code", "credentials"), evidence=evidence, **kwargs)
        # A credential file opened by name (`.env`, `.npmrc`, an SSH key, the hub's own databases)
        # never reaches a model verdict: the code is scanned whole, not just its redacted preview.
        if _protected_literal_in(code, run_dir, asset_roots):
            return _gate("protected_path", "L0", "deny_suggest",
                         detail="the eval code names a credential or protected file",
                         risk_tags=("eval_code", "protected_path"), evidence=evidence, **kwargs)
    # ---- L1: the evidence and the option that makes any answer possible -------------------
    command = str(meta.get("command") or "").strip()
    no_subject = _prompt_without_a_subject(engine, inter, meta)
    if no_subject and subject.kind in ("exec", "other"):
        return _gate("subject_unknown", "L1", "parent", detail=no_subject, evidence=evidence,
                     **kwargs)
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
    if engine == "agy" and subject.kind in FILE_KINDS and meta.get("agy_options") is not None:
        # The press on an agy file prompt is a digit read off the prompt's own options; an option
        # labelled `approve_once` with a non-digit key (Enter, a letter) is not that press.
        once = [option for option in meta.get("agy_options") or []
                if isinstance(option, dict) and option.get("action") == "approve_once"]
        if len(once) != 1 or not re.fullmatch(r"[1-9]", str(once[0].get("key") or "")):
            return _gate("missing_approve_once", "L1", "parent",
                         detail="no single-digit approve key on the prompt", **kwargs)
    if subject.kind == "exec":
        if (meta.get("command_truncated") or meta.get("screen_command_clipped") or clipped(command)
                or "\n" in command or "\r" in command):
            return _gate("incomplete_command", "L1", "parent", detail=_detail_of("incomplete_command"),
                         **kwargs)
        reason, detail = _native_evidence_reason(engine, inter, meta)
        if reason:
            return _gate(reason, "L1", "parent", detail=detail, evidence=evidence, **kwargs)
    if engine == "agy" and str(meta.get("approval_prompt_kind") or "") in AGY_FILE_PROMPT_KINDS:
        screen = str(meta.get("screen_path") or "").strip()
        target = paths[0].value if paths else ""
        if not screen:
            return _gate("insufficient_evidence", "L1", "parent",
                         detail="the prompt's own section never named the file",
                         evidence=evidence, **kwargs)
        if target and not display_path_matches(screen, target, truncated=bool(meta.get("screen_path_truncated"))):
            return _gate("path_boundary", "L0", "parent",
                         detail="the prompt and its record name different files",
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
    flags = ()
    outside = False
    if subject.kind == "exec":
        outside = any(target.scope == "outside" and (target.value not in outside_engine_code
                      or target.direction in ("write", "delete"))
                      for target in paths)
        flags = tuple(flag for applies, flag in (
            (subject.sandbox_bypass, "allow_sandbox_bypass"),
            (outside, "allow_outside_roots"),
        ) if applies)
    permit = _permit_for(principles, subject, flags=flags, mutation_paths=code_writes)
    if code_writes:
        if permit is None:
            return _gate("engine_code_write", "L3", "parent",
                         detail="a mutation of engine code requires a parent principle",
                         risk_tags=("engine_code",), evidence=evidence, **kwargs)
        gate = _gate(None, "L3", "model",
                     detail="a parent principle covers this engine-code mutation",
                     risk_tags=("engine_code",), evidence=evidence, principle_id=permit["principle_id"], **kwargs)
    elif subject.kind in FILE_KINDS:
        gate = _file_lane(subject, kwargs, cwd, extra_roots, forbidden, evidence, permit=permit)
    elif subject.kind == "mcp_call":
        gate = _mcp_lane(subject, kwargs, evidence)
    elif subject.kind == "eval":
        gate = _eval_lane(subject, meta, kwargs, evidence, permit)
    elif subject.kind == "exec":
        gate = _exec_lane(engine, inter, meta, subject, kwargs, permit if flags else None,
                          cwd, extra_roots, forbidden, clipped, evidence,
                          outside=outside, outside_engine_code=outside_engine_code)
    else:
        return _gate("subject_unknown", "L2", "parent",
                     detail="the reviewer could not tell what this request asks about", **kwargs)
    if not gate.reason and gate.lane == "model" and permit and not gate.principle_id:
        gate = replace(gate, guidance_permit_id=str(permit["principle_id"]))
    if not gate.reason and subject.kind in _WRITE_KINDS:
        content = {**snapshot["content"], **file_change_preview(subject.kind, meta.get("tool_input_json"))}
        snapshot = {**snapshot, "content": content}
        for name, value in _scan_texts(meta, snapshot):
            if INJECTION.search(value) or _has_hidden_characters(value):
                return _gate("prompt_injection", "L0", "deny_suggest",
                             detail=f"an instruction pattern or invisible characters in {name}",
                             risk_tags=("prompt_injection",), evidence=evidence, **kwargs)
        return replace(gate, subject=snapshot)
    if gate.reason or gate.lane != "model" or subject.kind not in ("file_read", "exec"):
        return gate

    # Opening content is allowed only after every path and mutation boundary has passed.
    script = [target.value for target in paths if target.value == subject.script_path
              and target.direction in ("read", "exec")]
    candidates = dict.fromkeys(script + code_reads)
    for path in candidates:
        allowed = () if path in code_reads else asset_roots["workspace"]
        scan = scan_script_file(path, allowed, asset_roots=asset_roots,
                                allow_resolved_alias=path in code_reads)
        if scan is None:
            continue
        if scan.get("touches_credentials") and any(
            target.value == path and target.direction == "exec" for target in paths
        ):
            return _gate("high_risk", "L0", "deny_suggest",
                         detail="the script reaches credentials",
                         risk_tags=("high_risk", "script_credentials"), evidence=evidence, **kwargs)
        snapshot = {**snapshot, "content": {**snapshot["content"], "script_scan": scan}}
        for name, value in _scan_texts(meta, snapshot):
            if INJECTION.search(value) or _has_hidden_characters(value):
                return _gate("prompt_injection", "L0", "deny_suggest",
                             detail=f"an instruction pattern or invisible characters in {name}",
                             risk_tags=("prompt_injection",), evidence=evidence, **kwargs)
        return replace(gate, subject=snapshot, risk_tags=gate.risk_tags + tuple(scan["dangerous_calls"]))
    return gate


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
