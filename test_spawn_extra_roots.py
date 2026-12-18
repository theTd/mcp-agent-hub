"""extra_roots: folders beyond cwd a worker may read and write, checked, and kept across a resume."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastmcp import Client

from spawn_extra_roots import EXTRA_ROOTS_MAX, extra_root_args, normalize_extra_roots, root_refusal
from test_spawn_wiring import SpawnWiringCase, _data


HERE = Path(__file__).resolve().parent


def short_name(path):
    """The 8.3 spelling of an existing Windows folder, or None when the volume keeps none."""
    if sys.platform != "win32":
        return None
    import ctypes

    buffer = ctypes.create_unicode_buffer(1024)
    size = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
    if not size or size >= len(buffer) or os.path.normcase(buffer.value) == os.path.normcase(str(path)):
        return None
    return buffer.value


def fake_links(links):
    """Patch os.path.realpath so each `link` folder resolves to its target, with no real link on
    disk: the link checks run where mklink and the symlink privilege are missing."""
    real = os.path.realpath
    table = [(os.path.normcase(os.path.abspath(str(link))), os.path.abspath(str(target)))
             for link, target in links.items()]

    def resolve(path, *args, **kwargs):
        text = os.path.abspath(os.fspath(path))
        for _ in range(16):
            key = os.path.normcase(text)
            for link, target in table:
                if key == link or key.startswith(link + os.sep):
                    text = target + text[len(link):]
                    break
            else:
                break
        return real(text, *args, **kwargs)

    return patch("os.path.realpath", resolve)


class NormalizeExtraRootsTests(unittest.TestCase):
    def setUp(self):
        # Not the default %TEMP%: on Windows it sits in AppData, which is itself a refused folder.
        self.tmp = tempfile.TemporaryDirectory(prefix="extra-roots-", dir=HERE)
        # Registered first, so it runs last: every junction a test makes is removed before it.
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "home"
        (self.home / ".ssh" / "keys").mkdir(parents=True)
        (self.home / "work").mkdir()
        self.data = self.base / "hubdata"
        (self.data / "briefs").mkdir(parents=True)
        self.shared = self.base / "shared"
        self.shared.mkdir()

    def check(self, *paths):
        return normalize_extra_roots([str(p) for p in paths], forbidden=[str(self.data)], home=str(self.home))

    def refused(self, path, words):
        with self.assertRaises(ValueError) as caught:
            self.check(path)
        self.assertIn(words, str(caught.exception))

    def test_real_folders_pass_in_order_without_duplicates(self):
        self.assertEqual(self.check(self.shared, self.home / "work", self.shared),
                         [str(self.shared), str(self.home / "work")])
        self.assertEqual(normalize_extra_roots(None), [])

    def test_shape_errors(self):
        for bad in ("E:/x", [1], ["relative/folder"], [""], ["E:\\x\x00"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_extra_roots(bad, home=str(self.home))
        with self.assertRaises(ValueError):
            self.check(*([self.shared] * (EXTRA_ROOTS_MAX + 1)))

    def test_missing_folders_and_files_are_refused(self):
        self.refused(self.base / "nope", "not an existing folder")
        (self.base / "file.txt").write_text("x", encoding="utf-8")
        self.refused(self.base / "file.txt", "not an existing folder")

    def test_roots_home_credentials_system_and_hub_data_are_refused(self):
        self.refused(Path(self.base.anchor), "drive or share root")
        self.refused(self.home, "home folder")
        self.refused(self.base, "home folder")  # it holds the home folder
        self.refused(self.home / ".ssh" / "keys", ".ssh")
        (self.home / ".hub-accounts" / "private").mkdir(parents=True, exist_ok=True)
        self.refused(self.home / ".hub-accounts" / "private", ".hub-accounts")
        self.refused(self.data, "data folder")
        self.refused(self.data / "briefs", "data folder")
        system = os.environ.get("SystemRoot") or os.environ.get("ProgramData")
        if system and os.path.isdir(system):
            self.refused(system, "system or application folder")

    def junction(self, link, target):
        """A directory junction at `link` to `target`, removed (never its target) at cleanup."""
        if sys.platform != "win32":
            self.skipTest("junctions are Windows folders")
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        if made.returncode != 0:
            self.skipTest("mklink /J is not available here")
        self.addCleanup(os.rmdir, link)  # removes the junction only, never its target
        return link

    def test_a_junction_to_an_allowed_folder_is_replaced_by_the_real_folder(self):
        link = self.junction(self.base / "link", self.shared)
        self.assertEqual(self.check(link), [str(self.shared)])
        (self.shared / "sub").mkdir()
        self.assertEqual(self.check(link / "sub"), [str(self.shared / "sub")])
        self.assertEqual(self.check(link / "sub" / ".." / "sub"), [str(self.shared / "sub")])

    def test_nested_junctions_resolve_to_the_last_target(self):
        first = self.junction(self.base / "first", self.shared)
        outer = self.base / "outer"
        outer.mkdir()
        second = self.junction(outer / "second", first)
        self.assertEqual(self.check(second), [str(self.shared)])

    def test_a_link_and_its_target_are_one_root(self):
        link = self.junction(self.base / "link", self.shared)
        self.assertEqual(self.check(self.shared, link, link), [str(self.shared)])
        self.assertEqual(self.check(link, self.shared), [str(self.shared)])
        roots = normalize_extra_roots([str(link), str(self.home / "work")], forbidden=[str(self.data)],
                                      home=str(self.home), cwd=str(self.shared))
        self.assertEqual(roots, [str(self.home / "work")])

    def test_a_junction_to_a_refused_folder_is_still_refused(self):
        for name, target, words in (
            ("to-home", self.home, "home folder"),
            ("to-base", self.base, "home folder"),
            ("to-ssh", self.home / ".ssh", ".ssh"),
            ("to-keys", self.home / ".ssh" / "keys", ".ssh"),
            ("to-data", self.data, "data folder"),
            ("to-briefs", self.data / "briefs", "data folder"),
            ("to-root", Path(self.base.anchor), "drive or share root"),
        ):
            with self.subTest(target=name):
                link = self.junction(self.shared / name, target)
                self.refused(link, words)
                self.refused(link, "resolves to")
        system = os.environ.get("SystemRoot") or os.environ.get("ProgramData")
        if system and os.path.isdir(system):
            self.refused(self.junction(self.shared / "to-system", system), "system or application folder")

    def test_a_junction_inside_a_refused_folder_is_refused_before_it_is_followed(self):
        link = self.junction(self.home / ".ssh" / "escape", self.shared)
        self.refused(link, ".ssh")

    def test_a_moved_private_folder_is_refused_by_its_real_name_too(self):
        # ~\.codex, ~\.gemini and friends are often junctions to another drive.
        moved = self.base / "moved" / "codex-home"
        (moved / "sessions").mkdir(parents=True)
        self.junction(self.home / ".codex", moved)
        self.refused(moved, ".codex")
        self.refused(moved / "sessions", ".codex")
        self.refused(self.junction(self.shared / "to-moved", moved / "sessions"), ".codex")
        # Its new parent holds it as surely as the home did (audit r1 B9).
        self.refused(self.base / "moved", ".codex")
        self.assertTrue(root_refusal(str(self.base / "moved"), home=str(self.home)))

    def test_a_moved_hub_data_folder_is_refused_by_its_real_name_too(self):
        real_data = self.base / "real-data"
        (real_data / "briefs").mkdir(parents=True)
        spelled = self.junction(self.base / "data-link", real_data)
        with self.assertRaises(ValueError) as caught:
            normalize_extra_roots([str(real_data / "briefs")], forbidden=[str(spelled)], home=str(self.home))
        self.assertIn("data folder", str(caught.exception))

    def test_a_dangling_junction_is_refused(self):
        gone = self.base / "gone"
        gone.mkdir()
        link = self.junction(self.base / "dangling", gone)
        gone.rmdir()
        self.refused(link, "not an existing folder")

    def test_a_directory_symlink_is_resolved_like_a_junction(self):
        link = self.base / "symlink"
        try:
            os.symlink(self.shared, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("directory symlinks need the symlink privilege here")
        self.addCleanup(os.rmdir if sys.platform == "win32" else os.unlink, link)
        self.assertEqual(self.check(link), [str(self.shared)])
        os.rmdir(link) if sys.platform == "win32" else os.unlink(link)
        os.symlink(self.home, link, target_is_directory=True)
        self.refused(link, "home folder")

    def test_network_device_and_extended_paths_are_refused(self):
        # Audit r1 B10/B11: none of these is compared with the local spellings of protected folders.
        ssh = str(self.home / ".ssh")
        for path in (r"\\127.0.0.1\C$\Users\someone\.ssh", r"\\localhost\C$\Windows",
                     "//server/share/folder", "\\\\?\\" + ssh, "\\\\.\\" + ssh,
                     "\\\\.\\" + str(self.home / ".ssh" / "escape"),
                     "\\\\?\\" + str(self.home / ".ssh" / "escape")):
            with self.subTest(path=path):
                with self.assertRaises(ValueError) as caught:
                    self.check(path)
                self.assertIn("network share, device or extended-length", str(caught.exception))
                self.assertTrue(root_refusal(path, home=str(self.home)))

    @unittest.skipUnless(os.name == "nt", "drive-less paths are a Windows spelling")
    def test_a_path_without_a_drive_letter_is_refused(self):
        # Python 3.12 calls `\Windows` absolute and resolves it on the hub's current drive (NB1).
        for path in ("\\Windows", "/shared", "\\" + str(self.shared)[3:]):
            with self.subTest(path=path):
                with self.assertRaises(ValueError) as caught:
                    self.check(path)
                self.assertIn("not an absolute path", str(caught.exception))
                self.assertTrue(root_refusal(path, home=str(self.home)))

    @unittest.skipUnless(sys.platform == "win32", "drive-relative paths are a Windows spelling")
    def test_a_drive_relative_path_is_refused(self):
        # Audit r2 NB8: `C:foo` is relative to the folder the hub process last used on drive C:.
        drive = str(self.shared)[:2]
        for path in (drive, drive + "foo", drive + str(self.shared)[3:]):
            with self.subTest(path=path):
                self.assertEqual(root_refusal(path, home=str(self.home)), "a drive-relative path")
                with self.assertRaises(ValueError) as caught:
                    self.check(path)
                self.assertIn("not an absolute path", str(caught.exception))

    @unittest.skipUnless(sys.platform == "win32", "extended-length spellings are Windows-only")
    def test_a_cwd_resolving_to_an_extended_length_spelling_is_still_cwd(self):
        # Audit r2 NB8: a cwd past MAX_PATH can resolve as `\\?\X:\...`; the entry naming the same
        # folder is compared in its plain spelling, so it is still dropped as cwd.
        real = os.path.realpath
        cwd = os.path.normcase(str(self.shared))

        def extended(path, *args, **kwargs):
            resolved = real(path, *args, **kwargs)
            if os.path.normcase(os.path.abspath(os.fspath(path))) == cwd:
                return "\\\\?\\" + resolved
            return resolved

        with patch("os.path.realpath", extended):
            self.assertEqual(normalize_extra_roots([str(self.shared), str(self.home / "work")],
                                                   forbidden=[str(self.data)], home=str(self.home),
                                                   cwd=str(self.shared)),
                             [str(self.home / "work")])

    def test_a_link_to_a_refused_folder_is_refused_by_root_refusal(self):
        # Audit r1 B11: root_refusal (claude_trust's check) follows links like normalize does.
        for name, target, words in (("to-ssh", self.home / ".ssh", ".ssh"),
                                    ("to-home", self.home, "home folder"),
                                    ("to-data", self.data, "data folder")):
            link = self.base / "links" / name
            with self.subTest(target=name), fake_links({link: target}):
                reason = root_refusal(str(link), forbidden=[str(self.data)], home=str(self.home))
                self.assertIn(words, reason)
                self.assertIn("a link, junction or short name for", reason)
        self.assertEqual(root_refusal(str(self.shared), forbidden=[str(self.data)], home=str(self.home)), "")

    def test_a_link_inside_a_refused_folder_is_refused_under_any_spelling(self):
        # Audit r1 B11: `SSH~1\escape` (an 8.3 alias of .ssh, then a link out of it) must not reach
        # its target unchecked. Simulated, so it runs where 8.3 names or mklink are missing.
        alias = self.home / "SSH~1"
        (alias / "escape").mkdir(parents=True)
        (self.home / ".ssh" / "escape").mkdir()
        with fake_links({alias: self.home / ".ssh", self.home / ".ssh" / "escape": self.shared}):
            self.refused(alias / "escape", ".ssh")
            self.assertIn(".ssh", root_refusal(str(alias / "escape"), home=str(self.home)))
            self.refused(self.home / ".ssh" / "escape", ".ssh")

    def test_moved_private_folder_simulated(self):
        moved = self.base / "elsewhere" / "codex-real"
        (moved / "sessions").mkdir(parents=True)
        with fake_links({self.home / ".codex": moved}):
            self.refused(moved, ".codex")
            self.refused(moved / "sessions", ".codex")
            self.refused(self.base / "elsewhere", ".codex")
            self.assertIn(".codex", root_refusal(str(self.base / "elsewhere"), home=str(self.home)))
            self.assertEqual(self.check(self.shared), [str(self.shared)])

    def test_a_real_8_3_alias_of_a_refused_folder_is_refused(self):
        ssh = self.home / ".ssh"
        alias = short_name(ssh)
        if alias is None:
            self.skipTest("this volume keeps no 8.3 names")
        self.assertIn(".ssh", root_refusal(alias, home=str(self.home)))
        self.refused(alias, ".ssh")
        link = self.junction(ssh / "escape", self.shared)
        self.refused(os.path.join(alias, link.name), ".ssh")

    def test_a_real_8_3_alias_of_a_system_folder_is_refused(self):
        # Read-only: `C:\PROGRA~1` names Program Files without matching its spelling (audit r1 B11).
        program_files = os.environ.get("ProgramFiles")
        alias = short_name(program_files) if program_files and os.path.isdir(program_files) else None
        if alias is None:
            self.skipTest("Program Files has no 8.3 name here")
        self.assertIn("system or application folder", root_refusal(alias, home=str(self.home)))
        self.refused(alias, "system or application folder")

    def test_claude_trust_refuses_links_to_refused_folders(self):
        import claude_trust

        for name, target in (("to-ssh", self.home / ".ssh"), ("to-home", self.home)):
            with self.subTest(target=name):
                link = self.junction(self.shared / name, target)
                self.assertIsNone(claude_trust.trust_key(str(link), home=str(self.home)))

    def test_the_returned_folder_is_spelled_as_on_disk(self):
        spelled = str(self.shared).upper() if sys.platform == "win32" else str(self.shared)
        self.assertEqual(self.check(spelled), [str(self.shared)])
        self.assertEqual(normalize_extra_roots([str(self.shared)], home=str(self.home), cwd="   "),
                         [str(self.shared)])

    def test_engine_flags(self):
        for engine in ("claude", "codex", "omp", "kimi", "agy"):
            self.assertEqual(extra_root_args(engine, "tui", ["E:\\a", "E:\\b"]), ["--add-dir=E:\\a", "--add-dir=E:\\b"])
        self.assertEqual(extra_root_args("pwsh", "tui", []), [])
        for engine, kind in (("pwsh", "tui"), ("omp", "web_gui"), ("doubao", "tui")):
            with self.subTest(engine=engine), self.assertRaises(ValueError) as caught:
                extra_root_args(engine, kind, ["E:\\a"])
            self.assertIn("put the files under cwd", str(caught.exception))


class ExtraRootsSpawnTests(SpawnWiringCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.shared_tmp = tempfile.TemporaryDirectory(prefix="extra-roots-shared-", dir=HERE)
        self.shared = str(Path(self.shared_tmp.name).resolve())

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self.shared_tmp.cleanup()

    def assert_root_launched(self, sess):
        flag = f"--add-dir={self.shared}"
        self.assertIn(flag, sess.args)
        self.assertEqual(sess.profile_snapshot["extra_roots"], [self.shared])
        self.assertIn(flag, sess.profile_snapshot["args"])
        record = {"engine": "omp", "profile_snapshot": sess.profile_snapshot,
                  "conversation_ref": {"session_dir": "d", "session_file": "f"}}
        self.assertIn(flag, self.hub.build_resume_launch(record)["args"])

    async def test_spawn_subagent_launches_and_resumes_with_the_root(self):
        data = await self.spawn_via_mcp(extra_roots=[self.shared])
        self.assert_root_launched(self.hub.sessions[data["session_id"]])

    async def test_spawn_subagents_and_rest_pass_it_through(self):
        async with Client(self.server.mcp) as client:
            data = _data(await client.call_tool("spawn_subagents", {"specs": [
                {"agent_type": "omp", "leaf_worker": True, "task": "Grouped", "extra_roots": [self.shared]},
            ]}))
        self.assert_root_launched(self.hub.sessions[data["sessions"][0]["session_id"]])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app),
                                     base_url="http://127.0.0.1:4444") as client:
            ok = await self.spawn_via_rest(client, extra_roots=[self.shared])
            bad = await self.spawn_via_rest(client, extra_roots=[str(self.root)])  # the hub's data folder
            preview = await client.post("/api/launch-preview",
                                        json={"profile_id": "omp", "extra_roots": [self.shared]})
        self.assertEqual(ok.status_code, 200)
        self.assert_root_launched(self.hub.sessions[ok.json()["session"]["session_id"]])
        self.assertEqual(bad.status_code, 400)
        # Refused as the hub's data folder, or first as a system folder when the scratch hub sits
        # in the default %TEMP% (AppData).
        self.assertIn("is refused", bad.text)
        self.assertEqual(preview.json().get("extra_roots"), [self.shared], preview.text)

    async def test_a_refused_root_starts_nothing(self):
        before = set(self.hub.sessions)
        with self.assertRaises(Exception) as caught:
            await self.spawn_via_mcp(extra_roots=["relative"])
        self.assertIn("absolute path", str(caught.exception))
        self.assertEqual(set(self.hub.sessions), before)


if __name__ == "__main__":
    unittest.main()
