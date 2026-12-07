"""The Windows spelling a launch hands to an engine, and the key two spellings compare by.

agy rewrites the paths its tools receive to `E:/...` (upper-case drive, forward slashes) and
compares them with its workspace root as plain strings. A workspace handed over as `e:\\...` starts
fine (Windows itself ignores the case) and then every edit inside it is reported as
`outside workspace`: the root and the tool path differ by one letter. `canonical_windows_path`
spells the drive the way agy does, once, at the Hub's launch entry points.

It deliberately leaves everything else alone: a non-Windows platform, a UNC or extended-length path
(`\\\\?\\E:\\...`), a relative path, and a drive-relative path (`C:foo`) all pass through unchanged.
Comparisons between two spellings of one path (screen vs transcript, prompt vs record) go through
`windows_path_key` instead: separators folded and, on Windows, case-folded, as a key only - never a
path to open.

A path can also arrive doubly escaped: agy hands a tool `e:\\\\mcpe\\\\a.py` when the JSON it read
was escaped twice, which used to become `e://mcpe//...` in a key and never compare equal to the
recorded `e:/mcpe/...`. `windows_path_key` folds the repeated separators (keeping a leading UNC
`//`) and `normalize_windows_tool_path` returns the same spelling as an openable path.

The canonical primitives beside them answer the questions the gate actually asks: `path_key` (one
key for two spellings, junctions resolved), `path_id` (the filesystem identity of an existing
path), `same_path` (identity first, key second), `under` (canonical containment) and
`is_display_truncated` (a screen spelling that ended in an ellipsis is a head, not a path).
"""
import json
import os
import stat
from pathlib import Path


def canonical_windows_path(path):
    """The launch spelling of `path`: a Windows drive letter upper-cased, separators unified.

    Only an absolute drive path (`E:\\...` or `E:/...`) is rewritten; every other form (UNC,
    extended-length, relative, drive-relative, posix) is returned as given, so a caller's mock or
    cross-platform path never changes underneath it.
    """
    if not isinstance(path, str):
        return path
    text = path.strip()
    if (os.name == "nt" and len(text) >= 3 and text[1] == ":" and text[2] in "\\/"
            and text[0].isascii() and text[0].isalpha()):
        return text[0].upper() + ":" + text[2:].replace("/", "\\")
    return text


def _collapse_separators(text, separator):
    """Fold runs of one separator into one, except a leading UNC pair (`\\\\server\\share`).

    `e:\\\\mcpe\\\\a.py` (a doubly escaped JSON value) collapses to `e:\\mcpe\\a.py`; a UNC path
    keeps the two leading slashes that make it one, so `\\\\server\\share\\a` stays as given.
    """
    text = text.replace("\\", separator).replace("/", separator)
    prefix = separator * 2 if text.startswith(separator * 2) else ""
    body = text[len(prefix):]
    while separator * 2 in body:
        body = body.replace(separator * 2, separator)
    return prefix + body


def _strip_json_quotes(text):
    """`"e:\\a.py"` (a JSON string that arrived quoted) -> `e:\\a.py`; anything else unchanged."""
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            decoded = json.loads(text)
        except ValueError:
            return text
        if isinstance(decoded, str):
            return decoded.strip()
    return text


def windows_path_key(value):
    """A comparable key for two spellings of one path: slash direction folded, case on Windows.

    `E:/work/a.fsh` and `e:\\WORK\\a.fsh` name the same file on Windows; agy's screen uses the
    first form and its transcript the second. A doubly escaped copy (`e://work//a.fsh`) is folded
    into the same key rather than compared literally, but a leading UNC `//` is kept. Use it to
    compare, never to open the file.
    """
    text = _strip_json_quotes(str(value or "").strip().strip('"').strip())
    if not text:
        return ""
    text = _collapse_separators(text, "/")
    return text.casefold() if os.name == "nt" else text


def path_key(value):
    """One canonical key for a path: the realpath, separator-folded, case-folded on Windows.

    Two spellings of one file compare equal here even when the operating system resolves them
    through different trees: a junction (`C:\\Users\\<user>\\.gemini\\…` ↔ `E:\\.gemini\\…`) resolves
    to the same target, so `realpath` folds it into one key. `windows_path_key` stays the lexical
    key (it never touches the disk); this one is the canonical key, and the price is that it can
    touch the disk.
    """
    text = _strip_json_quotes(str(value or "").strip())
    if not text:
        return ""
    try:
        resolved = os.path.realpath(text)
    except (OSError, ValueError):
        resolved = text
    folded = resolved.replace("\\", "/")
    if os.name == "nt":
        return folded.casefold()
    return folded


def path_id(value):
    """The filesystem identity of an existing path: `(st_dev, st_ino)`, else `None`.

    A path identity is the strongest "same file" proof there is: two names for one inode (a hard
    link, a case-folded spelling, a junction) share it, while two files with equal contents do not.
    A path that does not exist has no identity, and `None` says so instead of inventing one.
    """
    text = _strip_json_quotes(str(value or "").strip())
    if not text:
        return None
    try:
        info = os.stat(os.path.realpath(text))
    except (OSError, ValueError, TypeError):
        return None
    return (int(info.st_dev), int(info.st_ino))


def same_path(a, b):
    """Whether two spellings name one file: equal identities first, canonical keys second.

    An identity is only comparable when both sides have one; a missing file falls back to the
    canonical key, which still folds case and junctions without claiming an inode.
    """
    left, right = path_id(a), path_id(b)
    if left is not None and right is not None:
        return left == right
    first, second = path_key(a), path_key(b)
    return bool(first) and first == second


def under(path, root):
    """Whether `path` is `root` itself or sits inside it, compared canonically (never lexically)."""
    key, base = path_key(path), path_key(root).rstrip("/")
    if not key or not base:
        return False
    return key == base or key.startswith(base + "/")


def is_display_truncated(value):
    """Whether a screen spelling ended in a display ellipsis (`…` or `...`).

    A prompt box cuts a long path at its edge and draws an ellipsis; that spelling is a display
    copy of a head, never the whole path a record named.
    """
    text = str(value or "").strip()
    return text.endswith("…") or text.endswith("...")


def display_path_head(value):
    """The part of a clipped path the terminal actually displayed."""
    text = str(value or "").strip()
    if text.endswith("…"):
        return text[:-1]
    if text.endswith("..."):
        return text[:-3]
    return text


def display_path_matches(display, target, *, truncated=False):
    if not display or not target:
        return False
    if truncated or is_display_truncated(display):
        # A partial component cannot be resolved as if it were an existing file.
        head = display_path_head(display)
        lexical = _collapse_separators(head, "/")
        if os.name == "nt":
            lexical = lexical.casefold()
        if not lexical:
            return False
        if windows_path_key(target).startswith(lexical):
            return True
        parent, leaf = os.path.split(_collapse_separators(head, os.sep))
        try:
            resolved_parent, _ = resolve_approval_path(parent)
            resolved_target, _ = resolve_approval_path(target)
        except (OSError, ValueError, RuntimeError):
            return False
        suffix = leaf.casefold() if os.name == "nt" else leaf
        return windows_path_key(resolved_target).startswith(
            windows_path_key(resolved_parent).rstrip("/") + "/" + suffix)
    return same_path(normalize_windows_tool_path(display), normalize_windows_tool_path(target))


def link_like(info):
    return bool(stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def resolve_approval_path(value):
    """Resolve an existing prefix strictly and identify reparse points along the whole path."""
    spelling = normalize_windows_tool_path(os.fspath(value))
    if spelling.replace("\\", "/").startswith("//"):
        raise ValueError("network or device path")
    path = Path(os.path.abspath(spelling))
    missing = []
    linked = False
    for index, entry in enumerate((path, *path.parents)):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            if index == len(missing):
                missing.append(entry.name)
            continue
        linked |= link_like(info)
        if index == len(missing):
            if missing and not entry.is_dir():
                raise NotADirectoryError(str(entry))
            resolved = Path(os.path.realpath(entry, strict=True)).joinpath(*reversed(missing))
    if not path.anchor or len(missing) == len(path.parents) + 1:
        raise FileNotFoundError(str(path))
    return resolved, linked


def lexical_under(path, root):
    key, root_key = windows_path_key(path), windows_path_key(root)
    base = root_key.rstrip("/")
    return bool(key and root_key) and (key == base or key.startswith(base + "/"))


def normalize_windows_tool_path(value):
    """The openable spelling of a tool argument: one separator per run, quotes and escapes removed.

    A tool argument can arrive as a JSON string (`"e:\\\\mcpe\\\\a.py"`, which the engine escaped
    once more than it should) or as a path with doubled separators. Unless it is a UNC path, the
    runs are folded; a quoted JSON string is decoded once first. Separators become `\\` on Windows
    drive or backslash path, and stay `/` for a posix path, so the function never changes what a
    non-Windows caller means. Relative, UNC and non-Windows paths keep their meaning; only the
    spelling is repaired.
    """
    if not isinstance(value, str):
        return value
    text = _strip_json_quotes(value.strip())
    if not text:
        return text
    windows = (
        os.name == "nt"
        or "\\" in text
        or (len(text) >= 2 and text[1] == ":" and text[0].isascii() and text[0].isalpha())
    )
    return _collapse_separators(text, "\\" if windows else "/")

