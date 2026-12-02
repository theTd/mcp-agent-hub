"""The drive-letter spelling a launch hands an engine, and the key two spellings compare by.

agy compares the workspace root it was started in with the paths its tools receive as plain
strings. A root spelled `e:\\...` starts fine (Windows itself ignores the case) and then reports
every write inside the worktree as `outside workspace` (int-16471d59). The Hub spells the drive
the way agy does at the launch entry points, and trust comparisons fold case and slashes.
"""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fake_terminal_core import FakeTerminal
from session_manager import AgentSession, HubSessionManager
from spawn_extra_roots import extra_root_args, normalize_extra_roots
from windows_paths import (canonical_windows_path, normalize_windows_tool_path,
                           windows_path_key)

WINDOWS = os.name == "nt"


def lowercase_drive(path: str) -> str:
    """`E:\\work\\x` -> `e:\\work\\x`: what a shell or a caller can hand the Hub."""
    return path[:1].lower() + path[1:] if len(path) > 1 and path[1] == ":" else path


class CanonicalWindowsPathTests(unittest.TestCase):
    def test_the_drive_letter_is_upper_case_and_the_separators_unified(self):
        if not WINDOWS:
            self.skipTest("drive spelling is a Windows concern")
        self.assertEqual(canonical_windows_path("e:/work/x"), "E:\\work\\x")
        self.assertEqual(canonical_windows_path("e:\\work\\x"), "E:\\work\\x")
        # Separators inside the path are unified too; a drive-relative or relative form is not.
        self.assertEqual(canonical_windows_path("e:/work/x/"), "E:\\work\\x\\")
        self.assertEqual(canonical_windows_path("e:work/x"), "e:work/x".replace("\\", "/"))

    def test_every_other_form_is_left_alone(self):
        for value in (r"\\server\share\x", r"\\?\E:\x", "foo\\bar", "./x", "C:", "/tmp/x",
                      "https://example.invalid/x", "", None):
            with self.subTest(value=value):
                self.assertEqual(
                    canonical_windows_path(value),
                    value.strip() if isinstance(value, str) else value
                )

    def test_a_drive_path_on_a_platform_without_drives_is_unchanged(self):
        if WINDOWS:
            self.skipTest("on Windows the same spelling is canonicalised")
        self.assertEqual(canonical_windows_path("e:\\work\\x"), "e:\\work\\x")

    def test_the_key_folds_slashes_and_case_on_windows_only(self):
        self.assertEqual(windows_path_key(r"e:\work\a.fsh"), windows_path_key("E:/work/a.fsh"))
        if WINDOWS:
            # The report's screen spells it one way and its transcript the other.
            self.assertEqual(windows_path_key(r"e:\WORK\a.fsh"), windows_path_key("E:/work/a.fsh"))
        self.assertEqual(windows_path_key(" E:/work/a.fsh "), windows_path_key("E:/work/a.fsh"))
        self.assertEqual(windows_path_key('"E:/work/a.fsh"'), windows_path_key("E:/work/a.fsh"))
        self.assertEqual(windows_path_key(None), "")

    def test_a_doubly_separated_path_is_the_same_key_as_a_single_one(self):
        # The agy report: the tool argument was escaped twice, so its Path read `e:\\mcpe\\a.py`.
        self.assertEqual(windows_path_key(r"e:\\mcpe\\a.py"), windows_path_key("E:/mcpe/a.py"))
        self.assertEqual(windows_path_key(r"e:\\mcpe\\\\a.py"), windows_path_key("E:/mcpe/a.py"))
        self.assertEqual(windows_path_key(r"e:\mcpe\\clayvisual\shaders\a.fsh"),
                         windows_path_key("E:/mcpe/clayvisual/shaders/a.fsh"))

    def test_the_folder_of_a_doubly_separated_path_still_matches_the_workspace_root(self):
        root = r"e:\mcpe\clayvisual"
        doubled = r"e:\\mcpe\\clayvisual\\shaders\\a.fsh"
        self.assertTrue(windows_path_key(doubled).startswith(windows_path_key(root) + "/"))

    def test_the_leading_unc_pair_survives_the_fold(self):
        self.assertEqual(windows_path_key(r"\\server\share\a"), "//server/share/a")
        self.assertEqual(windows_path_key("//server//share//a"), "//server/share/a")
        extended = "//?/E:/x"
        self.assertEqual(windows_path_key(r"\\?\E:\x"),
                         extended.casefold() if WINDOWS else extended)

    def test_a_tool_path_is_normalised_once(self):
        self.assertEqual(normalize_windows_tool_path(r"e:\\mcpe\\a.py"), r"e:\mcpe\a.py")
        self.assertEqual(normalize_windows_tool_path(r"e:\\mcpe\\\\a.py"), r"e:\mcpe\a.py")
        self.assertEqual(normalize_windows_tool_path("E:/mcpe/a.py"), r"E:\mcpe\a.py")
        self.assertEqual(normalize_windows_tool_path('"e:\\\\mcpe\\\\a.py"'), r"e:\mcpe\a.py")
        # A UNC path keeps both of its leading separators; a relative path is only folded.
        self.assertEqual(normalize_windows_tool_path(r"\\server\share\a"), r"\\server\share\a")
        self.assertEqual(normalize_windows_tool_path(r"tools\\run.py"), r"tools\run.py")
        self.assertEqual(normalize_windows_tool_path(""), "")
        self.assertEqual(normalize_windows_tool_path(None), None)


class LaunchSpellingCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="hub-drive-", dir=Path(__file__).parent)
        self.root = Path(self.temp.name)
        data = self.root / "data"
        data.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        self.extra = self.root / "extra"
        self.extra.mkdir()
        profiles = data / "profiles.json"
        profiles.write_text(json.dumps({"profiles": {}}), encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda hub: hub._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=data)
        self.fake = self.hub.core = FakeTerminal()
        await self.hub.start()
        self.hub.profiles["agy-run"] = {
            "name": "agy", "engine": "agy", "enabled": True, "kind": "tui",
            "command": "unused", "args": [], "task_mode": "agy_interactive_flag",
        }
        self.patches = [
            patch.object(AgentSession, "start_pty"),
            patch.object(self.hub, "_schedule", lambda coro: coro.close()),
        ]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        await self.hub.archive_all_sessions_on_shutdown()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def test_resolve_launch_spells_the_cwd_like_agy(self):
        launch = self.hub.resolve_launch("agy-run", cwd=lowercase_drive(str(self.work)))
        self.assertEqual(launch["cwd"], canonical_windows_path(str(self.work)))
        if WINDOWS:
            self.assertTrue(launch["cwd"][:2].isupper(), launch["cwd"])

    def test_a_forward_slash_cwd_keeps_working_and_is_spelled_once(self):
        launch = self.hub.resolve_launch(
            "agy-run", cwd=lowercase_drive(str(self.work)).replace("\\", "/")
        )
        self.assertEqual(launch["cwd"], canonical_windows_path(str(self.work)))

    def test_hub_default_cwd_spells_the_drive_upper_case(self):
        with patch("session_manager.os.getcwd", return_value=lowercase_drive(str(self.work))):
            self.assertEqual(self.hub.hub_default_cwd(), canonical_windows_path(str(self.work)))
            launch = self.hub.resolve_launch("agy-run", cwd=None)
            self.assertEqual(launch["cwd"], canonical_windows_path(str(self.work)))

    def test_extra_roots_are_spelled_like_the_cwd_and_reach_add_dir(self):
        roots = normalize_extra_roots([lowercase_drive(str(self.extra))], forbidden=[str(self.root / "data")])
        self.assertEqual(roots, [canonical_windows_path(str(self.extra))])
        self.assertEqual(extra_root_args("agy", "tui", roots), [f"--add-dir={canonical_windows_path(str(self.extra))}"])

    def test_a_resume_from_an_old_row_re_spells_its_cwd(self):
        record = {
            "session_id": "agy-old", "engine": "agy", "profile_id": "agy-run", "title": "old",
            "profile_snapshot": {"cwd": lowercase_drive(str(self.work)), "command": "unused",
                                 "args": [], "engine": "agy"},
            "conversation_ref": {"conversation_id": "c-1"},
        }
        built = self.hub.build_resume_launch(record)
        self.assertEqual(built["cwd"], canonical_windows_path(str(self.work)))
        self.assertEqual(built["args"][0], "--conversation=c-1")

    async def test_create_session_stores_the_spelling_and_the_instructions_see_it(self):
        session = await self.hub.create_session("agy-run", task="do it",
                                                cwd=lowercase_drive(str(self.work)))
        self.assertEqual(session.cwd, canonical_windows_path(str(self.work)))
        self.assertEqual(session.profile_snapshot["cwd"], canonical_windows_path(str(self.work)))
        view = session.to_dict()
        self.assertEqual(view["cwd"], canonical_windows_path(str(self.work)))
        await self.hub.close_session(session.session_id)
