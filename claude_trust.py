"""claude-trust: pre-trust a Claude session's folders in `.claude.json` before it starts.

Claude Code 2.1.332 renders two startup questions before it accepts work:

    Accessing workspace:                       Adding a new directory:
    <cwd>                                      <dir>
    Quick safety check ...                     This session hasn't worked here before. Is this a
    ❯ No, exit                                 directory you created or one you trust?
      Yes, I trust this folder                 ❯ No, exit
                                                 Yes, add it

Both are answered by `session_manager`'s startup trust handler when they appear, but an answer typed
into the TUI lasts only for that process: `--add-dir` is never persisted, so every spawn asks again
(and the 90 s window a missed page costs is the reason this module exists). Writing
`projects["<key>"].hasTrustDialogAccepted = true` first means neither page is drawn at all.

Two things make the write safe to do on every spawn:
  * only cwd and the folders on the command line are trusted, after the same refusals
    `spawn_extra_roots.normalize_extra_roots` applies (drive roots, home, credentials, system and the
    hub's data folder are never trusted), and
  * the file is read-modify-written under a lock, keeping every other field, with a `.bak` copy and an
    atomic replace.

The write is a convenience, never a requirement: any error is logged and the spawn continues, with
the TUI trust handler as the fallback. `HUB_CLAUDE_PRETRUST=0`,
`CLAUDE_CODE_IGNORE_PERSISTED_TRUST=1` and `--ignore-persisted-trust` switch it off entirely, so a
caller who wants the dialogs can still get them.
"""
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from routing_critic_env import child_env
from spawn_extra_roots import root_refusal

logger = logging.getLogger("mcp-agent-hub.claude_trust")

# The hub's own switch, in the launch env or the hub's environment.
PRETRUST_ENV = "HUB_CLAUDE_PRETRUST"
# Claude Code's own switch: with it, Claude ignores persisted trust and asks anyway.
IGNORE_PERSISTED_TRUST_ENV = "CLAUDE_CODE_IGNORE_PERSISTED_TRUST"
IGNORE_PERSISTED_TRUST_FLAG = "--ignore-persisted-trust"
# Spellings that turn the hub's switch off (case-insensitive); "" means "not set".
FALSY = ("0", "false", "no", "off")
RECLAUDE_COMMANDS = ("reclaude", "reclaude.exe")
# `git rev-parse` is offline and local; a slow or hung one must never hold up a spawn.
GIT_TIMEOUT_SEC = 3.0
# One thread of this process at a time, and up to LOCK_RETRY_ATTEMPTS tries at the cross-process
# lock (another spawn, or a `reclaude` run, may be writing the same file).
LOCK_RETRY_ATTEMPTS = 3
LOCK_RETRY_SLEEP_SEC = 0.05
# A lock file older than this was left behind by a writer that died: no live writer holds a lock
# for half a minute, so it may be reclaimed instead of blocking every later spawn.
LOCK_STALE_SEC = 30.0
# Serializes every writer in this process; the lock file handles the other processes.
_PROCESS_LOCK = threading.Lock()


def _expand(path: str) -> str:
    return os.path.expanduser(os.path.expandvars(str(path).strip()))


def normalize_key(directory: str) -> str:
    """The spelling Claude's own key uses: absolute, symlinks resolved, `/` separators on Windows."""
    real = os.path.realpath(os.path.abspath(_expand(directory)))
    return real.replace("\\", "/") if os.name == "nt" else real


def resolve_git_common_root(directory: str) -> Optional[Path]:
    """The repository's common root for `directory`, or None when it is not inside one.

    Claude trusts a directory "for its whole repository", so a worktree resolves to the main
    repository's root (the parent of the common `.git`), exactly what its own trust key records. A
    bare repository, or a common dir that is not a `.git` folder, is not turned into a root: the
    caller falls back to the directory itself.
    """
    if not os.path.isdir(directory):
        return None
    try:
        completed = subprocess.run(
            ["git", "-C", directory, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            env=child_env(),
            capture_output=True, text=True, timeout=GIT_TIMEOUT_SEC,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    raw = (completed.stdout or "").strip().splitlines()
    if not raw:
        return None
    common = Path(raw[-1].strip())
    try:
        if not common.is_dir() or not common.is_absolute():
            return None
        # 2.1.332 prints `<root>/.git`; a bare repo prints the repo dir itself.
        if common.name.lower() != ".git":
            return None
    except OSError:
        return None
    return common.parent


def trust_key(directory: str, *, home: Optional[str] = None,
              forbidden: Iterable[str] = ()) -> Optional[str]:
    """The `.claude.json` key for `directory`, or None when it must not be pre-trusted.

    The refusal is checked TWICE: once on the directory as launched (so a path inside a credential
    folder is never trusted even when its repository root is somewhere else) and once on the
    resolved repository root, which is what the key really opens up.
    """
    if not str(directory or "").strip():
        return None
    if not os.path.isabs(_expand(directory)):
        return None
    target = directory
    common = resolve_git_common_root(_expand(directory))
    if common is not None:
        target = str(common)
    for candidate in (directory, target):
        reason = root_refusal(candidate, forbidden=forbidden, home=home)
        if reason:
            logger.warning("claude-trust: not pre-trusting %s: it is %s", target, reason)
            return None
    return normalize_key(target)


def add_dir_folders(args: Iterable[str]) -> List[str]:
    """The folders named by `--add-dir=<dir>` / `--add-dir <dir>` in an argv, in order."""
    items = [str(a) for a in (args or [])]
    folders: List[str] = []
    index = 0
    while index < len(items):
        token = items[index]
        if token.startswith("--add-dir="):
            value = token.split("=", 1)[1].strip()
            if value:
                folders.append(value)
        elif token == "--add-dir":
            # Claude's flag takes one value here: everything the hub emits is `--add-dir=<dir>`, and a
            # greedy read of a bare flag could swallow another option's value.
            if index + 1 < len(items):
                value = items[index + 1].strip()
                if value and not value.startswith("-"):
                    folders.append(value)
                    index += 1
        index += 1
    return folders


def pretrust_directories(launch: Dict[str, Any]) -> List[str]:
    """cwd plus every `--add-dir` folder of the finalized launch, deduplicated."""
    seen: Dict[str, None] = {}
    for folder in [str(launch.get("cwd") or "")] + add_dir_folders(launch.get("args") or []):
        if not folder.strip():
            continue
        if not os.path.isabs(_expand(folder)):
            continue
        key = os.path.normcase(os.path.abspath(_expand(folder))) if os.name == "nt" else \
            os.path.abspath(_expand(folder))
        if key not in seen:
            seen[key] = None
    return list(seen)


def _env_value(name: str, launch_env: Dict[str, Any], environ: Dict[str, Any]) -> str:
    """Launch env first (it is what the child really gets), then the hub's own environment."""
    for source in (launch_env, environ):
        raw = source.get(name)
        if raw is not None and str(raw).strip():
            return str(raw).strip()
    return ""


def pretrust_skip_reason(launch: Dict[str, Any], environ: Optional[Dict[str, Any]] = None) -> str:
    """Why this launch must not be pre-trusted ("" when it may be).

    The hub's own opt-out wins, then Claude's `CLAUDE_CODE_IGNORE_PERSISTED_TRUST` (persisted trust
    is ignored there, so writing it would only mislead), then the flag that asks for the same.
    """
    launch_env = dict(launch.get("env") or {})
    environ = dict(os.environ if environ is None else environ)
    hub = _env_value(PRETRUST_ENV, launch_env, environ)
    if hub.lower() in FALSY:
        return f"{PRETRUST_ENV}={hub}"
    ignore = _env_value(IGNORE_PERSISTED_TRUST_ENV, launch_env, environ)
    if ignore and ignore.lower() not in FALSY:
        return f"{IGNORE_PERSISTED_TRUST_ENV}={ignore}"
    for arg in launch.get("args") or []:
        token = str(arg)
        if token == IGNORE_PERSISTED_TRUST_FLAG or token.startswith(IGNORE_PERSISTED_TRUST_FLAG + "="):
            return IGNORE_PERSISTED_TRUST_FLAG
    return ""


def reclaude_config_dir(home: Optional[str] = None) -> Optional[Path]:
    """`reclaude`'s per-account config dir, read from `~/.rec/claude/current` (None when unset)."""
    base = Path(home or os.path.expanduser("~")) / ".rec" / "claude"
    try:
        if not (base / "current").is_file():
            return None
        account = (base / "current").read_text(encoding="utf-8", errors="replace").strip()
        if not account or "/" in account or "\\" in account or account in (".", ".."):
            return None
        candidate = base / "accounts" / account / "config"
        if candidate.is_dir():
            return candidate
    except OSError:
        return None
    return None


def config_dir_for_launch(launch: Dict[str, Any], *, profile_config_dir: Optional[str] = None,
                          home: Optional[str] = None,
                          environ: Optional[Dict[str, Any]] = None) -> Optional[Path]:
    """The config dir Claude will read (`CLAUDE_CONFIG_DIR`), or None for the plain home layout.

    Order: the launch's `CLAUDE_CONFIG_DIR` (already resolved from the profile and caller env by
    `resolve_launch`), then the profile's own `config_dir`, then the one the hub's own environment
    hands the child (`start_pty` copies it), then -- for `reclaude` -- the account dir it launches
    with, then nothing (Claude keeps `~/.claude.json` then).
    """
    launch_env = dict(launch.get("env") or {})
    raw = _env_value("CLAUDE_CONFIG_DIR", launch_env, {})
    if not raw:
        raw = str(profile_config_dir or "").strip()
    if not raw:
        raw = _env_value("CLAUDE_CONFIG_DIR", {}, dict(os.environ if environ is None else environ))
    if raw:
        return Path(os.path.abspath(_expand(raw)))
    command = str(launch.get("command") or "").strip()
    if command and Path(command).name.strip().lower() in RECLAUDE_COMMANDS:
        return reclaude_config_dir(home)
    return None


def trust_file(config_dir: Optional[Path], home: Optional[str] = None) -> Path:
    """The `.claude.json` a pre-trust write goes to."""
    if config_dir is not None:
        return Path(config_dir) / ".claude.json"
    return Path(home or os.path.expanduser("~")) / ".claude.json"


def _project_entry(projects: Dict[str, Any], key: str,
                   case_insensitive: bool) -> Optional[str]:
    """The existing `projects` key that already means `key` (exact, or differing only in case)."""
    if key in projects:
        return key
    if case_insensitive:
        folded = key.casefold()
        for existing in projects:
            if str(existing).casefold() == folded:
                return str(existing)
    return None


def _lock_path(target: Path) -> Path:
    return target.with_name(target.name + ".lock")


def _acquire_lock(target: Path) -> Tuple[Optional[int], bool]:
    """Try the cross-process lock: `(fd, busy)`.

    `fd` is the open descriptor of a lock this process now holds. `busy` says the lock file is there
    and still owned by another live writer -- the caller must then leave the target alone rather than
    write over a document someone else has open. `(None, False)` means no lock could be made at all
    (a read-only folder, an unusual filesystem): the intra-process lock and the atomic replace still
    keep that write coherent.
    """
    lock = _lock_path(target)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    for attempt in range(LOCK_RETRY_ATTEMPTS):
        try:
            return os.open(str(lock), flags), False
        except FileExistsError:
            if attempt + 1 < LOCK_RETRY_ATTEMPTS:
                time.sleep(LOCK_RETRY_SLEEP_SEC)
        except OSError:
            return None, False
    # Still there after every retry. A writer that died (a crash, a kill, a `reclaude` run that was
    # interrupted) leaves its lock file behind, and without reclaiming it no later spawn could ever
    # write the trust again -- so a lock older than LOCK_STALE_SEC is removed and tried once more.
    try:
        stale = (time.time() - lock.stat().st_mtime) > LOCK_STALE_SEC
    except OSError:
        stale = False
    if not stale:
        return None, True
    try:
        lock.unlink()
    except OSError:
        return None, True
    try:
        return os.open(str(lock), flags), False
    except FileExistsError:
        # Another process claimed the freshly freed name first: that is a real writer.
        return None, True
    except OSError:
        return None, False


def _release_lock(target: Path, fd: Optional[int]) -> None:
    """Drop a lock this process really holds (fd None means it never did: leave the file alone)."""
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        os.unlink(_lock_path(target))
    except OSError:
        pass


def _read_document(target: Path) -> Tuple[Dict[str, Any], str]:
    """(document, "") or ({}, reason): a broken file is reported, never raised."""
    if not target.is_file():
        return {}, ""
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        return {}, f"cannot read {target}: {exc}"
    if not text.strip():
        return {}, ""
    try:
        document = json.loads(text)
    except ValueError as exc:
        return {}, f"{target} is not valid JSON: {exc}"
    if not isinstance(document, dict):
        return {}, f"{target} does not hold a JSON object"
    projects = document.get("projects")
    if projects is not None and not isinstance(projects, dict):
        return {}, f"{target} has a 'projects' field that is not an object"
    return document, ""


def _write_document(target: Path, document: Dict[str, Any]) -> None:
    """Backup, then temp file in the same folder and an atomic replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file():
        try:
            shutil.copy2(target, target.with_name(target.name + ".bak"))
        except OSError as exc:
            logger.warning("claude-trust: no .bak copy of %s: %s", target, exc)
    temp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temp.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(temp, target)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def trust_directories(
    directories: Iterable[str],
    *,
    target: Path,
    home: Optional[str] = None,
    forbidden: Iterable[str] = (),
    case_insensitive: Optional[bool] = None,
) -> Dict[str, Any]:
    """Ensure every safe directory is trusted in `target`; returns what was done (never raises).

    The result carries `written` (a disk write happened), `added` / `updated` (the keys touched),
    `skipped` ({directory: reason}) and `error` ("" when nothing went wrong). Nothing is written when
    every key is already trusted, and a file that cannot be read or parsed is left untouched.
    """
    case_insensitive = os.name == "nt" if case_insensitive is None else case_insensitive
    keys: List[str] = []
    skipped: Dict[str, str] = {}
    for directory in directories:
        key = trust_key(directory, home=home, forbidden=forbidden)
        if key is None:
            skipped[str(directory)] = "refused or not an absolute folder"
            continue
        if key not in keys:
            keys.append(key)
    result: Dict[str, Any] = {"written": False, "added": [], "updated": [], "skipped": skipped,
                              "target": str(target), "error": ""}
    if not keys:
        return result
    with _PROCESS_LOCK:
        try:
            # Before the lock file, not just before the write: the lock lives in the same folder.
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("claude-trust: cannot prepare %s: %s", target.parent, exc)
            result["error"] = str(exc)
            return result
        fd, busy = _acquire_lock(target)
        if busy:
            # Another live writer holds the lock: its read-modify-write is in flight, and writing
            # now would either be lost or overwrite what it is about to store.
            logger.warning("claude-trust: lock busy for %s; skipping pre-trust write", target)
            result["error"] = f"lock busy for {target}"
            return result
        try:
            document, problem = _read_document(target)
            if problem:
                logger.warning("claude-trust: leaving %s alone: %s", target, problem)
                result["error"] = problem
                return result
            projects = document.get("projects")
            if not isinstance(projects, dict):
                projects = {}
                document["projects"] = projects
            for key in keys:
                existing = _project_entry(projects, key, case_insensitive)
                if existing is not None:
                    entry = projects.get(existing)
                    if not isinstance(entry, dict):
                        entry = {}
                        projects[existing] = entry
                    if entry.get("hasTrustDialogAccepted") is True:
                        continue
                    entry["hasTrustDialogAccepted"] = True
                    result["updated"].append(existing)
                else:
                    projects[key] = {"hasTrustDialogAccepted": True}
                    result["added"].append(key)
            if not result["added"] and not result["updated"]:
                return result
            try:
                _write_document(target, document)
            except OSError as exc:
                # This function promises never to raise: an unwritable target (its path is a folder,
                # the volume is read-only, the file is locked) is reported, not propagated.
                logger.warning("claude-trust: cannot write %s: %s", target, exc)
                result["error"] = str(exc)
                return result
            result["written"] = True
            logger.info("claude-trust: pretrusted %s in %s",
                        ", ".join(result["added"] + result["updated"]), target)
            return result
        finally:
            _release_lock(target, fd)


def apply_claude_pretrust(launch: Dict[str, Any], *, profile_config_dir: Optional[str] = None,
                          forbidden: Iterable[str] = (), home: Optional[str] = None,
                          environ: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Pre-trust cwd and `--add-dir` folders of a finalized launch; never raises, never blocks.

    Called on the real spawn path only -- after `resolve_launch` fixed cwd/args/env/command and before
    the PTY starts -- so a read-only launch preview still touches no disk. An opt-out, an untrusted
    nothing, or any IO/parse problem returns a result with `written` False and leaves the TUI trust
    handler to answer the dialogs as before.
    """
    result: Dict[str, Any] = {"written": False, "added": [], "updated": [], "skipped": {},
                              "target": "", "error": "", "disabled": ""}
    try:
        reason = pretrust_skip_reason(launch, environ)
        if reason:
            result["disabled"] = reason
            return result
        config_dir = config_dir_for_launch(launch, profile_config_dir=profile_config_dir,
                                           home=home, environ=environ)
        target = trust_file(config_dir, home=home)
        result["target"] = str(target)
        directories = pretrust_directories(launch)
        if not directories:
            return result
        outcome = trust_directories(directories, target=target, home=home, forbidden=forbidden)
        result.update(outcome)
        return result
    except Exception as exc:  # noqa: BLE001 - a pre-trust write must never fail a spawn
        logger.warning("claude-trust: pre-trust skipped after an error: %s", exc)
        result["error"] = str(exc)
        return result
