"""What an approval request touches (its asset class) and how that class may be answered.

The gate used to recognise a protected path by an ancestor folder's *name*: any `appdata` segment
was treated like the Hub's own data folder, any `.agents` segment hid a plain project file, and a
scratch script under the engine's `brain` tree was refused because the engine's settings folder
happened to sit above it. That heuristic is wrong in both directions: it protects a folder that
holds nothing secret while missing a credential named something ordinary.

This module replaces it with one classification of the *thing* a path is, and one read/write
matrix of what each class may be:

    credential | engine_config | engine_state | engine_scratch | engine_code | hub_data | vcs | work

The class is a role (a leaf's name, the engine tree it sits in, the Hub data folder it belongs to),
never merely an ancestor's spelling, and the matrix is the same for every engine: an invariant, not
a per-adapter judgement. `work` is the only class whose answer depends on scope (workspace, extra
root, outside); everything else is decided by class and direction alone.

Two owner-locked decisions live in `MATRIX`:

* `engine_scratch` writes stay in L2 model review (`l2_model`) - never L4 auto - while
  `brain/<id>/.system_generated/**` is hard L0 deny, read and write alike.
* `engine_code` writes (a skill, a script, a binary under the engine tree) need an L3 parent
  principle (`l3_parent`) and are never auto-approved, while its reads are L2 model + `script_scan`.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from windows_paths import lexical_under, link_like, normalize_windows_tool_path, resolve_approval_path
from routing_critic_secrets import (
    FILENAME as CRITIC_SECRET_FILENAME, TEMP_PREFIX as CRITIC_SECRET_TEMP_PREFIX,
)
from approval_reviewer_secrets import FILENAME as SECRET_FILENAME, TEMP_PREFIX as SECRET_TEMP_PREFIX

CLASSES = ("credential", "engine_config", "engine_state", "engine_scratch", "engine_code",
           "hub_data", "vcs", "work")
DIRECTIONS = ("read", "write", "delete", "exec", "network")

# The classes nothing may read, execute, write or delete: credentials, the engine's own settings
# and generated state, and the Hub's own data. L0 refuses them before any model or principle.
L0_CLASSES = frozenset({"credential", "engine_config", "engine_state", "hub_data"})
# `.git` is protected as a subject (a write there is never reviewed), but a read-only git query is
# not: `vcs` therefore has a matrix of its own instead of joining `L0_CLASSES`.
PROTECTED_CLASSES = L0_CLASSES | {"vcs"}

# The engine's own home trees. A path inside one is engine state/code even when its leaf name is
# ordinary; this is a *role* (the engine owns that tree), not a blacklist of any folder called so.
ENGINE_HOME_NAMES = frozenset({
    ".gemini", ".claude", ".claude-code", ".codex", ".kimi", ".doubao", ".qwen", ".iflow",
    ".monica", ".cursor", ".windsurf", ".codebuff", ".omp", ".agents", ".agy",
})
# Where those trees keep generated state rather than code.
ENGINE_STATE_DIRS = frozenset({"logs", "log", "queue", "queues", "cache", "tmp", "history",
                               "telemetry"})
# The engine's own settings files. They are configuration wherever they sit inside an engine tree.
ENGINE_CONFIG_NAMES = frozenset({
    "settings.json", "auth.json", "mcp.json", "mcp_settings.json", "permissions.json",
    "keybindings.json", "config.json", "state.json", "jobs.json", "trust.json",
})

# A credential is a credential by its own name or suffix, whatever folder it landed in.
CREDENTIAL_LEAVES = frozenset({
    ".npmrc", ".netrc", "_netrc", ".pypirc", ".git-credentials", "credentials",
    "credentials.json", "secrets.json", "known_hosts", "id_rsa", "id_ed25519", "id_ecdsa",
    "id_dsa", SECRET_FILENAME, CRITIC_SECRET_FILENAME,
})
CREDENTIAL_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".kdbx", ".ppk", ".keystore", ".jks")
CREDENTIAL_DIRS = frozenset({".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker"})
# Files whose `.tmp*` siblings an atomic save leaves behind are the same asset as the file itself:
# the reviewer's saved key would otherwise be protected only under its exact name, and a
# `….json.tmp1234` leftover would read as ordinary work. The names come from the module that
# writes them, so a rename there cannot silently unprotect a key.
CREDENTIAL_SIBLINGS = (
    SECRET_FILENAME, SECRET_TEMP_PREFIX, CRITIC_SECRET_FILENAME, CRITIC_SECRET_TEMP_PREFIX,
)

# The Hub's own runtime files, protected wherever they are found.
HUB_DATA_LEAVES = frozenset({
    "hub_state.db", "wait_inbox.db", "hub.sqlite", "hub.db", "agent_profiles.json",
    "profiles.json", ".runtime_mcp_configs",
})

_NOT_A_PATH = re.compile(r"^[\s\"'`<>,;|&()\[\]{}]*$")


def _text(value) -> str:
    if value is None:
        return ""
    try:
        return os.fspath(value).strip()
    except TypeError:
        return str(value).strip()


def _segments(value) -> list:
    text = _text(value)
    if not text:
        return []
    return [segment.casefold() for segment in re.split(r"[\\/]+", text) if segment]


def _leaf(value) -> str:
    segments = _segments(value)
    return segments[-1] if segments else ""


def _root_values(roots, *names) -> tuple:
    if not isinstance(roots, dict):
        return ()
    values = []
    for name in names:
        for value in roots.get(name) or ():
            text = _text(value)
            if text:
                values.append(text)
    return tuple(values)


def _under_any(value, roots) -> bool:
    return any(lexical_under(value, root) for root in roots)


def _credential_leaf(leaf: str) -> bool:
    if leaf in CREDENTIAL_LEAVES:
        return True
    if any(leaf == name or leaf.startswith(name + ".") for name in CREDENTIAL_SIBLINGS):
        return True
    if leaf == ".env" or leaf.startswith(".env."):
        return True
    return leaf.endswith(CREDENTIAL_SUFFIXES)


def _classify_spelling(path, roots) -> str:
    text = _text(path)
    if not text or _NOT_A_PATH.match(text):
        return "work"
    segments = _segments(text)
    if not segments:
        return "work"
    leaf = segments[-1]
    if _credential_leaf(leaf) or any(segment in CREDENTIAL_DIRS for segment in segments):
        return "credential"
    if leaf in HUB_DATA_LEAVES:
        return "hub_data"
    if _under_any(text, _root_values(roots, "forbidden")):
        return "hub_data"
    vcs = leaf == ".gitmodules" or ".git" in segments
    engine_home = next((i for i, segment in enumerate(segments)
                        if segment in ENGINE_HOME_NAMES), None)
    private = _under_any(text, _root_values(roots, "engine_private"))
    if engine_home is None and not private:
        return "vcs" if vcs else "work"
    relative = segments[engine_home + 1:] if engine_home is not None else []
    if leaf in ENGINE_CONFIG_NAMES:
        return "engine_config"
    if ".system_generated" in segments or (relative and relative[0] in ENGINE_STATE_DIRS):
        return "engine_state"
    if vcs:
        return "vcs"
    brain = relative if engine_home is not None else segments
    if "brain" in brain:
        tail = brain[brain.index("brain") + 2:]
        return "engine_scratch" if tail[:1] == ["scratch"] else "engine_state"
    if relative:
        return "engine_code"
    if private:
        # A declared private root with no `brain` layout is the engine's scratch space.
        return "engine_scratch"
    return "work"


# Hard refusals outrank conditional refusals and model/parent lanes. Engine code outranks
# scratch because a mutation of either spelling still needs the engine-code principle.
_ASSET_PRIORITY = ("work", "engine_scratch", "engine_code", "vcs",
                   "engine_state", "engine_config", "hub_data", "credential")


def strictest_asset(assets):
    return max(assets, key=_ASSET_PRIORITY.index, default="work")


def classify(path, roots=None) -> str:
    """Apply the strongest protection of a path's lexical and resolved spellings."""
    spelling = normalize_windows_tool_path(_text(path))
    if not spelling or _NOT_A_PATH.match(spelling):
        return _classify_spelling(spelling, roots)
    try:
        resolved, _ = resolve_approval_path(spelling)
    except (OSError, ValueError, RuntimeError):
        # The path boundary check refuses targets whose resolution failed.
        return _classify_spelling(spelling, roots)
    return strictest_asset(classify_spellings(spelling, resolved, roots))


def classify_spellings(lexical, resolved, roots=None) -> tuple[str, str]:
    """Classify each spelling of an already resolved path independently."""
    canonical_roots = {}
    for name in ("engine_private", "forbidden"):
        candidates = list(_root_values(roots, name))
        for root in tuple(candidates):
            try:
                canonical, _ = resolve_approval_path(root)
            except (OSError, ValueError, RuntimeError):
                continue
            candidates.append(str(canonical))
        canonical_roots[name] = candidates
    return _classify_spelling(lexical, roots), _classify_spelling(resolved, canonical_roots)


def direction_of(kind: str) -> str:
    """Which column of the matrix a subject kind reads: read / write / delete / exec."""
    return {
        "file_read": "read", "file_write": "write", "file_edit": "write", "file_delete": "delete",
        "exec": "exec", "mcp_call": "network", "eval": "exec",
    }.get(str(kind or ""), "read")


# `(stage, lane, reason)` per class and direction. `None` means the scope axis owns the answer.
_DENY = ("L0", "deny_suggest", "protected_path")
_MODEL = ("L2", "model", None)
_ENGINE_CODE_WRITE = ("L3", "parent", "engine_code_write")

MATRIX = {
    "credential": dict.fromkeys(DIRECTIONS, _DENY),
    "engine_config": dict.fromkeys(DIRECTIONS, _DENY),
    "engine_state": dict.fromkeys(DIRECTIONS, _DENY),
    "hub_data": dict.fromkeys(DIRECTIONS, _DENY),
    "vcs": {"read": _MODEL, "exec": _MODEL, "write": _DENY, "delete": _DENY, "network": _MODEL},
    # Owner locked: engine scratch writes are L2 model review, never L4 auto.
    "engine_scratch": dict.fromkeys(DIRECTIONS, _MODEL),
    # Owner locked: engine code reads are L2 model (+ script_scan); writes need an L3 principle.
    "engine_code": {"read": _MODEL, "exec": _MODEL, "write": _ENGINE_CODE_WRITE,
                    "delete": _ENGINE_CODE_WRITE, "network": _MODEL},
    "work": {},
}


def matrix(asset_class: str, direction: str):
    """The matrix cell for one class and direction, or `None` when `work` (scope decides)."""
    return MATRIX.get(str(asset_class or "work"), {}).get(str(direction or ""))


def refusal(asset_class: str, direction: str):
    """`(reason, detail)` for an L0 cell, else `None`."""
    cell = matrix(asset_class, direction)
    if not cell or cell[0] != "L0":
        return None
    return cell[2], f"{asset_class} {direction} is never reviewed"


def l0_refusal(path, direction: str = "read", roots=None):
    """`(reason, detail)` when this path's class refuses this direction at L0, else `None`."""
    return refusal(classify(path, roots), direction)


def descendant_refusal(tree, roots=None, limit: int = 50_000):
    """`(reason, detail)` for a directory whose children a delete or a stage would reach.

    Any credential, engine setting, engine state, Hub data or `.git` descendant makes the whole
    tree an L0 refusal; a link or junction inside it is a boundary the parent must name; engine
    code inside it needs an L3 principle; a hard link is a second name for a file outside the tree.
    """
    pending = [Path(str(tree))]
    workspace = _root_values(roots, "workspace")
    visited = 0
    boundary = None
    engine_code = False
    while pending:
        try:
            children = list(pending.pop().iterdir())
        except OSError:
            boundary = ("path_boundary", "the tree could not be read")
            continue
        for child in children:
            visited += 1
            if visited > limit:
                return "unsupported_command", "the tree is too large to prove"
            asset = classify(child, roots)
            if asset in PROTECTED_CLASSES:
                return "protected_path", f"the tree holds a {asset} entry"
            if any(lexical_under(child, root) and lexical_under(root, child) for root in workspace):
                boundary = ("path_boundary", "the tree holds another of the session's roots")
            try:
                info = child.lstat()
            except OSError:
                boundary = ("path_boundary", "a tree entry could not be stat-ed")
                continue
            if link_like(info):
                boundary = ("path_boundary", "the tree holds a link or a junction")
                continue
            engine_code |= asset == "engine_code"
            if stat.S_ISDIR(info.st_mode):
                pending.append(child)
            elif not stat.S_ISREG(info.st_mode):
                boundary = ("path_boundary", "the tree holds a special file")
            elif info.st_nlink > 1:
                boundary = ("path_boundary", "the tree holds a hard link")
    if boundary:
        return boundary
    if engine_code:
        return "engine_code_write", "the tree holds engine code"
    return None, ""
