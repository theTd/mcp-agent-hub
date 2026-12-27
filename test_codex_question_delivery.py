"""Synthetic Codex screens, a real writer queue and in-memory v2 answer claims."""
import asyncio
import json
from pathlib import Path
import sqlite3
import textwrap
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import hub_v2_commands as commands
import hub_v2_store
from session_manager import AgentSession, HubSessionManager, ScreenRead, _codex_question_panel
from test_hub_v2_events import assert_command_admitted, memory_backend


WORKING = "• Working (12m 23s • esc to interrupt)\n\n"
QUEUE = "• Queued follow-up inputs\n  ? 1 question\n    shift+← to answer\n\n"
FRAME = "─" * 58
EMPTY = f"{FRAME}\n› \n{FRAME}\n  GPT-6.3 Astra xhigh · fixture"
LIVE = WORKING + QUEUE + EMPTY + "\n  tab to queue message"
QUESTION = "Which test fixture should we use?"
OPTIONS = ["First sample", "Second sample"]
TEXT = ("Keep the test local — use a synthetic fixture.\r\n" + "重复数据，sample. " * 30).strip()
CLEAN = TEXT.replace("\r\n", "\n")
OPEN = "\x1b[1;2D"
DOWN = "\x1b[B"


def panel(selected=1, notes=None, options=True):
    rows = ["Question 1/1 (1 unanswered)", QUESTION, ""]
    if options:
        for i, label in enumerate(OPTIONS + ["None of the above"], 1):
            rows.append(f"{'›' if selected == i else ' '} {i}. {label}")
    if notes is not None:
        rows.append(f"› {notes}")
    if options and notes is not None:
        rows.append("tab or esc to clear notes | enter to submit answer")
    else:
        hint = "tab to add notes | " if options else ""
        rows.append(f"{hint}enter to submit answer | esc to interrupt")
    return "\n".join(rows)


class CodexQuestionDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name, value in dict(TUI_SUBMIT_EVIDENCE_SEC=.12, TUI_SUBMIT_CONFIRM_SEC=.12,
                                TUI_SUBMIT_CONFIRM_POLL_SEC=.005, TUI_TYPE_SETTLE_POLL_SEC=.005,
                                TUI_TYPE_SETTLE_SEC=.01, TUI_TYPE_SETTLE_CAP_SEC=.12).items():
            self.enterContext(patch("session_manager." + name, value))
        self.sql = sqlite3.connect(":memory:")
        self.addCleanup(self.sql.close)
        hub_v2_store.initialize(self.sql)
        hub = self.hub = HubSessionManager.__new__(HubSessionManager)
        session = self.s = AgentSession("s", "codex", "Codex", "tui", "fixture", ".", "unused", [])
        session.engine = "codex"
        session.status = "waiting_parent"
        session.is_process_alive = lambda: True
        session.pending_interaction = self.inter = dict(
            kind="question", request_id="q", prompt=QUESTION, options=OPTIONS,
            source="codex_jsonl_request_user_input", metadata=dict(tool_name="request_user_input_async"))
        session.pending_question_id = "q"
        self.screen = LIVE
        self.keys = []
        session.read_screen = lambda **kw: ScreenRead(self.screen, 2, 0, 120, 36, 0)
        session.write_input = self.write
        hub.sessions = {"s": session}
        hub.pending_questions = {}
        hub.parent_messages = {}
        hub._session_input_frozen = lambda: False
        hub.review_host = SimpleNamespace(parent_answer=AsyncMock())
        hub.approval_reviews = Mock()
        hub.approval_reviews.supports.return_value = hub.approval_reviews.start.return_value = False
        hub._capture_submit_diagnostic = Mock(return_value=None)
        for method in ("_v2_request", "poll_tui_screen_interactions_once", "_add_transcript_message",
                       "persist_session", "record_worker_event", "record_telemetry", "_record_principle_answer"):
            setattr(hub, method, AsyncMock(return_value=None))

        async def command(name, *args):
            return getattr(commands, name)(self.sql, *args)
        hub.db = SimpleNamespace(in_unit=True, v2_command=command)

    def write(self, key):
        self.keys.append(key)
        if key == OPEN:
            self.screen = panel()
        elif key == DOWN:
            self.screen = panel(2 if "› 1." in self.screen else 3)
        elif key.startswith("\x1b[200~"):
            self.screen = panel(3, key[6:-6])
        elif key in ("\r", "1", "2"):
            self.screen = WORKING + EMPTY
        return True

    def claims(self):
        return [json.loads(row[0]) for row in self.sql.execute("SELECT result FROM hub_v2_answer_claims")]

    def categories(self):
        return [call.args[1].get("category") for call in self.hub.record_worker_event.await_args_list]

    async def respond(self, **kwargs):
        return await self.hub.respond_to_interaction("s", request_id="q", **kwargs)

    def assert_pending(self, result):
        self.assertFalse(result["delivered"])
        self.assertFalse(result["ok"])
        self.assertIsNone(result["resolved_request_id"])
        self.assertTrue(result["recovery_hint"])
        self.assertIs(self.s.pending_interaction, self.inter)
        self.assertEqual(self.s.pending_question_id, "q")
        self.assertFalse(self.hub.parent_messages.get("s"))
        self.assertNotIn("delivery_confirmed", self.categories())
        self.assertFalse(any(row["delivered"] for row in self.claims()))

    async def test_working_queued_custom_reply_is_one_settled_paste_in_other(self):
        result = await self.respond(custom_input=TEXT)
        self.assertEqual(self.keys, [OPEN, DOWN, DOWN, f"\x1b[200~{CLEAN}\x1b[201~", "\r"])
        self.assertTrue(result["delivered"])
        self.assertEqual(result["response_state"], "delivered")
        self.assertTrue(self.claims()[0]["delivered"])
        self.assertEqual(self.categories(), ["delivery_confirmed"])
        self.assertIsNone(self.s.pending_interaction)

    async def test_numbered_notes_do_not_become_extra_options(self):
        for text in ("1. Keep fixture A\n2. Skip fixture B", "4. Custom plan"):
            with self.subTest(text=text):
                self.inter = dict(self.inter, request_id=text, metadata=dict(tool_name="request_user_input_async"))
                self.inter.pop("v2_request_id", None)
                self.s.pending_interaction, self.s.pending_question_id = self.inter, text
                self.keys.clear()
                self.screen = LIVE
                result = await self.hub.respond_to_interaction("s", request_id=text, custom_input=text)
                self.assertTrue(result["delivered"])
                self.assertEqual(self.keys, [OPEN, DOWN, DOWN, f"\x1b[200~{text}\x1b[201~", "\r"])

    async def test_existing_numbered_notes_are_a_draft(self):
        self.screen = panel(3, "1. unsaved")
        self.assertEqual(_codex_question_panel(self.screen, self.inter).draft, "1. unsaved")
        self.assert_pending(await self.respond(custom_input="reply"))
        self.assertEqual(self.keys, [])

    async def test_working_queued_option_uses_only_its_digit_after_writer_turn(self):
        blocker = self.hub._tui_writer_queue(self.s).claim("earlier")
        try:
            task = asyncio.create_task(self.respond(option_index=2))
            await asyncio.sleep(.01)
            self.assertEqual(self.keys, [])
        finally:
            blocker.release()
        result = await task
        self.assertTrue(result["delivered"])
        self.assertEqual(self.keys, [OPEN, "2"])
        self.assertEqual(self.claims()[0]["chosen_option_index"], 1)
        self.assertTrue((await self.respond(option_index=2))["idempotent"])
        self.assertEqual(self.keys, [OPEN, "2"])

    async def test_shift_left_ignored_does_not_paste_into_composer(self):
        self.s.write_input = lambda k: self.keys.append(k) or True
        result = await self.respond(custom_input=TEXT)
        self.assert_pending(result)
        self.assertEqual(self.keys, [OPEN])
        self.assertEqual(self.claims(), [])
        self.s.write_input = self.write
        self.assertTrue((await self.respond(option_index=1))["delivered"])

    async def test_stuck_widget_is_unconfirmed_and_retry_does_not_write(self):
        self.s.write_input = lambda key: (self.keys.append(key) or True) if key == "\r" else self.write(key)
        result = await self.respond(custom_input=TEXT)
        self.assert_pending(result)
        self.assertEqual(result["response_state"], "unconfirmed")
        self.assertIn("delivery_unconfirmed", self.categories())
        self.assertEqual(self.claims()[0]["response_state"], "accepted")
        self.assert_pending(await self.respond(custom_input=TEXT))
        self.assertEqual(self.keys.count("\r"), 1)

    async def test_return_to_queued_hint_or_work_spinner_cannot_confirm_a_digit(self):
        self.screen = panel()
        def write(key):
            self.keys.append(key)
            self.screen = LIVE
            return True
        self.s.write_input = write
        result = await self.respond(option_index=2)
        self.assert_pending(result)
        self.assertEqual(self.keys, ["2"])
        self.assertEqual(result["response_state"], "unconfirmed")
        self.assertFalse(self.claims()[0]["delivered"])

    async def test_refused_write_and_missed_echo_release_claim_without_enter(self):
        self.screen = panel()
        self.s.write_input = lambda key: False
        result = await self.respond(option_index=1)
        self.assert_pending(result)
        self.assertFalse(result["pty_written"])
        self.assertEqual(self.claims(), [])
        self.screen = panel(3)
        self.s.write_input = lambda key: self.keys.append(key) or True
        result = await self.respond(custom_input=TEXT)
        self.assert_pending(result)
        self.assertEqual(result["reason"], "typed_text_not_settled")
        self.assertEqual(self.keys, [f"\x1b[200~{CLEAN}\x1b[201~"])
        self.assertEqual(self.claims(), [])

    async def test_late_native_answer_confirms_once_without_a_second_digit(self):
        self.inter["metadata"]["tool_name"] = "request_user_input"
        self.s.transcript_path = str(Path(__file__))
        self.screen = panel()
        self.assert_pending(await self.respond(option_index=1))
        attempt = self.s._codex_question_attempt
        self.assertFalse(attempt.matches_output('{"accepted":true}'))
        self.assertFalse(attempt.matches_output('{"answers":{"q":"Second sample"}}'))
        self.assertTrue(attempt.matches_output('{"answers":{"q":{"answers":["First sample"]}}}'))
        await self.rollout(dict(type="function_call_output", call_id="q",
                                output='{"answers":{"q":{"answers":["First sample"]}}}'))
        self.assertTrue(self.claims()[0]["delivered"])
        self.assertTrue((await self.respond(option_index=1))["delivered"])
        self.assertIsNone(self.s.pending_interaction)
        self.assertEqual(self.keys, ["1"])
        self.assertEqual(self.categories().count("delivery_confirmed"), 1)

    async def test_dirty_composer_and_mismatched_widget_never_receive_keys(self):
        for screen in (LIVE.replace("› ", "› unrelated draft"), panel().replace(QUESTION, "Other?"),
                       panel().replace("2. Second sample", "2. Different"), panel(1, "unsaved"),
                       panel().replace("enter to", "⌃x enter to"), panel().replace("1/1", "1/2"),
                       "Trust this folder?", "", LIVE.replace("1 question", "2 questions")):
            self.screen = screen
            self.assert_pending(await self.respond(option_index=1))
            self.assertFalse(self.keys)
            self.assertEqual(self.claims(), [])

    async def test_replaced_while_typing_does_not_submit(self):
        def replace(key):
            self.write(key)
            if key.startswith("\x1b[200~"):
                self.s.pending_interaction = {"kind": "approval_request", "request_id": "other"}
            return True
        self.s.write_input = replace
        self.assertFalse((await self.respond(custom_input=TEXT))["delivered"])
        self.assertNotIn("\r", self.keys)
        self.assertEqual(self.s.pending_interaction["request_id"], "other")
        self.assertFalse(self.claims())

    async def test_session_replaced_while_waiting_cannot_receive_the_reply(self):
        blocker = self.hub._tui_writer_queue(self.s).claim("earlier")
        task = asyncio.create_task(self.respond(option_index=1))
        try:
            await asyncio.sleep(.01)
            self.hub.sessions["s"] = object()
        finally:
            blocker.release()
        self.assert_pending(await task)
        self.assertEqual(self.keys, [])
        self.assertEqual(self.claims(), [])

    async def test_cancelled_request_before_and_after_digit(self):
        blocker = self.hub._tui_writer_queue(self.s).claim("earlier")
        task = asyncio.create_task(self.respond(option_index=2))
        try:
            await asyncio.sleep(.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            blocker.release()
        self.assertEqual(self.keys, [])
        self.assertEqual(self.claims(), [])
        submitted = asyncio.Event()
        self.screen = panel()

        def write(key):
            self.keys.append(key)
            submitted.set()
            return True

        self.s.write_input = write
        task = asyncio.create_task(self.respond(option_index=2))
        await asyncio.wait_for(submitted.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assert_pending(await self.respond(option_index=2))
        self.assertEqual(self.keys, ["2"])
        self.assertEqual(self.claims()[0]["response_state"], "accepted")

    async def test_blocking_option(self):
        self.inter["metadata"]["tool_name"] = "request_user_input"
        self.screen = panel()
        self.assertTrue((await self.respond(option_index=1))["delivered"])
        self.assertEqual(self.keys, ["1"])

    async def test_idle_freeform_widget(self):
        self.inter["metadata"]["tool_name"] = "request_user_input"
        self.inter["options"] = []
        self.screen = panel(notes="Type your answer (optional)", options=False)

        def write(key):
            self.keys.append(key)
            self.screen = EMPTY if key == "\r" else panel(notes=key[6:-6], options=False)
            return True
        self.s.write_input = write
        result = await self.hub.deliver_parent_message("s", "yes", request_id="q")
        self.assertTrue(result["delivered"])
        self.assertEqual(self.keys, ["\x1b[200~yes\x1b[201~", "\r"])

    def composer(self, accepted):
        self.screen = EMPTY
        self.s.transcript_path = str(Path(__file__))
        self.hub._probe_transcript_for_user_submit = Mock(return_value=accepted)

        def write(key):
            self.keys.append(key)
            if key.startswith("\x1b[200~"):
                self.screen = EMPTY.replace("› ", "› " + "\n  ".join(textwrap.wrap(key[6:-6], 56)))
            elif key == "\x03" or (key == "\r" and accepted):
                self.screen = EMPTY
            return True
        self.s.write_input = write

    async def test_async_plain_composer_requires_exact_native_proof(self):
        self.composer(True)
        self.assertTrue((await self.respond(custom_input=TEXT))["delivered"])
        self.assertEqual(self.keys, [f"\x1b[200~{CLEAN}\x1b[201~", "\r"])
        self.assertEqual(self.hub._probe_transcript_for_user_submit.call_args.kwargs["expected_text"], CLEAN)

    async def test_an_approval_replacing_the_composer_during_paste_never_gets_enter(self):
        self.composer(True)
        async def settle(*args, **kwargs):
            self.s.pending_interaction = {"kind": "approval_request", "request_id": "new"}
            return self.screen, True, True, .1
        self.hub._await_typed_text_settled = settle
        self.assertFalse((await self.respond(custom_input="test"))["delivered"])
        self.assertEqual(self.keys, ["\x1b[200~test\x1b[201~"])
        self.assertEqual(self.claims(), [])
        self.assertEqual(self.s.pending_interaction["request_id"], "new")

    async def test_unsubmitted_composer_recovery_does_not_answer_question(self):
        await self.check_draft_clear("keep this draft")

    async def test_clear_long_paste_placeholder_releases_claim_and_cached_result(self):
        await self.check_draft_clear(CLEAN, placeholder=True)

    async def check_draft_clear(self, answer, placeholder=False):
        self.composer(False)
        if placeholder:
            write = self.s.write_input

            def show_placeholder(key):
                wrote = write(key)
                if key.startswith("\x1b[200~"):
                    self.screen = EMPTY.replace("› ", f"› [Pasted Content {len(answer)} chars]")
                return wrote

            self.s.write_input = show_placeholder
        result = await self.respond(custom_input=answer)
        self.assert_pending(result)
        self.assertEqual(result["response_state"], "unconfirmed")
        self.assertTrue(result["recovery_required"])
        self.assert_pending(await self.respond(custom_input=answer))
        self.assertEqual(self.keys, [f"\x1b[200~{answer}\x1b[201~", "\r"])
        self.add_pending_receipt()
        with self.assertRaises(ValueError):
            await self.hub.deliver_parent_message("s", "", clear_input=True)
        self.s.turn_open = False
        self.s.completion_reported = True
        clear = await self.hub.deliver_parent_message("s", "", clear_input=True)
        self.assertTrue(clear["input_cleared"])
        self.assertIs(self.s.pending_interaction, self.inter)
        self.assertEqual(self.claims(), [])
        self.assertNotIn("q", self.s._responded_request_ids)
        self.assertIsNone(self.s._codex_question_attempt)
        self.assertTrue(self.hub._request_awaits_parent("s", "q"))
        self.assertNotIn("delivery_confirmed", self.categories())
        receipt = json.loads(self.sql.execute("SELECT body FROM hub_v2_command_receipts").fetchone()[0])
        self.assertEqual(receipt["state"], "failed")
        self.assertFalse(receipt["result"]["delivered"])
        self.assertEqual(receipt["result"]["response_state"], "undelivered")
        self.s.completion_reported = False
        self.composer(True)
        self.assertTrue((await self.respond(custom_input="retry after explicit clear"))["delivered"])

    def add_pending_receipt(self):
        # A v2 conditional command can be awaiting the same native evidence.
        # Discarding the exact draft must finish its receipt as undelivered.
        command = dict(actor="parent", command_id="cmd", action="respond_approval",
                       target_id="s", payload_digest="digest")
        commands.record(self.sql, command, [], 1, "accepted_async", self.claims()[0])
        self.sql.execute("INSERT INTO hub_v2_command_pending VALUES(?,?,?,?,?,?,?)", (
            "parent", "cmd", "s", self.s.session_instance, self.s.turn_id,
            "respond_approval", self.inter["v2_request_id"]))

    async def rollout(self, payload, *, offset=None):
        """Run a real watcher iteration with just the synthetic record at the specified offset."""
        hub, s = self.hub, self.s
        path = Path(__file__)
        start = path.stat().st_size if offset is None else offset
        s.resume_attach, s.transcript_path = True, path
        s.conversation_ref = {"rollout_path": str(path)}
        hub._claim_transcript = AsyncMock(return_value=True)
        hub._codex_resume_new_rollout = AsyncMock(return_value=None)
        hub._codex_rollout_ownership_problem = Mock(return_value=False)
        hub._transcript_watch_alive = Mock(side_effect=[True, False])
        hub._observe_context_record = Mock()
        line = json.dumps({"type": "response_item", "payload": payload})
        with (patch("session_manager.read_complete_records", return_value=([(start, 0, line)], start + len(line))),
              patch("session_manager.TRANSCRIPT_TAIL_INTERVAL_SEC", 0)):
            await hub._watch_codex_rollout(s, path.parent)
        hub._observe_context_record.assert_called_once()

    async def register_async(self, *, completed=False, poll=True):
        hub, s = self.hub, self.s
        db = memory_backend(self.sql)
        del hub._v2_request, hub.persist_session, hub.poll_tui_screen_interactions_once
        hub.db.upsert_session = AsyncMock(side_effect=db.upsert_session)
        hub.db.v2_request = AsyncMock(side_effect=db.v2_request)
        hub.db.flush = AsyncMock(side_effect=self.sql.commit)
        hub.db.on_accept = lambda callback: callback()
        hub._archive_payload = Mock(return_value={})
        hub._doubao_recovery, hub.queued_launches, hub._launching_queued = {}, {}, {}
        hub.wait_inbox = Mock()
        hub._retry_pending_engine_error = AsyncMock(return_value=False)
        hub.review_host.refresh_shell_confirmation = AsyncMock()
        hub.review_host.abandon_input = AsyncMock()
        hub._attach_escalation_view = AsyncMock(return_value="")
        s.profile_snapshot = {"v2_context": {"scope_refs": ["fixture"]}}
        s.status, s.turn_open, s.pending_interaction, s.pending_question_id = "running", True, None, None
        if completed:
            s.status, s.turn_open, s.completion_reported = "completed", False, True
            await hub.persist_session(s)
            await hub.db.flush()
        await self.rollout(dict(type="function_call", name="request_user_input_async", call_id="q",
                                arguments={"questions": [dict(title=QUESTION, options=OPTIONS)]}))
        self.inter = s.pending_interaction
        self.assertIsNotNone(self.inter)
        await hub.persist_session(s)
        await hub.db.flush()
        self.assertTrue(hub._request_awaits_parent("s", "q"))
        self.assertEqual((await hub._wait_state_snapshot(["s"]))["state"], "ask")
        if poll:
            await hub.poll_tui_screen_interactions_once(s)

    async def poll_past_grace(self):
        # Patch this module's clock only, leaving asyncio's own clock alone.
        with patch("session_manager.time", wraps=time) as clock:
            for tick in (100, 102):
                clock.monotonic.return_value = tick
                await self.hub.poll_tui_screen_interactions_once(self.s)

    async def submit_stuck_digit(self):
        await self.register_async()
        self.screen = panel()
        self.s.write_input = lambda key: self.keys.append(key) or True
        self.assert_pending(await self.respond(option_index=2))
        self.add_pending_receipt()

    async def test_unconfirmed_widget_suppresses_repeat_ask_until_screen_closes(self):
        await self.submit_stuck_digit()
        self.assertFalse(self.hub._request_awaits_parent("s", "q"))
        self.assertNotEqual((await self.hub._wait_state_snapshot(["s"]))["state"], "ask")
        for screen in ("", WORKING, LIVE, EMPTY.replace("› ", "› unsent answer")):
            self.screen = screen
            await self.poll_past_grace()
            self.assertIs(self.s.pending_interaction, self.inter)
        self.screen = WORKING + EMPTY
        await self.poll_past_grace()
        self.assertIsNone(self.s.pending_interaction)
        self.assertTrue(self.claims()[0]["delivered"])
        self.assertEqual(self.keys, ["2"])

    async def test_explicit_widget_recovery_discards_only_the_bound_notes(self):
        await self.register_async()
        def stuck(key):
            if key == "\r":
                self.keys.append(key)
                return True
            if key == "\t":
                self.keys.append(key)
                self.screen = panel(3)
                return True
            return self.write(key)

        self.s.write_input = stuck
        self.assert_pending(await self.respond(custom_input="1. my notes"))
        self.add_pending_receipt()
        self.screen = panel(3, "unrelated draft")
        with self.assertRaises(ValueError):
            await self.hub.deliver_parent_message("s", "", clear_input=True)
        self.assertNotIn("\t", self.keys)
        self.screen = panel(3, "1. my notes")
        reply = await self.hub.deliver_parent_message("s", "", clear_input=True)
        self.assertTrue(reply["input_cleared"])
        self.assertEqual(self.keys[-1], "\t")
        self.assertNotIn("\x03", self.keys)
        self.assertFalse(self.claims())
        self.assertFalse(self.s._responded_request_ids)
        self.assertTrue(self.hub._request_awaits_parent("s", "q"))
        request = hub_v2_store.current(self.sql, self.inter["v2_request_id"])["payload"]
        self.assertTrue(request["facts"]["valid"])
        self.s.write_input = self.write
        self.assertTrue((await self.respond(option_index=1))["delivered"])

    async def test_cancelled_unconfirmed_widget_settles_without_confirmation(self):
        await self.submit_stuck_digit()
        await self.hub.clear_pending_interaction(self.s, "q", closure="cancelled")
        self.assertIsNone(self.s.pending_interaction)
        self.assertFalse(self.claims())
        self.assertNotIn("delivery_confirmed", self.categories())
        receipt = json.loads(self.sql.execute("SELECT body FROM hub_v2_command_receipts").fetchone()[0])
        self.assertEqual(receipt["state"], "failed")
        self.assertFalse(receipt["result"]["delivered"])

    async def test_reset_digit_requires_an_explicitly_unanswered_bound_question(self):
        await self.submit_stuck_digit()
        self.screen = panel().replace("(1 unanswered)", "(0 unanswered)")
        with self.assertRaises(ValueError):
            await self.hub.deliver_parent_message("s", "", clear_input=True)
        self.assertFalse(self.claims()[0]["delivered"])
        self.screen = panel()
        result = await self.hub.deliver_parent_message("s", "", clear_input=True)
        self.assertFalse(result["pty_written"])
        self.assertFalse(self.claims())
        self.assertTrue(self.hub._request_awaits_parent("s", "q"))
        self.assertEqual(self.keys, ["2"])

    async def test_async_widget_late_native_user_proof_settles_claim_and_followup(self):
        await self.submit_stuck_digit()
        def message(text):
            return dict(type="message", role="user", content=[dict(type="input_text", text=text)])
        await self.rollout(message(OPTIONS[1]), offset=0)
        await self.rollout(message("Separate steer"))
        await self.rollout(dict(type="function_call_output", call_id="q", output='{"accepted":true}'))
        self.assertIs(self.s.pending_interaction, self.inter)
        self.assertFalse(self.claims()[0]["delivered"])
        await self.rollout(message(OPTIONS[1]))
        self.assertIsNone(self.s.pending_interaction)
        self.assertTrue(self.claims()[0]["delivered"])
        receipt = json.loads(self.sql.execute("SELECT body FROM hub_v2_command_receipts").fetchone()[0])
        self.assertEqual(receipt["state"], "succeeded")
        self.assertTrue(receipt["result"]["delivered"])
        self.assertEqual(self.categories().count("delivery_confirmed"), 1)
        self.assertEqual(self.keys, ["2"])
        self.assertIsNone(self.hub._steer_interaction(self.s))
        self.composer(True)
        self.hub._schedule = asyncio.create_task
        self.hub._loop = asyncio.get_running_loop()
        follow = await self.hub.deliver_parent_message("s", "fresh message")
        self.assertIsNone(follow["resolved_question_id"])
        claim = self.hub._tui_writer_queue(self.s).claim("check")
        await asyncio.wait_for(claim.wait_turn(), 2)
        claim.release()
        self.assertEqual(self.keys[1:], ["\x1b[200~fresh message\x1b[201~", "\r"])

    async def test_human_answer_closes_only_after_bound_widget_leaves(self):
        await self.register_async()
        self.screen = panel()
        await self.poll_past_grace()
        self.assertIs(self.s.pending_interaction, self.inter)
        self.screen = EMPTY
        await self.hub.poll_tui_screen_interactions_once(self.s)
        self.assertTrue(self.hub._request_awaits_parent("s", "q"))
        self.screen = LIVE
        await self.hub.poll_tui_screen_interactions_once(self.s)
        self.screen = EMPTY
        await self.poll_past_grace()
        self.assertIsNone(self.s.pending_interaction)
        self.assertFalse(self.hub._request_awaits_parent("s", "q"))
        self.assertFalse(self.keys or self.claims())
        self.assertNotIn("delivery_confirmed", self.categories())
        self.assertNotEqual((await self.hub._wait_state_snapshot(["s"]))["state"], "ask")

    async def test_human_answer_between_registration_and_first_poll(self):
        await self.register_async(completed=True, poll=False)
        self.screen = EMPTY
        await self.poll_past_grace()
        self.assertIsNone(self.s.pending_interaction)
        request = hub_v2_store.current(self.sql, self.inter["v2_request_id"])["payload"]
        self.assertEqual(request["state"], "resolved")
        self.assertEqual(hub_v2_store.task_for(self.sql, "s")["payload"]["state"], "completed")
        self.assertFalse(self.claims() or self.keys)

    async def test_plain_composer_without_first_widget_is_not_a_human_answer(self):
        self.screen = EMPTY
        await self.register_async(poll=False)
        await self.poll_past_grace()
        self.assertIs(self.s.pending_interaction, self.inter)

    async def test_only_post_submit_matching_async_result_confirms_delivery(self):
        await self.submit_stuck_digit()
        answer = dict(type="function_call_output", call_id="q", output='{"answers":{"q":["Second sample"]}}')
        await self.rollout(dict(answer, output='{"accepted":true}'))
        await self.rollout(dict(answer, call_id="unrelated"))
        await self.rollout(answer, offset=0)
        self.assertFalse(self.claims()[0]["delivered"])
        await self.rollout(answer)
        self.assertTrue(self.claims()[0]["delivered"])
        self.assertIsNone(self.s.pending_interaction)

    async def test_idle_separate_steer_keeps_an_answerable_v2_request(self):
        await self.register_async(completed=True)
        self.s.set_final_response("historic", "codex_task_complete")
        await self.hub.persist_session(self.s)
        await self.hub.db.flush()
        initial = hub_v2_store.current(self.sql, self.inter["v2_request_id"])["payload"]
        self.assertEqual(initial["state"], "open")
        await self.rollout(dict(type="message", role="user", content=[dict(type="input_text", text="Separate steer")]))
        await self.hub.persist_session(self.s)
        await self.hub.db.flush()
        request = self.s.pending_interaction["v2_request_id"]
        event = hub_v2_store.current(self.sql, request)["payload"]
        task = hub_v2_store.task_for(self.sql, "s")["payload"]
        self.assertEqual((event["state"], event["turn_id"], task["turn_id"]), ("open", self.s.turn_id, self.s.turn_id))
        self.assertTrue(self.hub._request_awaits_parent("s", "q"))
        assert_command_admitted(self.sql, self.hub, self.s, self.s.turn_id, "respond_approval",
                                dict(request_id=request, option_digest=event["option_digest"], scope="once", option_index=1))

    async def test_idle_async_composer_opens_fresh_turn_only_after_native_proof(self):
        self.s.turn_open = False
        self.s.set_final_response("previous answer", "codex_task_complete")
        self.s.completion_reported = True
        old_turn = self.s.turn_id
        self.hub._doubao_recovery = {}
        self.hub.wait_inbox = Mock()
        self.composer(True)
        self.assertTrue((await self.respond(option_index=2))["delivered"])
        self.assertEqual(self.keys, ["\x1b[200~Second sample\x1b[201~", "\r"])
        self.assertNotEqual(self.s.turn_id, old_turn)
        self.assertIsNone(self.s.final_response)
        self.assertEqual(self.s.previous_turn_answer, "previous answer")
        self.assertEqual(self.s.previous_turn_id, old_turn)
        self.assertTrue(self.s.turn_open)

    async def test_existing_queued_draft_is_never_appended_to_or_cleared_while_working(self):
        self.screen = LIVE.replace("› ", "› " + "\n  ".join(textwrap.wrap(CLEAN, 56)))
        self.assert_pending(await self.respond(custom_input=TEXT))
        self.assertEqual(self.keys, [])
        self.assertFalse(self.claims())
        self.s.turn_open = False
        self.s.completion_reported = True
        with self.assertRaises(ValueError):
            await self.hub.deliver_parent_message("s", "", clear_input=True)
        self.assertEqual(self.keys, [])

    async def test_invalid_choice_and_control_injection_cannot_claim(self):
        for args in ({}, {"option_index": 3}, {"option_index": 1, "custom_input": "ambiguous"},
                     {"custom_input": "   "}, {"custom_input": "\x1b[201~break"}):
            with self.assertRaises(ValueError):
                await self.respond(**args)
            self.assertEqual(self.claims(), [])
            self.assertEqual(self.keys, [])
