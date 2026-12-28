import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
from urllib.parse import unquote
import zipfile

from tools import portable_release as release
from tools.subprocess_no_window import hidden_window_kwargs


REPO = "theTd/mcp-agent-hub"
COMMIT = "f" * 40
ANNOTATED = "a" * 40
DATE = "2026-12-08T08:00:00Z"
PAYLOAD = b"MZ portable executable fixture"


def digest(content):
    return hashlib.sha256(content).hexdigest()


class FakeGitHub:
    def __init__(self):
        self.releases = {}
        self.latest = None
        self.remote_commit = COMMIT
        self.annotated = False
        self.assets = {}
        self.calls = []
        self.creates = []
        self.edits = []
        self.hide_drafts_from_list = False
        self.create_response = lambda row: row
        self.asset_views = []
        self.upload_errors = []
        self.upload_name = lambda name: name
        self.upload_state = "uploaded"
        self.upload_size_offset = 0
        self.next_asset = 100

    def add_release(self, tag, *, draft=False, prerelease=False):
        row = {"id": len(self.releases) + 1, "tag_name": tag, "draft": draft, "prerelease": prerelease}
        self.releases[tag] = row
        self.assets[row["id"]] = {}
        return row

    def add_asset(self, row, name, content, *, state="uploaded", size_offset=0, with_digest=True):
        asset = {
            "id": self.next_asset, "name": name, "size": len(content) + size_offset,
            "state": state, "digest": f"sha256:{digest(content)}" if with_digest else None,
        }
        self.next_asset += 1
        self.assets[row["id"]][name] = asset, content

    def __call__(self, args, *, stdout, stderr, input=None, **kwargs):
        self.calls.append(args)
        self.assert_command(args[0] == "gh", args)

        def result(body):
            return subprocess.CompletedProcess(args, 0, json.dumps(body).encode(), b"")

        def error(detail):
            return subprocess.CompletedProcess(args, 1, b"", detail)

        if args[1] == "release":
            action, tag = args[2:4]
            self.assert_command(args[4:6] == ["--repo", f"github.com/{REPO}"], args)
            if action == "upload":
                if self.upload_errors:
                    return error(self.upload_errors.pop(0))
                row = self.releases[tag]
                self.assert_command(row["draft"] and "--clobber" not in args, args)
                for path in map(Path, args[6:]):
                    name = self.upload_name(path.name)
                    self.assert_command(name not in self.assets[row["id"]], args)
                    self.add_asset(row, name, path.read_bytes(), state=self.upload_state,
                                   size_offset=self.upload_size_offset)
                return result(None)

        self.assert_command(args[1:4] == ["api", "--hostname", "github.com"], args)
        endpoint = args[4].removeprefix(f"repos/{REPO}/")
        if endpoint.startswith("git/ref/tags/"):
            self.assert_command(unquote(endpoint).startswith("git/ref/tags/v"), args)
            obj = {"type": "tag", "sha": ANNOTATED} if self.annotated else {
                "type": "commit", "sha": self.remote_commit,
            }
            return result({"object": obj})
        if endpoint == f"git/tags/{ANNOTATED}":
            return result({"object": {"type": "commit", "sha": self.remote_commit}})
        if endpoint == "releases":
            self.assert_command(args[5:] == ["-X", "POST", "--input", "-"], args)
            create = json.loads(input)
            tag = create["tag_name"]
            self.assert_command(tag not in self.releases, args)
            self.creates.append(create)
            row = self.add_release(tag, draft=create["draft"], prerelease=create["prerelease"])
            return result(self.create_response(row))
        if endpoint == "releases?per_page=100":
            self.assert_command(args[5:] == ["--paginate", "--slurp"], args)
            rows = [row for row in self.releases.values() if not (self.hide_drafts_from_list and row["draft"])]
            return result([rows[:1], rows[1:]])
        if endpoint == "releases/latest":
            if self.latest is None:
                return error(b"gh: Not Found (HTTP 404)")
            return result(self.releases[self.latest])
        if endpoint.endswith("/assets?per_page=100"):
            self.assert_command(args[5:] == ["--paginate", "--slurp"], args)
            entries = self.assets[int(endpoint.split("/")[1])]
            assets = [asset for asset, _ in entries.values()]
            if self.asset_views:
                view = self.asset_views.pop(0)
                if isinstance(view, bytes):
                    return error(view)
                if view is not None:
                    assets = view(assets)
            return result([assets])
        if endpoint.startswith("releases/assets/"):
            target = int(endpoint.split("/")[-1])
            for entries in self.assets.values():
                for name, (asset, contents) in entries.items():
                    if asset["id"] == target:
                        if args[5:] == ["-X", "DELETE"]:
                            del entries[name]
                        else:
                            self.assert_command(args[5:] == ["-H", "Accept: application/octet-stream"], args)
                            stdout.write(contents)
                        return result(None)
        if args[5:] == ["-X", "PATCH", "--input", "-"]:
            edit = json.loads(input)
            row = next(row for row in self.releases.values() if str(row["id"]) == endpoint.split("/")[-1])
            self.assert_command(row["draft"], args)
            self.edits.append(edit)
            row.update(draft=edit["draft"], prerelease=edit["prerelease"])
            if edit["make_latest"] == "true":
                self.latest = row["tag_name"]
            return result(row)
        raise AssertionError(f"unexpected GitHub command {args}")

    @staticmethod
    def assert_command(condition, args):
        if not condition:
            raise AssertionError(f"unexpected GitHub command {args}")

    def uploads(self):
        return [[Path(name).name for name in args[6:]] for args in self.calls if args[1:3] == ["release", "upload"]]

    def mutations(self):
        return [
            args for args in self.calls
            if args[1] == "release" or any(flag in args for flag in ("DELETE", "PATCH", "POST"))
        ]


class PortableReleaseTests(unittest.TestCase):
    def setUp(self):
        self.sleep = mock.Mock()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.dist = self.root / "dist"
        self.dist.mkdir()
        (self.root / release.TAURI_CONFIG).parent.mkdir(parents=True)

    def set_version(self, version):
        (self.root / "VERSION").write_bytes(f"{version}\n".encode())
        (self.root / release.TAURI_CONFIG).write_text(json.dumps({"version": version}), encoding="utf-8")

    def write_zip(self, path, payload=PAYLOAD, *, include_readme=True):
        with zipfile.ZipFile(path, "w") as bundle:
            bundle.writestr(release.ZIP_EXE, payload)
            bundle.writestr("config.example.json", "{}")
            if include_readme:
                bundle.writestr("README.zh-CN.md", "# Release")

    def files(self, version="1.0.0", *, payload=PAYLOAD):
        self.set_version(version)
        exe, sidecar, privacy, archive = (self.dist / name for name in release.binary_names(version))
        exe.write_bytes(payload)
        sidecar.write_bytes(f"{digest(payload)}  {exe.name}\n".encode())
        privacy.write_bytes(b'{"ok":true}\n')
        self.write_zip(archive, payload)
        return exe, sidecar, privacy, archive

    def manifest(self, *, published_at=DATE):
        return release.manifest(self.dist, REPO, root=self.root, published_at=published_at, skip_build_probe=True)

    def package(self, version="1.0.0", *, payload=PAYLOAD):
        self.files(version, payload=payload)
        return self.manifest()

    def publish(self, gh, tag="v1.0.0"):
        return release.publish(self.dist, REPO, tag, COMMIT, runner=gh, sleep=self.sleep)

    def test_check_tag_cli_exactly_matches_version(self):
        self.set_version("1.0.0")
        cases = [
            ("v1.0.0", 0, "1.0.0", "stable"),
            ("1.0.0", 1, "1.0.0", "stable"),
            ("v1.01.0", 1, "1.0.0", "stable"),
            ("v1.0.0 ", 1, "1.0.0", "stable"),
            ("v2.0.0", 1, "1.0.0", "stable"),
            ("v1.0.0-rc.1+b", 0, "1.0.0-rc.1+b", "prerelease"),
            ("v1.0.0-rc.1+c", 1, "1.0.0-rc.1+b", "prerelease"),
        ]
        for tag, expected, version, channel in cases:
            with self.subTest(tag=tag):
                self.set_version(version)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    status = release.main(["check-tag", "--tag", tag, "--root", str(self.root)])
                self.assertEqual(status, expected)
                self.assertEqual(json.loads(out.getvalue()), {
                    "ok": not expected, "tag": tag, "version": version, "channel": channel,
                })

    def test_manifest_round_trip_checks_exact_five_files(self):
        version = "1.0.0-beta.1+build.1"
        exe, *_ = self.files(version)
        data = self.manifest(published_at="2026-12-08T16:00:00.123456789+08:00")
        self.assertEqual(data["published_at"], "2026-12-08T08:00:00.123456789Z")
        self.assertEqual(data["exe"], {
            "name": exe.name,
            "url": (
                f"https://github.com/{REPO}/releases/download/v1.0.0-beta.1%2Bbuild.1/"
                "mcp-agent-hub-1.0.0-beta.1%2Bbuild.1-windows-x64-portable.exe"
            ),
            "bytes": len(PAYLOAD),
            "sha256": digest(PAYLOAD),
        })
        self.assertEqual(release.validate(self.dist, REPO, tag=f"v{version}"), data)
        with self.assertRaisesRegex(ValueError, "requested tag"):
            release.validate(self.dist, REPO, tag="v1.0.0")
        manifest = self.dist / "latest.json"
        self.assertTrue(manifest.read_bytes().endswith(b"\n"))
        self.assertNotIn(b"\r", manifest.read_bytes())
        for path in list(self.dist.iterdir()):
            with self.subTest(file=path.name):
                contents = path.read_bytes()
                path.unlink()
                with self.assertRaises((ValueError, FileNotFoundError)):
                    release.validate(self.dist, REPO)
                path.write_bytes(contents)
        (self.dist / "extra.exe").touch()
        with self.assertRaisesRegex(ValueError, "unexpected release files"):
            release.validate(self.dist, REPO)

    def test_validate_rejects_duplicate_unknown_missing_and_invalid_fields(self):
        expected = self.package()
        path = self.dist / "latest.json"
        raw = path.read_text(encoding="utf-8")
        for fragment in ('"tag":', '"sha256":'):
            path.write_text(raw.replace(fragment, fragment + ' "extra", ' + fragment), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
                release.validate(self.dist, REPO)
        for key, value, error in (
            ("schema_version", True, "schema_version"),
            ("schema_version", 2, "schema_version"),
            ("extra", "unknown", "keys differ"),
            ("published_at", "2026-12-08T09:00:00+01:00", "UTC"),
            ("published_at", "2026-02-30T08:00:00Z", "day"),
            ("platform", "win32", "platform"),
        ):
            with self.subTest(key=key, value=value):
                path.write_text(json.dumps({**expected, key: value}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, error):
                    release.validate(self.dist, REPO)
        for key, value in (("url", "https://example.com/exe"), ("bytes", float(len(PAYLOAD))), ("sha256", "0" * 64)):
            with self.subTest(key=key):
                path.write_text(json.dumps({**expected, "exe": {**expected["exe"], key: value}}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "exe\\." + key):
                    release.validate(self.dist, REPO)
        expected["exe"].pop("name")
        path.write_text(json.dumps(expected), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "missing.*name"):
            release.validate(self.dist, REPO)

    def test_manifest_checks_tauri_version_and_probe(self):
        exe, *_ = self.files()
        (self.root / release.TAURI_CONFIG).write_text('{"version":"0.1.0"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "differs from VERSION"):
            self.manifest()
        self.set_version("1.0.0")
        info = {
            "portable": True, "version": "1.0.0", "exe_sha256": digest(PAYLOAD),
            "update_plan_versions": [1, 2], "update_boot_protocol": 2,
        }
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(info).encode()))
        release.probe_build(exe, "1.0.0", digest(PAYLOAD), runner=runner)
        # probe_build runs the resolved absolute path, so compare against str(exe.resolve()):
        # tempfile may live under an 8.3 short path (e.g. C:\Users\RUNNER~1\...) that expands.
        runner.assert_called_once_with([str(exe.resolve()), "--print-build-info"], capture_output=True, timeout=30, check=True,
                                       **hidden_window_kwargs())
        for key, value in (
            ("portable", False), ("version", "1.0.0+different"), ("exe_sha256", "0" * 64),
            ("update_plan_versions", [1, 2.0]), ("update_boot_protocol", True), ("update_boot_protocol", 1),
        ):
            with self.subTest(key=key):
                runner.return_value.stdout = json.dumps({**info, key: value}).encode()
                with self.assertRaisesRegex(ValueError, "print-build-info"):
                    release.probe_build(exe, "1.0.0", digest(PAYLOAD), runner=runner)
        with mock.patch.object(release, "probe_build") as probe:
            release.manifest(self.dist, REPO, root=self.root, published_at=DATE)
            probe.assert_called_once_with(exe, "1.0.0", digest(PAYLOAD))

    def test_bad_sidecar_zip_and_exe_size_are_rejected(self):
        exe, sidecar, _, archive = self.files()
        sidecar.write_text("0" * 64, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "sidecar|sha256"):
            self.manifest()
        sidecar.write_text(digest(PAYLOAD), encoding="utf-8")
        self.write_zip(archive, b"Z" + PAYLOAD[1:])
        with self.assertRaisesRegex(ValueError, "EXE bytes differ"):
            self.manifest()
        self.write_zip(archive, include_readme=False)
        with self.assertRaisesRegex(ValueError, "exactly"):
            self.manifest()
        self.write_zip(archive)
        self.assertEqual(release.MAX_EXE_BYTES, 512 * 1024 * 1024)
        with mock.patch.object(release, "MAX_EXE_BYTES", len(PAYLOAD) - 1):
            with self.assertRaisesRegex(ValueError, "bytes"):
                self.manifest()
        exe.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "bytes"):
            self.manifest()
        self.assertFalse((self.dist / "latest.json").exists())

    def test_prerelease_uploads_manifest_last_and_publishes_once(self):
        version = "1.1.0-rc.1+test"
        self.package(version)
        gh = FakeGitHub()
        gh.annotated = True
        release.publish(self.dist, REPO, f"v{version}", COMMIT, runner=gh)
        self.assertEqual(gh.uploads(), [list(release.binary_names(version)), ["latest.json"]])
        self.assertEqual(gh.creates, [{
            "tag_name": f"v{version}", "target_commitish": COMMIT, "name": f"v{version}",
            "draft": True, "prerelease": True, "generate_release_notes": True,
        }])
        self.assertEqual(gh.edits, [{"draft": False, "prerelease": True, "make_latest": "false"}])
        self.assertFalse(any("releases/latest" in arg for args in gh.calls for arg in args))
        self.assertTrue(any("v1.1.0-rc.1%2Btest" in arg for args in gh.calls for arg in args))
        tag_checks = [index for index, args in enumerate(gh.calls) if args[4].endswith(f"git/tags/{ANNOTATED}")]
        create_index = next(index for index, args in enumerate(gh.calls) if "POST" in args)
        self.assertEqual(len(tag_checks), 2)
        self.assertLess(tag_checks[0], create_index)
        self.assertIn("PATCH", gh.calls[tag_checks[1] + 1])

    def test_create_uses_draft_response_when_release_list_lags(self):
        self.package()
        gh = FakeGitHub()
        gh.hide_drafts_from_list = True
        self.publish(gh)
        self.assertEqual(sum(args[4].endswith("/releases?per_page=100") for args in gh.calls), 1)
        self.assertEqual(gh.uploads(), [list(release.binary_names("1.0.0")), ["latest.json"]])
        self.assertEqual(gh.edits, [{"draft": False, "prerelease": False, "make_latest": "true"}])
        self.sleep.assert_not_called()

    def test_invalid_draft_response_stops_before_upload(self):
        self.package()
        for invalid in ({"id": None}, {"id": True}, {"id": 0}, {"tag_name": "v1.0.1"}, {"draft": False}):
            with self.subTest(invalid=invalid):
                gh = FakeGitHub()
                gh.create_response = lambda row: {**row, **invalid}
                with self.assertRaisesRegex(ValueError, "invalid draft release"):
                    self.publish(gh)
                self.assertEqual(gh.uploads(), [])
                self.assertEqual(gh.edits, [])
                self.sleep.assert_not_called()

    def test_retry_upload_when_release_is_not_yet_visible(self):
        self.package()
        gh = FakeGitHub()
        gh.upload_errors = [b"gh: Not Found (HTTP 404)", b"release not found"]
        self.publish(gh)
        binaries = list(release.binary_names("1.0.0"))
        self.assertEqual(gh.uploads(), [binaries, binaries, binaries, ["latest.json"]])
        self.assertEqual(self.sleep.call_args_list, [mock.call(0.5), mock.call(1)])
        self.assertFalse(gh.releases["v1.0.0"]["draft"])

    def test_upload_lookup_retries_are_bounded(self):
        self.package()
        gh = FakeGitHub()
        gh.upload_errors = [b"release not found"] * 6
        with self.assertRaisesRegex(ValueError, "release not found"):
            self.publish(gh)
        self.assertEqual(len(gh.uploads()), 5)
        self.assertEqual(self.sleep.call_args_list, [mock.call(0.5), mock.call(1), mock.call(2), mock.call(4)])
        self.assertEqual(gh.edits, [])

    def test_upload_rejects_permanent_errors_without_retrying(self):
        self.package()
        for detail in (
            b"HTTP 401: Unauthorized", b"HTTP 403: release not found", b"HTTP 422: Validation Failed",
            b"HTTP 404: Not Found (https://uploads.github.com/repos/owner/repo/releases/1/assets)",
        ):
            with self.subTest(detail=detail):
                gh = FakeGitHub()
                gh.upload_errors = [detail]
                with self.assertRaisesRegex(ValueError, detail.decode().split(":")[0]):
                    self.publish(gh)
                self.assertEqual(gh.uploads(), [list(release.binary_names("1.0.0"))])
                self.assertEqual(gh.edits, [])
                self.sleep.assert_not_called()

    def test_retry_asset_visibility_without_uploading_again(self):
        self.package()
        gh = FakeGitHub()
        gh.asset_views = [
            b"gh: Not Found (HTTP 404)", None,
            lambda assets: assets[:-1],
            lambda assets: [*assets[:-1], {**assets[-1], "state": "starter", "size": 0}],
        ]
        self.publish(gh)
        self.assertEqual(gh.uploads(), [list(release.binary_names("1.0.0")), ["latest.json"]])
        self.assertEqual(self.sleep.call_args_list, [mock.call(0.5), mock.call(0.5), mock.call(1)])
        self.assertFalse(gh.releases["v1.0.0"]["draft"])

    def test_uploaded_hash_mismatch_fails_even_when_another_asset_is_missing(self):
        self.package()
        gh = FakeGitHub()
        gh.asset_views = [None, lambda assets: [{**assets[0], "digest": f"sha256:{'0' * 64}"}, *assets[1:-1]]]
        with self.assertRaisesRegex(ValueError, "differs in upload state, size or SHA-256"):
            self.publish(gh)
        self.sleep.assert_not_called()
        self.assertEqual(gh.edits, [])

    def test_draft_is_verified_after_upload_before_publication(self):
        self.package()
        for problem in ("name", "size", "state"):
            with self.subTest(problem=problem):
                gh = FakeGitHub()
                if problem == "name":
                    gh.upload_name = lambda name: name.replace("-", ".")
                elif problem == "size":
                    gh.upload_size_offset = 1
                else:
                    gh.upload_state = "starter"
                self.sleep.reset_mock()
                with self.assertRaisesRegex(ValueError, "release asset"):
                    self.publish(gh)
                if problem == "state":
                    self.assertEqual(self.sleep.call_count, 4)
                else:
                    self.sleep.assert_not_called()
                self.assertTrue(gh.releases["v1.0.0"]["draft"])
                self.assertEqual(gh.edits, [])

    def test_resume_partial_draft_and_keep_correct_assets(self):
        self.package()
        gh = FakeGitHub()
        draft = gh.add_release("v1.0.0", draft=True)
        names = release.binary_names("1.0.0")
        gh.add_asset(draft, names[0], PAYLOAD)
        gh.add_asset(draft, names[1], b"failed", state="starter")
        gh.add_asset(draft, "latest.json", (self.dist / "latest.json").read_bytes())
        exe_id = gh.assets[draft["id"]][names[0]][0]["id"]
        self.publish(gh)
        self.assertEqual(gh.uploads(), [list(names[1:]), ["latest.json"]])
        self.assertEqual(gh.assets[draft["id"]][names[0]][0]["id"], exe_id)
        self.assertEqual(gh.edits, [{"draft": False, "prerelease": False, "make_latest": "true"}])

    def test_stable_feed_refuses_downgrade_or_equal_precedence_different_bytes(self):
        self.package()
        for tag, payload, error in (
            ("v1.0.1", PAYLOAD, "move the stable feed backward"),
            ("v1.0.0+older", b"X" + PAYLOAD[1:], "different EXE bytes at equal"),
        ):
            with self.subTest(tag=tag):
                gh = FakeGitHub()
                current = gh.add_release(tag)
                gh.latest = tag
                gh.add_asset(current, release.binary_names(tag[1:])[0], payload, with_digest=False)
                with self.assertRaisesRegex(ValueError, error):
                    self.publish(gh)
                self.assertEqual(gh.mutations(), [])
        gh = FakeGitHub()
        current = gh.add_release("v1.0.0+older")
        gh.latest = current["tag_name"]
        gh.add_asset(current, release.binary_names("1.0.0+older")[0], PAYLOAD)
        self.publish(gh)
        self.assertEqual(gh.latest, "v1.0.0")

    def test_idempotent_publish_and_existing_conflicts_never_mutate(self):
        self.package()
        gh = FakeGitHub()
        published = gh.add_release("v1.0.0")
        for path in self.dist.iterdir():
            gh.add_asset(published, path.name, path.read_bytes(), with_digest=path.name != "latest.json")
        self.publish(gh)
        self.assertEqual(gh.mutations(), [])
        expected = (self.dist / "latest.json").read_bytes()
        gh.add_asset(published, "latest.json", expected.replace(b"2026", b"2025"))
        with self.assertRaisesRegex(ValueError, "latest.json.*differs"):
            self.publish(gh)
        self.assertEqual(gh.mutations(), [])
        gh.add_asset(published, "extra.zip", b"")
        with self.assertRaisesRegex(ValueError, "asset names differ"):
            self.publish(gh)
        self.assertEqual(gh.mutations(), [])

    def test_invalid_dist_and_wrong_remote_commit_fail_before_writes(self):
        gh = FakeGitHub()
        with self.assertRaises(FileNotFoundError):
            self.publish(gh)
        self.assertEqual(gh.calls, [])
        self.package()
        gh.remote_commit = "e" * 40
        with self.assertRaisesRegex(ValueError, "expected commit"):
            self.publish(gh)
        self.assertEqual(gh.mutations(), [])


if __name__ == "__main__":
    unittest.main()
