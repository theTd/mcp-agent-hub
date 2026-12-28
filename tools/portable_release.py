"""Assemble, verify and publish a portable Windows release."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote
import zipfile
import zlib

if __package__:
    from .version_sync import REPO_ROOT, compare_precedence, json_field, parse_semver, read_version
else:
    from version_sync import REPO_ROOT, compare_precedence, json_field, parse_semver, read_version

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tools.subprocess_no_window import hidden_window_kwargs  # noqa: E402


PLATFORM = "windows-x64-portable"
MAX_EXE_BYTES = 512 * 1024 * 1024
MANIFEST = "latest.json"
TAURI_CONFIG = "desktop/src-tauri/tauri.conf.json"
ZIP_EXE = "MCP Agent Hub.exe"
ZIP_NAMES = {ZIP_EXE, "README.zh-CN.md", "config.example.json"}
VISIBILITY_RETRY_DELAYS = (0.5, 1, 2, 4)
RFC3339 = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2})[Tt]([0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(\.[0-9]+)?([Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
)


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def check_tag(tag: str, version: str) -> dict:
    channel = "prerelease" if parse_semver(version).prerelease else "stable"
    return {"ok": tag == f"v{version}", "tag": tag, "version": version, "channel": channel}


def utc_timestamp(value: str | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    match = RFC3339.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError(f"invalid RFC3339 published_at {value!r}")
    date, time, fraction, offset = match.groups()
    utc = datetime.fromisoformat(f"{date}T{time}{offset.upper()}").astimezone(timezone.utc)
    return f"{utc.isoformat(timespec='seconds').removesuffix('+00:00')}{fraction or ''}Z"


def repo_slug(repo: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repo) or repo.split("/")[1] in {".", ".."}:
        raise ValueError(f"expected owner/repo, found {repo!r}")
    return repo


def binary_names(version: str) -> tuple[str, str, str, str]:
    base = f"mcp-agent-hub-{version}-{PLATFORM}"
    return f"{base}.exe", f"{base}.exe.sha256", f"{base}.exe.privacy.json", f"{base}.zip"


def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def sidecar_sha256(path: Path, exe_name: str) -> str:
    pattern = r"([0-9A-Fa-f]{64})(?:[ \t]+\*?" + re.escape(exe_name) + r")?"
    match = re.fullmatch(pattern, path.read_text(encoding="utf-8").strip())
    if not match:
        raise ValueError(f"invalid SHA-256 sidecar {path.name}")
    return match[1].lower()


def verify_zip(archive: Path, exe: Path, size: int) -> None:
    try:
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.infolist()
            if len(members) != len(ZIP_NAMES) or {member.filename for member in members} != ZIP_NAMES:
                raise ValueError(f"{archive.name} must contain exactly {', '.join(sorted(ZIP_NAMES))}")
            if bundle.getinfo(ZIP_EXE).file_size != size:
                raise ValueError(f"{archive.name} EXE bytes differ from {exe.name} (size mismatch)")
            with bundle.open(ZIP_EXE) as packed, exe.open("rb") as standalone:
                while chunk := standalone.read(1024 * 1024):
                    if packed.read(len(chunk)) != chunk:
                        raise ValueError(f"{archive.name} EXE bytes differ from {exe.name}")
                if packed.read(1):
                    raise ValueError(f"{archive.name} EXE bytes differ from {exe.name}")
    except (zipfile.BadZipFile, EOFError, RuntimeError, zlib.error) as exc:
        raise ValueError(f"invalid ZIP {archive.name}: {exc}") from exc


def inspect_binaries(dist: Path, version: str) -> tuple[int, str]:
    names = binary_names(version)
    missing = [name for name in names if not (dist / name).is_file()]
    if missing:
        raise ValueError(f"missing release files: {', '.join(missing)}")
    exe, sidecar, _, archive = (dist / name for name in names)
    size = exe.stat().st_size
    if not 0 < size <= MAX_EXE_BYTES:
        raise ValueError(f"{exe.name} must have 1 to {MAX_EXE_BYTES} bytes, found {size}")
    digest = sha256(exe)
    if sidecar_sha256(sidecar, exe.name) != digest:
        raise ValueError(f"{sidecar.name} does not match {exe.name}")
    verify_zip(archive, exe, size)
    return size, digest


# The Rust edition. The Python edition boots with protocol 1 and refuses to install this one.
UPDATE_BOOT_PROTOCOL = 2


def probe_build(exe: Path, version: str, digest: str, *, runner=subprocess.run) -> None:
    result = runner([str(exe.resolve()), "--print-build-info"], capture_output=True, timeout=30, check=True,
                    **hidden_window_kwargs())
    try:
        info = json.loads(result.stdout, object_pairs_hook=unique_object)
    except ValueError as exc:
        raise ValueError(f"invalid --print-build-info JSON: {exc}") from exc
    if not isinstance(info, dict):
        raise ValueError("--print-build-info must return an object")
    plans = info.get("update_plan_versions")
    boot = info.get("update_boot_protocol")
    if (
        info.get("portable") is not True
        or info.get("version") != version
        or info.get("exe_sha256") != digest
        or not isinstance(plans, list)
        or not any(type(plan) is int and plan == 2 for plan in plans)
        or type(boot) is not int
        or boot != UPDATE_BOOT_PROTOCOL
    ):
        raise ValueError("--print-build-info disagrees with the portable version, hash or update protocol")


def manifest_data(repo: str, version: str, published_at: str, size: int, digest: str) -> dict:
    tag = f"v{version}"
    exe = binary_names(version)[0]
    return {
        "schema_version": 1,
        "version": version,
        "tag": tag,
        "channel": check_tag(tag, version)["channel"],
        "platform": PLATFORM,
        "published_at": published_at,
        "exe": {
            "name": exe,
            "url": f"https://github.com/{repo}/releases/download/{quote(tag, safe='')}/{quote(exe, safe='')}",
            "bytes": size,
            "sha256": digest,
        },
    }


def manifest(
    dist: Path, repo: str, *, root: Path = REPO_ROOT, published_at: str | None = None,
    skip_build_probe: bool = False,
) -> dict:
    repo = repo_slug(repo)
    version = read_version(root)
    config_version = json_field((root / TAURI_CONFIG).read_text(encoding="utf-8")).value
    if config_version != version:
        raise ValueError(f"{TAURI_CONFIG} version {config_version!r} differs from VERSION {version!r}")
    timestamp = utc_timestamp(published_at)
    size, digest = inspect_binaries(dist, version)
    if not skip_build_probe:
        probe_build(dist / binary_names(version)[0], version, digest)
    data = manifest_data(repo, version, timestamp, size, digest)
    (dist / MANIFEST).write_bytes((json.dumps(data, indent=2) + "\n").encode("utf-8"))
    return data


def exact_keys(value, expected: set[str], field: str) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    if value.keys() != expected:
        missing, unknown = expected - value.keys(), value.keys() - expected
        raise ValueError(f"{field} keys differ (missing {sorted(missing)}, unknown {sorted(unknown)})")


def validate(dist: Path, repo: str, *, tag: str | None = None) -> dict:
    repo = repo_slug(repo)
    data = json.loads((dist / MANIFEST).read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    exact_keys(data, {"schema_version", "version", "tag", "channel", "platform", "published_at", "exe"}, MANIFEST)
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError("unsupported latest.json schema_version")
    exact_keys(data["exe"], {"name", "url", "bytes", "sha256"}, "latest.json exe")
    version = data["version"]
    if not isinstance(version, str):
        raise ValueError("latest.json version must be a SemVer string")
    parse_semver(version)
    if tag is not None and tag != data["tag"]:
        raise ValueError(f"latest.json tag {data['tag']!r} differs from requested tag {tag!r}")
    timestamp = utc_timestamp(data["published_at"])
    if timestamp != data["published_at"]:
        raise ValueError("latest.json published_at must be RFC3339 in UTC with a trailing Z")
    if type(data["exe"]["bytes"]) is not int:
        raise ValueError("latest.json exe.bytes must be an integer")
    size, digest = inspect_binaries(dist, version)
    extra = {path.name for path in dist.iterdir()} - {MANIFEST, *binary_names(version)}
    if extra:
        raise ValueError(f"unexpected release files: {', '.join(sorted(extra))}")
    expected = manifest_data(repo, version, timestamp, size, digest)
    for field in ("tag", "channel", "platform"):
        if data[field] != expected[field]:
            raise ValueError(f"latest.json {field} must equal {expected[field]!r}")
    for field, value in expected["exe"].items():
        if data["exe"][field] != value:
            raise ValueError(f"latest.json exe.{field} must equal {value!r}")
    return data


class GitHubError(ValueError):
    def __init__(self, args, detail):
        super().__init__(f"gh {' '.join(args[:3])} failed: {detail}")
        self.detail = detail
        self.uploading = args[:2] == ["release", "upload"]
        status = re.search(r"\bHTTP ([0-9]{3})\b", detail, re.IGNORECASE)
        self.status = int(status[1]) if status else None

    def may_be_visibility_lag(self):
        if self.status is not None:
            # A transfer failure may follow successful uploads in the same command.
            return self.status == 404 and "https://uploads.github.com/" not in self.detail
        return self.uploading and self.detail.lower().removeprefix("gh: ") == "release not found"


class AssetsNotVisible(ValueError):
    """An expected asset is missing or its upload is still starting."""


def retry_visibility(operation, *args, sleep):
    for delay in (*VISIBILITY_RETRY_DELAYS, None):
        try:
            return operation(*args)
        except AssetsNotVisible:
            if delay is None:
                raise
        except GitHubError as exc:
            if delay is None or not exc.may_be_visibility_lag():
                raise
        sleep(delay)


class GitHub:
    def __init__(self, repo: str, runner):
        self.repo = repo
        self.runner = runner

    def run(self, args, *, missing_ok=False, stdout=subprocess.PIPE, **kwargs):
        run_kwargs = dict(kwargs)
        creationflags = run_kwargs.pop("creationflags", 0)
        result = self.runner(["gh", *args], stdout=stdout, stderr=subprocess.PIPE, **run_kwargs,
                             **hidden_window_kwargs(creationflags))
        if result.returncode:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            error = GitHubError(args, detail)
            if missing_ok and error.status == 404:
                return None
            raise error
        return result

    def api(self, endpoint, *args, missing_ok=False, **kwargs):
        return self.run(
            ["api", "--hostname", "github.com", f"repos/{self.repo}/{endpoint}", *args],
            missing_ok=missing_ok, **kwargs,
        )

    def json(self, endpoint, *args, missing_ok=False, **kwargs):
        result = self.api(endpoint, *args, missing_ok=missing_ok, **kwargs)
        return json.loads(result.stdout) if result is not None else None

    def list(self, endpoint):
        pages = self.json(f"{endpoint}?per_page=100", "--paginate", "--slurp")
        return [item for page in pages for item in page]

    def assets(self, release):
        assets = self.list(f"releases/{release['id']}/assets")
        indexed = {asset["name"]: asset for asset in assets}
        if len(assets) != len(indexed):
            raise ValueError("GitHub returned duplicate asset names")
        return indexed

    def release_command(self, action, tag, *args):
        self.run(["release", action, tag, "--repo", f"github.com/{self.repo}", *args])

    def create_draft(self, tag, commit, prerelease):
        # GitHub ignores target_commitish when the verified tag already exists.
        draft = self.json(
            "releases", "-X", "POST", "--input", "-",
            input=json.dumps({
                "tag_name": tag, "target_commitish": commit, "name": tag, "draft": True,
                "prerelease": prerelease, "generate_release_notes": True,
            }).encode("utf-8"),
        )
        if (
            not isinstance(draft, dict)
            or type(draft.get("id")) is not int or draft["id"] <= 0
            or draft.get("tag_name") != tag or draft.get("draft") is not True
        ):
            raise ValueError(f"GitHub returned an invalid draft release for {tag}")
        return draft

    def verify_tag(self, tag, commit):
        obj = self.json(f"git/ref/tags/{quote(tag, safe='')}")["object"]
        visited = set()
        while obj["type"] == "tag":
            sha = obj["sha"]
            if not re.fullmatch(r"[0-9a-f]{40}", sha) or sha in visited:
                raise ValueError(f"invalid annotated tag chain for {tag}")
            visited.add(sha)
            obj = self.json(f"git/tags/{sha}")["object"]
        if obj["type"] != "commit" or obj["sha"] != commit:
            raise ValueError(f"remote tag {tag} resolves to {obj['sha']}, expected commit {commit}")

    def asset_sha256(self, asset):
        digest = asset.get("digest") or ""
        if re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            return digest.removeprefix("sha256:")
        # Older uploaded assets may lack a digest. Hash the authenticated download
        # without holding hundreds of MiB in memory.
        with tempfile.TemporaryFile() as handle:
            self.api(f"releases/assets/{asset['id']}", "-H", "Accept: application/octet-stream",
                     stdout=handle)
            handle.seek(0)
            return hashlib.file_digest(handle, "sha256").hexdigest()

    def asset_matches(self, asset, expected):
        size, digest = expected
        return (
            asset["state"] == "uploaded" and asset["size"] == size
            and self.asset_sha256(asset) == digest
        )


def verify_assets(gh: GitHub, release: dict, expected: dict) -> None:
    assets = gh.assets(release)
    missing, extra = expected.keys() - assets.keys(), assets.keys() - expected.keys()
    if extra:
        raise ValueError(f"release asset names differ (missing {sorted(missing)}, extra {sorted(extra)})")
    starter = None
    for name, asset in assets.items():
        if asset["state"] == "starter":
            starter = name
        elif not gh.asset_matches(asset, expected[name]):
            raise ValueError(f"release asset {name} differs in upload state, size or SHA-256")
    if missing:
        raise AssetsNotVisible(f"release asset names differ (missing {sorted(missing)}, extra [])")
    if starter is not None:
        raise AssetsNotVisible(f"release asset {starter} differs in upload state, size or SHA-256")


def check_stable_feed(gh: GitHub, data: dict) -> None:
    latest = gh.json("releases/latest", missing_ok=True)
    if latest is None:
        return
    current = latest["tag_name"]
    if not current.startswith("v") or latest["draft"] or latest["prerelease"]:
        raise ValueError(f"invalid latest stable release {current!r}")
    current_version = current[1:]
    if parse_semver(current_version).prerelease:
        raise ValueError(f"invalid latest stable release {current!r}")
    order = compare_precedence(data["version"], current_version)
    if order < 0:
        raise ValueError(f"publishing {data['tag']} would move the stable feed backward from {current}")
    if order == 0:
        current_exe = gh.assets(latest).get(binary_names(current_version)[0])
        if current_exe is None or not gh.asset_matches(current_exe, (data["exe"]["bytes"], data["exe"]["sha256"])):
            raise ValueError(f"stable release {current} has different EXE bytes at equal SemVer precedence")


def upload_draft(
    gh: GitHub, draft: dict, dist: Path, names: tuple[str, ...], expected: dict,
    *, sleep=time.sleep, newly_created=False,
) -> None:
    assets = retry_visibility(gh.assets, draft, sleep=sleep) if newly_created else gh.assets(draft)
    extra = assets.keys() - expected.keys()
    if extra:
        raise ValueError(f"unexpected draft assets: {', '.join(sorted(extra))}")
    pending = {
        name for name in names
        if name not in assets or not gh.asset_matches(assets[name], expected[name])
    }
    if not pending:
        verify_assets(gh, draft, expected)
        return

    # If any binary needs to be replaced, put the manifest back last.
    pending.add(MANIFEST)
    for name in reversed(names):
        if name in pending and name in assets:
            gh.api(f"releases/assets/{assets[name]['id']}", "-X", "DELETE")
    binaries = [str(dist / name) for name in names[:-1] if name in pending]
    if binaries:
        retry_visibility(gh.release_command, "upload", draft["tag_name"], *binaries, sleep=sleep)
    retry_visibility(gh.release_command, "upload", draft["tag_name"], str(dist / MANIFEST), sleep=sleep)
    retry_visibility(verify_assets, gh, draft, expected, sleep=sleep)


def publish(dist: Path, repo: str, tag: str, commit: str, *, runner=subprocess.run, sleep=time.sleep) -> None:
    data = validate(dist, repo, tag=tag)
    gh = GitHub(repo, runner)
    gh.verify_tag(tag, commit)
    prerelease = data["channel"] == "prerelease"
    names = (*binary_names(data["version"]), MANIFEST)
    expected = {
        name: ((dist / name).stat().st_size, sha256(dist / name)) for name in names
    }
    matches = [release for release in gh.list("releases") if release["tag_name"] == tag]
    if len(matches) > 1:
        raise ValueError(f"multiple GitHub releases for {tag}")
    release = matches[0] if matches else None
    if release and not release["draft"]:
        if release["prerelease"] != prerelease:
            raise ValueError(f"published release {tag} has the wrong prerelease flag")
        verify_assets(gh, release, expected)
        return

    if not prerelease:
        check_stable_feed(gh, data)
    newly_created = release is None
    if newly_created:
        release = gh.create_draft(tag, commit, prerelease)
    upload_draft(gh, release, dist.resolve(), names, expected, sleep=sleep, newly_created=newly_created)
    gh.verify_tag(tag, commit)
    gh.api(
        f"releases/{release['id']}", "-X", "PATCH", "--input", "-",
        input=json.dumps({
            "draft": False, "prerelease": prerelease, "make_latest": "false" if prerelease else "true",
        }).encode("utf-8"),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    tag_command = commands.add_parser("check-tag")
    tag_command.add_argument("--tag", required=True)
    tag_command.add_argument("--root", type=Path, default=REPO_ROOT)
    assemble = commands.add_parser("manifest")
    assemble.add_argument("--root", type=Path, default=REPO_ROOT)
    assemble.add_argument("--published-at")
    assemble.add_argument("--skip-build-probe", action="store_true")
    verify = commands.add_parser("validate")
    verify.add_argument("--tag")
    release = commands.add_parser("publish")
    release.add_argument("--tag", required=True)
    release.add_argument("--commit", required=True)
    for command in (assemble, verify, release):
        command.add_argument("--dist", type=Path, required=True)
        command.add_argument("--repo", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "check-tag":
            result = check_tag(args.tag, read_version(args.root))
            print(json.dumps(result))
            return int(not result["ok"])
        if args.command == "manifest":
            manifest(args.dist, args.repo, root=args.root, published_at=args.published_at,
                     skip_build_probe=args.skip_build_probe)
        elif args.command == "validate":
            validate(args.dist, args.repo, tag=args.tag)
        else:
            publish(args.dist, args.repo, args.tag, args.commit)
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as exc:
        print(f"portable release: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
