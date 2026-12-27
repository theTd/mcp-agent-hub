"""Long Codex steering must never concatenate drafts or claim transcript growth as delivery."""
import asyncio
import importlib
import json
from pathlib import Path
import tempfile
import textwrap
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fake_terminal_core import FakeTerminal
from session_manager import AgentSession, HubSessionManager, ScreenRead, agy_user_request
from test_session_approvals import APP_MODAL
from transcript_summarizer import sanitize_tui_screen_text


AGY_RULE = "─" * 30
AGY_COMPOSER = f"{AGY_RULE}\n> \n{AGY_RULE}\n  status"
AGY_PERMISSION = """Requesting permission for
git status

Run this command?
> 1. Yes, allow
  2. No, deny"""

# K8: the 80x24 screens Codex 0.172+/0.175+ draw -- a rule, the "› " prompt row, the wrapped rows
# indented two columns, a closing rule, then its status rows (live: codex-a37e1676, codex-e397dd09).
CODEX_RULE = "─" * 80
CODEX_STATUS = [
    "  GPT-6.2-Sol high · E:\\work\\demo · composer",
    "  ← for agents · ? for shortcuts",
]
CODEX_ABOVE = [
    "  Read the parser tests before changing the reader.",
    "  Worked for 12s • 09:41",
]


def codex_draft(text, width=78):
    """The composer rows Codex draws for `text`: "› first line", then 2-space wrapped rows."""
    rows = textwrap.wrap(text, width=width, break_long_words=True, break_on_hyphens=False)
    return ["› " + rows[0]] + ["  " + row for row in rows[1:]]


def codex_framed(draft_rows, *, above=CODEX_ABOVE, footer=CODEX_STATUS, top_rule=True):
    """An 80-col framed Codex screen: transcript above, rule, draft, rule, status rows."""
    rows = list(above)
    if top_rule:
        rows.append(CODEX_RULE)
    rows.extend(draft_rows)
    rows.append(CODEX_RULE)
    rows.extend(footer)
    return "\n".join(rows)


def codex_50_row_screen(continuation=42, above=3):
    """A 50-row framed screen whose draft runs past 40 rows on a 50-row terminal.

    Returns (screen, draft rows): the draft reads "› …", then `continuation` 2-space rows.
    """
    draft = ["› Read every row of the draft before you submit it."] + [
        f"  continuation row {n} of the paste" for n in range(continuation)]
    head = [f"  earlier answer row {n}" for n in range(above)]
    return "\n".join([*head, CODEX_RULE, *draft, CODEX_RULE, *CODEX_STATUS]), draft


class CodexDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="hub-delivery-")
        self.root = Path(self.temp.name)
        profiles = self.root / "profiles.json"
        profiles.write_text('{"profiles":{}}', encoding="utf-8")
        self.fake = FakeTerminal()
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        self.hub.core = self.fake
        await self.hub.start()
        self.sess = AgentSession("codex-delivery", "codex", "Codex", "tui", "Test", str(self.root), "unused", [],
                                 core=self.fake)
        self.sess.engine = "codex"
        self.sess.status = "completed"
        self.sess._loop = asyncio.get_running_loop()
        self.hub.sessions[self.sess.session_id] = self.sess
        self.fake.spawn(self.sess.session_id, ["fixture"])
        self.hub._on_core_tick()
        # The keystrokes the seam's `write` queued, in order (what the old FakePty recorded).
        self.pty_inputs = self.fake.inputs_of(self.sess.session_id)
        self.screen = "› \n\n  ? for shortcuts"
        self.cursor_x = 0
        # §10: the screen is the core's `screen` reply (the fake's), not a pyte object's display.
        self.sess.read_screen = lambda **kw: ScreenRead(self.screen, self.cursor_x, 0, 120, 36, 0)
        self.path = self.root / "rollout.jsonl"
        self.path.write_text("", encoding="utf-8")
        self.sess.transcript_path = self.path

    async def asyncTearDown(self):
        await self.hub.archive_all_sessions_on_shutdown()
        self.temp.cleanup()

    def append_user(self, text):
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user",
                "content": [{"type": "input_text", "text": text}]}}, ensure_ascii=False) + "\n")

    async def test_exact_native_proof_rejects_growth_old_and_partial_messages(self):
        self.append_user("expected middle END")
        size = self.path.stat().st_size
        self.append_user("expected WRONG END")
        with self.path.open("a") as f:
            f.write('{"type":"event_msg","payload":{"type":"token_count"}}\n')
        self.assertFalse(self.hub._probe_transcript_for_user_submit(self.sess, size, "expected", "END",
                                                                  expected_text="expected middle END"))
        self.append_user("expected middle END")
        self.assertTrue(self.hub._probe_transcript_for_user_submit(self.sess, size, "", "",
                                                                 expected_text="expected middle END"))

    async def test_one_enter_and_exact_multiline_proof(self):
        text = "Long canary 中文\n" + "ordinary prose with spaces " * 100 + "END"
        def write(data):
            self.pty_inputs.append(data)
            if data == "\r": self.append_user(text)
            return True
        with patch.object(self.sess, "write_input", write), patch.object(self.hub, "_await_typed_text_settled",
                AsyncMock(return_value=("› draft", True, True, 1))):
            result = await self.hub._submit_text_to_tui(self.sess, text, "\r")
        self.assertTrue(result["ok"])
        self.assertEqual(self.pty_inputs, ["\x1b[200~" + text + "\x1b[201~", "\r"])
        self.assertIsNone(self.sess._tui_draft_pending)

    async def test_unsettled_text_never_presses_enter_and_blocks_next_send(self):
        with patch.object(self.hub, "_await_typed_text_settled", AsyncMock(return_value=("› bad", True, False, 10))):
            result = await self.hub._submit_text_to_tui(self.sess, "long original message", "\r")
        self.assertFalse(result["ok"])
        self.assertEqual(result["attempts"], 0)
        self.assertNotIn("\r", self.pty_inputs)
        self.assertTrue(Path(result["diagnostic_path"]).exists())
        before = list(self.pty_inputs)
        response = await self.hub.deliver_parent_message(self.sess.session_id, "do not concatenate")
        self.assertFalse(response["delivered"])
        self.assertEqual(response["reason"], "input_recovery_required")
        self.assertIn("clear_input=true", response["recovery_hint"])
        self.assertEqual(self.pty_inputs, before)
        # Mid-turn clear_input is refused, so the hint must not send the parent there first
        # (codex-624fde89: the parent was left with no way forward).
        self.sess.status = "running"
        response = await self.hub.deliver_parent_message(self.sess.session_id, "STOP")
        self.assertEqual(response["reason"], "input_recovery_required")
        self.assertIn("has not read it", response["recovery_hint"])
        self.assertIn("only between turns", response["recovery_hint"])
        self.assertIn("terminate_subagent", response["recovery_hint"])
        self.assertEqual(self.pty_inputs, before)

    async def test_a_queued_live_message_says_it_has_not_been_read(self):
        with patch.object(self.hub, "_submit_queued_live_text", AsyncMock()):
            response = await self.hub.deliver_parent_message(self.sess.session_id, "a steer")
        self.assertIsNone(response["delivered"])
        self.assertEqual(response["injection"], "pending")
        self.assertEqual(response["state"], "queued")
        self.assertIn("not read yet", response["note"])

    async def test_unconfirmed_has_no_retry_even_when_composer_clears(self):
        with patch.object(self.hub, "_await_typed_text_settled", AsyncMock(return_value=(self.screen, True, True, 1))), \
             patch("session_manager.TUI_SUBMIT_EVIDENCE_SEC", .02):
            result = await self.hub._submit_text_to_tui(self.sess, "unconfirmed canary", "\r")
        self.assertIsNone(result["ok"])
        self.assertEqual(self.pty_inputs.count("\r"), 1)
        self.append_user("unconfirmed canary")
        self.assertTrue(self.hub._reconcile_codex_submit(self.sess))

    async def test_existing_draft_and_empty_message_never_write(self):
        self.screen = "› leftover text\n\n  ? for shortcuts"
        result = await self.hub._submit_text_to_tui(self.sess, "another message", "\r")
        self.assertEqual(result["reason"], "input_recovery_required")
        self.sess.last_injection = {"ok": False, "reason": "previous_failure"}
        result = await self.hub.deliver_parent_message(self.sess.session_id, "", press_enter=False)
        self.assertEqual(result["reason"], "empty_text")
        self.assertFalse(self.pty_inputs)

    async def test_clear_is_guarded_and_confirmed_without_submitting_draft(self):
        result = await self.hub._clear_tui_draft(self.sess)
        self.assertEqual(result["reason"], "input_already_empty")
        self.screen = "› 1. Fix it\n\n  ? for shortcuts"
        self.sess._tui_draft_pending = {"reason": "failure"}
        self.sess.status = "running"
        with self.assertRaises(ValueError): await self.hub._clear_tui_draft(self.sess)
        self.assertFalse(self.pty_inputs)
        self.sess.status = "completed"
        def write(data):
            self.pty_inputs.append(data)
            self.screen = "› \n\n  ? for shortcuts"
            return True
        with patch.object(self.sess, "write_input", write):
            result = await self.hub.deliver_parent_message(self.sess.session_id, "", clear_input=True)
        self.assertTrue(result["input_cleared"])
        self.assertEqual(self.pty_inputs, ["\x03"])
        self.assertIsNone(self.sess._tui_draft_pending)

    async def test_request_report_never_uses_another_injection(self):
        with patch("session_manager.HubSessionManager", return_value=self.hub):
            server = importlib.import_module("server")
        self.sess.last_injection = {"submit_id": "first", "ok": False}
        self.sess.last_injection = {"submit_id": "second", "pending": True}
        self.assertFalse(server._injection_report(self.sess, submit_id="first")["last_injection"]["ok"])
        self.assertIsNone(server._injection_report(self.sess, submit_id="")["last_injection"])
        self.assertIsNone(server._injection_report(self.sess, submit_id="missing")["last_injection"])

    def test_split_conpty_paste_placeholder_counts_literal_prefix(self):
        self.assertTrue(self.hub._tui_paste_placeholder_holds("codex", "literal prefix [Pasted Content 2000 chars]", 2015))

    async def test_repeated_tail_never_counts_as_complete_paste(self):
        text = "Repeated tail. " * 50
        self.screen = "› Repeated tail.\n\n  ? for shortcuts"
        loop = asyncio.get_running_loop()
        update = loop.call_later(.08, lambda: setattr(self, "screen", "› " + text.strip() + "\n\n  ? for shortcuts"))
        started = loop.time()
        try:
            with patch("session_manager.TUI_TYPE_SETTLE_SEC", .02), patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .01):
                result = await self.hub._await_typed_text_settled(self.sess, "codex", text[:30], text[-30:],
                                                               typed_len=len(text), expected_text=text)
            self.assertTrue(result[2])
            self.assertGreaterEqual(loop.time() - started, .08)
        finally:
            update.cancel()

    LONG = ("One follow-up, no game and no code change. The record says a call returned state, "
            "but no file holds that call or its answer. Write the raw file with each command and "
            "its full return, then add one line under the table. Report in under 5 lines.")

    def test_scrolled_composer_showing_the_end_counts_as_whole(self):
        # 80x24 shape: the top rows scrolled out of the composer, an arrow marks them.
        visible = self.LONG[self.LONG.index("but no file"):]
        line = visible[:60] + "   ↑ " + visible[60:]
        self.assertTrue(self.hub._codex_composer_shows_whole(line, self.LONG))
        self.assertTrue(self.hub._codex_composer_shows_whole(self.LONG, self.LONG))
        # A scrolled view whose end is not the text's end (still growing) never counts.
        middle = self.LONG[self.LONG.index("but no file"):self.LONG.index("then add")]
        self.assertFalse(self.hub._codex_composer_shows_whole(middle[:40] + " ↑ " + middle[40:], self.LONG))
        # Without the arrow a bare suffix is a partial draft, not a scrolled one.
        self.assertFalse(self.hub._codex_composer_shows_whole(visible, self.LONG))
        # Too little visible text is not trusted.
        self.assertFalse(self.hub._codex_composer_shows_whole("↑ " + self.LONG[-20:], self.LONG))

    def test_scroll_mark_flush_against_a_full_row_counts(self):
        # Live (live-codex-scrolled-paste): a full top row ends "…without changing↑", no space before the mark.
        visible = self.LONG[self.LONG.index("but no file"):]
        cut = visible.rindex(" ", 0, 60)  # the top row ends on a word, the mark right after it
        self.assertTrue(self.hub._codex_composer_shows_whole(visible[:cut] + "↑ " + visible[cut + 1:], self.LONG))
        # An arrow inside a word is text, not the mark.
        self.assertFalse(self.hub._codex_composer_shows_whole(visible.replace("file", "fi↑le", 1), self.LONG))

    STOP = ("STOP — do not start another run. Reply now with what you measured so far "
            "and where the raw files are.")

    def test_an_em_dash_the_composer_does_not_draw_still_counts_as_whole(self):
        # codex-624fde89 (2026-11-16): the composer drew the typed em dash as nothing, the exact
        # match never held, so Enter was never pressed and the steer sat in the composer.
        shown = self.STOP.replace("—", "")
        self.assertTrue(self.hub._codex_composer_shows_whole(shown, self.STOP))
        self.assertTrue(self.hub._codex_composer_shows_whole(self.STOP, self.STOP))
        # A draft still arriving is never whole, dash or no dash.
        self.assertFalse(self.hub._codex_composer_shows_whole(shown[:-12], self.STOP))
        self.assertFalse(self.hub._codex_composer_shows_whole(self.STOP[:-12], self.STOP))

    async def test_an_em_dash_the_composer_does_not_draw_settles(self):
        self.screen = "› " + self.STOP.replace("—", "") + "\n\n  ? for shortcuts"
        with patch("session_manager.TUI_TYPE_SETTLE_SEC", .02), patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .01):
            result = await self.hub._await_typed_text_settled(self.sess, "codex", self.STOP[:30], self.STOP[-30:],
                                                           typed_len=len(self.STOP), expected_text=self.STOP)
        self.assertTrue(result[2])

    async def test_scrolled_composer_with_a_flush_mark_settles(self):
        visible = self.LONG[self.LONG.index("but no file"):]
        cut = visible.rindex(" ", 0, 60)
        self.screen = "› " + visible[:cut] + "↑\n  " + visible[cut + 1:] + "\n\n  ? for shortcuts"
        with patch("session_manager.TUI_TYPE_SETTLE_SEC", .02), patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .01):
            result = await self.hub._await_typed_text_settled(self.sess, "codex", self.LONG[:30], self.LONG[-30:],
                                                           typed_len=len(self.LONG), expected_text=self.LONG)
        self.assertTrue(result[2])

    async def test_scrolled_composer_settles(self):
        visible = self.LONG[self.LONG.index("but no file"):]
        self.screen = "› " + visible[:60] + "   ↑\n  " + visible[60:] + "\n\n  ? for shortcuts"
        with patch("session_manager.TUI_TYPE_SETTLE_SEC", .02), patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .01):
            result = await self.hub._await_typed_text_settled(self.sess, "codex", self.LONG[:30], self.LONG[-30:],
                                                           typed_len=len(self.LONG), expected_text=self.LONG)
        self.assertTrue(result[2])

    async def test_text_still_growing_at_the_cap_keeps_waiting(self):
        # Send #2 shape: Codex takes the paste in a few words per frame, past the cap.
        loop = asyncio.get_running_loop()
        words = self.LONG.split(" ")
        state = {"n": 1}
        def grow():
            state["n"] += 1
            self.screen = "› " + " ".join(words[:state["n"]]) + "\n\n  ? for shortcuts"
            if state["n"] < len(words):
                handles.append(loop.call_later(.01, grow))
        handles = [loop.call_later(.01, grow)]
        try:
            with patch("session_manager.TUI_TYPE_SETTLE_SEC", .05), patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .005), \
                 patch("session_manager.TUI_TYPE_SETTLE_CAP_SEC", .05), patch("session_manager.TUI_TYPE_STALL_SEC", .2):
                result = await self.hub._await_typed_text_settled(self.sess, "codex", self.LONG[:30], self.LONG[-30:],
                                                               typed_len=len(self.LONG), expected_text=self.LONG)
        finally:
            for h in handles: h.cancel()
        self.assertTrue(result[2])
        self.assertGreater(result[3], .05)

    async def test_stalled_partial_text_gives_up_after_the_stall(self):
        # typed_len=1 keeps the codex length floor (typed_len * .01 s) under the patched cap.
        self.screen = "› " + self.LONG[:80] + "\n\n  ? for shortcuts"
        with patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .005), patch("session_manager.TUI_TYPE_SETTLE_CAP_SEC", .05), \
             patch("session_manager.TUI_TYPE_STALL_SEC", .1), patch("session_manager.TUI_TYPE_SETTLE_HARD_CAP_SEC", 5):
            result = await self.hub._await_typed_text_settled(self.sess, "codex", self.LONG[:30], self.LONG[-30:],
                                                           typed_len=1, expected_text=self.LONG)
        self.assertFalse(result[2])
        self.assertLess(result[3], 1)

    async def test_growth_stops_at_the_hard_cap(self):
        loop = asyncio.get_running_loop()
        state = {"n": 0}
        def churn():
            state["n"] += 1
            self.screen = "› partial " + "x" * (state["n"] % 7) + "\n\n  ? for shortcuts"
            handles.append(loop.call_later(.01, churn))
        handles = [loop.call_later(.01, churn)]
        try:
            with patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .005), patch("session_manager.TUI_TYPE_SETTLE_CAP_SEC", .05), \
                 patch("session_manager.TUI_TYPE_STALL_SEC", 1), patch("session_manager.TUI_TYPE_SETTLE_HARD_CAP_SEC", .3):
                result = await self.hub._await_typed_text_settled(self.sess, "codex", self.LONG[:30], self.LONG[-30:],
                                                               typed_len=1, expected_text=self.LONG)
        finally:
            for h in handles: h.cancel()
        self.assertFalse(result[2])
        self.assertLess(result[3], 1)

    def test_placeholder_is_empty_only_with_native_cursor_at_start(self):
        self.cursor_x = 2
        self.assertTrue(self.hub._codex_composer_empty(self.sess, "Ask Codex to do anything"))
        self.cursor_x = 26
        self.assertFalse(self.hub._codex_composer_empty(self.sess, "Ask Codex to do anything"))

    async def test_failure_event_does_not_mutate_native_terminal(self):
        # The terminal the seam would read: a failure record must not write to it.
        before = self.fake.session(self.sess.session_id).ring
        await self.hub._record_tui_injection(self.sess, {"ok": False, "reason": "unsettled", "attempts": 0})
        self.assertEqual(self.fake.session(self.sess.session_id).ring, before)
        self.assertTrue(any(e["type"] == "input_delivery" for e in self.hub.get_worker_events(self.sess.session_id)))

    async def test_draft_only_write_does_not_start_a_turn(self):
        result = await self.hub.deliver_parent_message(self.sess.session_id, "draft only", press_enter=False)
        self.assertTrue(result["pty_written"])
        self.assertEqual(self.sess.status, "completed")
        self.assertEqual(self.sess.last_injection["attempts"], 0)
        self.assertEqual(result["submit_id"], self.sess.last_injection["submit_id"])

    async def test_missing_native_transcript_never_types_or_claims_old_message(self):
        self.sess.transcript_path = None
        result = await self.hub._submit_text_to_tui(self.sess, "canary", "\r")
        self.assertEqual(result["reason"], "native_transcript_unavailable")
        self.assertFalse(result["ok"])
        self.assertFalse(self.pty_inputs)

    async def test_five_engines_confirm_from_native_records_without_reading_screen(self):
        text = "Native exact message 中文"
        records = {
            "codex": {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"text": text}]}},
            "claude": {"type": "user", "message": {"content": [{"type": "text", "text": text}]}},
            "omp": {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": text}]}},
            "kimi": {"type": "turn.prompt", "origin": {"kind": "user"}, "input": [{"text": text}]},
            "agy": {"type": "USER_INPUT", "content": text},
        }
        with patch.object(self.sess, "read_screen", side_effect=AssertionError("Screen is not a submit proof")):
            for engine, record in records.items():
                with self.subTest(engine=engine):
                    self.path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
                    result = await self.hub._confirm_tui_submit(self.sess, text[:5], text[-5:], 0, engine,
                                                             marks={"expected_text": text})
                    self.assertEqual(result, ("confirmed", "transcript_user_message"))

    async def test_five_engines_do_not_fall_back_to_screen_or_transcript_growth(self):
        self.path.write_text('{"type":"event_msg","payload":{"type":"token_count"}}\n', encoding="utf-8")
        with patch.object(self.sess, "read_screen", side_effect=AssertionError("Screen must not decide submission")):
            for engine in ("codex", "claude", "omp", "kimi", "agy"):
                with self.subTest(engine=engine):
                    result = await self.hub._confirm_tui_submit(self.sess, "native", "message", 0, engine,
                        deadline=time.time() + .01, marks={"expected_text": "native exact message"})
                    self.assertEqual(result, ("unknown", "unconfirmed"))

    async def test_failed_send_requires_inspection_instead_of_collecting_previous_turn(self):
        with patch("session_manager.HubSessionManager", return_value=self.hub):
            server = importlib.import_module("server")
        self.sess._tui_draft_pending = {"reason": "unsubmitted_draft"}
        self.sess.last_injection = {"submit_id": "old", "ok": True}
        with patch.object(server, "hub", self.hub), patch.object(server, "ensure_profiles_loaded", AsyncMock()):
            result = await server.send_to_subagent(self.sess.session_id, "do not append", wait_seconds=0)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["delivery"]["reason"], "input_recovery_required")
        self.assertFalse(result["delivery"]["delivered"])

    async def test_unregistered_codex_app_approval_blocks_before_write(self):
        self.screen = APP_MODAL
        result = await self.hub._submit_codex_text(self.sess, "canary", "\r")
        self.assertEqual(result["reason"], "blocked_by_dialog")
        self.assertEqual(result["dialog"], "codex_approval_modal")
        self.assertEqual(result["attempts"], 0)
        self.assertEqual(self.pty_inputs, [])

    async def test_app_approval_appearing_during_paste_blocks_enter(self):
        with patch.object(self.hub, "_await_typed_text_settled",
                          AsyncMock(return_value=(APP_MODAL, True, True, .1))):
            result = await self.hub._submit_codex_text(self.sess, "canary", "\r")
        self.assertFalse(result["ok"])
        self.assertEqual(result["attempts"], 0)
        self.assertEqual(self.pty_inputs, ["\x1b[200~canary\x1b[201~"])

    async def test_trust_modal_suppresses_generic_extra_enter(self):
        self.sess.engine = "custom"
        screen = "Trust this folder?\n> 1. Continue\n  2. Back"
        with patch.object(self.hub, "_await_typed_text_settled",
                          AsyncMock(return_value=(self.screen, True, True, .1))), \
             patch.object(self.hub, "_confirm_tui_submit", AsyncMock(return_value=("unknown", "unconfirmed"))):
            self.screen = screen
            result = await self.hub._submit_text_to_tui(self.sess, "canary", "\r")
        self.assertFalse(result["extra_press"])
        self.assertEqual(result["dialog"], "Trust this folder?")
        self.assertEqual(self.pty_inputs, ["canary", "\r"])


class TuiComposerAndDialogTests(unittest.TestCase):
    def test_selector_row_is_not_a_codex_composer_even_at_zero_indent(self):
        for glyph in ("›", ">"):
            screen = f"› History\n  • Answer\n{glyph} 1. Allow\n  2. Allow for this session"
            self.assertIsNone(HubSessionManager._tui_input_line(screen, "codex"))

    def test_numbered_draft_is_the_composer_across_glyph_engines(self):
        for engine, glyph in (("codex", "›"), ("agy", ">"), ("claude", "❯"), ("omp", "❯")):
            draft = f"{glyph} 1. Fix it"
            with self.subTest(engine=engine):
                framed = [AGY_RULE, draft, AGY_RULE] if engine != "codex" else [draft, ""]
                self.assertEqual(HubSessionManager._tui_composer_span(
                    [f"{glyph} earlier task", "  • Answer", *framed, "  status"], engine),
                    ("1. Fix it", 2 if engine == "codex" else 3, 2 if engine == "codex" else 3, 0))
                if engine != "claude":
                    self.assertEqual(HubSessionManager._tui_input_line(draft, engine), "1. Fix it")

    def test_selector_footer_and_work_indicator_are_distinct(self):
        self.assertFalse(HubSessionManager._tui_agent_active(APP_MODAL))
        self.assertTrue(HubSessionManager._tui_agent_active("Working... (esc to cancel)"))
        dialog = HubSessionManager._tui_blocking_dialog
        codex = SimpleNamespace(engine="codex")
        field = "Field 1/2\nenter to submit"
        options = "› 1. Continue\n  2. Cancel\nesc to cancel"
        for screen in (field, options, APP_MODAL):
            self.assertEqual(dialog(screen, codex), "codex_approval_modal")
            self.assertEqual(dialog(screen + "\n› Ask Codex to do anything", codex), "")
            for engine in ("agy", "claude", "omp", "custom"):
                self.assertNotEqual(dialog(screen, SimpleNamespace(engine=engine)), "codex_approval_modal")
        for engine in ("agy", "claude", "omp", "custom"):
            quoted = "The sample footer says enter to submit | esc to cancel"
            self.assertEqual(dialog(quoted, SimpleNamespace(engine=engine)), "")
        for screen in ("› 1. Fix the parser\n  Working... (esc to cancel)",
                       "› 1. Fix the parser\nenter to submit",
                       "› 1. Fix the parser\n\n  2. Back\nesc to cancel",
                       "Allow Codex to use java?"):
            self.assertEqual(dialog(screen, codex), "")

    def test_sanitized_screen_keeps_selected_numbered_option(self):
        screen = "  › 1. Allow   Run the tool and continue\n  › Ask Codex to do anything\n› hi\n> "
        self.assertEqual(sanitize_tui_screen_text(screen, engine="codex"),
                         ["› 1. Allow   Run the tool and continue"])

    def test_agy_wrapped_composer_excludes_background_task_footer(self):
        # agy-4e9f56cb had five visible text rows, two running tasks and an overflow row.
        prompt = [AGY_RULE, "> first row", "  second row", "  third row", "  fourth row", "  fifth row"]
        tasks = ["  ● [03:00:14] first command… running", "  ● [03:00:04] second command… running", "  ↓ 1 more"]
        for footer in ([AGY_RULE] + tasks, tasks + [AGY_RULE]):
            # Extra status rows put the start of the prompt above the ten-row scan window.
            rows = prompt + footer + ["  status", "  hint", "  working"]
            with self.subTest(footer=footer):
                self.assertEqual(HubSessionManager._tui_composer_span(rows, "agy"),
                                 ("first row second row third row fourth row fifth row", 1, 5, 4))
        scrolled = ["  wrapped row"] * 12 + [AGY_RULE] + tasks + ["  status"]
        self.assertEqual(HubSessionManager._tui_composer_span(scrolled, "agy"),
                         (" ".join(["wrapped row"] * 12), 0, 11, 11))

    def test_agy_background_task_exemption_still_rejects_real_history(self):
        for row in ("  ● Edited 1 file", "  ● Ran git status", "  • Answer", "  ✗ Tool failed", "  ⏺ Tool output"):
            with self.subTest(row=row):
                self.assertIsNone(HubSessionManager._tui_input_line(AGY_COMPOSER + "\n" + row, "agy"))

    def test_agy_paste_placeholder_count_and_slack(self):
        holds = HubSessionManager._tui_paste_placeholder_holds
        self.assertTrue(holds("agy", "[Pasted text #1 1320 chars]", 1320))
        self.assertTrue(holds("agy", "[Pasted text #1 1320 chars]", 1336))
        self.assertFalse(holds("agy", "[Pasted text #1 1320 chars]", 1337))
        self.assertTrue(holds("agy", "[Pasted text #1 +20 lines]", 1320))


class CodexRuleFramedComposerTests(unittest.TestCase):
    """K8: Codex 0.172+/0.175+ draw the composer between two rules (live: codex-a37e1676)."""

    STEER = ("Read the failing composer test before touching the parser, then make the rule framed "
             "screen yield the whole draft with its wrapped rows instead of a single prompt row.")
    TALL = (
        "Keep this checkpoint on one page, and read every row of the composer frame before you "
        "answer. 1) Write down which row is the prompt, which rows are the wrapped draft and which "
        "row closes the frame, then name the exact text the parser returned. 2) Confirm that a blank "
        "row inside the draft never ends the frame, because a paste with paragraphs has to survive "
        "the round trip unchanged and a truncated draft would be submitted too early. 3) Confirm "
        "that a two space bullet inside the draft is draft text, while a column zero bullet ends "
        "the scan at once and marks the prompt row above it as submitted history. 4) Report the row "
        "numbers you used, the closing rule you matched and the number of wrapped rows the span "
        "counted. 5) Say plainly what makes the parser give up, and name the fallback it uses then, "
        "so the parent can tell a misread composer from a composer that was never drawn at all."
    )

    def span(self, screen, engine="codex"):
        return HubSessionManager._tui_composer_span(screen.splitlines(), engine)

    def test_a_multi_line_draft_is_read_whole(self):
        draft = codex_draft(self.STEER)
        self.assertGreaterEqual(len(draft), 3)
        span = self.span(codex_framed(draft))
        self.assertIsNotNone(span)
        text, first, last, wrapped = span
        prompt = len(CODEX_ABOVE) + 1  # the rule sits between the transcript and the prompt row
        self.assertEqual((first, last, wrapped), (prompt, prompt + len(draft) - 1, len(draft) - 1))
        self.assertEqual(text, self.STEER)
        self.assertTrue(HubSessionManager._codex_composer_shows_whole(text, self.STEER))

    def test_a_draft_above_the_bottom_scan_window_is_not_a_single_row(self):
        # codex-f6f78d94/codex-e397dd09: the prompt row sits ABOVE the bottom ten rows, so only a
        # span closed by the bottom rule inside them can be the composer.
        draft = codex_draft(self.TALL)
        self.assertGreaterEqual(len(draft), 12)
        above = [f"  earlier answer row {n}" for n in range(8)]
        lines = codex_framed(draft, above=above).splitlines()
        self.assertGreaterEqual(len(lines), 20)
        window = len(lines) - 10
        prompt = len(above) + 1
        self.assertLess(prompt, window, "the live shape needs the prompt above the scan window")
        self.assertGreaterEqual(prompt + len(draft), window)
        self.assertEqual(HubSessionManager._tui_composer_span(lines, "codex"),
                         (self.TALL, prompt, prompt + len(draft) - 1, len(draft) - 1))

    def test_a_draft_that_pushed_the_status_rows_off_the_screen_still_reads_whole(self):
        # codex-e397dd09: twelve draft rows, the closing rule is the LAST row, status rows gone.
        draft = codex_draft(self.TALL)
        self.assertEqual(len(draft), 12)
        above = [f"  earlier answer row {n}" for n in range(6)]
        lines = codex_framed(draft, above=above, footer=[]).splitlines()
        self.assertEqual(lines[-1], CODEX_RULE)
        span = HubSessionManager._tui_composer_span(lines, "codex")
        self.assertEqual(span[1:], (7, 7 + len(draft) - 1, len(draft) - 1))

    def test_internal_blank_rows_and_a_flush_scroll_mark_do_not_truncate(self):
        # A multi-paragraph paste (codex-e397dd09 drew blank rows inside the frame) with the
        # scrolled-composer arrow flush against a full top row.
        first = ("› Here is the checklist, and the next word is exactly multi-open").ljust(79) + "↑"
        self.assertEqual(len(first), 80)
        rows = [first, "  - open the frame and count its rows", "", "  - keep the blank rows", "",
                "  Proceed!"]
        lines = [*CODEX_ABOVE, CODEX_RULE, *rows, CODEX_RULE, *CODEX_STATUS]
        span = HubSessionManager._tui_composer_span(lines, "codex")
        self.assertIsNotNone(span)
        text, first_row, last_row, wrapped = span
        self.assertEqual((first_row, last_row, wrapped), (3, 3 + len(rows) - 1, len(rows) - 1))
        self.assertTrue(text.endswith("Proceed!"), text)
        expected = ("Here is the checklist, and the next word is exactly multi-open "
                    "- open the frame and count its rows - keep the blank rows Proceed!")
        self.assertTrue(HubSessionManager._codex_composer_shows_whole(text, expected))

    def test_two_space_bullets_inside_the_frame_are_draft_text(self):
        rows = ["› Fix the two findings below, in order.",
                "  • first: the frame reader stops at a blank row",
                "  • second: a two space bullet ends the scan",
                "  Then report back in one line."]
        span = self.span(codex_framed(rows))
        self.assertEqual(span, (" ".join(["Fix the two findings below, in order.",
                                          "• first: the frame reader stops at a blank row",
                                          "• second: a two space bullet ends the scan",
                                          "Then report back in one line."]), 3, 6, 3))

    def test_a_column_zero_answer_row_ends_the_frame_as_submitted_history(self):
        # An answer's markdown rule, the submitted "› …" it introduced, and the "• …" answer.
        above = [f"  answer row {n}" for n in range(9)]
        lines = [*above, CODEX_RULE, "› Which function reads the composer?",
                 "• `_tui_wrapped_glyph_composer`, in session_manager.py.",
                 "  It scans upward from the bottom of the screen.",
                 "  Worked for 4s • 09:52", ""]
        # The prompt row is inside the bottom scan window, where a lone "›" row would otherwise
        # be taken for the composer.
        self.assertGreaterEqual(10, len(lines) - 10)
        self.assertIsNone(HubSessionManager._tui_composer_span(lines, "codex"))

    def test_a_numbered_selector_with_a_footer_is_still_not_a_composer(self):
        screen = ("Allow Codex to run this command?\n"
                  "› 1. Yes, proceed\n"
                  "  2. No, and tell Codex what to do differently\n"
                  "enter to submit | esc to cancel")
        self.assertIsNone(HubSessionManager._tui_input_line(screen, "codex"))

    def test_the_pre_0172_blank_terminated_layout_still_reads_whole(self):
        # c1l_screens.txt / live-codex-scrolled-paste: no rules, a blank row under the draft.
        lines = ["  earlier answer row", "", "› " + self.STEER, "  " + self.STEER[:40], "",
                 "  ? for shortcuts"]
        span = HubSessionManager._tui_composer_span(lines, "codex")
        self.assertEqual(span[:2], (" ".join([self.STEER, self.STEER[:40]]), 2))
        self.assertTrue(HubSessionManager._codex_composer_shows_whole(
            span[0], self.STEER + " " + self.STEER[:40]))

    def test_a_growing_draft_missing_its_last_chars_is_never_whole(self):
        rows = codex_draft(self.STEER)
        truncated = [*rows[:-1], rows[-1][:-2]]
        span = self.span(codex_framed(truncated))
        self.assertIsNotNone(span)
        self.assertFalse(HubSessionManager._codex_composer_shows_whole(span[0], self.STEER))
        self.assertFalse(HubSessionManager._codex_composer_shows_whole(span[0], self.STEER + " tail"))

    def test_the_idle_framed_composer_keeps_its_placeholder_and_cursor_rule(self):
        screen = codex_framed(["› Ask Codex to do anything"], above=[])
        self.assertEqual(HubSessionManager._tui_input_line(screen, "codex"), "Ask Codex to do anything")

        def session(cursor_x):
            return SimpleNamespace(read_screen=lambda **kw: ScreenRead(screen, cursor_x, 0, 80, 24, 0))

        self.assertTrue(HubSessionManager._codex_composer_empty(
            session(2), "Ask Codex to do anything"))
        self.assertFalse(HubSessionManager._codex_composer_empty(
            session(26), "Ask Codex to do anything"))

    def test_chrome_rows_skip_a_tall_draft_that_quotes_the_busy_phrases(self):
        draft = codex_draft(self.TALL, width=70)
        draft.append("  Keep going while the status row says Working, and stop when esc to interrupt clears.")
        above = [f"  answer row {n}" for n in range(8)] + ["• Working through the open questions"]
        screen = codex_framed(draft, above=above, footer=["  GPT-6.2-Sol high · E:\\work\\demo"])
        lines = screen.splitlines()
        span = HubSessionManager._tui_composer_span(lines, "codex")
        self.assertEqual(span[1:], (len(above) + 1, len(above) + len(draft), len(draft) - 1))
        rows = [ln.strip() for ln in HubSessionManager._tui_chrome_rows(screen, "codex")]
        self.assertIn("• Working through the open questions", rows)
        # The draft quotes codex's own busy phrase: on the composer's rows it is typed text, so the
        # indicator must not report the engine as busy (readiness/steering would wait forever).
        self.assertIn("esc to interrupt", draft[-1])
        self.assertEqual(HubSessionManager._tui_busy_indicator(screen, "codex"), "")

    def test_a_framed_draft_with_no_closing_rule_never_swallows_the_footer(self):
        # The closing rule never came and a blank row separates the draft's two paragraphs: the span
        # may stop short -- the caller then never sees the whole text and presses no Enter -- but it
        # may not read the rows below the draft as typed text.
        lines = [*CODEX_ABOVE, CODEX_RULE, "› Fix the composer reader today.", "",
                 "  Keep the selector untouched.", "  ? for shortcuts", "  GPT-6.2-Sol high"]
        span = HubSessionManager._tui_composer_span(lines, "codex")
        self.assertIsNotNone(span)
        self.assertEqual(span[0], "Fix the composer reader today.")
        self.assertNotIn("untouched", span[0])
        self.assertNotIn("for shortcuts", span[0])
        self.assertLess(span[2], len(lines) - 1)
        self.assertFalse(HubSessionManager._codex_composer_shows_whole(
            span[0], "Fix the composer reader today. Keep the selector untouched."))

    def test_a_framed_draft_that_fills_the_screen_reads_to_the_last_row(self):
        # The closing rule itself scrolled below the last row: every row down to the bottom is
        # wrapped draft text, so the span covers them all.
        rows = ["› Fix the composer reader today."] + [
            f"  wrapped draft row {n} with words" for n in range(4)]
        lines = [*CODEX_ABOVE, CODEX_RULE, *rows]
        span = HubSessionManager._tui_composer_span(lines, "codex")
        self.assertEqual(span[1:], (3, 3 + len(rows) - 1, len(rows) - 1))

    def test_a_draft_of_42_continuation_rows_reads_whole_on_a_50_row_viewport(self):
        # F3: the scan runs to the end of the viewport, not to an arbitrary 40-row cap, so a long
        # paste on a 50-row terminal (42 continuation rows) still finds its closing rule.
        screen, rows = codex_50_row_screen()
        lines = screen.splitlines()
        self.assertEqual(len(lines), 50)
        span = HubSessionManager._tui_composer_span(lines, "codex")
        self.assertIsNotNone(span)
        self.assertEqual(span[1:], (4, 4 + len(rows) - 1, len(rows) - 1))
        self.assertTrue(span[0].startswith("Read every row of the draft before you submit it."))
        self.assertTrue(span[0].endswith("continuation row 41 of the paste"))
        self.assertTrue(HubSessionManager._codex_composer_shows_whole(
            span[0], " ".join(row[2:] if row.startswith("› ") else row.strip() for row in rows)))

    def test_a_history_block_under_its_closing_rule_is_never_the_composer(self):
        # F1: "rule / › Previous question / rows / rule / • Answer / Worked for 4s" is a submitted
        # turn. Taking its prompt row for the composer would let clear_input send that turn Ctrl+C.
        lines = [*CODEX_ABOVE, CODEX_RULE, "› Where does the frame reader start?",
                 "  It walks up from the bottom of the screen and stops",
                 "  at the closing rule of the frame, then joins the",
                 "  wrapped rows of the text into one line.",
                 CODEX_RULE, "• `_tui_wrapped_glyph_composer` reads it.",
                 "  Worked for 4s • 09:41"]
        self.assertIsNone(HubSessionManager._tui_composer_span(lines, "codex"))
        self.assertIsNone(HubSessionManager._tui_input_line("\n".join(lines), "codex"))

    def test_an_unindented_row_inside_the_frame_is_not_a_draft(self):
        # F1: a row closer to column 0 than the draft's text means this is no codex draft frame, so
        # the frame never closes on it. Under an opening rule that row is the answer of a turn the
        # rule framed, and at row 0 the layout is one this parser does not know: neither may fall back
        # to the single prompt row, because _clear_tui_draft would take that submitted "› …" for a
        # live draft and send it Ctrl+C. Only the legacy shapes keep their old single-row reading.
        for rule_above in (True, False):
            with self.subTest(rule_above=rule_above):
                body = ["› Fix the reader today.", "a column zero row", CODEX_RULE, *CODEX_STATUS]
                lines = ([*CODEX_ABOVE, CODEX_RULE] if rule_above else []) + body
                self.assertIsNone(HubSessionManager._tui_composer_span(lines, "codex"))
                self.assertIsNone(HubSessionManager._tui_input_line("\n".join(lines), "codex"))

    def test_a_numbered_selector_rule_between_options_and_footer_is_not_a_composer(self):
        # F1: codex draws a rule (and sometimes a blank row) between the selector's options and its
        # footer, so the option block must be read through them ("› 1. Yes" is not a composer).
        for tail in (["esc to cancel"],
                     ["enter to submit | esc to cancel"],
                     ["", CODEX_RULE, "esc to cancel"]):
            with self.subTest(tail=tail):
                screen = "\n".join([
                    "Allow Codex to run this command?",
                    CODEX_RULE,
                    "› 1. Yes, proceed",
                    "  2. No, and tell Codex what to do differently",
                    CODEX_RULE,
                    *tail,
                ])
                self.assertIsNone(HubSessionManager._tui_input_line(screen, "codex"))

    def test_a_pasted_divider_inside_the_draft_does_not_close_the_frame(self):
        # F2: "  ──────── divider label" is a divider the paste carried (indented, text after the
        # glyphs). Only a column-0 row of nothing but rule glyphs is the frame's own border.
        rows = ["› Check this before you answer.",
                "  ──────── divider label",
                "  next line"]
        lines = [*CODEX_ABOVE, CODEX_RULE, *rows, CODEX_RULE, *CODEX_STATUS]
        self.assertTrue(HubSessionManager._tui_codex_rule_row(CODEX_RULE))
        self.assertFalse(HubSessionManager._tui_codex_rule_row("  " + CODEX_RULE))
        self.assertFalse(HubSessionManager._tui_codex_rule_row(rows[1]))
        self.assertEqual(HubSessionManager._tui_composer_span(lines, "codex"),
                         ("Check this before you answer. ──────── divider label next line", 3, 5, 2))

    def test_an_unclosed_overflow_keeps_both_paragraphs(self):
        # F3: the closing rule scrolled below the last row and the paste carries a real paragraph
        # break: its blank row is text, and the legacy "blank" terminator would cut the draft there.
        rows = ["› Draft the reply in two paragraphs.",
                "", "  First paragraph row, then its break.", "",
                "  Second paragraph row down to the last line."]
        lines = [*CODEX_ABOVE, CODEX_RULE, *rows]
        span = HubSessionManager._tui_composer_span(lines, "codex")
        self.assertIsNotNone(span)
        self.assertEqual(span[0], "Draft the reply in two paragraphs. First paragraph row, then its "
                                  "break. Second paragraph row down to the last line.")
        self.assertEqual(span[1:], (3, 3 + len(rows) - 1, len(rows) - 1))

    def test_an_unclosed_frame_never_absorbs_the_status_rows(self):
        # F3: the closing rule never came and the rows under the draft are codex's own status rows.
        # Reading them as typed text would submit the draft plus the status bar.
        lines = [*CODEX_ABOVE, CODEX_RULE, "› Draft one line.",
                 "  second paragraph row", "  third row of the draft",
                 "  GPT-6.2-Sol high", "  ? for shortcuts"]
        span = HubSessionManager._tui_composer_span(lines, "codex")
        self.assertIsNotNone(span)
        self.assertEqual(span[0], "Draft one line.")
        for chrome in ("GPT-", "for shortcuts"):
            self.assertNotIn(chrome, span[0])
        self.assertFalse(HubSessionManager._codex_composer_shows_whole(
            span[0], "Draft one line. second paragraph row third row of the draft"))


class CodexRuleFramedDeliveryTests(unittest.IsolatedAsyncioTestCase):
    """K8: a framed Codex composer settles and submits the whole draft, or never presses Enter."""

    asyncTearDown = CodexDeliveryTests.asyncTearDown
    append_user = CodexDeliveryTests.append_user
    STEER = CodexRuleFramedComposerTests.STEER
    TALL = CodexRuleFramedComposerTests.TALL
    HIDDEN = ("Hidden opening behind the arrow: read the two paragraphs below as one message and "
              "keep their break.\n\n")
    SCROLLED = HIDDEN + (
        "Visible paragraph one says the frame reader returns every row of the draft even though "
        "the head of the paste scrolled out of the composer.\n\n"
        "Visible paragraph two ends with the exact words the parser sees before it presses Enter.")

    @staticmethod
    def settle():
        return patch.multiple("session_manager", TUI_TYPE_SETTLE_SEC=.02, TUI_TYPE_SETTLE_POLL_SEC=.01)

    async def asyncSetUp(self):
        await CodexDeliveryTests.asyncSetUp(self)

    async def submit_with(self, screen, text, *, expect_ok=True):
        def write(data):
            self.pty_inputs.append(data)
            if data == "\r":
                if expect_ok:
                    self.append_user(text)
            else:
                self.screen = screen
            return True

        with patch.object(self.sess, "write_input", write), self.settle():
            return await self.hub._submit_codex_text(self.sess, text, "\r")

    async def test_a_multi_line_framed_draft_settles_and_submits_once(self):
        result = await self.submit_with(codex_framed(codex_draft(self.STEER)), self.STEER)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["reason"], "transcript_user_message")
        self.assertTrue(result["echo_settled"])
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(self.pty_inputs, [f"\x1b[200~{self.STEER}\x1b[201~", "\r"])

    async def test_a_tall_framed_draft_above_the_scan_window_settles(self):
        # 80x24: rule row 8, prompt row 9, twelve wrapped rows, rule row 22, status row 23.
        above = [f"  earlier answer row {n}" for n in range(8)]
        screen = codex_framed(codex_draft(self.TALL), above=above)
        self.assertEqual(len(screen.splitlines()), 24)
        result = await self.submit_with(screen, self.TALL)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["echo_settled"])
        self.assertEqual(self.pty_inputs, [f"\x1b[200~{self.TALL}\x1b[201~", "\r"])

    @staticmethod
    def scrolled_screen(text, hidden_len, clip=77):
        """The framed screen of a scrolled paste: nothing before `hidden_len` ever reached the screen.

        `clip` fills the prompt row (80 columns), so the arrow sits flush against its last character
        as in the live capture live-codex-scrolled-paste.
        """
        first, second = text[hidden_len:].split("\n\n")
        rows = ["› " + first[:clip] + "↑", "  " + first[clip:], "", "  " + second]
        return "\n".join([*CODEX_ABOVE, CODEX_RULE, *rows, CODEX_RULE, *CODEX_STATUS])

    async def test_a_scrolled_multi_paragraph_paste_settles_and_presses_enter(self):
        # F5: a longer multi-paragraph message whose head is hidden above the arrow, with real "\n\n"
        # breaks. Only the clipped suffix is on screen, so the exact echo never holds and Enter must
        # come from _codex_composer_shows_whole's arrow path.
        self.assertIn("\n\n", self.SCROLLED)
        screen = self.scrolled_screen(self.SCROLLED, len(self.HIDDEN))
        self.assertEqual(len(screen.splitlines()[3]), 80)
        self.assertTrue(screen.splitlines()[3].endswith("↑"))
        span = HubSessionManager._tui_composer_span(screen.splitlines(), "codex")
        self.assertNotIn("Hidden opening", span[0])
        self.assertNotEqual(span[0], self.SCROLLED)
        self.assertFalse(HubSessionManager._codex_composer_shows_whole(span[0], self.HIDDEN))
        self.assertTrue(HubSessionManager._codex_composer_shows_whole(span[0], self.SCROLLED))
        result = await self.submit_with(screen, self.SCROLLED)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["reason"], "transcript_user_message")
        self.assertTrue(result["echo_settled"])
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(self.pty_inputs, [f"\x1b[200~{self.SCROLLED}\x1b[201~", "\r"])

    async def test_a_scrolled_draft_missing_its_suffix_never_gets_an_enter(self):
        # F5 companion: the same scrolled shape, still growing -- its last words have not arrived, so
        # the visible rows are not the text's end and no Enter may be pressed.
        screen = self.scrolled_screen(self.SCROLLED, len(self.HIDDEN))
        growing = screen.replace("before it presses Enter.", "before it presses")
        self.assertNotEqual(growing, screen)
        with patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .005), \
             patch("session_manager.TUI_TYPE_SETTLE_CAP_SEC", .05), \
             patch("session_manager.TUI_TYPE_STALL_SEC", .1), \
             patch("session_manager.TUI_TYPE_SETTLE_HARD_CAP_SEC", 5):
            result = await self.submit_with(growing, self.SCROLLED, expect_ok=False)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "typed_text_not_settled")
        self.assertEqual(result["attempts"], 0)
        self.assertEqual(self.pty_inputs, [f"\x1b[200~{self.SCROLLED}\x1b[201~"])

    async def test_a_draft_holding_a_pasted_divider_settles(self):
        rows = ["› Check this before you answer.",
                "  ──────── divider label",
                "  next line"]
        expected = "Check this before you answer. ──────── divider label next line"
        result = await self.submit_with(codex_framed(rows), expected)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["echo_settled"])

    async def test_a_history_block_is_never_the_clear_target(self):
        # F1: the "› …" row of a submitted turn is not a composer, so clear_input must refuse to send
        # Ctrl+C into it instead of wiping a question the worker already answered.
        lines = [*CODEX_ABOVE, CODEX_RULE, "› Where does the frame reader start?",
                 "  It walks up from the bottom of the screen and stops",
                 "  at the closing rule of the frame, then joins the",
                 "  wrapped rows of the text into one line.",
                 CODEX_RULE, "• `_tui_wrapped_glyph_composer` reads it.",
                 "  Worked for 4s • 09:41"]
        self.screen = "\n".join(lines)
        with self.assertRaises(ValueError):
            await self.hub._clear_tui_draft(self.sess)
        self.assertEqual(self.pty_inputs, [])

    async def test_a_scrolled_draft_beyond_the_bottom_rows_settles(self):
        # F3: a 50-row terminal keeps the whole frame; the prompt row sits above the bottom ten rows.
        screen, rows = codex_50_row_screen()
        self.assertEqual(len(screen.splitlines()), 50)
        expected = " ".join(row[2:] if row.startswith("› ") else row.strip() for row in rows)
        result = await self.submit_with(screen, expected)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["echo_settled"])
        self.assertEqual(self.pty_inputs, [f"\x1b[200~{expected}\x1b[201~", "\r"])

    async def test_two_space_bullets_inside_the_frame_settle(self):
        rows = ["› Fix the two findings below, in order.",
                "  • first: the frame reader stops at a blank row",
                "  • second: a two space bullet ends the scan",
                "  Then report back in one line."]
        expected = " ".join(row[2:] if row.startswith("› ") else row.strip() for row in rows)
        result = await self.submit_with(codex_framed(rows), expected)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["echo_settled"])

    async def test_a_partial_framed_draft_never_gets_an_enter(self):
        rows = codex_draft(self.STEER)
        self.screen = "› \n\n  ? for shortcuts"
        with patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .005), \
             patch("session_manager.TUI_TYPE_SETTLE_CAP_SEC", .05), \
             patch("session_manager.TUI_TYPE_STALL_SEC", .1), \
             patch("session_manager.TUI_TYPE_SETTLE_HARD_CAP_SEC", 5):
            result = await self.submit_with(codex_framed([*rows[:-1], rows[-1][:-2]]), self.STEER,
                                            expect_ok=False)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "typed_text_not_settled")
        self.assertEqual(self.pty_inputs, [f"\x1b[200~{self.STEER}\x1b[201~"])

    async def test_a_framed_draft_already_in_the_composer_requires_recovery(self):
        self.screen = codex_framed(codex_draft(self.STEER))
        result = await self.hub._submit_codex_text(self.sess, "another message", "\r")
        self.assertEqual(result["reason"], "input_recovery_required")
        self.assertEqual(self.pty_inputs, [])

    async def test_a_missing_composer_keeps_the_screen_as_evidence(self):
        self.screen = "plain output\nnothing else here"
        result = await self.hub._submit_codex_text(self.sess, "hello", "\r")
        self.assertEqual(result["reason"], "composer_unavailable")
        self.assertTrue(Path(result["diagnostic_path"]).exists())
        self.assertEqual(self.pty_inputs, [])
        # A session object too bare to draw loses only the file, never the send.
        self.assertIsNone(self.hub._capture_submit_diagnostic(
            SimpleNamespace(session_id="bare-fake"), "composer_unavailable"))

    async def test_a_failing_diagnostic_never_turns_into_a_submit_error(self):
        # F4: the capture is best-effort. A core that already closed (read_raw_tail raising) may cost
        # the evidence file, never the reason the caller already knows.
        def tail(_chars):
            raise RuntimeError("core is gone")
        self.sess.read_raw_tail = tail
        self.screen = "plain output\nnothing else here"
        result = await self.hub._submit_codex_text(self.sess, "hello", "\r")
        self.assertEqual(result["reason"], "composer_unavailable")
        self.assertFalse(result["ok"])
        self.assertIsNone(result["diagnostic_path"])
        self.assertEqual(self.pty_inputs, [])

    async def test_a_short_divider_below_the_selector_options_is_never_the_composer(self):
        # F1 (R2): the divider between the numbered options and "esc to cancel" may be the short one
        # ("────", four glyphs, under TUI_RULE_ROW_RE's eight). It must be read as part of the
        # selector: otherwise the option block ends on it, no 1..N block is found and the selector's
        # own "› 1. Yes" row becomes the composer that clear_input sends Ctrl+C to.
        for tail in (["esc to cancel"],
                     ["enter to submit | esc to cancel"],
                     ["", "────", "", "esc to cancel"]):
            with self.subTest(tail=tail):
                self.screen = "\n".join([
                    "Allow Codex to run this command?",
                    "› 1. Yes, proceed",
                    "  2. No, and tell Codex what to do differently",
                    "────",
                    *tail,
                ])
                self.assertIsNone(
                    HubSessionManager._tui_composer_span(self.screen.splitlines(), "codex"))
                self.assertIsNone(HubSessionManager._tui_input_line(self.screen, "codex"))
                with self.assertRaises(ValueError):
                    await self.hub._clear_tui_draft(self.sess)
                self.assertEqual(self.pty_inputs, [])
                self.assertNotIn("\x03", self.pty_inputs)

    async def test_an_unindented_row_inside_a_frame_is_never_the_clear_target(self):
        # F1 (R2): the frame scan stops at a column-0 row that is neither a border nor indented like
        # the draft. When that failed the frame, execution fell through to the single-row fallback and
        # returned the prompt row as a live composer -- under an opening rule, and at viewport row 0
        # (no rule above, no blank terminator below).
        for rule_above in (True, False):
            with self.subTest(rule_above=rule_above):
                body = ["› Fix the reader today.", "a column zero row", CODEX_RULE, *CODEX_STATUS]
                lines = ([*CODEX_ABOVE, CODEX_RULE] if rule_above else []) + body
                self.screen = "\n".join(lines)
                self.assertIsNone(HubSessionManager._tui_composer_span(lines, "codex"))
                with self.assertRaises(ValueError):
                    await self.hub._clear_tui_draft(self.sess)
                self.assertEqual(self.pty_inputs, [])
                self.assertNotIn("\x03", self.pty_inputs)

    async def test_a_draft_line_naming_a_product_is_not_status_chrome(self):
        # F3 (R2): "  Codex should explain this…" is ordinary draft prose. Reading it as codex's model
        # status row rejected the whole unclosed overflow draft, dropping every continuation row.
        rows = ["› Draft the reply in three paragraphs.",
                "  Codex should explain this before it answers.",
                "  Then keep every continuation row of the paste.",
                "  And end with the exact words of this line."]
        expected = " ".join(row[2:] if row.startswith("› ") else row.strip() for row in rows)
        lines = [*CODEX_ABOVE, CODEX_RULE, *rows]
        span = HubSessionManager._tui_composer_span(lines, "codex")
        self.assertIsNotNone(span)
        self.assertEqual(span[0], expected)
        self.assertEqual(span[1:], (3, 3 + len(rows) - 1, len(rows) - 1))
        result = await self.submit_with("\n".join(lines), expected)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["echo_settled"])
        self.assertEqual(self.pty_inputs, [f"\x1b[200~{expected}\x1b[201~", "\r"])

    async def test_a_flush_arrow_on_the_prompt_row_still_proves_the_overflow(self):
        # F3 (R2): codex marks the scrolled-away head with "↑" on its top visible row, which is the
        # prompt row itself, and the mark sits flush when that row is full. The overflow test read
        # only the rows below the prompt row and only took a mark followed by whitespace, so a draft
        # padded with trailing blank rows was rejected and never settled.
        hidden = "Hidden opening behind the arrow, scrolled above the composer.\n\n"
        visible = ("Visible paragraph one says the frame reader keeps every row of the draft even "
                   "though the head of the paste scrolled out of the composer.\n\n"
                   "Visible paragraph two ends with the exact words the parser sees before Enter.")
        first, second = visible.split("\n\n")
        prompt = "› " + first[:77] + "↑"          # 80 columns: the arrow sits flush on the prompt row
        rows = [prompt, "  " + first[77:], "", "  " + second]
        lines = [*CODEX_ABOVE, CODEX_RULE, *rows, ""]
        self.assertEqual(len(prompt), 80)
        span = HubSessionManager._tui_composer_span(lines, "codex")
        self.assertIsNotNone(span)
        self.assertNotIn("Hidden opening", span[0])
        self.assertEqual(span[1:], (3, 3 + len(rows) - 1, len(rows) - 1))
        self.assertTrue(HubSessionManager._codex_composer_shows_whole(span[0], hidden + visible))
        result = await self.submit_with("\n".join(lines), hidden + visible)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["echo_settled"])
        self.assertEqual(self.pty_inputs, [f"\x1b[200~{hidden + visible}\x1b[201~", "\r"])

    async def test_a_gpt_prose_row_is_not_status_chrome(self):
        # F3 (R3): "  GPT-6.2 should explain why the error rate is high" opens with a model name but is
        # prose, not codex's model line: reading it as chrome dropped the whole unclosed overflow.
        rows = ["› Draft the reply in three paragraphs.",
                "  GPT-6.2 should explain why the error rate is high",
                "  Then keep every continuation row of the paste.",
                "  And end with the exact words of this line."]
        expected = " ".join(row[2:] if row.startswith("› ") else row.strip() for row in rows)
        lines = [*CODEX_ABOVE, CODEX_RULE, *rows]
        span = HubSessionManager._tui_composer_span(lines, "codex")
        self.assertIsNotNone(span)
        self.assertEqual(span[0], expected)
        self.assertEqual(span[1:], (3, 3 + len(rows) - 1, len(rows) - 1))
        result = await self.submit_with("\n".join(lines), expected)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["echo_settled"])
        self.assertEqual(self.pty_inputs, [f"\x1b[200~{expected}\x1b[201~", "\r"])

    async def test_a_flush_arrow_with_two_continuation_rows_still_proves_the_overflow(self):
        # F3 (R3): the arrow already says the head scrolled away, so one or two continuation rows are
        # a real overflow; the blank rows below them are padding, not text.
        hidden = "Hidden opening behind the arrow, scrolled above the composer.\n\n"
        first = ("Visible paragraph one keeps every row of the draft even though the head of the "
                 "paste scrolled out of the composer.")
        second = "Visible paragraph two ends with the exact words before Enter."
        prompt = "› " + first[:77] + "↑"          # 80 columns: the arrow sits flush on the prompt row
        rows = [prompt, "  " + first[77:], "  " + second]
        lines = [*CODEX_ABOVE, CODEX_RULE, *rows, "", ""]
        self.assertEqual(len(prompt), 80)
        span = HubSessionManager._tui_composer_span(lines, "codex")
        self.assertIsNotNone(span)
        self.assertNotIn("Hidden opening", span[0])
        self.assertEqual(span[1:], (3, 3 + len(rows) - 1, len(rows) - 1))
        self.assertTrue(HubSessionManager._codex_composer_shows_whole(span[0], hidden + first + second))
        result = await self.submit_with("\n".join(lines), hidden + first + " " + second)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["echo_settled"])
        self.assertEqual(self.pty_inputs,
                         [f"\x1b[200~{hidden + first + ' ' + second}\x1b[201~", "\r"])


class AgyDeliveryTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = CodexDeliveryTests.asyncTearDown

    async def asyncSetUp(self):
        await CodexDeliveryTests.asyncSetUp(self)
        self.sess.engine = "agy"
        self.sess.status = "running"
        self.sess.turn_open = True
        self.screen = AGY_COMPOSER

    def append_user(self, text, *, wrapped=True):
        if wrapped:
            text = (f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n"
                    "<ADDITIONAL_METADATA>\nThe current local time is: now\n</ADDITIONAL_METADATA>\n"
                    "<USER_SETTINGS_CHANGE>\nAllow session only\n</USER_SETTINGS_CHANGE>")
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "USER_INPUT", "content": text}, ensure_ascii=False) + "\n")

    async def test_full_native_proof_unwraps_and_normalizes_agy_user_records(self):
        expected = "LIVE_STEER_PROBE — test 1–2"
        self.append_user("LIVE_STEER_PROBE  test 12")
        probe = self.hub._probe_transcript_for_user_submit
        self.assertTrue(probe(self.sess, 0, "", "", expected_text=expected))
        size_before = self.path.stat().st_size
        for content in ("LIVE_STEER_PROBE WRONG test 12", "LIVE_STEER_PROBE  test 12 next steer", "—"):
            self.append_user(content)
        self.assertFalse(probe(self.sess, size_before, "", "", expected_text=expected))
        self.assertFalse(probe(self.sess, size_before, "", "", expected_text="–"))
        self.assertFalse(probe(self.sess, 0, "", "", expected_text="The current local time is: now"))
        self.append_user(expected, wrapped=False)
        self.assertTrue(probe(self.sess, size_before, "", "", expected_text=expected))

    async def test_agy_submit_pre_write_guards(self):
        self.sess.pending_interaction = {"request_id": "permission"}
        result = await self.hub._submit_text_to_tui(self.sess, "steer", "\r")
        self.assertEqual((result["reason"], result["attempts"]), ("waiting_for_interaction", 0))
        self.assertFalse(result.get("recovery_required"))
        self.sess.pending_interaction = None
        for screen, reason, dialog in ((AGY_PERMISSION, "blocked_by_dialog", "agy_approval_modal"),
                                       ("Generating...", "composer_unavailable", None)):
            with self.subTest(reason=reason):
                self.screen = screen
                result = await self.hub._submit_text_to_tui(self.sess, "steer", "\r")
                self.assertEqual((result["reason"], result["attempts"], result.get("dialog")), (reason, 0, dialog))
                self.assertFalse(result.get("recovery_required"))
        self.assertEqual(self.pty_inputs, [])

    async def test_queued_agy_message_never_uses_blind_write(self):
        self.screen = AGY_PERMISSION
        self.enterContext(patch("session_manager.AGY_BOX_CALL_WAIT_SEC", .01))
        handle = (await self.hub.wait_inbox.create([self.sess.session_id]))["wait_handle"]
        reply = await self.hub.deliver_parent_message(self.sess.session_id, "do something")
        woke = await self.hub.wait_inbox.wait(handle, 2)
        self.assertEqual(woke["state"], "ask")
        rid = self.sess.pending_interaction["request_id"]
        self.assertEqual(woke["requests"][0]["request_id"], rid)
        await self.hub.clear_pending_interaction(self.sess)
        woke = await self.hub.wait_inbox.wait(handle, 2)
        self.assertEqual(woke["state"], "undelivered")
        self.assertEqual(woke["messages"][0]["message_id"], reply["submit_id"])
        self.assertEqual(woke["messages"][0]["reason"], "blocked_by_dialog")
        self.assertEqual(woke["messages"][0]["interaction"]["request_id"], rid)
        self.assertEqual(self.pty_inputs, [])

    async def test_agy_does_not_press_enter_without_composer_echo(self):
        self.screen += "\n  ● [03:00:14] steer running"
        with patch("session_manager.TUI_TYPE_SETTLE_SEC", .01), \
             patch("session_manager.TUI_TYPE_SETTLE_CAP_SEC", .03), \
             patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .01):
            result = await self.hub._submit_text_to_tui(self.sess, "steer", "\r")
        self.assertEqual((result["reason"], result["attempts"]), ("typed_text_not_settled", 0))
        self.assertFalse(result["echoed"])
        self.assertFalse(result["echo_settled"])
        self.assertTrue(result["recovery_required"])
        self.assertEqual(self.pty_inputs, ["\x1b[200~steer\x1b[201~"])

    async def test_agy_post_paste_dialog_wakes_parent_and_blocks_resend_into_draft(self):
        self.screen = AGY_COMPOSER.replace("> ", "> Auto mode: Task")
        ring = self.fake.session(self.sess.session_id).ring
        handle = (await self.hub.wait_inbox.create([self.sess.session_id]))["wait_handle"]
        with patch.object(self.hub, "_await_typed_text_settled",
                          AsyncMock(return_value=(AGY_PERMISSION, True, True, .1))):
            await self.hub.deliver_parent_message(self.sess.session_id, "steer")
            woke = await self.hub.wait_inbox.wait(handle, 2)
        self.assertEqual(woke["state"], "undelivered")
        self.assertEqual(woke["messages"][0]["reason"], "blocked_by_dialog")
        self.assertIn("Do not resend", woke["messages"][0]["recovery_hint"])
        self.assertNotIn("clear_input", woke["messages"][0]["recovery_hint"])
        self.assertTrue(self.sess.last_injection["recovery_required"])
        self.assertEqual(self.fake.session(self.sess.session_id).ring, ring)
        self.screen = AGY_COMPOSER.replace("> ", "> steer")
        result = await self.hub._submit_text_to_tui(self.sess, "steer", "\r")
        self.assertEqual((result["reason"], result["attempts"]), ("input_recovery_required", 0))
        self.assertFalse(result["ok"])
        self.assertTrue(result["recovery_required"])
        self.assertEqual(self.pty_inputs, ["\x1b[200~steer\x1b[201~"])

    async def test_agy_unclosed_frame_keeps_wrapped_rows_and_drops_the_task_list(self):
        # Minor 1 (R2): an unclosed composer frame is a ONE-ROW span, so the rows below it are the
        # wrapped continuation of the draft -- unless they are the closing rule, the task list (which
        # can repeat the message in a command description) or the status chrome.
        tail = "wrapped tail marker"
        self.screen = "\n".join([
            "  earlier output",
            AGY_RULE,
            "> first row of a long steer",
            f"  {tail}",
            "  ● [03:00:14] steer running",
            "  ↓ 1 more",
        ])
        with patch("session_manager.TUI_TYPE_SETTLE_SEC", .01), \
             patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .01), \
             patch("session_manager.TUI_TYPE_SETTLE_CAP_SEC", .2):
            screen, echoed, settled, _waited = await self.hub._await_typed_text_settled(
                self.sess, "agy", "steer", tail, typed_len=40)
        self.assertEqual(screen, self.screen)
        self.assertTrue(echoed)
        self.assertTrue(settled)
        # The same tail inside a task row under the closing rule is not the composer's echo.
        self.screen = f"{AGY_RULE}\n> \n{AGY_RULE}\n  ● [03:00:14] {tail}"
        with patch("session_manager.TUI_TYPE_SETTLE_SEC", .01), \
             patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .01), \
             patch("session_manager.TUI_TYPE_SETTLE_CAP_SEC", .2):
            _screen, echoed, settled, _waited = await self.hub._await_typed_text_settled(
                self.sess, "agy", "steer", tail, typed_len=40)
        self.assertFalse(echoed)
        self.assertFalse(settled)
        # R3: AGY wraps the draft onto 2-space-indented rows, so a bullet row under the prompt row is
        # a continuation of the typed text (its end is still shown) -- while column-0 history and an
        # indented task row stop the echo.
        self.screen = f"{AGY_RULE}\n> steer the composer and confirm the\n  • final checklist item"
        with patch("session_manager.TUI_TYPE_SETTLE_SEC", .01), \
             patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .01), \
             patch("session_manager.TUI_TYPE_SETTLE_CAP_SEC", .2):
            _screen, echoed, settled, _waited = await self.hub._await_typed_text_settled(
                self.sess, "agy", "steer", "final checklist item", typed_len=40)
        self.assertTrue(echoed)
        self.assertTrue(settled)
        self.assertTrue(HubSessionManager._agy_echo_tail_stop("● Edited 1 file"))
        self.assertTrue(HubSessionManager._agy_echo_tail_stop("  ● [03:00:14] steer running"))

    async def test_agy_partial_echo_is_not_settled(self):
        with patch.object(self.hub, "_await_typed_text_settled",
                          AsyncMock(return_value=(self.screen, True, False, .1))):
            result = await self.hub._submit_text_to_tui(self.sess, "steer", "\r")
        self.assertEqual(result["reason"], "typed_text_not_settled")
        self.assertTrue(result["echoed"])
        self.assertTrue(result["recovery_required"])
        self.assertEqual(self.pty_inputs, ["\x1b[200~steer\x1b[201~"])

    def test_agy_request_keeps_literal_closing_tag_and_ignores_extra_metadata(self):
        content = ("<FIRST_1>ahead</FIRST_1>\r\n<USER_REQUEST>\r\n"
                   "keep </USER_REQUEST>\nthis line\n</USER_REQUEST>\n"
                   "<OTHER>after</OTHER>\n<THIRD_3>after again</THIRD_3>")
        self.assertEqual(agy_user_request(content), "keep </USER_REQUEST>\nthis line")
        plain = "Review this literal block:\n<USER_REQUEST>\nhello\n</USER_REQUEST>"
        self.assertEqual(agy_user_request(plain), plain)

    async def test_agy_enters_only_once_and_confirms_wrapped_transcript(self):
        expected = "LIVE_STEER_PROBE — test 1–2"

        def write(data):
            self.pty_inputs.append(data)
            if data == "\r":
                self.append_user("LIVE_STEER_PROBE  test 12")
            else:
                self.screen = f"{AGY_RULE}\n> LIVE_STEER_PROBE  test 12\n{AGY_RULE}\n  status"
            return True

        with patch.object(self.sess, "write_input", write), patch("session_manager.TUI_TYPE_SETTLE_SEC", .01), \
             patch("session_manager.TUI_TYPE_SETTLE_POLL_SEC", .01):
            result = await self.hub._submit_text_to_tui(self.sess, expected, "\r")
        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "transcript_user_message")
        self.assertEqual(self.pty_inputs, [f"\x1b[200~{expected}\x1b[201~", "\r"])

    async def test_agy_late_proof_removes_only_the_matched_steer_from_done(self):
        self.append_user("second steer")  # history predates both submissions
        handle = (await self.hub.wait_inbox.create([self.sess.session_id]))["wait_handle"]
        with patch.object(self.hub, "_await_typed_text_settled",
                          AsyncMock(return_value=(self.screen, True, True, .1))), \
             patch("session_manager.TUI_SUBMIT_EVIDENCE_SEC", .02):
            for text in ("first steer — now", "second steer"):
                reply = await self.hub.deliver_parent_message(self.sess.session_id, text)
                woke = await self.hub.wait_inbox.wait(handle, 2)
                self.assertEqual(woke["state"], "undelivered")
                self.assertEqual(woke["messages"][0]["message_id"], reply["submit_id"])
                self.assertIn("AGY queues mid-turn messages", woke["messages"][0]["recovery_hint"])
                self.assertFalse(woke["messages"][0]["confirmed_failure"])
                self.assertNotIn("_agy_submit_proof", self.sess.last_injection)
        self.assertEqual(self.pty_inputs.count("\r"), 2)
        self.append_user("first steer  now")
        await self.hub.record_worker_event(self.sess.session_id, {"type": "turn_completed", "content": "Done."})
        done = await self.hub.wait_inbox.wait(handle, 2)
        self.assertEqual(done["state"], "done")
        remaining = done["results"][0]["undelivered_messages"]
        self.assertEqual([m["message_id"] for m in remaining], [reply["submit_id"]])

    async def test_agy_late_attachment_ignores_identical_history_then_checks_appends(self):
        self.append_user("same steer")
        self.sess.transcript_path = None
        handle = (await self.hub.wait_inbox.create([self.sess.session_id]))["wait_handle"]
        with patch.object(self.hub, "_await_typed_text_settled",
                          AsyncMock(return_value=(self.screen, True, True, .1))), \
             patch("session_manager.TUI_SUBMIT_EVIDENCE_SEC", .02):
            reply = await self.hub.deliver_parent_message(self.sess.session_id, "same steer")
            self.assertEqual((await self.hub.wait_inbox.wait(handle, 2))["state"], "undelivered")
        self.sess.transcript_path = self.path
        remaining = self.hub._undelivered_view(self.sess)
        self.assertEqual([item["message_id"] for item in remaining], [reply["submit_id"]])
        self.assertEqual(self.hub._undelivered_view(self.sess), remaining)
        self.append_user("same steer")
        self.assertEqual(self.hub._undelivered_view(self.sess), [])

    async def test_recovery_hints_follow_engine_capabilities(self):
        for engine, words in (("agy", "AGY queues"), ("codex", "Codex holds"), ("omp", "worker's transcript")):
            with self.subTest(engine=engine):
                self.sess.engine = engine
                hint = self.hub._undelivered_recovery_hint(self.sess, {"ok": None, "reason": "unconfirmed"})
                self.assertIn(words, hint)
                if engine == "omp":
                    self.assertNotIn("Codex", hint)
                    self.assertNotIn("AGY", hint)
                hint = self.hub._undelivered_recovery_hint(self.sess, {"ok": False, "recovery_required": True})
                self.assertEqual("clear_input=true" in hint, engine == "codex")


class UndeliveredWakeTests(unittest.IsolatedAsyncioTestCase):
    """Owner decision hub-friction-1116 (undelivered-wake): a live message the worker never read wakes
    wait_url with state=undelivered, leaves it waiting, and is listed in the turn's done result."""

    # The Codex fixture without re-running its tests.
    asyncTearDown = CodexDeliveryTests.asyncTearDown
    append_user = CodexDeliveryTests.append_user

    async def asyncSetUp(self):
        await CodexDeliveryTests.asyncSetUp(self)
        self.sess.status = "running"  # a steer in the middle of a turn
        self.handle = (await self.hub.wait_inbox.create([self.sess.session_id]))["wait_handle"]

    async def test_a_steer_stuck_in_the_composer_wakes_the_wait_and_lands_in_the_result(self):
        with patch.object(self.hub, "_await_typed_text_settled", AsyncMock(return_value=("› STOP", True, False, 10))):
            reply = await self.hub.deliver_parent_message(self.sess.session_id, "STOP now")
            woke = await self.hub.wait_inbox.wait(self.handle, 5)
        self.assertEqual(woke["state"], "undelivered", woke)
        [message] = woke["messages"]
        self.assertEqual(message["message_id"], reply["submit_id"])
        self.assertEqual(message["reason"], "typed_text_not_settled")
        self.assertTrue(message["confirmed_failure"])
        self.assertIn("still in the worker's composer", message["recovery_hint"])
        self.assertIn("terminate_subagent, then resume_subagent", message["recovery_hint"])
        self.assertEqual(self.hub.wait_inbox._row(self.handle)["state"], "waiting")
        self.assertEqual((await self.hub.wait_inbox.wait(self.handle, 0.1))["state"], "waiting")
        await self.hub.record_worker_event(self.sess.session_id, {"type": "turn_completed", "content": "Stopped."})
        done = await self.hub.wait_inbox.wait(self.handle, 1)
        self.assertEqual(done["state"], "done")
        self.assertEqual([m["message_id"] for m in done["results"][0]["undelivered_messages"]], [reply["submit_id"]])
        # The next turn starts clean.
        self.hub.begin_new_turn(self.sess, status="running")
        self.assertEqual(self.sess.undelivered_messages, [])

    async def test_an_unconfirmed_submit_that_lands_later_is_dropped_from_the_result(self):
        with patch.object(self.hub, "_await_typed_text_settled", AsyncMock(return_value=(self.screen, True, True, 1))), \
             patch("session_manager.TUI_SUBMIT_EVIDENCE_SEC", .02):
            result = await self.hub._submit_text_to_tui(self.sess, "queued steer", "\r")
        self.assertIsNone(result["ok"])
        await self.hub._record_tui_injection(self.sess, dict(result, mode="parent_message", submit_id="inj-late"))
        woke = await self.hub.wait_inbox.wait(self.handle, 1)
        self.assertEqual(woke["state"], "undelivered")
        self.assertFalse(woke["messages"][0]["confirmed_failure"])
        self.assertIn("Do not resend", woke["messages"][0]["recovery_hint"])
        self.append_user("queued steer")  # Codex submitted it after its next tool call
        await self.hub.record_worker_event(self.sess.session_id, {"type": "turn_completed", "content": "Done."})
        done = await self.hub.wait_inbox.wait(self.handle, 1)
        self.assertNotIn("undelivered_messages", done["results"][0])
        self.assertIsNone(self.sess._tui_draft_pending)

    async def test_failed_steer_restores_activity_only_if_it_still_owns_it(self):
        with patch("session_manager.HubSessionManager", return_value=self.hub):
            server = importlib.import_module("server")
        for newer in (None, "Running a tool"):
            self.sess.current_activity = "Previous progress"

            async def fail(*args):
                self.assertEqual(self.sess.current_activity, "Steering message from parent: steer")
                if newer:
                    self.sess.current_activity = newer
                return {"ok": False, "reason": "blocked_by_dialog", "attempts": 0}

            with patch.object(server, "hub", self.hub), patch.object(server, "ensure_profiles_loaded", AsyncMock()), \
                 patch.object(self.hub, "_submit_text_to_tui", side_effect=fail):
                reply = await server.send_to_subagent(self.sess.session_id, "steer", wait_seconds=0)
                self.assertEqual(reply["delivery"]["state"], "queued")
                woke = await self.hub.wait_inbox.wait(self.handle, 2)
            self.assertEqual(woke["state"], "undelivered")
            self.assertEqual(self.sess.current_activity, newer or "Previous progress")

    async def test_unchecked_writes_and_startup_text_never_wake(self):
        await self.hub._record_tui_injection(self.sess, dict(self.hub._unchecked_live_result(), submit_id="inj-u"))
        await self.hub._record_tui_injection(self.sess, {"ok": False, "reason": "write_failed", "attempts": 0})
        self.assertEqual((await self.hub.wait_inbox.wait(self.handle, 0.1))["state"], "waiting")
        self.assertEqual(self.sess.undelivered_messages, [])

    async def test_a_group_result_lists_it_from_the_live_session(self):
        await self.hub._record_tui_injection(self.sess, {"ok": False, "reason": "write_failed", "attempts": 0,
                                                         "mode": "parent_message", "submit_id": "inj-g"})
        self.sess.status = "completed"
        self.sess.completion_reported = True
        state = await self.hub._wait_state_snapshot([self.sess.session_id])
        self.assertEqual(state["state"], "done")
        self.assertEqual(state["results"][0]["undelivered_messages"][0]["message_id"], "inj-g")
        json.dumps(state)  # nothing but plain data reaches the parent


class ScreenEchoKeyTests(unittest.TestCase):
    def test_drops_what_terminals_draw_differently_and_keeps_letters(self):
        from session_manager import screen_echo_key
        self.assertEqual(screen_echo_key("a — b… “c” → d×e │"), "abcde")
        self.assertEqual(screen_echo_key("x\u200dy\u0301z"), "xyz")  # zero-width joiner, combining acute
        # Ambiguous-width letters are text, compared as typed; CJK and full-width punctuation too.
        self.assertEqual(screen_echo_key("да αβ"), "даαβ")
        self.assertEqual(screen_echo_key("停止，回复"), "停止，回复")
        # Nothing but such characters: compared as typed, whitespace aside.
        self.assertEqual(screen_echo_key(" → — "), "→—")
        self.assertEqual(screen_echo_key(None), "")


if __name__ == "__main__":
    unittest.main()
