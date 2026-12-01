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
"""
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


def windows_path_key(value):
    """A comparable key for two spellings of one path: slash direction folded, case on Windows.

    `E:/work/a.fsh` and `e:\\WORK\\a.fsh` name the same file on Windows; agy's screen uses the
    first form and its transcript the second. Use it to compare, never to open the file.
    """
    text = str(value or "").strip().strip('"').strip()
    if not text:
        return ""
    text = text.replace("\\", "/")
    return text.casefold() if os.name == "nt" else text
