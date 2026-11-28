"""Claude Code 2.1.332 trust pages: recognition, the per-page startup state machine, and pre-trust.

The fixtures are `tools/fixtures/terminal/claude-trust-2.1.332`: the `--add-dir` page as Claude draws
it before the `❯` glyph exists (`adddir_early.txt`) and once the cursor sits on `No, exit`
(`adddir_late.txt`). Enter on either of those declines the folder and kills the CLI, so most of these
tests are about what the hub must NOT type.
"""
import asyncio
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_trust import (
    add_dir_folders,
    apply_claude_pretrust,
    config_dir_for_launch,
    normalize_key,
    pretrust_skip_reason,
    resolve_git_common_root,
    trust_directories,
    trust_file,
    trust_key,
)
import claude_trust
from fake_terminal_core import FakeTerminal
from session_manager import (
    AgentSession,
    HubSessionManager,
    ScreenRead,
    TUI_TRUST_DIALOG_PHRASES,
    TUI_TRUST_OPTION_NO_RE,
    TUI_TRUST_OPTION_YES_RE,
    tui_trust_dialog_is_cancel_first,
    tui_trust_dialog_page_key,
    tui_trust_dialog_visible,
)

FIXTURES = Path(__file__).parent / "tools" / "fixtures" / "terminal" / "claude-trust-2.1.332"
ADDDIR_EARLY = (FIXTURES / "adddir_early.txt").read_text(encoding="utf-8")
ADDDIR_LATE = (FIXTURES / "adddir_late.txt").read_text(encoding="utf-8")


def adddir(folder):
    return ADDDIR_LATE.replace("<DIR_A>", folder)


def adddir_early(folder):
    return ADDDIR_EARLY.replace("<DIR_A>", folder)


def focused_yes(screen):
    """The same page with the cursor moved from `No, exit` down to `Yes, add it`."""
    return screen.replace("❯ No, exit", "  No, exit").replace("  Yes, add it", "❯ Yes, add it")


WORKSPACE_PAGE = """ Accessing workspace:

 C:\\Users\\someone\\project

 Quick safety check: Is this a project you created or one you trust? (Like your own code, or a
 colleague's.) If not, take a moment to review what's in this folder first.

 Claude Code'll be able to read, edit, and execute files here.

 Security guide

 ❯ No, exit
   Yes, I trust this folder

 Enter to confirm ·Esc to cancel
"""

WORKSPACE_PAGE_YES = """ Accessing workspace:

 C:\\Users\\someone\\project

 Quick safety check: Is this a project you created or one you trust? (Like your own code, or a
 colleague's.) If not, take a moment to review what's in this folder first.

 Claude Code'll be able to read, edit, and execute files here.

 Security guide

   No, exit
 ❯ Yes, I trust this folder

 Enter to confirm ·Esc to cancel
"""

CODEX_FOLDER_PAGE = """  Folder access

  C:\\Users\\someone\\project

  Trust this folder?

  › 1. Trust and continue
    2. Back to Agent Command Center

  enter continue · esc back
"""

CLAUDE_COMPOSER = """Claude Code v2.1.332

────────────────────────────────────────────────────────────────
❯ 
────────────────────────────────────────────────────────────────
  ⏵⏵ auto mode on (shift+tab to cycle)
"""


class TrustPageDetectionTests(unittest.TestCase):
    def test_the_add_dir_page_is_a_trust_page_on_both_frames(self):
        for screen in (ADDDIR_EARLY, ADDDIR_LATE):
            self.assertTrue(tui_trust_dialog_visible(screen))
            self.assertEqual(HubSessionManager._tui_blocking_dialog(screen), "Adding a new directory")
            # The page's rows are choices, not a composer: nothing may be typed into it.
            self.assertIsNone(HubSessionManager._tui_input_line(screen, "claude"))

    def test_the_workspace_page_is_a_trust_page_with_no_composer(self):
        for screen in (WORKSPACE_PAGE, WORKSPACE_PAGE_YES):
            self.assertTrue(tui_trust_dialog_visible(screen))
            self.assertTrue(HubSessionManager._tui_blocking_dialog(screen))
            self.assertIsNone(HubSessionManager._tui_input_line(screen, "claude"))

    def test_the_composer_is_not_a_trust_page(self):
        self.assertFalse(tui_trust_dialog_visible(CLAUDE_COMPOSER))
        self.assertEqual(HubSessionManager._tui_blocking_dialog(CLAUDE_COMPOSER), "")
        self.assertEqual(HubSessionManager._tui_input_line(CLAUDE_COMPOSER, "claude"), "")

    def test_the_captured_phrases_are_registered(self):
        for phrase in ("Adding a new directory",
                       "Is this a directory you created or one you trust?",
                       "Yes, add it"):
            self.assertIn(phrase, TUI_TRUST_DIALOG_PHRASES)

    def test_cancel_first_pages_are_recognized_even_before_the_glyph(self):
        # The early frame has no `❯` at all: the No-above-Yes row order is the only proof.
        self.assertNotIn("❯", ADDDIR_EARLY)
        for screen in (ADDDIR_EARLY, ADDDIR_LATE, WORKSPACE_PAGE, WORKSPACE_PAGE_YES):
            self.assertTrue(tui_trust_dialog_is_cancel_first(screen))

    def test_other_engines_pages_are_not_cancel_first(self):
        # Codex's page offers "Trust and continue" only: Enter is the answer, as before.
        self.assertFalse(tui_trust_dialog_is_cancel_first(CODEX_FOLDER_PAGE))
        self.assertFalse(tui_trust_dialog_is_cancel_first("Ask Codex to do anything\n› \n"))
        self.assertTrue(tui_trust_dialog_visible(CODEX_FOLDER_PAGE))

    def test_page_key_ignores_the_moving_cursor(self):
        self.assertEqual(tui_trust_dialog_page_key(ADDDIR_LATE),
                         tui_trust_dialog_page_key(focused_yes(ADDDIR_LATE)))
        self.assertEqual(tui_trust_dialog_page_key(WORKSPACE_PAGE),
                         tui_trust_dialog_page_key(WORKSPACE_PAGE_YES))
        # The glyph-less early frame is the same page, not a new one.
        self.assertEqual(tui_trust_dialog_page_key(ADDDIR_EARLY),
                         tui_trust_dialog_page_key(ADDDIR_LATE))

    def test_each_page_in_a_sequence_has_its_own_key(self):
        keys = [
            tui_trust_dialog_page_key(WORKSPACE_PAGE),
            tui_trust_dialog_page_key(adddir("E:\\work\\alpha")),
            tui_trust_dialog_page_key(adddir("E:\\work\\beta")),
        ]
        self.assertEqual(len(set(keys)), 3, keys)
        # A status line animating above the page does not make a new page.
        moving = "✻ Cogitated for 3s\n" + ADDDIR_LATE
        self.assertEqual(tui_trust_dialog_page_key(moving), tui_trust_dialog_page_key(ADDDIR_LATE))
        self.assertEqual(tui_trust_dialog_page_key(CLAUDE_COMPOSER), "")

    def test_a_prose_line_starting_with_no_is_not_cancel_first(self):
        """A non-Claude page (Codex/OMP) whose wrapped prose starts a line with "No ..." ..."""
        screen = NON_CLAUDE_NO_PROSE_PAGE
        self.assertTrue(tui_trust_dialog_visible(screen))
        self.assertIn("Trust this folder?", screen)
        self.assertTrue(TUI_TRUST_OPTION_NO_RE.search(screen), "the prose really starts a `No` row")
        self.assertIsNone(TUI_TRUST_OPTION_YES_RE.search(screen), "the page offers no `Yes` row")
        # Neither row carries the cursor, so this can only be decided by the row pair.
        self.assertFalse(tui_trust_dialog_is_cancel_first(screen))
        # ... and its Enter path is the untouched one: no Down first.
        self.assertTrue(HubSessionManager._tui_blocking_dialog(screen))

    def test_a_page_anchored_only_on_an_option_row_still_gets_a_key(self):
        """`Yes, I trust this folder` with no `Accessing workspace` above it is still a page."""
        screen = WORKSPACE_PAGE_YES_ROWS_ONLY
        self.assertTrue(tui_trust_dialog_visible(screen))
        key = tui_trust_dialog_page_key(screen)
        self.assertTrue(key, "a visible trust page must never fingerprint as ''")
        # The cursor moving over those rows is not a new page.
        moved = screen.replace("❯ No, exit", "  No, exit").replace(
            "  Yes, I trust this folder", "❯ Yes, I trust this folder")
        self.assertEqual(tui_trust_dialog_page_key(moved), key)
        # A genuinely different page still gets a different key.
        self.assertNotEqual(tui_trust_dialog_page_key(adddir("E:\\work\\alpha")), key)


NON_CLAUDE_NO_PROSE_PAGE = """  Folder access

  C:\\Users\\someone\\project

  Trust this folder?

  No files will be modified without your approval.

  › 1. Trust and continue
    2. Back to Agent Command Center

  enter continue · esc back
"""

WORKSPACE_PAGE_YES_ROWS_ONLY = """ Quick safety check

 Claude Code'll be able to read, edit, and execute files here.

 ❯ No, exit
   Yes, I trust this folder

 Enter to confirm ·Esc to cancel
"""


class _WatcherCase(unittest.IsolatedAsyncioTestCase):
    """A live-ish claude session whose screen and keystrokes the test scripts."""

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="hub-claude-trust-")
        self.root = Path(self.temp.name)
        profiles = self.root / "profiles.json"
        profiles.write_text('{"profiles":{}}', encoding="utf-8")
        self.pretrust_env = patch.dict(os.environ, {"HUB_CLAUDE_PRETRUST": "0"}, clear=False)
        self.pretrust_env.start()
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        self.fake = FakeTerminal()
        self.hub.core = self.fake
        await self.hub.start()
        self.written = []
        self.reads = 0
        self.screen = CLAUDE_COMPOSER
        self.sess = self.session("claude-trust")

    async def asyncTearDown(self):
        await self.hub.archive_all_sessions_on_shutdown()
        self.temp.cleanup()
        self.pretrust_env.stop()

    def session(self, sid):
        sess = AgentSession(sid, "claude", "Claude", "tui", "Test", str(self.root), "unused", [],
                            core=self.fake)
        sess.engine = "claude"
        sess.status = "starting"
        sess._loop = asyncio.get_running_loop()
        sess.spawned_at = time.time() - 1.0
        sess.read_screen = self.read_screen
        sess.write_input = self.write_input
        self.hub.sessions[sid] = sess
        self.fake.spawn(sid, ["fixture"])
        self.hub._on_core_tick()
        return sess

    def read_screen(self, **kwargs):
        self.reads += 1
        return ScreenRead(self.screen, 0, 0, 120, 36, 0)

    def write_input(self, text):
        self.written.append((self.reads, text))
        return True

    def patched(self, **extra):
        values = dict(
            TUI_DIALOG_POLL_SEC=0.01,
            TUI_TRUST_STABLE_SEC=0.01,
            TUI_TRUST_CONFIRM_SETTLE_SEC=0.01,
            TUI_TRUST_RETRY_INTERVAL_SEC=0.01,
            TUI_TRUST_OPEN_GUARD_SEC=0.01,
            TUI_TRUST_DOWN_SETTLE_SEC=0.01,
            TUI_TRUST_STUCK_SEC=10.0,
        )
        values.update(extra)
        return patch.multiple("session_manager", **values)

    async def run_watcher(self, timeout=8, until=None):
        """Run the startup watcher; wait for it to end, or for `until()` (then let it settle)."""
        task = self.hub._schedule(
            self.hub._watch_tui_startup_and_type(self.sess, None, 0.0, "\r")
        )
        try:
            if until is None:
                await asyncio.wait_for(task, timeout)
            else:
                async with asyncio.timeout(timeout):
                    while not until():
                        await asyncio.sleep(0.01)
                # A give-up leaves the watcher looping until the window deadline: stop it first.
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def keys(self):
        return [text for _, text in self.written]

    def first_write_after(self):
        return self.written[0][0] if self.written else None


class StartupTrustStateMachineTests(_WatcherCase):
    async def test_early_add_dir_frame_is_never_entered(self):
        """No `❯` is drawn yet: no key at all until it is, and Enter only once `❯ Yes` holds."""
        late_from = {"read": None}

        def read_screen(**kwargs):
            self.reads += 1
            if late_from["read"] is None and self.reads >= 8:
                late_from["read"] = self.reads
                self.screen = ADDDIR_LATE
            return ScreenRead(self.screen, 0, 0, 120, 36, 0)

        def write_input(text):
            self.written.append((self.reads, text))
            if text == "\x1b[B":
                self.screen = focused_yes(ADDDIR_LATE)
            elif text == "\r":
                self.screen = CLAUDE_COMPOSER
            return True

        self.screen, self.reads = ADDDIR_EARLY, 0
        self.sess.read_screen = read_screen
        self.sess.write_input = write_input
        with self.patched():
            await self.run_watcher()
        self.assertEqual(self.keys(), ["\x1b[B", "\r"])
        # The Down waited for the page that really draws the cursor: no blind key on the early frame.
        self.assertGreaterEqual(self.first_write_after(), late_from["read"])

    async def test_a_focused_no_never_receives_enter(self):
        """The cursor stays on `No, exit` (a remount keeps bouncing it back): no Enter, ever."""
        self.screen = ADDDIR_LATE
        with self.patched(TUI_TRUST_STUCK_SEC=0.4):
            await self.run_watcher(until=lambda: self.sess.trust_auto_dismiss_exhausted)
        self.assertNotIn("\r", self.keys())
        # Down is the only safe move, and it is bounded by TUI_TRUST_MAX_DOWNS.
        self.assertEqual(self.keys(), ["\x1b[B", "\x1b[B"])
        self.assertTrue(self.sess.trust_auto_dismiss_exhausted)

    async def test_every_page_of_a_sequence_is_answered_in_order(self):
        """workspace -> dirA -> dirB -> composer: three Down + three Enter, in that order."""
        pages = [
            WORKSPACE_PAGE, WORKSPACE_PAGE_YES,
            adddir_early("E:\\work\\alpha"), adddir("E:\\work\\alpha"),
            focused_yes(adddir("E:\\work\\alpha")),
            adddir_early("E:\\work\\beta"), adddir("E:\\work\\beta"),
            focused_yes(adddir("E:\\work\\beta")),
        ]
        early = {2, 5}  # painted pages with no `❯` yet, like Claude's ~0.44 s lag
        state = {"page": 0, "reads": 0}

        def read_screen(**kwargs):
            self.reads += 1
            state["reads"] += 1
            if state["page"] in early and state["reads"] >= 3 and state["page"] + 1 < len(pages):
                state["page"] += 1
                state["reads"] = 0
                self.screen = pages[state["page"]]
            return ScreenRead(self.screen, 0, 0, 120, 36, 0)

        def write_input(text):
            self.written.append((self.reads, text))
            state["page"] += 1
            state["reads"] = 0
            self.screen = pages[state["page"]] if state["page"] < len(pages) else CLAUDE_COMPOSER
            return True

        self.screen = pages[0]
        self.sess.read_screen = read_screen
        self.sess.write_input = write_input
        with self.patched():
            await self.run_watcher()
        self.assertEqual(self.keys(), ["\x1b[B", "\r", "\x1b[B", "\r", "\x1b[B", "\r"])
        self.assertFalse(self.sess.trust_auto_dismiss_exhausted)
        self.assertIsNone(self.sess.pending_interaction)

    async def test_slow_remount_bounce_gets_one_more_down_then_enter(self):
        """First Down bounces back to `❯ No, exit`: no Enter on No, a second Down, then Enter."""
        downs = {"n": 0}

        def write_input(text):
            self.written.append((self.reads, text))
            if text == "\x1b[B":
                downs["n"] += 1
                # The first move is undone by Claude's 150 ms held->settled remount.
                self.screen = ADDDIR_LATE if downs["n"] == 1 else focused_yes(ADDDIR_LATE)
            elif text == "\r":
                self.screen = CLAUDE_COMPOSER
            return True

        self.screen = ADDDIR_LATE
        self.sess.write_input = write_input
        with self.patched():
            await self.run_watcher()
        self.assertEqual(self.keys(), ["\x1b[B", "\x1b[B", "\r"])

    async def test_a_page_that_never_draws_the_cursor_is_left_to_the_parent(self):
        self.screen = ADDDIR_EARLY
        with self.patched(TUI_TRUST_STUCK_SEC=0.3):
            await self.run_watcher(until=lambda: self.sess.trust_auto_dismiss_exhausted)
        self.assertEqual(self.keys(), [], "no keystroke may be guessed on a cursor-less page")
        self.assertTrue(self.sess.trust_auto_dismiss_exhausted)

    async def test_a_second_page_gets_answered_after_the_first_was_given_up_on(self):
        """Page 1 exhausts `trust_auto_dismiss_exhausted`; page 2 must still be answered normally.

        The user dismissing the stuck page by hand is the case this guards: the flag is per PAGE,
        so a new fingerprint resets it, or the rest of the startup sequence would be left to the
        parent even though the hub can still answer it.
        """
        alpha = adddir("E:\\work\\alpha")
        beta = focused_yes(adddir("E:\\work\\beta"))
        state = {"swapped": False, "gave_up_on_page1": False}

        def read_screen(**kwargs):
            self.reads += 1
            if not state["swapped"] and self.sess.trust_auto_dismiss_exhausted:
                state["gave_up_on_page1"] = True
                state["swapped"] = True
                self.screen = beta
            return ScreenRead(self.screen, 0, 0, 120, 36, 0)

        def write_input(text):
            self.written.append((self.reads, text))
            if text == "\r" and self.screen == beta:
                self.screen = CLAUDE_COMPOSER
            return True

        self.screen = alpha
        self.sess.read_screen = read_screen
        self.sess.write_input = write_input
        with self.patched(TUI_TRUST_STUCK_SEC=0.4):
            await self.run_watcher(until=lambda: self.screen == CLAUDE_COMPOSER)
        self.assertTrue(state["gave_up_on_page1"])
        # Page 1: two Downs, never an Enter. Page 2: one Enter, no Down.
        self.assertEqual(self.keys(), ["\x1b[B", "\x1b[B", "\r"])
        self.assertFalse(self.sess.trust_auto_dismiss_exhausted,
                         "the give-up of page 1 must not survive into page 2")

    async def test_codex_folder_page_is_entered_directly_without_down(self):
        self.sess.engine = "codex"

        def write_input(text):
            self.written.append((self.reads, text))
            if text == "\r":
                self.screen = "› \n\n  ? for shortcuts"
            return True

        self.screen = CODEX_FOLDER_PAGE
        self.sess.write_input = write_input
        with self.patched():
            await self.run_watcher()
        self.assertEqual(self.keys(), ["\r"])


class AddDirArgumentTests(unittest.TestCase):
    def test_both_spellings_are_read(self):
        self.assertEqual(add_dir_folders(["--add-dir=E:\\a", "--add-dir", "E:\\b"]), ["E:\\a", "E:\\b"])
        self.assertEqual(add_dir_folders(["--add-dir=", "--add-dir"]), [])
        # A bare flag never swallows the next option.
        self.assertEqual(add_dir_folders(["--add-dir", "--model", "x"]), [])
        self.assertEqual(add_dir_folders(None), [])


class _TrustFileCase(unittest.TestCase):
    """Pre-trust tests on a scratch tree.

    The scratch tree usually lives under the system's own temp folder (%LOCALAPPDATA%), which the
    real guardrail refuses (it sits inside the user's AppData). `relax_guard` empties those folder
    lists for this class; the refusal rules themselves are exercised in `UnsafeRootTests` against
    the real constants.
    """

    relax_guard = True

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="claude-pretrust-")
        self.base = Path(self.temp.name).resolve()
        # The scratch tree can be created inside somebody else's git worktree (TMP pointed at a folder
        # in the hub's own checkout): without a ceiling `git rev-parse` there reports the HOST repository
        # as this folder's root, so a scratch folder would resolve to a root the guardrail refuses
        # ("the hub's data folder, inside it or holding it") and every pre-trust test would fail for
        # a reason that has nothing to do with the code under test.
        self.git_ceiling = patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.base)})
        self.git_ceiling.start()
        self.addCleanup(self.git_ceiling.stop)
        self.home = self.base / "home"
        (self.home / ".ssh" / "keys").mkdir(parents=True)
        self.config_dir = self.base / "config"
        self.config_dir.mkdir()
        self.work = self.base / "work"
        self.work.mkdir()
        self.dir_a = self.base / "dir-a"
        self.dir_a.mkdir()
        self.dir_b = self.base / "dir-b"
        self.dir_b.mkdir()
        self.data = self.base / "hubdata"
        self.data.mkdir()
        self.relaxed_guard = None
        if self.relax_guard:
            self.relaxed_guard = patch.multiple(
                "spawn_extra_roots", SYSTEM_FOLDER_VARS=(), HOME_PRIVATE_FOLDERS=())
            self.relaxed_guard.start()

    def tearDown(self):
        if self.relaxed_guard is not None:
            self.relaxed_guard.stop()
        self.temp.cleanup()

    def launch(self, args=(), cwd=None, env=None, command="claude"):
        return {"engine": "claude", "kind": "tui", "command": command,
                "args": list(args), "cwd": str(cwd or self.work), "env": dict(env or {})}

    def apply(self, launch, **kwargs):
        kwargs.setdefault("home", str(self.home))
        kwargs.setdefault("forbidden", [str(self.data)])
        kwargs.setdefault("environ", {})
        return apply_claude_pretrust(launch, **kwargs)

    def document(self, path=None):
        return json.loads((path or (self.config_dir / ".claude.json")).read_text(encoding="utf-8"))


class PreTrustTests(_TrustFileCase):
    def test_cwd_and_both_add_dir_spellings_are_trusted(self):
        outcome = self.apply(self.launch(
            args=[f"--add-dir={self.dir_a}", "--add-dir", str(self.dir_b)],
            env={"CLAUDE_CONFIG_DIR": str(self.config_dir)},
        ))
        self.assertTrue(outcome["written"], outcome)
        projects = self.document()["projects"]
        self.assertEqual(sorted(projects), sorted([
            normalize_key(str(self.work)),
            normalize_key(str(self.dir_a)),
            normalize_key(str(self.dir_b)),
        ]))
        for entry in projects.values():
            self.assertIs(entry["hasTrustDialogAccepted"], True)

    def test_the_file_keeps_everything_it_had(self):
        target = self.config_dir / ".claude.json"
        original = {
            "numStartups": 7,
            "theme": "dark",
            "projects": {
                normalize_key(str(self.base / "other")): {
                    "hasTrustDialogAccepted": False, "allowedTools": ["Bash(ls:*)"],
                },
            },
        }
        target.write_text(json.dumps(original), encoding="utf-8")
        outcome = self.apply(self.launch(env={"CLAUDE_CONFIG_DIR": str(self.config_dir)}))
        self.assertTrue(outcome["written"], outcome)
        document = self.document()
        self.assertEqual(document["numStartups"], 7)
        self.assertEqual(document["theme"], "dark")
        self.assertEqual(document["projects"][normalize_key(str(self.base / "other"))],
                         {"hasTrustDialogAccepted": False, "allowedTools": ["Bash(ls:*)"]})
        # A `.bak` copy of the previous file is kept before the replace.
        backup = self.config_dir / ".claude.json.bak"
        self.assertTrue(backup.is_file())
        self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), original)

    def test_an_already_trusted_file_is_not_rewritten(self):
        target = self.config_dir / ".claude.json"
        self.apply(self.launch(env={"CLAUDE_CONFIG_DIR": str(self.config_dir)}))
        before = target.read_text(encoding="utf-8")
        stamp = target.stat().st_mtime_ns
        outcome = self.apply(self.launch(env={"CLAUDE_CONFIG_DIR": str(self.config_dir)}))
        self.assertFalse(outcome["written"], outcome)
        self.assertEqual(target.read_text(encoding="utf-8"), before)
        self.assertEqual(target.stat().st_mtime_ns, stamp)

    def test_an_existing_key_is_updated_in_place_not_duplicated(self):
        target = self.config_dir / ".claude.json"
        spelled = normalize_key(str(self.work)).upper() if os.name == "nt" else \
            normalize_key(str(self.work))
        target.write_text(json.dumps({"projects": {
            spelled: {"hasTrustDialogAccepted": False, "mcpServers": {"x": 1}},
        }}), encoding="utf-8")
        outcome = trust_directories(
            [str(self.work)], target=target, home=str(self.home),
            forbidden=[str(self.data)], case_insensitive=True,
        )
        self.assertTrue(outcome["written"], outcome)
        self.assertEqual(outcome["updated"], [spelled])
        projects = self.document()["projects"]
        self.assertEqual(list(projects), [spelled], "a second key differing only in case appeared")
        self.assertEqual(projects[spelled], {"hasTrustDialogAccepted": True, "mcpServers": {"x": 1}})

    @unittest.skipUnless(os.name == "nt", "case-insensitive keys are a Windows rule")
    def test_windows_spawn_lookup_finds_the_existing_key_in_another_case(self):
        target = self.config_dir / ".claude.json"
        target.write_text(json.dumps({"projects": {
            normalize_key(str(self.work)).upper(): {"hasTrustDialogAccepted": False},
        }}), encoding="utf-8")
        outcome = self.apply(self.launch(env={"CLAUDE_CONFIG_DIR": str(self.config_dir)}))
        self.assertTrue(outcome["written"], outcome)
        self.assertEqual(len(self.document()["projects"]), 1)

    def test_opt_outs_skip_the_write(self):
        for env, args, environ in (
            ({"HUB_CLAUDE_PRETRUST": "0"}, [], {}),
            ({"HUB_CLAUDE_PRETRUST": "false"}, [], {}),
            ({}, [], {"HUB_CLAUDE_PRETRUST": "OFF"}),
            ({"CLAUDE_CODE_IGNORE_PERSISTED_TRUST": "1"}, [], {}),
            ({}, [], {"CLAUDE_CODE_IGNORE_PERSISTED_TRUST": "true"}),
            ({}, ["--ignore-persisted-trust"], {}),
            ({}, ["--ignore-persisted-trust=1"], {}),
        ):
            with self.subTest(env=env, args=args, environ=environ):
                target = self.config_dir / ".claude.json"
                launch = self.launch(args=args, env={"CLAUDE_CONFIG_DIR": str(self.config_dir), **env})
                self.assertTrue(pretrust_skip_reason(launch, environ))
                outcome = self.apply(launch, environ=environ)
                self.assertFalse(outcome["written"], outcome)
                self.assertTrue(outcome["disabled"], outcome)
                self.assertFalse(target.exists())

    def test_config_dir_resolution_order(self):
        # 1) the launch env
        self.assertEqual(
            config_dir_for_launch(self.launch(env={"CLAUDE_CONFIG_DIR": str(self.config_dir)}),
                                  environ={}),
            self.config_dir)
        # 2) the profile's own config_dir
        self.assertEqual(
            config_dir_for_launch(self.launch(), profile_config_dir=str(self.config_dir),
                                  environ={}),
            self.config_dir)
        # 3) the hub's own environment, which the child inherits
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.dir_a)}):
            self.assertEqual(config_dir_for_launch(self.launch(), home=str(self.home)),
                             self.dir_a)
        # 4) reclaude's account dir
        account = self.home / ".rec" / "claude" / "accounts" / "work" / "config"
        account.mkdir(parents=True)
        (self.home / ".rec" / "claude" / "current").write_text("work", encoding="utf-8")
        self.assertEqual(
            config_dir_for_launch(self.launch(command="reclaude"), home=str(self.home), environ={}),
            account)
        # 5) nothing configured: the plain home layout
        self.assertIsNone(config_dir_for_launch(self.launch(command="claude"), home=str(self.home),
                                                environ={}))
        self.assertEqual(trust_file(None, home=str(self.home)), self.home / ".claude.json")
        self.assertEqual(trust_file(self.config_dir, home=str(self.home)),
                         self.config_dir / ".claude.json")

    def test_the_home_fallback_is_used_when_no_config_dir_is_set(self):
        outcome = self.apply(self.launch(command="claude"))
        self.assertEqual(outcome["target"], str(self.home / ".claude.json"))
        self.assertTrue(outcome["written"], outcome)
        self.assertIn(normalize_key(str(self.work)),
                      self.document(self.home / ".claude.json")["projects"])

    def test_corrupt_json_degrades_gracefully(self):
        target = self.config_dir / ".claude.json"
        target.write_text("{ this is not json", encoding="utf-8")
        outcome = self.apply(self.launch(env={"CLAUDE_CONFIG_DIR": str(self.config_dir)}))
        self.assertFalse(outcome["written"], outcome)
        self.assertTrue(outcome["error"])
        self.assertEqual(target.read_text(encoding="utf-8"), "{ this is not json")

    def test_an_unwritable_target_degrades_gracefully(self):
        target = self.config_dir / ".claude.json"
        target.mkdir()  # a folder where the file belongs: the replace cannot succeed
        outcome = self.apply(self.launch(env={"CLAUDE_CONFIG_DIR": str(self.config_dir)}))
        self.assertFalse(outcome["written"], outcome)
        self.assertTrue(outcome["error"], outcome)
        self.assertTrue(target.is_dir())

    def test_trust_directories_itself_never_raises_on_an_unwritable_target(self):
        """Called directly (no `apply_claude_pretrust` safety net) the contract still holds."""
        target = self.config_dir / ".claude.json"
        target.mkdir()  # a folder where the file belongs: the replace cannot succeed
        outcome = trust_directories(
            [str(self.work)], target=target, home=str(self.home), forbidden=[str(self.data)],
        )
        self.assertFalse(outcome["written"], outcome)
        self.assertTrue(outcome["error"], outcome)
        self.assertTrue(target.is_dir())

    def test_nothing_to_trust_is_a_no_op(self):
        outcome = apply_claude_pretrust({"engine": "claude", "command": "claude", "args": [],
                                        "cwd": "", "env": {}}, home=str(self.home),
                                       environ={})
        self.assertFalse(outcome["written"], outcome)
        self.assertFalse((self.home / ".claude.json").exists())


class LockContentionTests(_TrustFileCase):
    """The cross-process `.claude.json.lock`: honoured while live, reclaimed once stale."""

    def lock(self, target):
        return target.with_name(target.name + ".lock")

    def test_an_active_lock_skips_the_write_and_leaves_the_file_alone(self):
        target = self.config_dir / ".claude.json"
        original = {"numStartups": 3, "projects": {}}
        target.write_text(json.dumps(original), encoding="utf-8")
        before = target.read_text(encoding="utf-8")
        self.lock(target).write_text("", encoding="utf-8")  # a live writer, mtime is now
        outcome = trust_directories(
            [str(self.work)], target=target, home=str(self.home), forbidden=[str(self.data)],
        )
        self.assertFalse(outcome["written"], outcome)
        self.assertIn("lock", outcome["error"], "the error must say the lock was busy")
        self.assertEqual(target.read_text(encoding="utf-8"), before,
                         "an active lock must stop the pre-trust write")
        self.assertEqual(outcome["added"], [])
        self.assertTrue(self.lock(target).is_file(), "the other writer's lock is not ours to drop")

    def test_a_stale_lock_is_recovered_and_the_write_succeeds(self):
        target = self.config_dir / ".claude.json"
        target.write_text(json.dumps({"projects": {}}), encoding="utf-8")
        lock = self.lock(target)
        lock.write_text("", encoding="utf-8")
        stale = time.time() - (claude_trust.LOCK_STALE_SEC + 30.0)
        os.utime(lock, (stale, stale))  # a writer that died LOCK_STALE_SEC+ ago
        outcome = trust_directories(
            [str(self.work)], target=target, home=str(self.home), forbidden=[str(self.data)],
        )
        self.assertTrue(outcome["written"], outcome)
        self.assertEqual(outcome["error"], "")
        self.assertIn(normalize_key(str(self.work)), self.document()["projects"])
        self.assertFalse(lock.exists(), "the reclaimed lock is released after the write")


class UnsafeRootTests(_TrustFileCase):
    relax_guard = False  # the real refusal constants, deliberately

    def refused(self, directory):
        self.assertIsNone(trust_key(str(directory), home=str(self.home),
                                    forbidden=[str(self.data)]))
        outcome = self.apply(self.launch(cwd=directory))
        self.assertFalse(outcome["written"], outcome)
        self.assertTrue(outcome["skipped"], outcome)

    def test_drive_root_home_credentials_system_and_hub_data_are_refused(self):
        self.refused(self.home)
        self.refused(self.base)  # it holds the home folder
        self.refused(self.home / ".ssh" / "keys")
        self.refused(self.data)
        system = os.environ.get("SystemRoot") or os.environ.get("ProgramData")
        if system and os.path.isdir(system):
            self.assertIsNone(trust_key(system, home=str(self.home), forbidden=[]))
        drive = Path(self.base.anchor)
        self.assertIsNone(trust_key(str(drive), home=str(self.home), forbidden=[]))

    def test_a_repository_root_never_smuggles_an_unsafe_folder_in(self):
        """A folder inside the home is refused by the repository root it would resolve to."""
        if subprocess.run(["git", "--version"], capture_output=True).returncode != 0:
            self.skipTest("git is not installed")
        _git("init", "-q", cwd=self.home)
        inside = self.home / "inner"
        inside.mkdir()
        self.assertTrue(same_folder(resolve_git_common_root(str(inside)), self.home))
        self.assertIsNone(trust_key(str(inside), home=str(self.home), forbidden=[]))


def same_folder(left, right):
    """The two paths name the same folder, whatever case the drive or the temp tree was made in."""
    if left is None:
        return False
    return os.path.normcase(os.path.realpath(str(left))) == \
        os.path.normcase(os.path.realpath(str(right)))


def _git(*args, cwd=None):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=str(cwd) if cwd else None, capture_output=True,
                          text=True, env=env, check=True)


class GitTrustKeyTests(_TrustFileCase):
    def setUp(self):
        super().setUp()
        if subprocess.run(["git", "--version"], capture_output=True).returncode != 0:
            self.skipTest("git is not installed")
        self.repo = self.base / "repo"
        self.repo.mkdir()
        _git("init", "-q", cwd=self.repo)
        (self.repo / "file.txt").write_text("x", encoding="utf-8")
        _git("add", "file.txt", cwd=self.repo)
        _git("commit", "-q", "-m", "init", cwd=self.repo)

    def test_a_folder_inside_a_repository_resolves_to_its_common_root(self):
        inside = self.repo / "src"
        inside.mkdir()
        self.assertTrue(same_folder(resolve_git_common_root(str(inside)), self.repo))
        self.assertEqual(trust_key(str(inside), home=str(self.home)), normalize_key(str(self.repo)))
        self.assertEqual(trust_key(str(self.repo), home=str(self.home), forbidden=[str(self.data)]),
                         normalize_key(str(self.repo)))

    def test_a_git_worktree_resolves_to_the_main_repository(self):
        tree = self.base / "tree"
        _git("worktree", "add", "-q", str(tree), "-b", "side", cwd=self.repo)
        self.assertTrue((tree / "file.txt").is_file())
        self.assertTrue(same_folder(resolve_git_common_root(str(tree)), self.repo))
        outcome = self.apply(self.launch(cwd=tree, env={"CLAUDE_CONFIG_DIR": str(self.config_dir)}))
        self.assertTrue(outcome["written"], outcome)
        self.assertEqual(list(self.document()["projects"]), [normalize_key(str(self.repo))])

    def test_a_plain_folder_without_a_repository_is_its_own_key(self):
        self.assertIsNone(resolve_git_common_root(str(self.work)))
        self.assertEqual(trust_key(str(self.work), home=str(self.home)),
                         normalize_key(str(self.work)))


class LaunchWiringTests(_WatcherCase):
    """The spawn path itself: resolve_launch stays read-only, create_session/resume write the trust.

    The scratch tree lives under the system temp folder, which the real guardrail refuses (it sits
    inside the user's AppData), so the folder checks are relaxed here; they are covered by
    `UnsafeRootTests` against the real constants.
    """

    def setUp(self):
        self.hub_profile = {"name": "claude", "engine": "claude", "enabled": True, "kind": "tui",
                            "command": "unused", "args": [], "task_mode": "pty_input"}
        self.relaxed_guard = patch.multiple(
            "spawn_extra_roots", SYSTEM_FOLDER_VARS=(), HOME_PRIVATE_FOLDERS=())
        self.relaxed_guard.start()
        self.addCleanup(self.relaxed_guard.stop)
        # Folders of their own, outside the hub's data folder (which the hub never pre-trusts).
        self.scratch_dir = tempfile.TemporaryDirectory(prefix="claude-launch-")
        self.addCleanup(self.scratch_dir.cleanup)
        self.scratch = Path(self.scratch_dir.name)
        # Same isolation as `_TrustFileCase`: the scratch tree may sit inside the hub's own checkout,
        # where `git rev-parse` would hand this folder the HOST repository as its root.
        self.git_ceiling = patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.scratch)})
        self.git_ceiling.start()
        self.addCleanup(self.git_ceiling.stop)

    async def test_resolve_launch_writes_no_trust_file(self):
        self.hub.profiles["claude"] = self.hub_profile
        work = self.scratch / "work"
        work.mkdir()
        config = self.scratch / "config"
        config.mkdir()
        launch = self.hub.resolve_launch(
            "claude", cwd=str(work), env={"CLAUDE_CONFIG_DIR": str(config)},
            extra_args=[f"--add-dir={self.scratch / 'shared'}"])
        self.assertIn(f"--add-dir={self.scratch / 'shared'}", launch["args"])
        self.assertFalse((config / ".claude.json").exists(),
                         "a read-only launch preview must not write a trust file")

    async def test_the_spawn_path_pre_trusts_cwd_and_add_dir(self):
        self.hub.profiles["claude"] = self.hub_profile
        work = self.scratch / "work"
        work.mkdir()
        shared = self.scratch / "shared"
        shared.mkdir()
        config = self.scratch / "config"
        config.mkdir()
        os.environ.pop("HUB_CLAUDE_PRETRUST", None)
        with patch.object(AgentSession, "start_pty"), \
                patch.object(self.hub, "_schedule", lambda coro: coro.close()):
            sess = await self.hub.create_session(
                "claude", cwd=str(work), env={"CLAUDE_CONFIG_DIR": str(config)},
                extra_args=[f"--add-dir={shared}"],
            )
        self.assertTrue(sess.args)
        projects = json.loads((config / ".claude.json").read_text(encoding="utf-8"))["projects"]
        self.assertIn(normalize_key(str(work)), projects)
        self.assertIn(normalize_key(str(shared)), projects)
        for entry in projects.values():
            self.assertIs(entry["hasTrustDialogAccepted"], True)

    async def test_the_resume_launch_is_pre_trusted_too(self):
        shared = self.scratch / "shared"
        shared.mkdir()
        work = self.scratch / "work"
        work.mkdir()
        config = self.scratch / "config"
        config.mkdir()
        snapshot = {
            "profile_id": "claude", "engine": "claude", "kind": "tui", "command": "unused",
            "args": [f"--add-dir={shared}"],
            "env": {"CLAUDE_CONFIG_DIR": str(config)},
            "cwd": str(work), "config_dir": str(config),
        }
        built = self.hub.build_resume_launch({"engine": "claude", "profile_snapshot": snapshot,
                                              "conversation_ref": {"session_id": "abc"}})
        os.environ.pop("HUB_CLAUDE_PRETRUST", None)
        outcome = self.hub._pretrust_claude_folders(
            "claude-resume", {"engine": "claude", "command": built["command"],
                              "args": list(built["args"]), "env": dict(built["env"]),
                              "cwd": built["cwd"]},
            snapshot.get("config_dir"),
        )
        self.assertTrue(outcome["written"], outcome)
        projects = json.loads((config / ".claude.json").read_text(encoding="utf-8"))["projects"]
        self.assertEqual(sorted(projects), sorted([
            normalize_key(str(work)), normalize_key(str(shared)),
        ]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
