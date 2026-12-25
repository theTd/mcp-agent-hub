"""Codex folder-trust page auto-dismiss/approval and rollout ownership regressions."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fake_terminal_core import FakeTerminal
from session_manager import (AgentSession, HubSessionManager, ScreenRead,
                             parse_codex_trust_prompt,
                             tui_trust_dialog_visible)


TRUST_SCREEN = """  Folder access

  E:\\misc\\mcp-agent-hub

  Trust this folder?

  › 1. Trust and continue
    2. Back to Agent Command Center

  enter continue · esc back
"""

TRUST_SCREEN_WRAPPED = """  Folder access

  Trust
  this
  folder?

  › 1. Trust and continue
    2. Back to Agent Command Center

  enter continue · esc back
"""

# Codex 0.172.0 adds rows besides the two the hub knows: "Keep current directory" leaves the folder
# untrusted, "Open restricted" opens it without trusting it.
TRUST_SCREEN_172 = """  Folder access

  E:\\repo

  Trust this folder?

  › 1. Trust and continue
    2. Keep current directory
    3. Open restricted

  enter continue · esc back
"""

COMPOSER_SCREEN = "› \n\n  ? for shortcuts"


class TrustParserTests(unittest.TestCase):
    def test_real_folder_access_page(self):
        parsed = parse_codex_trust_prompt(TRUST_SCREEN)
        self.assertEqual(parsed["header"], "Folder access")
        self.assertEqual(parsed["folder"], "E:\\misc\\mcp-agent-hub")
        self.assertEqual([o["label"] for o in parsed["options"]],
                         ["Trust and continue", "Back to Agent Command Center"])
        self.assertEqual(parsed["option_actions"], ["approve_once", "deny"])
        self.assertIn("enter continue", parsed["footer"])

    def test_narrow_screen_wraps_the_question(self):
        parsed = parse_codex_trust_prompt(TRUST_SCREEN_WRAPPED)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["option_actions"], ["approve_once", "deny"])
        self.assertTrue(tui_trust_dialog_visible(TRUST_SCREEN_WRAPPED))
        # The question alone (no title) is the page too.
        only_question = "Trust\nthis\nfolder?\n1. Trust and continue\n2. Back to Agent Command Center"
        self.assertEqual(parse_codex_trust_prompt(only_question)["header"], "Trust this folder?")

    def test_ordinary_screen_is_not_a_trust_page(self):
        self.assertIsNone(parse_codex_trust_prompt(COMPOSER_SCREEN))
        self.assertIsNone(parse_codex_trust_prompt("Worked for 35s"))
        self.assertFalse(tui_trust_dialog_visible(COMPOSER_SCREEN))

    def test_missing_option_rows_fall_back_to_the_two_known_choices(self):
        parsed = parse_codex_trust_prompt("Folder access\n\nTrust this folder?\n")
        self.assertEqual([o["action"] for o in parsed["options"]], ["approve_once", "deny"])

    def test_172_rows_classify_keep_and_open_restricted(self):
        """P2-7: "Keep current directory" leaves the folder untrusted; "Open restricted" is neither."""
        parsed = parse_codex_trust_prompt(TRUST_SCREEN_172)
        self.assertEqual([o["action"] for o in parsed["options"]],
                         ["approve_once", "deny", "unknown"])
        self.assertEqual(parsed["option_actions"], ["approve_once", "deny", "unknown"])


class _HubCase(unittest.IsolatedAsyncioTestCase):
    create_default_session = True

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="hub-codex-trust-")
        self.root = Path(self.temp.name)
        profiles = self.root / "profiles.json"
        profiles.write_text('{"profiles":{}}', encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        self.fake = FakeTerminal()
        self.hub.core = self.fake
        await self.hub.start()
        self.written = []
        self.screen = TRUST_SCREEN
        if self.create_default_session:
            self.sess = self.session("codex-trust")
            self.sess.read_screen = lambda **kw: ScreenRead(self.screen, 0, 0, 120, 36, 0)
            self.sess.write_input = self.record_write

    async def asyncTearDown(self):
        await self.hub.archive_all_sessions_on_shutdown()
        self.temp.cleanup()

    def session(self, sid, engine="codex"):
        sess = AgentSession(sid, engine, "Codex", "tui", "Test", str(self.root), "unused", [],
                            core=self.fake)
        sess.engine = engine
        sess.status = "starting"
        sess._loop = asyncio.get_running_loop()
        # The filesystem's birth clock and time.time() are different sources; a rollout written a
        # few ms after the object exists must still count as created after the spawn.
        sess.spawned_at = time.time() - 1.0
        self.hub.sessions[sid] = sess
        self.fake.spawn(sid, ["fixture"])
        self.hub._on_core_tick()
        return sess

    def record_write(self, text):
        self.written.append(text)
        return True

    def resume_session(self, sid="codex-trust"):
        """A session resumed from disk: conversation_ref and transcript predate the new process."""
        sess = self.session(sid)
        transcript = self.root / f"{sid}.jsonl"
        transcript.write_text('{"type": "session_meta"}\n', encoding="utf-8")
        sess.conversation_ref = "existing-rollout"
        sess.transcript_path = str(transcript)
        return sess

    def patched_trust_timing(self, trust_stable=0.01, grace=0.05):
        return patch.multiple(
            "session_manager",
            TUI_DIALOG_POLL_SEC=0.01,
            TUI_TRUST_STABLE_SEC=trust_stable,
            TUI_TRUST_CONFIRM_SETTLE_SEC=0.01,
            TUI_TRUST_RETRY_INTERVAL_SEC=0.01,
            # These sessions live in an untrusted temp folder; a short grace keeps the tests quick
            # while the dedicated grace tests below patch their own value.
            CODEX_UNTRUSTED_STARTUP_GRACE_SECONDS=grace,
        )


class TrustStartupWatcherTests(_HubCase):
    async def test_enter_dropped_before_the_page_settled_is_pressed_again(self):
        """Codex discards the first typeahead; the second Enter closes the page."""
        presses = {"n": 0}

        def write(text):
            self.written.append(text)
            if text == "\r":
                presses["n"] += 1
                if presses["n"] >= 2:
                    self.screen = COMPOSER_SCREEN
            return True

        self.sess.write_input = write
        with self.patched_trust_timing():
            task = self.hub._schedule(
                self.hub._watch_tui_startup_and_type(self.sess, None, 0.0, "\r")
            )
            try:
                await asyncio.wait_for(task, 5)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(presses["n"], 2)
        self.assertEqual(self.written, ["\r", "\r"])

    async def test_exhausted_auto_dismiss_becomes_a_parent_approval(self):
        with self.patched_trust_timing(), patch("session_manager.TUI_TRUST_MAX_ATTEMPTS", 2):
            task = self.hub._schedule(
                self.hub._watch_tui_startup_and_type(self.sess, None, 0.0, "\r")
            )
            try:
                async with asyncio.timeout(5):
                    while not self.sess.trust_auto_dismiss_exhausted:
                        await asyncio.sleep(0.01)
                await asyncio.sleep(0.1)
                self.assertEqual(self.written.count("\r"), 2, "no Enter after giving up")
                interaction = await self.hub.poll_tui_screen_interactions_once(self.sess)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(interaction["kind"], "approval_request")
        self.assertEqual(interaction["metadata"]["codex_prompt"], "trust")
        self.assertEqual(interaction["metadata"]["option_actions"], ["approve_once", "deny"])
        self.assertEqual(self.sess.status, "waiting_parent")
        # The parent's "1" approves: one Enter, and the pending prompt is cleared.
        response = await self.hub.deliver_parent_message(self.sess.session_id, "1")
        self.assertTrue(response["delivered"])
        self.assertIn("\r", self.written[2:])
        self.assertIsNone(self.sess.pending_interaction)
        self.assertFalse(self.sess.trust_auto_dismiss_exhausted)

    async def test_deny_sends_escape_back_to_the_command_center(self):
        from session_manager import ApprovalDenyReasonRequired

        self.sess.trust_auto_dismiss_exhausted = True
        interaction = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertEqual(interaction["metadata"]["codex_prompt"], "trust")
        # Agent entry refuses bare deny with deny_reason_required.
        with self.assertRaises(ApprovalDenyReasonRequired):
            await self.hub.respond_to_interaction(
                self.sess.session_id, decision="deny", require_principle=True
            )
        self.assertEqual(self.written, [])
        # Denying with a reason succeeds and marks delivery not_applicable (trust page has no composer).
        result = await self.hub.respond_to_interaction(
            self.sess.session_id, decision="deny", deny_reason="不信任此目录，返回主界面",
            require_principle=True,
        )
        self.assertTrue(result["delivered"])
        self.assertEqual(result["deny_reason_delivery"], "not_applicable")
        self.assertEqual(self.written, ["\x1b"])
        self.assertIsNone(self.sess.pending_interaction)

    async def test_choosing_another_trust_row_moves_the_cursor_instead_of_trusting(self):
        """P2-7: option 3 ("Open restricted") must never become Enter on row 1 ("Trust")."""
        self.screen = TRUST_SCREEN_172
        self.sess.trust_auto_dismiss_exhausted = True
        interaction = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertEqual(interaction["metadata"]["option_actions"],
                         ["approve_once", "deny", "unknown"])
        result = await self.hub.respond_to_interaction(
            self.sess.session_id, option_index=3, request_id=interaction["request_id"])
        self.assertTrue(result["delivered"])
        self.assertEqual(self.written, ["\x1b[B\x1b[B\r"])
        self.assertEqual(result["approval_action"], "unknown")
        self.assertIsNone(self.sess.pending_interaction)

    async def test_choosing_the_keep_row_selects_it_by_cursor(self):
        self.screen = TRUST_SCREEN_172
        self.sess.trust_auto_dismiss_exhausted = True
        interaction = await self.hub.poll_tui_screen_interactions_once(self.sess)
        result = await self.hub.respond_to_interaction(
            self.sess.session_id, option_index=2, deny_reason="保持当前目录即可",
            request_id=interaction["request_id"])
        self.assertEqual(self.written, ["\x1b[B\r"])
        self.assertEqual(result["approval_action"], "deny_feedback")
        self.assertEqual(result["deny_reason_delivery"], "not_applicable")

    async def test_claude_style_dialog_moves_off_no_before_enter(self):
        """The old guard stays: never press Enter while "No, exit" is the focused row."""
        self.screen = "Do you trust the files in this folder?\n❯ 1. No, exit\n  2. Yes, I trust this folder"

        def write(text):
            self.written.append(text)
            if text == "\x1b[B":
                self.screen = ("Do you trust the files in this folder?\n  1. No, exit\n"
                               "❯ 2. Yes, I trust this folder")
            elif text == "\r":
                self.screen = COMPOSER_SCREEN
            return True

        self.sess.write_input = write
        with self.patched_trust_timing(), patch("session_manager.TUI_TRUST_OPEN_GUARD_SEC", 0.01):
            task = self.hub._schedule(
                self.hub._watch_tui_startup_and_type(self.sess, None, 0.0, "\r")
            )
            try:
                await asyncio.wait_for(task, 5)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.written, ["\x1b[B", "\r"])

    async def test_running_startup_watcher_keeps_the_page_off_the_parent(self):
        self.sess._startup_watch_active = True
        self.sess._startup_watch_until = time.time() + 60
        self.assertIsNone(await self.hub.poll_tui_screen_interactions_once(self.sess))
        self.assertIsNone(self.sess.pending_interaction)
        # A watcher that already gave up or exited leaves the page to the parent.
        self.sess._startup_watch_active = False
        interaction = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertEqual(interaction["metadata"]["codex_prompt"], "trust")

    async def test_resume_answers_a_folder_page_that_arrives_after_empty_frames(self):
        """A resume keeps conversation_ref from its last process; an empty first frame is not
        "past startup", and the page that follows must still be answered by this watcher."""
        sess = self.resume_session("codex-resume-page")
        frames = {"n": 0, "screen": "", "dismissed": False}

        def read_screen(**kw):
            frames["n"] += 1
            if frames["n"] > 3 and not frames["dismissed"]:
                frames["screen"] = TRUST_SCREEN
            return ScreenRead(frames["screen"], 0, 0, 120, 36, 0)

        def write(text):
            self.written.append(text)
            if text == "\r":
                frames["dismissed"] = True
                frames["screen"] = COMPOSER_SCREEN
            return True

        sess.read_screen = read_screen
        sess.write_input = write
        with self.patched_trust_timing(trust_stable=0.2):
            task = self.hub._schedule(
                self.hub._auto_handle_tui_startup_and_trust(sess, None, 0.0, "\r")
            )
            try:
                async with asyncio.timeout(5):
                    while frames["screen"] != TRUST_SCREEN:
                        await asyncio.sleep(0.005)
                    self.assertTrue(sess._startup_watch_active,
                                    "the watcher must still own the startup window")
                    # The page is on screen and this watcher owns it: no parent approval.
                    self.assertIsNone(await self.hub.poll_tui_screen_interactions_once(sess))
                    self.assertIsNone(sess.pending_interaction)
                await asyncio.wait_for(task, 5)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.written, ["\r"])
        self.assertFalse(sess._startup_watch_active)
        self.assertIsNone(sess.pending_interaction)

    async def test_resume_past_the_page_exits_and_releases_the_watch(self):
        """A resume that lands straight in the composer (idle or busy) has no page to answer:
        the watcher must exit on the live screen and release the startup window."""
        busy_screen = "Starting MCP servers\n› \n\n  ? for shortcuts"
        for label, screen in (("composer", COMPOSER_SCREEN), ("busy", busy_screen)):
            with self.subTest(label):
                self.written = []
                sess = self.resume_session(f"codex-resume-{label}")
                sess.read_screen = lambda **kw: ScreenRead(screen, 0, 0, 120, 36, 0)
                sess.write_input = self.record_write
                with self.patched_trust_timing():
                    task = self.hub._schedule(
                        self.hub._auto_handle_tui_startup_and_trust(sess, None, 0.0, "\r")
                    )
                    try:
                        await asyncio.wait_for(task, 5)
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                self.assertFalse(sess._startup_watch_active)
                self.assertEqual(self.written, [])
                self.assertIsNone(sess.pending_interaction)


class CodexUntrustedStartupTests(_HubCase):
    """Codex 0.172.0 draws the composer on frame 1 and the trust page seconds later."""

    def codex_home(self, trusted=False):
        home = self.root / "codex-home"
        home.mkdir(exist_ok=True)
        if trusted:
            key = '"' + str(self.root).replace("\\", "\\\\").replace('"', '\\"') + '"'
            (home / "config.toml").write_text(
                f"[projects.{key}]\ntrust_level = \"trusted\"\n", encoding="utf-8")
        return home

    def frames(self, page_after=0.3):
        """The session screen: composer first, the folder page only after `page_after` seconds."""
        state = {"page_at": time.time() + page_after, "dismissed": False}

        def read_screen(**kw):
            if not state["dismissed"] and time.time() >= state["page_at"]:
                return ScreenRead(TRUST_SCREEN, 0, 0, 120, 36, 0)
            return ScreenRead(COMPOSER_SCREEN, 0, 0, 120, 36, 0)

        def write(text):
            self.written.append(text)
            if text == "\r":
                state["dismissed"] = True
            return True

        return state, read_screen, write

    async def test_untrusted_composer_waits_for_the_late_trust_page(self):
        """The 5-6 s late page is compressed; the point is the composer alone never ends the watcher."""
        self.sess.profile_snapshot = {"env": {"CODEX_HOME": str(self.codex_home())}, "args": []}
        state, read_screen, write = self.frames()
        self.sess.read_screen = read_screen
        self.sess.write_input = write
        with self.patched_trust_timing(grace=60.0):
            task = self.hub._schedule(
                self.hub._auto_handle_tui_startup_and_trust(self.sess, None, 0.0, "\r")
            )
            try:
                await asyncio.sleep(0.15)
                self.assertTrue(self.sess._startup_watch_active,
                                "a composer over an untrusted folder is not past startup")
                self.assertEqual(self.written, [])
                self.assertIsNone(await self.hub.poll_tui_screen_interactions_once(self.sess))
                async with asyncio.timeout(5):
                    while not state["dismissed"]:
                        await asyncio.sleep(0.01)
                self.assertEqual(self.written, ["\r"], "the late page is answered by the watcher")
                self.assertIsNone(self.sess.pending_interaction)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_trusted_folder_composer_exits_at_once(self):
        """A folder Codex already trusts cannot draw the late page, so the composer proves it."""
        self.sess.profile_snapshot = {
            "env": {"CODEX_HOME": str(self.codex_home(trusted=True))}, "args": []}
        self.sess.read_screen = lambda **kw: ScreenRead(COMPOSER_SCREEN, 0, 0, 120, 36, 0)
        with self.patched_trust_timing(grace=60.0):
            task = self.hub._schedule(
                self.hub._auto_handle_tui_startup_and_trust(self.sess, None, 0.0, "\r")
            )
            await asyncio.wait_for(task, 5)
        self.assertFalse(self.sess._startup_watch_active)
        self.assertEqual(self.written, [])
        self.assertIsNone(self.sess.pending_interaction)

    async def test_resume_untrusted_waits_and_answers_the_late_page(self):
        """`codex resume` pre-seeds conversation_ref, so only the grace/live screen may end it."""
        sess = self.resume_session("codex-resume-grace")
        sess.profile_snapshot = {"env": {"CODEX_HOME": str(self.codex_home())}, "args": []}
        state, read_screen, write = self.frames()
        sess.read_screen = read_screen
        sess.write_input = write
        with self.patched_trust_timing(grace=60.0):
            task = self.hub._schedule(
                self.hub._auto_handle_tui_startup_and_trust(sess, None, 0.0, "\r")
            )
            try:
                await asyncio.sleep(0.15)
                self.assertTrue(sess._startup_watch_active)
                self.assertEqual(self.written, [])
                async with asyncio.timeout(5):
                    while not state["dismissed"]:
                        await asyncio.sleep(0.01)
                self.assertEqual(self.written, ["\r"])
                self.assertIsNone(sess.pending_interaction)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_untrusted_composer_exits_after_the_grace_period(self):
        """A page that never arrives must not hold the window open forever."""
        self.sess.profile_snapshot = {"env": {"CODEX_HOME": str(self.codex_home())}, "args": []}
        self.sess.read_screen = lambda **kw: ScreenRead(COMPOSER_SCREEN, 0, 0, 120, 36, 0)
        with self.patched_trust_timing(grace=0.3):
            task = self.hub._schedule(
                self.hub._auto_handle_tui_startup_and_trust(self.sess, None, 0.0, "\r")
            )
            await asyncio.sleep(0.15)
            self.assertTrue(self.sess._startup_watch_active, "still inside the grace period")
            await asyncio.wait_for(task, 5)
        self.assertFalse(self.sess._startup_watch_active)
        self.assertEqual(self.written, [])
        self.assertIsNone(self.sess.pending_interaction)

    async def test_untrusted_task_is_not_typed_before_the_late_page(self):
        """P1-1: a startup task must never be typed into frame 1 and lose its typeahead."""
        self.sess.profile_snapshot = {"env": {"CODEX_HOME": str(self.codex_home())}, "args": []}
        state, read_screen, write = self.frames(page_after=0.3)
        self.sess.read_screen = read_screen
        self.sess.write_input = write
        submits = []

        async def submit(session, text, submit_key, prior=None):
            submits.append((text, list(self.written)))
            return {"ok": True, "reason": "transcript_user_message", "attempts": 1, "label": "成功"}

        async def record(session, result):
            return None

        with self.patched_trust_timing(grace=60.0), \
                patch("session_manager.TUI_READY_STABLE_SEC", 0.01), \
                patch.object(self.hub, "_submit_text_to_tui", submit), \
                patch.object(self.hub, "_record_tui_injection", record):
            task = self.hub._schedule(
                self.hub._auto_handle_tui_startup_and_trust(self.sess, "do the task", 0.05, "\r")
            )
            try:
                async with asyncio.timeout(5):
                    while not submits:
                        await asyncio.sleep(0.01)
                await asyncio.wait_for(task, 5)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(submits[0][0], "do the task")
        # The folder page's own Enter is the only keystroke that preceded the task.
        self.assertEqual(submits[0][1], ["\r"])
        self.assertTrue(state["dismissed"], "the late page was answered by this watcher")
        self.assertIsNone(self.sess.pending_interaction)


class CodexSubmitReasonTests(_HubCase):
    async def test_submit_distinguishes_prompt_dialog_and_missing_composer(self):
        result = await self.hub._submit_codex_text(self.sess, "hello", "\r")
        self.assertEqual(result["reason"], "blocked_by_dialog")
        self.assertIn(result["dialog"], ("Folder access", "Trust this folder?"))

        self.sess.pending_interaction = {"request_id": "int-trust", "kind": "approval_request"}
        result = await self.hub._submit_codex_text(self.sess, "hello", "\r")
        self.assertEqual(result["reason"], "waiting_for_interaction")
        self.assertEqual(result["interaction_id"], "int-trust")

        self.sess.pending_interaction = None
        self.screen = "plain output\nnothing else here"
        result = await self.hub._submit_codex_text(self.sess, "hello", "\r")
        self.assertEqual(result["reason"], "composer_unavailable")
        self.assertEqual(self.written, [])

    async def test_recovery_hints_name_the_real_problem(self):
        for reason, needle in (
            ("waiting_for_interaction", "Answer it first"),
            ("blocked_by_dialog", "dialog owns the worker's screen"),
        ):
            hint = self.hub._undelivered_recovery_hint(self.sess, {"ok": False, "reason": reason})
            self.assertIn(needle, hint)


class CodexRolloutOwnershipTests(_HubCase):
    create_default_session = False

    def rollout(self, name, payload):
        path = self.root / f"rollout-{name}.jsonl"
        path.write_text(json.dumps({"type": "session_meta", "payload": payload}) + "\n", encoding="utf-8")
        return path

    def own_meta(self, **extra):
        return {"id": "0199-own", "cwd": str(self.root), "originator": "codex_cli_rs", **extra}

    async def test_guardian_and_subagent_rollouts_are_never_claimed(self):
        cases = {
            "guardian": {"thread_source": "guardian_review"},
            "parent": {"parent_thread_id": "thread-1"},
            "subagent": {"source": {"subagent": {"other": "reviewer"}}},
            "other-cwd": {"cwd": str(self.root / "somewhere-else")},
        }
        for name, extra in cases.items():
            with self.subTest(case=name):
                sess = self.session(f"codex-own-{name}")
                try:
                    path = self.rollout(name, self.own_meta(**extra))
                    self.assertTrue(self.hub._codex_rollout_ownership_problem(sess, path))
                    self.assertIsNone(await self.hub._claim_conversation(sess, [path]))
                finally:
                    # Every case owns the engine's FIFO alone; a leftover session without a
                    # transcript would make the next one wait its turn instead of testing the rule.
                    self.hub.sessions.pop(sess.session_id, None)

    async def test_own_rollout_in_its_cwd_is_claimed(self):
        sess = self.session("codex-own-normal")
        path = self.rollout("normal", self.own_meta())
        self.assertEqual(self.hub._codex_rollout_ownership_problem(sess, path), "")
        self.assertEqual(await self.hub._claim_conversation(sess, [path]), path)

    async def test_session_id_taken_by_another_session_is_rejected(self):
        sess = self.session("codex-taken")
        path = self.rollout("taken", self.own_meta(id="0199-taken"))
        owner = self.session("codex-owner")
        owner.transcript_path = self.root / "owner.jsonl"
        owner.conversation_ref = {"session_id": "0199-taken", "rollout_path": "owner.jsonl"}
        self.assertEqual(
            self.hub._codex_rollout_ownership_problem(sess, path), "session_id_taken"
        )
        self.assertIsNone(await self.hub._claim_conversation(sess, [path]))

    async def test_unmarked_rollout_after_the_spawn_window_is_not_claimed(self):
        sess = self.session("codex-late")
        sess.spawned_at = time.time() - 3600
        path = self.rollout("late", self.own_meta())
        self.assertIsNone(await self.hub._claim_conversation(sess, [path]))

    async def test_marked_rollout_is_claimed_even_after_the_spawn_window(self):
        sess = self.session("codex-marked")
        sess.spawned_at = time.time() - 3600
        # A marker is direct evidence: a different folder spelling must not hide it.
        path = self.rollout("marked", self.own_meta(id="0199-marked", cwd=str(self.root / "elsewhere")))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "response_item", "payload": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text",
                             "text": self.hub._task_with_session_marker(sess.session_id, "task")}],
            }}) + "\n")
        self.assertEqual(await self.hub._claim_conversation(sess, [path]), path)

    async def test_empty_and_garbage_rollouts_do_not_raise(self):
        empty = self.root / "rollout-empty.jsonl"
        empty.write_text("", encoding="utf-8")
        garbage = self.root / "rollout-garbage.jsonl"
        garbage.write_text("not json\n{broken\n", encoding="utf-8")
        self.assertEqual(self.hub._codex_session_meta(empty), {})
        self.assertEqual(self.hub._codex_session_meta(garbage), {})
        self.assertIsNone(self.hub._codex_session_id_from_rollout(empty))
