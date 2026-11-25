"""Terminate cancels the cloud turn before it kills the Doubao TUI client.

Doubao runs with `JobPolicy::ClientOnly`, so `kill` spares the shared `doubao.exe --type=service`
daemon: the agent loop (cloud-side, local tools through that daemon) would keep running with no TUI
left to answer its next `ask_risky` permission card. These tests prove the cancel-before-kill
contract: one `\\x1b` on a busy turn, Enter on the card's own `Reject and stop` row, zero keys when
idle, a bounded budget when the writer or the write queue refuses, and that the kill always runs.

No engine process and no account: the PTY is the fake terminal core's scripted screen, and the
timing constants are patched down so the suite runs in a couple of seconds.
"""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from doubao_session_record import doubao_stop_row_index, parse_doubao_prompt
from fake_terminal_core import FakeTerminal
from session_manager import AgentSession, HubSessionManager
from test_doubao_integration import BUSY_SCREEN, CONFIRM_CARD_WIDE, idle_screen

# Every test runs on these instead of the real budgets (seconds of polling would make the suite
# unusable); the code reads them as module globals, so patching them is exact.
FAST_CANCEL_TIMINGS = {
    "DOUBAO_CANCEL_CLAIM_TIMEOUT_SEC": 0.2,
    "DOUBAO_CANCEL_KEY_GAP_SEC": 0.01,
    "DOUBAO_CANCEL_SETTLE_SEC": 0.35,
    "DOUBAO_CANCEL_ESCALATE_SETTLE_SEC": 0.25,
    "DOUBAO_CANCEL_POLL_SEC": 0.02,
    "DOUBAO_CANCEL_TOTAL_MAX_SEC": 2.0,
    "DOUBAO_PROMPT_KEY_GUARD_SEC": 0.05,
}
STOP_FAILED_ROW = "✗ stop_failed: 请求停止云端任务失败。"
CARD_ROWS = ("Allow once", "Reject", "Reject and stop")


def card_with_cursor(row: str, rows=CARD_ROWS) -> str:
    """`CONFIRM_CARD_WIDE` with Ink's `❯` moved onto `row` (the cursor is excluded from the signature)."""
    text = CONFIRM_CARD_WIDE
    for label in rows:
        text = text.replace(f"❯ {label}", f"  {label}")
    return text.replace(f"  {row}\n", f"❯ {row}\n", 1)


def card_without_stop_row() -> str:
    """A confirmation card whose own options cannot stop the turn (`Reject` only)."""
    return CONFIRM_CARD_WIDE.replace("  Reject and stop\n", "")


class DoubaoStopRowIndexTests(unittest.TestCase):
    """The pure helper the cancel relies on: which card row rejects AND stops the turn."""

    def test_english_stop_row(self):
        self.assertEqual(
            doubao_stop_row_index({"options": ["Allow once", "Reject", "Reject and stop"]}), 3
        )

    def test_chinese_stop_row(self):
        self.assertEqual(
            doubao_stop_row_index({"options": ["允许一次", "拒绝", "拒绝并停止"]}), 3
        )
        self.assertEqual(
            doubao_stop_row_index({"options": ["拒绝并终止", "拒绝"]}), 1
        )

    def test_a_plain_reject_is_not_a_stop_row(self):
        self.assertIsNone(doubao_stop_row_index({"options": ["Allow once", "Reject"]}))

    def test_an_allow_only_card_has_no_stop_row(self):
        self.assertIsNone(doubao_stop_row_index({"options": ["Allow once"]}))

    def test_empty_and_absent_parsed_are_none(self):
        self.assertIsNone(doubao_stop_row_index(None))
        self.assertIsNone(doubao_stop_row_index({}))
        self.assertIsNone(doubao_stop_row_index({"options": []}))
        self.assertIsNone(doubao_stop_row_index({"options": "Reject and stop"}))

    def test_the_real_wide_card_fixture_puts_it_on_row_three(self):
        parsed = parse_doubao_prompt(CONFIRM_CARD_WIDE)
        self.assertIsNotNone(parsed)
        self.assertEqual(doubao_stop_row_index(parsed), 3)
        self.assertEqual(parsed["selected_index"], 1)
        self.assertIsNone(doubao_stop_row_index(parse_doubao_prompt(card_without_stop_row())))


class DoubaoTerminateCancelCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.tmp = tempfile.TemporaryDirectory(prefix="hub-doubao-cancel-",
                                              ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        profiles = self.root / "profiles.json"
        profiles.write_text('{"profiles":{}}', encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        self.fake = FakeTerminal()
        self.hub.core = self.fake
        await self.hub.start()
        self.timings = patch.multiple("session_manager", **FAST_CANCEL_TIMINGS)
        self.timings.start()
        self.sid = "doubao-cancel"
        # What reached the core, in arrival order: ("write", key) / ("kill", grace_ms).
        self.events = []
        # The keystrokes themselves: the close retires the fake's id, so the core's per-session
        # list is gone by the time a test asserts (the hub's own record is kept here instead).
        self.written = []
        self.on_write = lambda text: None
        self._instrument_core()

    async def asyncTearDown(self):
        self.timings.stop()
        self.hub.sessions = {}
        await self.hub.archive_all_sessions_on_shutdown()
        self.tmp.cleanup()

    def _instrument_core(self):
        """Records every keystroke and kill in arrival order, so "before" is provable, not implied."""
        fake = self.fake
        write, kill = fake.write, fake.kill

        def scripted_write(session_id, text, deadline_ms=None):
            self.events.append(("write", text))
            if session_id == self.sid:
                self.on_write(text)
            result = write(session_id, text, deadline_ms)
            if session_id == self.sid:
                self.written.append(text)
            return result

        def scripted_kill(session_id, grace_ms=None):
            self.events.append(("kill", int(grace_ms or 0)))
            return kill(session_id, grace_ms)

        fake.write = scripted_write
        fake.kill = scripted_kill

    def session(self, sid=None, status="running") -> AgentSession:
        sid = sid or self.sid
        sess = AgentSession(sid, "doubao", "doubao", "tui", "Doubao cancel", str(self.root),
                            "unused", [], core=self.fake)
        sess.engine = "doubao"
        sess.status = status
        self.fake.spawn(sid, ["fixture"])
        sess._loop = asyncio.get_running_loop()
        self.hub.sessions[sid] = sess
        self.hub._on_core_tick()
        return sess

    def screen(self, text: str, sid=None):
        self.fake.set_screen(sid or self.sid, text)

    def kinds(self):
        return [event[0] for event in self.events]

    def inputs(self, sid=None):
        """The keystrokes that really reached the PTY (an attempt the core refused is not one)."""
        return list(self.written)

    def cancel_events(self, sid=None):
        return [event for event in self.hub.worker_events
                if event.get("session_id") == (sid or self.sid) and event.get("type") == "doubao_cloud_cancel"]

    def script_esc_stops(self, answer="已停止云端任务"):
        def on_write(text):
            if text == "\x1b":
                self.screen(idle_screen(answer))
        self.on_write = on_write

    def script_card(self, stop_row=3, clear_on_enter=True):
        """Repaints the card as Ink would: one row further per `↑↓` arrow, cleared on Enter."""
        state = {"cursor": 1}

        def on_write(text):
            if text == "\x1b[B":
                state["cursor"] = min(state["cursor"] + 1, len(CARD_ROWS))
                self.screen(card_with_cursor(CARD_ROWS[state["cursor"] - 1]))
            elif text == "\r" and clear_on_enter:
                self.screen(idle_screen("已停止云端任务"))
        self.on_write = on_write

    # ---- 1. the Esc goes out strictly before the kill ---------------------------------------
    async def test_a_busy_turn_gets_one_esc_proved_before_the_kill(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)  # the turn never stops: the cancel has to give up, the kill must not

        result = await self.hub.close_session(self.sid, source="mcp")

        self.assertEqual(result["doubao_cancel"]["state"], "timeout")
        self.assertEqual(result["doubao_cancel"]["keys"], ["esc", "esc"])
        self.assertEqual(result["doubao_cancel"]["evidence"], "still_busy")
        # Ordinal, not merely "both happened": every key was written before the core's kill.
        self.assertEqual(self.kinds(), ["write", "write", "kill"])
        self.assertEqual(self.inputs(), ["\x1b", "\x1b"])
        self.assertEqual(len(self.fake.kill_calls), 1)
        self.assertEqual(sess.status, "terminated")

    # ---- 2. a turn that stops on the first Esc costs one key and no settle wait -------------
    async def test_a_verified_stop_returns_at_once_with_a_single_esc(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)
        seen = {}

        def on_write(text):
            if text == "\x1b":
                # The terminate state is already written when the key goes out: the session is
                # `terminated`, yet the cancel still types (nothing in the write path gates on it).
                seen["status"] = sess.status
                seen["terminated_by_user"] = sess.terminated_by_user
                self.screen(idle_screen("已停止云端任务"))

        self.on_write = on_write

        with patch("session_manager.DOUBAO_CANCEL_SETTLE_SEC", 2.0):
            result = await self.hub.close_session(self.sid, source="console")

        cancel = result["doubao_cancel"]
        self.assertEqual(cancel["state"], "stopped")
        self.assertEqual(cancel["keys"], ["esc"])
        self.assertEqual(cancel["evidence"], "busy_row_gone")
        # It returned on the first poll, far inside the 2 s settle window it was allowed (a tight
        # bound here would make slow Windows thread-pool scheduling a flaky failure).
        self.assertLess(cancel["elapsed_ms"], 800)
        self.assertEqual(self.kinds(), ["write", "kill"])
        self.assertEqual(self.inputs(), ["\x1b"])
        self.assertEqual(seen["status"], "terminated")
        self.assertTrue(seen["terminated_by_user"])

    # ---- 3. only a NEW `stop_failed` receipt fails the attempt ------------------------------
    async def test_a_new_stop_failed_receipt_reports_failed_and_still_kills(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)
        receipts = []

        def on_write(text):
            if text == "\x1b":
                # The CLI draws its receipt for THIS attempt, with a leading status glyph, only
                # after the key went out; attempt #1's row must not decide attempt #2's verdict.
                receipts.append(STOP_FAILED_ROW)
                self.screen(BUSY_SCREEN + "\n" + "\n".join(receipts))

        self.on_write = on_write

        result = await self.hub.close_session(self.sid, source="mcp")

        cancel = result["doubao_cancel"]
        self.assertEqual(cancel["state"], "failed")
        self.assertEqual(cancel["evidence"], "stop_failed")
        self.assertEqual(cancel["keys"], ["esc", "esc"])
        self.assertEqual(self.kinds(), ["write", "write", "kill"])
        self.assertEqual(sess.status, "terminated")
        self.assertEqual(len(self.fake.kill_calls), 1)

    # ---- 3a. a receipt already on screen never condemns a later, successful Esc -------------
    async def test_a_stale_stop_failed_row_does_not_fail_a_successful_esc(self):
        sess = self.session()
        # Drawn before any key (an earlier turn's receipt): the baseline must swallow it.
        self.screen(BUSY_SCREEN + "\n" + STOP_FAILED_ROW)
        self.script_esc_stops()

        result = await self.hub.close_session(self.sid, source="mcp")

        cancel = result["doubao_cancel"]
        self.assertEqual(cancel["state"], "stopped")
        self.assertEqual(cancel["keys"], ["esc"])
        self.assertEqual(cancel["evidence"], "busy_row_gone")
        self.assertEqual(self.inputs(), ["\x1b"])

    # ---- 3b. attempt #1's receipt does not poison attempt #2 --------------------------------
    async def test_a_second_esc_after_a_new_receipt_still_settles_as_stopped(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)
        escapes = []

        def on_write(text):
            if text == "\x1b":
                escapes.append(text)
                if len(escapes) == 1:
                    self.screen(BUSY_SCREEN + "\n" + STOP_FAILED_ROW)
                else:
                    self.screen(idle_screen("已停止云端任务"))

        self.on_write = on_write

        result = await self.hub.close_session(self.sid, source="mcp")

        cancel = result["doubao_cancel"]
        self.assertEqual(cancel["state"], "stopped")
        self.assertEqual(cancel["keys"], ["esc", "esc"])
        self.assertEqual(self.kinds(), ["write", "write", "kill"])

    # ---- 4. an idle session gets zero keystrokes -------------------------------------------
    async def test_an_idle_session_sends_no_keys_and_needs_no_event(self):
        self.session()
        self.screen(idle_screen("上一轮答案"))

        result = await self.hub.close_session(self.sid, source="mcp")

        self.assertEqual(result["doubao_cancel"]["state"], "not_needed")
        self.assertEqual(self.inputs(), [])
        self.assertEqual(self.kinds(), ["kill"])
        self.assertEqual(self.cancel_events(), [])

    # ---- 5. a confirmation card is stopped by its own `Reject and stop` row -----------------
    async def test_a_confirm_card_is_stopped_on_its_own_reject_and_stop_row(self):
        sess = self.session()
        self.screen(CONFIRM_CARD_WIDE)
        self.script_card()

        result = await self.hub.close_session(self.sid, source="mcp")

        cancel = result["doubao_cancel"]
        self.assertEqual(cancel["state"], "stopped")
        self.assertEqual(cancel["keys"], ["enter"])
        self.assertEqual(cancel["evidence"], "card_closed")
        # Two arrows onto row 3, then one Enter; no lone Esc and never a blind Enter on row 1.
        self.assertEqual(self.inputs(), ["\x1b[B", "\x1b[B", "\r"])
        self.assertNotIn("\x1b", self.inputs())
        self.assertEqual(self.kinds()[-1], "kill")
        self.assertEqual(sess.status, "terminated")

    # ---- 6a. a card with no stop row falls back to the footer's Esc --------------------------
    async def test_a_card_without_a_stop_row_falls_back_to_esc(self):
        self.session()
        self.screen(card_without_stop_row())
        self.script_esc_stops()

        result = await self.hub.close_session(self.sid, source="mcp")

        self.assertEqual(result["doubao_cancel"]["state"], "stopped")
        self.assertEqual(result["doubao_cancel"]["keys"], ["esc"])
        self.assertEqual(self.inputs(), ["\x1b"])

    # ---- 6b. a cursor that cannot be proved never gets a blind Enter ------------------------
    async def test_an_unverified_cursor_never_presses_enter(self):
        self.session()
        self.screen(CONFIRM_CARD_WIDE)
        # The screen never follows the arrows, so the cursor can never be proved on row 3.
        self.script_esc_stops()

        result = await self.hub.close_session(self.sid, source="mcp")

        self.assertEqual(result["doubao_cancel"]["state"], "stopped")
        self.assertNotIn("\r", self.inputs())
        self.assertEqual(self.inputs()[-1], "\x1b")

    # ---- 7. the archive keeps the pre-cancel screen, not the post-cancel one ----------------
    async def test_the_archive_snapshot_is_the_pre_cancel_screen(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)
        self.script_esc_stops("停止后的屏幕")
        captured = {}
        archive = self.hub._archive_session

        async def spy(session, end_reason=None, snapshot=None, keep_brief=False):
            captured["snapshot"] = dict(snapshot or {})
            return await archive(session, end_reason=end_reason, snapshot=snapshot,
                                 keep_brief=keep_brief)

        with patch.object(self.hub, "_archive_session", new=spy):
            await self.hub.close_session(self.sid, source="mcp")

        # The archive was handed the snapshot taken BEFORE the cancel's Esc.
        self.assertIn("esc to interrupt", captured["snapshot"]["screen_text"])
        self.assertNotIn("停止后的屏幕", captured["snapshot"]["screen_text"])
        # And that snapshot is the scrollback the row stores (`last_screen` itself is re-read by
        # the ordinary death finalization afterwards, for every engine).
        record = await self.hub.db.get_session_record(self.sid)
        self.assertIn("esc to interrupt", str(record.get("scrollback_text") or ""))
        self.assertNotIn("停止后的屏幕", str(record.get("scrollback_text") or ""))
        self.assertEqual(sess.end_reason, "terminated")

    # ---- 8. a full write queue is bounded and never blocks the kill -------------------------
    async def test_a_full_write_queue_reports_not_sent_without_a_hang(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)
        self.fake.set_write_timeouts(self.sid, 1)

        result = await self.hub.close_session(self.sid, source="mcp")

        cancel = result["doubao_cancel"]
        self.assertEqual(cancel["state"], "not_sent")
        self.assertEqual(cancel["evidence"], "write_refused")
        self.assertLess(cancel["elapsed_ms"], 500)
        # The hub tried to type and the core refused it: nothing reached the PTY, the kill did.
        self.assertEqual(self.written, [])
        self.assertEqual(self.kinds(), ["write", "kill"])
        self.assertEqual(sess.status, "terminated")

    # ---- 9. a writer already typing is waited for, bounded, and never interleaved ----------
    async def test_a_busy_writer_is_waited_for_then_given_up_on(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)
        held = sess.tui_writer.claim("parent_message")

        try:
            result = await self.hub.close_session(self.sid, source="mcp")
        finally:
            held.release()

        cancel = result["doubao_cancel"]
        self.assertEqual(cancel["state"], "not_sent")
        self.assertEqual(cancel["evidence"], "writer_busy")
        self.assertEqual(self.inputs(), [])
        self.assertEqual(self.kinds(), ["kill"])
        self.assertEqual(len(self.fake.kill_calls), 1)

    # ---- 10. a card whose answer is already in flight gets only the footer's Esc ------------
    async def test_an_approval_in_flight_skips_the_card_and_uses_esc(self):
        sess = self.session()
        self.screen(CONFIRM_CARD_WIDE)
        sess.pending_interaction = {"request_id": "req-1", "metadata": {"response_state": "sent"}}
        self.script_esc_stops()

        result = await self.hub.close_session(self.sid, source="mcp")

        self.assertEqual(result["doubao_cancel"]["state"], "stopped")
        self.assertEqual(self.inputs(), ["\x1b"])
        self.assertNotIn("\r", self.inputs())
        self.assertEqual(self.kinds(), ["write", "kill"])

    # ---- 11a. the resume's predecessor kill never types into the TUI -----------------------
    async def test_a_superseded_predecessor_is_never_cancelled(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)

        await self.hub._end_predecessor(self.sid, sess)

        self.assertEqual(self.inputs(), [])
        self.assertEqual(self.kinds(), ["kill"])

    # ---- 11b. a planned stop kills the tree and never types into the TUI -------------------
    async def test_a_shutdown_with_a_busy_turn_sends_no_keys(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)

        await self.hub.archive_all_sessions_on_shutdown(planned=False)

        self.assertEqual(self.inputs(), [])
        self.assertNotIn("write", self.kinds())
        self.assertIn("kill_all", self.fake.calls)
        # The stop archives an interrupted turn; what matters is that it is no longer running.
        self.assertIn(sess.status, ("interrupted", "terminated"))

    # ---- 11c. a session terminated mid-startup never submits its startup text ---------------
    async def test_a_terminated_session_never_submits_its_startup_text(self):
        sess = self.session()
        self.assertTrue(self.hub._tui_startup_session_current(sess), "the control must be live")

        # What `terminate()` writes before the cancel: the startup watcher must stop typing here
        # instead of opening a fresh cloud turn (or waiting for evidence that will never come).
        sess.terminated_by_user = True
        sess.status = "terminated"

        self.assertFalse(self.hub._tui_startup_session_current(sess))

    # ---- 12. a cancellation mid-cancel still kills the live TUI ------------------------------
    async def test_a_cancelled_close_still_kills_the_live_process(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)
        close = asyncio.ensure_future(self.hub.close_session(self.sid, source="mcp"))
        loop = asyncio.get_running_loop()  # the write happens in a worker thread: capture it here

        def on_write(text):
            if text == "\x1b":
                # Whoever asked for the close went away right after the key went out (a desktop
                # window closed, a parent disconnected): the cancellation lands inside the hook.
                loop.call_soon_threadsafe(close.cancel)

        self.on_write = on_write

        with self.assertRaises(asyncio.CancelledError):
            await close

        # The kill ran anyway: a terminated session whose process leaks is never archived or reaped.
        self.assertEqual(len(self.fake.kill_calls), 1)
        state = self.fake.sessions.get(self.sid)
        self.assertTrue(state is None or not state.alive, "the TUI must be dead")
        self.assertTrue(sess.terminated_by_user)
        self.assertEqual(sess.status, "terminated")

    # ---- 13. an already-dead session runs no hook and sends nothing -------------------------
    async def test_a_dead_session_close_runs_no_hook_and_sends_no_keys(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)
        # What the drained death record leaves behind: the object is still listed, its process is not.
        sess._alive = False
        self.assertFalse(sess.is_process_alive())
        cancel_spy = AsyncMock(return_value={"state": "stopped", "keys": ["esc"]})

        with patch.object(self.hub, "_cancel_doubao_turn", new=cancel_spy):
            result = await self.hub.close_session(self.sid, source="mcp")

        self.assertEqual(cancel_spy.await_count, 0)
        self.assertNotIn("doubao_cancel", result)
        self.assertFalse(result["was_alive"])
        self.assertEqual(self.inputs(), [])
        self.assertEqual(self.fake.kill_calls, [])

    # ---- 14. a second close for the same id types no second cancel --------------------------
    async def test_a_reentry_guard_never_types_a_second_cancel(self):
        self.session()
        self.screen(BUSY_SCREEN)
        self.hub._doubao_cancel_inflight.add(self.sid)
        try:
            result = await self.hub.close_session(self.sid, source="console")
        finally:
            self.hub._doubao_cancel_inflight.discard(self.sid)

        cancel = result["doubao_cancel"]
        self.assertEqual(cancel["state"], "not_needed")
        self.assertEqual(cancel["evidence"], "reentry")
        self.assertEqual(self.inputs(), [])
        self.assertEqual(self.kinds(), ["kill"])

    # ---- 15. a refused escalation is never reported as "nothing was sent" --------------------
    async def test_a_refused_escalation_is_never_reported_as_not_sent(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)  # never stops: the primary Esc is sent, then the escalation is tried
        escapes = []

        def on_write(text):
            if text == "\x1b":
                escapes.append(text)
                if len(escapes) == 2:
                    # The core's queue refuses the escalation's key: nothing reaches the PTY.
                    self.fake.set_write_timeouts(self.sid, 1)

        self.on_write = on_write

        result = await self.hub.close_session(self.sid, source="mcp")

        cancel = result["doubao_cancel"]
        # The primary Esc DID go out, so "not_sent" would be a lie: the honest state is the one
        # the first attempt earned (the turn never stopped -> timeout), with this evidence.
        self.assertNotEqual(cancel["state"], "not_sent")
        self.assertEqual(cancel["state"], "timeout")
        self.assertEqual(cancel["evidence"], "escalation_write_refused")
        self.assertEqual(cancel["keys"], ["esc"])
        self.assertEqual(self.inputs(), ["\x1b"])
        self.assertEqual(sess.status, "terminated")

    # ---- 16. a TUI that dies mid-cancel is never reported as a stopped cloud turn -----------
    async def test_a_process_that_dies_mid_cancel_is_reported_as_process_exited(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)

        def on_write(text):
            if text == "\x1b":
                # The client died on its own while the key was in flight: a dead local TUI proves
                # nothing about the cloud turn it started.
                sess._alive = False

        self.on_write = on_write

        result = await self.hub.close_session(self.sid, source="mcp")

        cancel = result["doubao_cancel"]
        self.assertEqual(cancel["state"], "process_exited")
        self.assertEqual(cancel["evidence"], "process_exited")
        self.assertEqual(cancel["keys"], ["esc"])
        self.assertNotEqual(cancel["state"], "stopped")

    # ---- 17. the prompt detector never re-opens a session a close already ended --------------
    async def test_poll_interactions_is_a_noop_once_terminated(self):
        live = self.session("doubao-live")
        self.screen(CONFIRM_CARD_WIDE, "doubao-live")
        # Control: the very same card IS registered while the session is live.
        self.assertIsNotNone(await self.hub.poll_tui_screen_interactions_once(live))
        self.assertEqual(live.status, "waiting_parent")

        sess = self.session()
        self.screen(CONFIRM_CARD_WIDE)
        sess.status = "terminated"
        sess.terminated_by_user = True
        self.assertIsNone(await self.hub.poll_tui_screen_interactions_once(sess))
        # The close's `terminated` stands, and no stale card is left for a parent to answer.
        self.assertEqual(sess.status, "terminated")
        self.assertIsNone(sess.pending_interaction)

    # ---- 18. an in-flight submit gives the writer back so the cancel can go out --------------
    async def test_a_terminate_aborts_an_in_flight_submit_and_still_cancels(self):
        sess = self.session()
        self.screen(BUSY_SCREEN)
        self.script_esc_stops()
        claim = sess.tui_writer.claim("parent_message")
        # The marks a real caller takes before its Enter: the busy row already counts as active,
        # so this screen proves nothing and the wait keeps watching.
        marks = self.hub._tui_submit_marks(sess, BUSY_SCREEN, "doubao", "submit me")
        marks["expected_text"] = "submit me"

        async def in_flight_submit():
            try:
                await claim.wait_turn()
                return await self.hub._confirm_tui_submit(
                    sess, "submit me", "submit me", 0, "doubao", echoed=False, marks=marks,
                )
            finally:
                claim.release()

        submit = asyncio.ensure_future(in_flight_submit())
        # Inside the 15 s evidence window now, holding the session's TuiWriterQueue.
        await asyncio.sleep(0.3)
        self.assertIn(claim, sess.tui_writer._open)
        with patch("session_manager.DOUBAO_CANCEL_CLAIM_TIMEOUT_SEC", 1.0):
            result = await self.hub.close_session(self.sid, source="mcp")
        verdict = await submit

        self.assertEqual(verdict, ("aborted", "session_terminated"))
        cancel = result["doubao_cancel"]
        self.assertEqual(cancel["state"], "stopped")
        self.assertEqual(cancel["keys"], ["esc"])
        self.assertEqual(self.inputs(), ["\x1b"])
        self.assertEqual(self.kinds(), ["write", "kill"])

    # ---- 19. an approval claimed during the guard is never raced by the card action ----------
    async def test_an_approval_claimed_during_the_guard_turns_the_card_action_into_esc(self):
        sess = self.session()
        self.screen(CONFIRM_CARD_WIDE)
        self.script_esc_stops()
        loop = asyncio.get_running_loop()

        def claim_answer():
            sess.pending_interaction = {"request_id": "req-1", "metadata": {"response_state": "sending"}}

        with patch("session_manager.DOUBAO_PROMPT_KEY_GUARD_SEC", 0.2):
            # Half-way through the 400 ms paint guard a responder claims the card's answer.
            loop.call_later(0.1, claim_answer)
            result = await self.hub.close_session(self.sid, source="mcp")

        cancel = result["doubao_cancel"]
        self.assertEqual(cancel["state"], "stopped")
        self.assertEqual(cancel["keys"], ["esc"])
        # No arrow and no Enter ever went out: the card belongs to the answer in flight.
        self.assertEqual(self.inputs(), ["\x1b"])
        self.assertNotIn("\r", self.inputs())


if __name__ == "__main__":
    unittest.main()
