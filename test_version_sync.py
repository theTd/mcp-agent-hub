import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tools import version_sync as sync


def lock_entry(name, version="@VERSION@", *, registry=False):
    source = 'source = "registry+https://github.com/rust-lang/crates.io-index"\r\n' if registry else ""
    return f'[[package]]\r\nname = "{name}"\r\nversion  = "{version}" # package version\r\n{source}\r\n'


def cargo_package():
    return (
        '# keep the layout\r\n[package] # local package\r\nversion = \'@VERSION@\' # edit this\r\n'
        '[package.metadata]\r\nversion = "3.3.3"\r\n'
        '[dependencies]\r\nfoo = { version = "4.4.4" }\r\n'
    )


class VersionSyncTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        crates = ("conpty_session", "hub_runtime", "hub_terminal_core", "terminal_stream")
        self.files = {
            "VERSION": "@VERSION@\n",
            "server.py": 'DESCRIPTION = "山"; HUB_VERSION: str = \'@VERSION@\'  # keep this\r\n',
            "desktop/package.json": '{"nested":{"version":"9.8.7"}, "version" : "@VERSION@"}\n',
            "desktop/src-tauri/tauri.conf.json": '{\r\n  "version": "@VERSION@",\r\n  "bundle": {}\r\n}\r\n',
            "desktop/src-tauri/Cargo.toml": cargo_package(),
            "desktop/src-tauri/Cargo.lock": (
                "version = 4\r\n\r\n"
                + lock_entry("mcp-agent-hub-desktop", "5.5.5", registry=True)
                + lock_entry("mcp-agent-hub-desktop")
                + lock_entry("semver", "1.0.28", registry=True)
            ),
            "terminal-core/Cargo.lock": "version = 4\r\n\r\n" + "".join(
                lock_entry(name) + lock_entry(name, "6.6.6", registry=True)
                for name in crates
            ),
        }
        for name in crates:
            self.files[f"terminal-core/{name}/Cargo.toml"] = cargo_package()
        for filename, contents in self.files.items():
            self.write(filename, contents.replace("@VERSION@", "1.0.0"))

    def write(self, filename, contents):
        path = self.root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents.encode("utf-8"))

    def run_cli(self, *args):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            status = sync.main(["--root", str(self.root), *args])
        return status, stderr.getvalue()

    def snapshot(self):
        return {
            filename: ((self.root / filename).read_bytes(), (self.root / filename).stat().st_mtime_ns)
            for filename in self.files if (self.root / filename).is_file()
        }

    def test_check_lists_all_drift_and_performs_zero_writes(self):
        self.assertEqual(self.run_cli("--check"), (0, ""))
        for relative, text in self.files.items():
            if relative != "VERSION":
                self.write(relative, text.replace("@VERSION@", "0.9.1"))
        before = self.snapshot()
        with mock.patch.object(Path, "write_bytes", side_effect=AssertionError("check wrote a file")):
            status, errors = self.run_cli("--check")
        self.assertEqual(status, 1)
        for relative, fields in sync.MIRRORS.items():
            for name in fields:
                self.assertIn(f"{relative} [{name}]: expected '1.0.0', found '0.9.1'", errors)
        self.assertEqual(self.snapshot(), before)

    def test_hub_runtime_manifest_and_workspace_lock_drift(self):
        manifest = "terminal-core/hub_runtime/Cargo.toml"
        lock = "terminal-core/Cargo.lock"
        self.write(manifest, cargo_package().replace("@VERSION@", "0.9.1"))
        contents = self.files[lock].replace(lock_entry("hub_runtime"), lock_entry("hub_runtime", "0.9.2"))
        self.write(lock, contents.replace("@VERSION@", "1.0.0"))
        status, errors = self.run_cli("--check")
        self.assertEqual(status, 1)
        self.assertIn(f"{manifest} [package.version]: expected '1.0.0', found '0.9.1'", errors)
        self.assertIn(f"{lock} [hub_runtime]: expected '1.0.0', found '0.9.2'", errors)

    def test_missing_and_ambiguous_mirrors_are_reported_together(self):
        (self.root / "desktop/src-tauri/tauri.conf.json").unlink()
        self.write("desktop/package.json", '{"version":"1.0.0","v\\u0065rsion":"1.0.0"}\n')
        self.write("server.py", 'HUB_VERSION="1.0.0"\nHUB_VERSION="1.0.0"\n')
        self.write(
            "terminal-core/Cargo.lock",
            lock_entry("conpty_session", "1.0.0") * 2
            + lock_entry("hub_terminal_core", "1.0.0", registry=True)
            + lock_entry("terminal_stream", "0.1.0"),
        )
        status, errors = self.run_cli("--check")
        self.assertEqual(status, 1)
        self.assertIn("desktop/src-tauri/tauri.conf.json [version]", errors)
        self.assertIn("desktop/package.json [version]: ambiguous", errors)
        self.assertIn("server.py [HUB_VERSION]: ambiguous", errors)
        self.assertIn("terminal-core/Cargo.lock [conpty_session]: ambiguous", errors)
        self.assertIn("terminal-core/Cargo.lock [hub_terminal_core]: missing", errors)
        self.assertIn("terminal-core/Cargo.lock [terminal_stream]: expected", errors)

    def test_set_rewrites_only_the_target_versions(self):
        version = "2.14.3-rc.2+build.15"
        self.assertEqual(self.run_cli("--set", version), (0, ""))
        for filename, text in self.files.items():
            with self.subTest(filename=filename):
                self.assertEqual(
                    (self.root / filename).read_bytes(), text.replace("@VERSION@", version).encode("utf-8")
                )
        self.assertEqual(self.run_cli("--check"), (0, ""))

    def test_set_with_any_bad_location_or_invalid_argument_writes_nothing(self):
        before = self.snapshot()
        self.assertEqual(self.run_cli("--set", "1.0.0-01")[0], 1)
        self.assertEqual(self.snapshot(), before)
        self.write("terminal-core/Cargo.lock", lock_entry("conpty_session", "1.0.0"))
        before = self.snapshot()
        self.assertEqual(self.run_cli("--set", "2.0.0")[0], 1)
        self.assertEqual(self.snapshot(), before)

    def test_canonical_file_has_exactly_one_utf8_semver_line(self):
        for invalid in ("\ufeff1.0.0\n", "1.0.0 \n", "1.0.0\n\n", "1.0.0"):
            with self.subTest(invalid=invalid):
                self.write("VERSION", invalid)
                self.assertIn("VERSION:", self.run_cli("--check")[1])
        self.write("VERSION", "1.0.0\r\n")
        self.assertEqual(self.run_cli("--check"), (0, ""))
        self.assertEqual(self.run_cli("--set", "1.0.0"), (0, ""))
        self.assertEqual((self.root / "VERSION").read_bytes(), b"1.0.0\n")


class SemVerTests(unittest.TestCase):
    def test_invalid_syntax_and_u64_overflow(self):
        invalid = [
            "", "1", "1.0", "1.0.0.0", "v1.0.0", "01.0.0", "1.00.0", "1.0.00",
            "1.0.0-01", "1.0.0-rc.01", "1.0.0-", "1.0.0+", "1.0.0-a..b",
            "1.0.0+build.", "1.0.0+with_underscore", "1.0.0-雪", "١.0.0", "1.0.0\n", " 1.0.0",
            "18446744073709551616.0.0", "0.18446744073709551616.0", "0.0.18446744073709551616",
            "9" * 5000 + ".0.0",
        ]
        for version in invalid:
            with self.subTest(version=version[:80]):
                with self.assertRaises(ValueError):
                    sync.parse_semver(version)
        limit = 2**64 - 1
        self.assertEqual(sync.parse_semver(f"{limit}.{limit}.{limit}+0000").core, (limit,) * 3)

    def test_precedence_and_build_metadata(self):
        versions = [
            "1.0.0-1", "1.0.0-2", "1.0.0-10", "1.0.0-Z", "1.0.0-alpha", "1.0.0-alpha.1",
            "1.0.0-alpha.beta", "1.0.0-beta", "1.0.0-beta.2", "1.0.0-beta.11", "1.0.0-rc.1",
            "1.0.0", "1.0.9", "1.0.10", "2.0.0",
        ]
        for first, second in zip(versions, versions[1:]):
            with self.subTest(first=first, second=second):
                self.assertEqual(sync.compare_precedence(first, second), -1)
                self.assertEqual(sync.compare_precedence(second, first), 1)
        self.assertEqual(sync.compare_precedence("1.0.0+abc", "1.0.0+xyz"), 0)
        self.assertEqual(sync.compare_precedence("1.0.0-rc.9+abc", sync.parse_semver("1.0.0-rc.9")), 0)
        self.assertEqual(sync.compare_precedence("1.0.0-" + "9" * 5000, "1.0.0-alpha"), -1)


if __name__ == "__main__":
    unittest.main()
