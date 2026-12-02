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
"""
import json
import os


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

