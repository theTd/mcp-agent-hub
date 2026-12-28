"""Check or update the repository's canonical SemVer and its mirrors."""

import argparse
import ast
from dataclasses import dataclass
import io
import json
from pathlib import Path
import re
import sys
import tomllib


REPO_ROOT = Path(__file__).resolve().parents[1]
SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?",
    re.ASCII,
)
U64_MAX = 2**64 - 1
JSON_WHITESPACE = re.compile(r"[ \t\r\n]*")
MIRRORS = {
    "server.py": ("HUB_VERSION",),
    "desktop/package.json": ("version",),
    "desktop/src-tauri/tauri.conf.json": ("version",),
    "desktop/src-tauri/Cargo.toml": ("package.version",),
    "desktop/src-tauri/Cargo.lock": ("mcp-agent-hub-desktop",),
    "terminal-core/conpty_session/Cargo.toml": ("package.version",),
    "terminal-core/hub_runtime/Cargo.toml": ("package.version",),
    "terminal-core/hub_terminal_core/Cargo.toml": ("package.version",),
    "terminal-core/terminal_stream/Cargo.toml": ("package.version",),
    "terminal-core/Cargo.lock": ("conpty_session", "hub_runtime", "hub_terminal_core", "terminal_stream"),
}


@dataclass(frozen=True)
class SemVer:
    core: tuple[int, int, int]
    prerelease: tuple[str, ...]
    build: tuple[str, ...]


def parse_semver(value: str) -> SemVer:
    match = SEMVER.fullmatch(value)
    if not match:
        raise ValueError(f"invalid SemVer {value!r}")
    major, minor, patch, pre, build = match.groups()
    if any(len(part) > 20 or int(part) > U64_MAX for part in (major, minor, patch)):
        raise ValueError("SemVer major, minor and patch must fit in an unsigned 64-bit integer")
    return SemVer(
        (int(major), int(minor), int(patch)),
        tuple(pre.split(".")) if pre else (),
        tuple(build.split(".")) if build else (),
    )


def compare_precedence(a: str | SemVer, b: str | SemVer) -> int:
    def key(value: str | SemVer):
        version = parse_semver(value) if isinstance(value, str) else value
        # Numeric identifiers are compared by length and digits to avoid a conversion limit.
        identifiers = tuple(
            (0, len(part), part) if part.isdigit() else (1, 0, part)
            for part in version.prerelease
        )
        return version.core, not version.prerelease, identifiers

    left, right = key(a), key(b)
    return (left > right) - (left < right)


def read_version(root: Path) -> str:
    raw = (root / "VERSION").read_bytes().decode("utf-8")
    # Git can translate the single LF to CRLF on Windows checkout.
    if not raw.endswith("\n"):
        raise ValueError("expected one newline-terminated SemVer")
    version = raw.removesuffix("\n").removesuffix("\r")
    parse_semver(version)
    return version


@dataclass(frozen=True)
class Field:
    value: str
    start: int
    end: int
    quote: str


def unique(matches):
    if not matches:
        raise ValueError("missing field")
    if len(matches) != 1:
        raise ValueError("ambiguous field")
    return matches[0]


def json_field(content: str, name: str = "version") -> Field:
    """Locate a top-level JSON string and keep its original character span."""
    obj = json.loads(content)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    offset = JSON_WHITESPACE.match(content).end() + 1
    decoder = json.JSONDecoder()
    matches = []
    while True:
        offset = JSON_WHITESPACE.match(content, offset).end()
        if content[offset] == "}":
            break
        key, offset = decoder.raw_decode(content, offset)
        colon = content.index(":", offset)
        start = JSON_WHITESPACE.match(content, colon + 1).end()
        value, end = decoder.raw_decode(content, start)
        if key == name:
            matches.append((value, start, end))
        offset = JSON_WHITESPACE.match(content, end).end()
        if content[offset] == "}":
            break
        offset += 1
    value, start, end = unique(matches)
    if not isinstance(value, str):
        raise ValueError("expected a version string")
    return Field(value, start, end, '"')


def python_field(content: str, name: str) -> Field:
    matches = []
    for node in ast.parse(content).body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        else:
            continue
        if any(isinstance(target, ast.Name) and target.id == name for target in targets):
            matches.append((node, targets))
    node, targets = unique(matches)
    value = node.value
    if (
        isinstance(node, ast.AugAssign) or len(targets) != 1
        or not isinstance(value, ast.Constant) or not isinstance(value.value, str)
    ):
        raise ValueError("expected a standalone version string assignment")
    lines = io.StringIO(content, newline="").readlines()

    def position(line: int, byte_column: int) -> int:
        column = len(lines[line - 1].encode("utf-8")[:byte_column].decode("utf-8"))
        return sum(len(part) for part in lines[:line - 1]) + column

    start = position(value.lineno, value.col_offset)
    end = position(value.end_lineno, value.end_col_offset)
    quote = "'" if content[start] == "'" else '"'
    return Field(value.value, start, end, quote)


TOML_VERSION = re.compile(
    r"""^[ \t]*(?:version|"version"|'version')[ \t]*=[ \t]*(?P<literal>"(?:[^"\\\r\n]|\\.)*"|'[^'\r\n]*')[ \t]*(?:#[^\r\n]*)?\r?$""",
    re.MULTILINE,
)
CARGO_LOCK_PACKAGE = re.compile(r"^[ \t]*\[\[[ \t]*package[ \t]*\]\][ \t]*(?:#[^\r\n]*)?\r?$", re.MULTILINE)
TOML_MARKER = "version-sync-edit-location"


def toml_field(content: str, field: str, *, lock: bool) -> Field:
    document = tomllib.loads(content)
    start, end = 0, len(content)
    if lock:
        packages = document.get("package", [])
        if not isinstance(packages, list) or not all(isinstance(package, dict) for package in packages):
            raise ValueError("expected Cargo.lock package tables")
        index = unique([
            index for index, package in enumerate(packages)
            if package.get("name") == field and "source" not in package
        ])
        spans = [match.start() for match in CARGO_LOCK_PACKAGE.finditer(content)]
        if len(spans) != len(packages):
            raise ValueError("cannot locate the workspace package table unambiguously")
        start, end = (spans + [end])[index:index + 2]
        container = packages[index]
    else:
        container = document.get("package", {})
        if not isinstance(container, dict):
            raise ValueError("expected the Cargo [package] table")
    value = container.get("version")
    if value is None:
        raise ValueError("missing version field")
    if not isinstance(value, str):
        raise ValueError("expected a version string")

    # Verify the span by reparsing with a marker, so a nested table or a line
    # inside a multiline string cannot be mistaken for this package's version.
    candidates = []
    marker = TOML_MARKER if value != TOML_MARKER else TOML_MARKER + "-2"
    container["version"] = marker
    for match in TOML_VERSION.finditer(content, start, end):
        left, right = match.span("literal")
        quote = content[left]
        marked = content[:left] + f"{quote}{marker}{quote}" + content[right:]
        if tomllib.loads(marked) == document:
            candidates.append(Field(value, left, right, quote))
    return unique(candidates)


def locate_mirrors(root: Path, version: str | None, *, check: bool):
    edits = {}
    errors = []
    for relative, names in MIRRORS.items():
        path = root / relative
        try:
            content = path.read_bytes().decode("utf-8")
        except (OSError, ValueError) as exc:
            errors.extend(f"{relative} [{name}]: {exc}" for name in names)
            continue
        fields = []
        for name in names:
            try:
                if path.suffix == ".json":
                    field = json_field(content, name)
                elif path.suffix == ".py":
                    field = python_field(content, name)
                else:
                    field = toml_field(content, name, lock=path.suffix == ".lock")
                fields.append(field)
                if check and version is not None and field.value != version:
                    raise ValueError(f"expected {version!r}, found {field.value!r}")
            except (ValueError, SyntaxError) as exc:
                errors.append(f"{relative} [{name}]: {exc}")
        new_content = content
        if not check:
            for field in sorted(fields, key=lambda field: field.start, reverse=True):
                if field.value != version:
                    literal = f"{field.quote}{version}{field.quote}"
                    new_content = new_content[:field.start] + literal + new_content[field.end:]
            if new_content != content:
                edits[path] = new_content.encode("utf-8")
    return edits, errors


def check_versions(root: Path) -> list[str]:
    errors = []
    version = None
    try:
        version = read_version(root)
    except (OSError, ValueError) as exc:
        errors.append(f"VERSION: {exc}")
    _, mirror_errors = locate_mirrors(root, version, check=True)
    return errors + mirror_errors


def set_version(root: Path, version: str) -> list[str]:
    parse_semver(version)
    edits, errors = locate_mirrors(root, version, check=False)
    canonical = root / "VERSION"
    version_bytes = f"{version}\n".encode("ascii")
    try:
        before = canonical.read_bytes()
    except FileNotFoundError:
        before = None
    except OSError as exc:
        errors.append(f"VERSION: {exc}")
    if errors:
        return errors
    if before != version_bytes:
        edits[canonical] = version_bytes
    for path, contents in edits.items():
        path.write_bytes(contents)
    return check_versions(root)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--set", metavar="SEMVER", dest="version")
    args = parser.parse_args(argv)
    try:
        errors = check_versions(args.root) if args.check else set_version(args.root, args.version)
    except (OSError, ValueError) as exc:
        errors = [str(exc)]
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
