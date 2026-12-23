"""extra_roots: folders beyond cwd that a spawned worker may read AND write.

Owner decision `hub-friction-1116` (read-roots, 2026-11-16): the field is named for what it does.
Every engine flag that adds a folder (--add-dir on claude, codex, omp, kimi and agy) grants writes as
well as reads, so a read-only promise could not be kept. The checks here keep a parent from handing a
worker a drive root, the user's home, system or credential folders, or the hub's own data.
"""
import os
import re
from typing import Any, Iterable, List, Optional

from windows_paths import canonical_windows_path

EXTRA_ROOT_ENGINES = ("claude", "codex", "qoder", "omp", "kimi", "agy")
EXTRA_ROOTS_MAX = 8
# Credential and engine-config folders directly under the user's home: never a root, nor inside one.
HOME_PRIVATE_FOLDERS = (
    ".hub-accounts", ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".config",
    ".codex", ".claude", ".kimi", ".kimi-code", ".omp", ".gemini", ".antigravity", "AppData",
)
# System and per-user application folders: never a root, inside one, or a folder holding one.
SYSTEM_FOLDER_VARS = ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData", "APPDATA", "LOCALAPPDATA")


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _within(path: str, folder: str) -> bool:
    """`path` is `folder` or inside it (both already normalized)."""
    return path == folder or path.startswith(folder.rstrip("\\/") + os.sep)


def _is_volume_root(path: str) -> bool:
    drive, rest = os.path.splitdrive(path)
    return rest in ("", "\\", "/") or _norm(os.path.dirname(path)) == _norm(path)


_EXTENDED_DRIVE = re.compile(r"[\\/][\\/][?.][\\/]([A-Za-z]:[\\/].*)\Z", re.S)


def _network_or_device(path: str) -> bool:
    """A UNC share (`\\\\server\\share`, `\\\\127.0.0.1\\C$`), a device or extended-length path
    (`\\\\.\\`, `\\\\?\\`), in either slash spelling: none is compared with the local spellings of
    home, credential and system folders, so none is ever a root."""
    text = str(path or "").strip()
    return len(text) >= 2 and text[0] in "\\/" and text[1] in "\\/"


def _is_plain_local_abs(path: str) -> bool:
    """An absolute path on a local drive. On Windows that means an explicit `X:\\` or `X:/`: Python
    3.12 calls `\\foo` absolute and resolves it against the hub's current drive."""
    text = str(path or "")
    if not text or "\x00" in text or _network_or_device(text):
        return False
    if os.name == "nt":
        return (len(text) >= 3 and text[0].isascii() and text[0].isalpha() and text[1] == ":"
                and text[2] in "\\/")
    return os.path.isabs(text)


def _local_spelling(real: str) -> Optional[str]:
    """`real` as a plain local path: a `\\\\?\\X:\\...` prefix is dropped; None for any other
    network, device or extended-length form."""
    match = _EXTENDED_DRIVE.match(real)
    if match:
        real = match.group(1)
    return None if _network_or_device(real) else real


def _spellings(folder: str) -> List[str]:
    """`folder` as given and as the real folder it leads to (normalized; one entry when equal).

    A protected folder is often itself a junction (`~\\.codex` moved to another drive): a path is
    compared with both spellings, so naming the moved folder directly, a link to it, or a folder
    holding the moved folder is refused like naming it through the home folder.
    """
    spellings = [_norm(folder)]
    try:
        real = _local_spelling(os.path.realpath(folder))
    except (OSError, ValueError):
        return spellings
    if real is not None and _norm(real) != spellings[0]:
        spellings.append(_norm(real))
    return spellings


class _Protected:
    """Every spelling of every protected folder, resolved once per check."""

    def __init__(self, home: str, forbidden: List[str]):
        self.home = _spellings(home)
        self.private = [(os.path.join(home, name), _spellings(os.path.join(home, name)))
                        for name in HOME_PRIVATE_FOLDERS]
        self.system = [(value, _spellings(value))
                       for value in (os.environ.get(var) for var in SYSTEM_FOLDER_VARS) if value]
        self.forbidden = [_spellings(folder) for folder in forbidden]

    def inside(self, key: str) -> Optional[str]:
        """Why a folder at `key` is inside a protected folder (never asks whether it holds one)."""
        for private, spellings in self.private:
            if any(_within(key, spelling) for spelling in spellings):
                return f"inside {private} (credentials or engine settings)"
        for value, spellings in self.system:
            if any(_within(key, folder) for folder in spellings):
                return f"the system or application folder {value}, inside it or holding it"
        for spellings in self.forbidden:
            if any(_within(key, folder) for folder in spellings):
                return "the hub's data folder, inside it or holding it"
        return None

    def refusal(self, path: str) -> Optional[str]:
        if _network_or_device(path):
            return "a network share, device or extended-length path"
        key = _norm(path)
        if _is_volume_root(path):
            return "a drive or share root"
        if any(_within(spelling, key) for spelling in self.home):
            return "the user's home folder or a folder holding it"
        for private, spellings in self.private:
            if any(_within(key, spelling) or _within(spelling, key) for spelling in spellings):
                return f"inside {private} or holding it (credentials or engine settings)"
        for value, spellings in self.system:
            if any(_within(key, folder) or _within(folder, key) for folder in spellings):
                return f"the system or application folder {value}, inside it or holding it"
        for spellings in self.forbidden:
            if any(_within(key, folder) or _within(folder, key) for folder in spellings):
                return "the hub's data folder, inside it or holding it"
        return None

    def through_links(self, path: str) -> Optional[str]:
        """Why a folder on the way to `path` is protected once resolved.

        Every proper prefix is resolved: an 8.3 alias (`SSH~1`) or a link that leads into a
        protected folder refuses the whole path, even when the last link leads somewhere allowed.
        A prefix is only asked whether it lies inside a protected folder: `C:\\Users\\me` holds
        the home and the drive root holds everything.
        """
        prefix = os.path.dirname(path)
        while prefix and prefix != path:
            try:
                real = os.path.realpath(prefix)
            except (OSError, ValueError):
                return "a path that cannot be resolved"
            local = _local_spelling(real)
            if local is None:
                return "reached through a network share, device or extended-length path"
            if _norm(local) != _norm(prefix):
                reason = self.inside(_norm(local))
                if reason:
                    return f"reached through {prefix}, which is {local}: {reason}"
            path, prefix = prefix, os.path.dirname(prefix)
        return None


def root_refusal(path: str, *, forbidden: Iterable[str] = (),
                 home: Optional[str] = None) -> str:
    """Why `path` must never be handed to an engine ("" when it is fine).

    The same rule as `normalize_extra_roots`, exposed for callers that write a folder into an engine's
    own trust store (`claude_trust`): a drive or share root, a network share, device or
    extended-length path, the user's home or a folder holding it, a folder inside the user's
    credentials/engine settings or holding one, a system or application folder (inside it or
    holding it), or the hub's data folder (inside it or holding it). The path is checked as given,
    through every resolved prefix, and as the real folder it leads to (links, junctions and 8.3
    names followed), so a link to `~\\.ssh` is refused like `~\\.ssh`.
    """
    text = str(path or "").strip()
    if os.name == "nt" and text[:1] in ("\\", "/") and not _network_or_device(text):
        return "a path without a drive letter"
    if (os.name == "nt" and len(text) >= 2 and text[1] == ":"
            and (len(text) == 2 or text[2] not in "\\/")):
        # `C:foo` is relative to whatever folder the hub process last used on drive C:.
        return "a drive-relative path"
    protected = _Protected(_norm(home or os.path.expanduser("~")),
                           [_norm(str(folder)) for folder in forbidden if folder])
    reason = protected.refusal(text) or protected.through_links(text)
    if reason:
        return reason
    try:
        real = os.path.realpath(text)
    except (OSError, ValueError):
        return "a path that cannot be resolved"
    local = _local_spelling(real)
    if local is None:
        return "a link or junction to a network share, device or extended-length path"
    if _norm(local) != _norm(text):
        reason = protected.refusal(local)
        if reason:
            return f"a link, junction or short name for {local}, which is {reason}"
    return ""


def _real_folder(path: str) -> str:
    """The folder `path` really is once every link, junction and 8.3 name on the way is followed.

    Raises ValueError when it cannot be resolved, or resolves to something that is not a plain
    local folder (a share, a `\\\\?\\` volume or a device path): such a target has no spelling
    the engines and the approval gate would agree on.
    """
    try:
        real = os.path.realpath(path, strict=True)
    except (OSError, ValueError) as exc:
        raise ValueError(f"extra_roots entry {path} goes through a link or junction that cannot be resolved") from exc
    local = _local_spelling(real)
    if local is None or not _is_plain_local_abs(local):
        raise ValueError(f"extra_roots entry {path} resolves to {real}, which is not a plain local folder path")
    real = canonical_windows_path(local)
    if not os.path.isdir(real):
        raise ValueError(f"extra_roots entry {path} resolves to {real}, which is not an existing folder")
    return real


def normalize_extra_roots(value: Any, *, forbidden: Iterable[str] = (), home: Optional[str] = None,
                          cwd: Optional[str] = None) -> List[str]:
    """The checked absolute folders, in order, duplicates dropped; raises ValueError naming the entry.

    Each entry must be an absolute path on a local drive (`X:\\...` on Windows; never a share,
    device or extended-length path) to an existing folder. It is checked as given, through every
    resolved prefix, and as the real folder it leads to once links, junctions and 8.3 names are
    followed: none may be a drive or share root, the user's home or a folder holding it, a folder
    inside HOME_PRIVATE_FOLDERS or holding one, a system or application folder (inside it or
    holding it), or a `forbidden` folder (the hub's data folder), inside it or holding it. Each
    protected folder is compared under its real spelling too (`~\\.codex` moved to another drive).
    The returned folder is always the real one, so the grant an engine receives is the folder the
    checks passed, not a link that could later be pointed elsewhere. The drive letter is spelled
    the way the engines spell it (see `windows_paths`), so the `--add-dir` value and agy's own tool
    path name one folder rather than two. Entries naming the same real folder, or `cwd`, are
    dropped after the first.
    """
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError("extra_roots must be a list of absolute folder paths")
    if len(value) > EXTRA_ROOTS_MAX:
        raise ValueError(f"extra_roots takes at most {EXTRA_ROOTS_MAX} folders")
    protected = _Protected(_norm(home or os.path.expanduser("~")),
                           [_norm(str(folder)) for folder in forbidden if folder])
    roots: List[str] = []
    seen = set()
    if cwd and str(cwd).strip():
        try:
            # The spelling `_real_folder` gives an entry: a long path resolves as `\\?\X:\...`.
            local_cwd = _local_spelling(os.path.realpath(str(cwd).strip()))
            if local_cwd:
                seen.add(_norm(local_cwd))
        except (OSError, ValueError):
            pass
    for raw in value:
        text = raw.strip()
        if _network_or_device(text):
            raise ValueError(f"extra_roots entry {raw!r} is refused: a network share, device or "
                             "extended-length path")
        if not _is_plain_local_abs(text):
            raise ValueError(f"extra_roots entry {raw!r} is not an absolute path")
        path = canonical_windows_path(os.path.abspath(text))
        if not os.path.isdir(path):
            raise ValueError(f"extra_roots entry {path} is not an existing folder")
        reason = protected.refusal(path) or protected.through_links(path)
        if reason:
            raise ValueError(f"extra_roots entry {path} is refused: {reason}")
        real = _real_folder(path)
        if _norm(real) != _norm(path):
            reason = protected.refusal(real)
            if reason:
                raise ValueError(f"extra_roots entry {path} resolves to {real}, which is refused: {reason}")
        path = real
        if _norm(path) not in seen:
            seen.add(_norm(path))
            roots.append(path)
    return roots


def extra_root_args(engine: str, kind: str, roots: List[str]) -> List[str]:
    """The engine's argv for the roots: one --add-dir=<folder> each.

    The joined form is used for every engine: claude's --add-dir takes several values, and a
    separate value list could swallow the positional task that follows the options.
    """
    if not roots:
        return []
    if kind != "tui" or engine not in EXTRA_ROOT_ENGINES:
        raise ValueError(
            f"extra_roots works on {', '.join(EXTRA_ROOT_ENGINES)} only, not {engine or kind}: "
            "it has no flag that adds a folder; put the files under cwd"
        )
    return [f"--add-dir={root}" for root in roots]
