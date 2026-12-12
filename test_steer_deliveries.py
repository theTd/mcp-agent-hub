"""Console steer receipts, writer guards and inspector projections."""
import asyncio
import importlib
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from fake_terminal_core import FakeTerminal
from concurrency_policy import CapacityError
from session_manager import (
    AgentSession, HubSessionManager, ScreenRead, SteerDelivery, TuiWriterClaim,
)
from transcript_feed import PROMPT_TEXT_LIMIT, TOOL_DIFF_LIMIT


class ConsoleSteerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="hub-steer-")))
        profiles = self.root / "profiles.json"
        profiles.write_text('{"profiles":{}}', encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
            self.server = importlib.import_module("server")
        self.hub.core = FakeTerminal()
        await self.hub.start()
        self.addAsyncCleanup(self.hub.archive_all_sessions_on_shutdown)
        self.enterContext(patch.object(self.server, "hub", self.hub))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.server.app), base_url="http://127.0.0.1",
        ))
        self.sid = "steer-test"
        self.url = f"/api/sessions/{self.sid}"
        self.sess = AgentSession(self.sid, "test", "Test", "tui", "Test", str(self.root), "unused", [],
                                 core=self.hub.core)
        self.sess.engine = "codex"
        self.sess.status = "completed"
        self.sess.profile_snapshot = {"engine": "codex"}
        self.hub.sessions[self.sid] = self.sess
        self.hub.core.spawn(self.sid, ["fixture"])
        self.hub._on_core_tick()
        self.inputs = self.hub.core.inputs_of(self.sid)
        self.screen = "› \n\n  ? for shortcuts"
        self.sess.read_screen = lambda **_: ScreenRead(self.screen, 0, 0, 120, 36, 0)
        self.native = self.root / "rollout.jsonl"
        self.native.write_text("", encoding="utf-8")
        self.sess.transcript_path = self.native

    async def send(self, text="Run the checks", **fields):
        return await self.client.post(self.url + "/message", json={"intent": "steer", "text": text, **fields})

    async def transcript(self, **params):
        reply = await self.client.get(self.url + "/transcript", params=params)
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    async def view(self):
        reply = await self.client.get(self.url)
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    async def settled(self, submit_id, state):
        async with asyncio.timeout(3):
            while True:
                row = next(item for item in self.sess.steer_deliveries if item.submit_id == submit_id)
                if row.state == state:
                    return row.view()
                await asyncio.sleep(.01)

    async def native_prompt(self, text):
        floor = self.native.stat().st_size
        with self.native.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}],
            }}) + "\n")
        await self.hub.note_native_user_prompt(self.sess, text, native_position=(self.native, floor))

    async def test_pending_landed_and_native_acknowledgment_share_id(self):
        pasted = asyncio.Event()
        resume = asyncio.Event()
        original = "  Private steer canary\r\nwith exact space  "

        async def settle(*args, **kwargs):
            pasted.set()
            await resume.wait()
            return self.screen, True, True, .1

        head = self.hub._tui_writer_queue(self.sess).claim("fixture")
        with patch.object(self.hub, "_await_typed_text_settled", side_effect=settle):
            body = (await self.send(original)).json()
            submit_id = body["steer_delivery"]["submit_id"]
            self.assertEqual(body["delivery"]["submit_id"], submit_id)
            self.assertEqual(body["steer_delivery"]["state"], "pending")
            self.hub.parent_messages[self.sid][-1]["read_by_worker"] = True
            pending = await self.transcript()
            self.assertEqual(pending["steer_deliveries"][0]["state"], "pending")
            self.assertNotIn("text", pending["steer_deliveries"][0])
            head.release()
            await asyncio.wait_for(pasted.wait(), 3)
            view = await self.view()
            self.assertEqual(view["steer_deliveries"][0]["state"], "landed")
            self.assertFalse(view["tui_draft_pending"])
            resume.set()
            async with asyncio.timeout(3):
                while "\r" not in self.inputs:
                    await asyncio.sleep(.01)
            await self.native_prompt(original.replace("\r\n", "\n").strip())
            ack = await self.settled(submit_id, "acknowledged")
        self.assertEqual(ack["reason"], "transcript_user_message")
        self.assertIsNone(self.sess._tui_draft_pending)
        self.assertFalse((await self.view())["tui_draft_pending"])
        self.assertEqual((await self.transcript())["steer_deliveries"], [ack])
        self.assertNotIn("Private steer canary", (await self.client.get("/api/sessions")).text)
        await self.hub.persist_session(self.sess, final=True)
        self.assertNotIn("Private steer canary", json.dumps(await self.hub.db.get_session_record(self.sid)))

    async def test_unconfirmed_recovery_text_and_version_then_late_ack(self):
        original = "  Late confirmation\r\n  in its original form  "
        with (
            patch.object(self.hub, "_await_typed_text_settled",
                         AsyncMock(return_value=(self.screen, True, True, .1))),
            patch("session_manager.TUI_SUBMIT_EVIDENCE_SEC", .005),
        ):
            receipt = (await self.send(original)).json()["steer_delivery"]
            await self.settled(receipt["submit_id"], "unconfirmed")
        self.assertTrue((await self.view())["tui_draft_pending"])
        feed = await self.transcript()
        self.assertEqual(feed["steer_deliveries"][0]["text"], original)
        self.assertTrue(feed["steer_deliveries"][0]["recovery_required"])
        self.assertFalse(feed["steer_deliveries"][0]["retryable"])
        self.assertTrue((await self.transcript(since=feed["version"]))["unchanged"])
        self.assertNotIn("Late confirmation", (await self.client.get("/api/sessions")).text)
        await self.native_prompt(original.replace("\r\n", "\n").strip())
        updated = await self.transcript(since=feed["version"])
        self.assertNotEqual(updated["version"], feed["version"])
        self.assertEqual(updated["steer_deliveries"][0]["submit_id"], receipt["submit_id"])
        self.assertEqual(updated["steer_deliveries"][0]["state"], "acknowledged")
        self.assertNotIn("text", updated["steer_deliveries"][0])
        self.assertFalse((await self.view())["tui_draft_pending"])

    async def test_unchecked_write_is_landed_and_receipts_are_bounded(self):
        self.sess.engine = "pwsh"
        for index in range(6):
            receipt = (await self.send(f"shell fixture {index}")).json()["steer_delivery"]
            row = await self.settled(receipt["submit_id"], "landed")
            self.assertEqual(row["reason"], "live_write_unchecked")
        view = await self.view()
        self.assertEqual(len(view["steer_deliveries"]), 5)
        self.assertIsNone(view["tui_draft_pending"])
        self.assertNotIn("shell fixture", json.dumps(view))

    async def test_structured_and_legacy_409_then_legacy_answer(self):
        responder = AsyncMock(return_value={"delivered": True, "resolved_request_id": "structured"})
        with patch.object(self.hub, "respond_to_interaction", responder):
            self.sess.pending_interaction = {"request_id": "structured", "kind": "approval_request"}
            for forced_resume in (False, True):
                with patch.object(self.server, "_session_can_receive", return_value=not forced_resume):
                    conflict = await self.send()
                self.assertEqual(conflict.status_code, 409)
                self.assertEqual(conflict.json(), {
                    "error": "interaction_pending", "message": "会话有待处理的交互，请先通过审批面板回答",
                    "session_id": self.sid, "request_id": "structured",
                })
            responder.assert_not_awaited()
            legacy = await self.send("allow", intent=None)
            self.assertEqual(legacy.json()["delivery"]["injection"], "interaction")
            responder.assert_awaited_once()
        self.sess.pending_interaction = None
        self.sess.pending_question_id = "legacy"
        question = {"answered": False, "event": asyncio.Event()}
        self.hub.pending_questions["legacy"] = question
        conflict = await self.send()
        self.assertEqual((conflict.status_code, conflict.json()["request_id"]), (409, "legacy"))
        self.assertFalse(question["answered"])
        self.assertFalse(self.inputs)
        self.assertFalse(self.hub.parent_messages.get(self.sid))
        self.assertEqual((await self.view())["steer_deliveries"], [])
        legacy = await self.send("answer text", intent=None)
        self.assertEqual(legacy.json()["delivery"]["resolved_question_id"], "legacy")
        self.assertEqual(question["answer"], "answer text")

    async def test_pending_interaction_at_writer_acquisition_is_retryable(self):
        claim = self.hub._tui_writer_queue(self.sess).claim("fixture")
        with patch.object(self.hub, "respond_to_interaction", AsyncMock()) as responder:
            reply = await self.send("  keep exactly  ")
            submit_id = reply.json()["steer_delivery"]["submit_id"]
            self.sess.pending_question_id = "late-legacy"
            self.hub.pending_questions["late-legacy"] = {"answered": False}
            claim.release()
            failed = await self.settled(submit_id, "failed")
            responder.assert_not_awaited()
        self.assertEqual(failed["reason"], "interaction_pending")
        self.assertTrue(failed["retryable"])
        self.assertFalse(failed["recovery_required"])
        self.assertFalse(self.inputs)
        self.assertEqual((await self.transcript())["steer_deliveries"][0]["text"], "  keep exactly  ")

    async def test_pending_interaction_after_paste_blocks_enter(self):
        async def settle(*args, **kwargs):
            self.sess.pending_interaction = {"request_id": "late", "kind": "approval_request"}
            return self.screen, True, True, .1

        with patch.object(self.hub, "_await_typed_text_settled", side_effect=settle):
            receipt = (await self.send()).json()["steer_delivery"]
            failed = await self.settled(receipt["submit_id"], "failed")
        self.assertEqual(failed["reason"], "interaction_pending")
        self.assertTrue(failed["recovery_required"])
        self.assertFalse(failed["retryable"])
        self.assertEqual(self.inputs, ["\x1b[200~Run the checks\x1b[201~"])
        self.assertTrue((await self.view())["tui_draft_pending"])

    async def test_polling_is_memory_only_and_clear_input_distinguishes_outcomes(self):
        probe = patch.object(self.hub, "_probe_transcript_for_user_submit", side_effect=AssertionError("probe"))
        with probe, patch.object(self.sess, "read_screen", side_effect=AssertionError("screen")):
            # An undelivered row plus a submitted Codex draft: the one state where _undelivered_view
            # would reconcile (and so probe the transcript) if reconcile=False were ever dropped.
            self.sess.undelivered_messages = [{"message_id": "inj-fixture", "reason": "unconfirmed"}]
            self.sess._tui_draft_pending = {"expected_text": "in flight", "attempts": 1, "size_before": 0}
            self.assertFalse((await self.view())["tui_draft_pending"])
            self.sess.undelivered_messages = []
            self.sess._tui_draft_pending = {"reason": "existing_draft"}
            self.assertTrue((await self.client.get("/api/sessions")).json()["sessions"][0]["tui_draft_pending"])
            self.sess._tui_draft_pending = {"reason": "unsubmitted_draft"}
            self.assertTrue((await self.view())["tui_draft_pending"])
            await self.transcript()
            for suffix in ("/trace", "/transcript-summary", "/final"):
                self.assertEqual((await self.client.get(self.url + suffix)).status_code, 200)

        async def clear(text=""):
            return await self.client.post(self.url + "/input", json={"text": text, "clear_input": True})

        empty = (await clear()).json()
        self.assertTrue(empty["ok"])
        self.assertEqual(empty["delivery"]["reason"], "input_already_empty")
        self.assertFalse((await self.view())["tui_draft_pending"])
        self.assertEqual((await clear("nonempty")).status_code, 400)
        self.screen = "› saved draft\n\n  ? for shortcuts"
        with (
            patch("session_manager.TUI_CLEAR_VERIFY_SEC", .01),
            patch.object(self.hub, "poll_tui_screen_interactions_once", AsyncMock()),
        ):
            unconfirmed = (await clear()).json()
        self.assertFalse(unconfirmed["ok"])
        self.assertEqual(unconfirmed["delivery"]["reason"], "clear_unconfirmed")
        self.assertTrue((await self.view())["tui_draft_pending"])

        def write(data):
            self.inputs.append(data)
            self.screen = "› \n\n  ? for shortcuts"
            return True

        with patch.object(self.sess, "write_input", side_effect=write):
            cleared = (await clear()).json()
        self.assertTrue(cleared["ok"])
        self.assertEqual(cleared["delivery"]["reason"], "input_cleared")
        self.assertFalse((await self.view())["tui_draft_pending"])
        self.assertEqual(self.inputs, ["\x03", "\x03"])

    async def test_prompt_budget_and_live_capacity_conflict(self):
        self.assertEqual((await self.send("x" * (PROMPT_TEXT_LIMIT + 1))).status_code, 400)
        self.sess.turn_open = False
        capacity = {"at_capacity": True, "engine": "codex", "active": 1}
        with patch.object(self.hub, "_concurrency_state", return_value=capacity):
            reply = await self.send("x" * PROMPT_TEXT_LIMIT)
        self.assertEqual(reply.status_code, 409)
        self.assertEqual(reply.json()["error"], "capacity_full")
        self.assertEqual(reply.json()["capacity"]["reason"], "capacity_full")
        self.assertFalse(self.inputs)

    async def test_queue_starting_and_resume_capacity_contracts(self):
        queue = {"position": 2}
        with patch.dict(self.hub.queued_launches, {self.sid: SimpleNamespace(queue_view=lambda hub: queue)}):
            queued = await self.send()
        self.assertEqual((queued.status_code, queued.json()["error"], queued.json()["queue"]),
                         (409, "session_queued", queue))
        with patch.dict(self.hub._launching_queued, {self.sid: object()}):
            starting = await self.send()
        self.assertEqual((starting.status_code, starting.json()["error"], starting.json()["queue"]),
                         (409, "session_starting", None))
        error = CapacityError("fixture full", capacity={"reason": "capacity_full", "active": 1})
        with (
            patch.object(self.server, "_session_can_receive", return_value=False),
            patch.object(self.hub, "resume_subagent", AsyncMock(side_effect=error)),
        ):
            archived = await self.send()
        self.assertEqual((archived.status_code, archived.json()), (409, error.to_dict()))

    async def test_resume_live_fallback_correlates_the_receipt(self):
        self.sess.engine = "pwsh"
        with patch.object(self.server, "_session_can_receive", return_value=False):
            reply = (await self.send("raced resume")).json()
        self.assertFalse(reply["resumed"])
        submit_id = reply["steer_delivery"]["submit_id"]
        self.assertEqual(reply["delivery"]["submit_id"], submit_id)
        await self.settled(submit_id, "landed")

    async def test_interaction_appearing_during_resume_fallback_is_refused(self):
        async def before_lock(*args, **kwargs):
            self.sess.pending_interaction = {"request_id": "arrived", "kind": "question"}

        with (
            patch.object(self.server, "_session_can_receive", return_value=False),
            patch.object(self.hub, "_cancel_doubao_recovery", side_effect=before_lock),
            patch.object(self.hub, "respond_to_interaction", AsyncMock()) as responder,
        ):
            response = await self.send()
        self.assertEqual((response.status_code, response.json()["request_id"]), (409, "arrived"))
        responder.assert_not_awaited()
        self.assertFalse(self.inputs)
        self.assertFalse(self.hub.parent_messages.get(self.sid))

    async def resume_fixture(self, mode, text):
        record = self.hub._record_from_session(self.sess)
        record["engine"] = "kimi"
        record["profile_snapshot"] = {"engine": "kimi", "kind": "tui", "startup_delay_sec": .001}
        self.sess._alive = False
        self.sess.status = "exited"
        built = {"command": "unused", "args": [], "cwd": str(self.root), "message_mode": mode}

        async def start_pty(start, loop, **kwargs):
            start.__self__._alive = True
            start.__self__.status = "running"

        with (
            patch.object(self.hub, "_load_record_for_resume", AsyncMock(return_value=record)),
            patch.object(self.hub, "compute_resumable", return_value=(True, "")),
            patch.object(self.hub, "build_resume_launch", return_value=built),
            patch.object(self.hub, "_start_with_claim_retry", side_effect=start_pty),
            patch.object(self.hub, "_end_predecessor", AsyncMock()),
            patch.object(self.hub, "_watch_kimi_session", AsyncMock()),
            patch.object(self.hub, "_watch_tui_interactive_prompts", AsyncMock()),
        ):
            response = await self.send(text)
        self.assertEqual(response.status_code, 200, response.text)
        self.sess = self.hub.sessions[self.sid]
        return response.json()

    async def test_deferred_resume_carries_the_admitted_id_and_original_text(self):
        original = "  exact resumed prompt\r\n  "
        submitted = asyncio.Event()
        proceed = asyncio.Event()

        async def submit(session, text, submit_key, *, prior, steer):
            self.assertIs(session.steer_deliveries[-1], steer)
            self.assertEqual(steer.text, original)
            self.assertIn(f"[Hub Session: session_id={self.sid}]", text)
            self.assertNotEqual(text, original)
            submitted.set()
            await proceed.wait()
            return {"ok": False, "reason": "composer_unavailable", "attempts": 0}

        with (
            patch("session_manager.TUI_DIALOG_POLL_SEC", .001),
            patch("session_manager.TUI_READY_STABLE_SEC", 0),
            patch.object(AgentSession, "read_screen", return_value=ScreenRead("ready", 0, 0, 120, 36, 0)),
            patch.object(self.hub, "_tui_ready", return_value=(True, "fixture")),
            patch.object(self.hub, "_submit_text_to_tui", side_effect=submit),
        ):
            body = await self.resume_fixture("pty_input", original)
            self.assertTrue(body["resumed"])
            receipt = body["steer_delivery"]
            self.assertEqual(receipt["state"], "pending")
            self.assertEqual(receipt["submit_id"], body["delivery"]["submit_id"])
            await asyncio.wait_for(submitted.wait(), 3)
            proceed.set()
            failed = await self.settled(receipt["submit_id"], "failed")
        self.assertTrue(failed["retryable"])
        self.assertEqual(self.sess.last_injection["submit_id"], receipt["submit_id"])
        self.assertEqual((await self.transcript())["steer_deliveries"][0]["text"], original)

    async def test_argv_resume_is_landed_until_explicit_confirmation(self):
        with patch.object(self.hub, "_watch_tui_startup_and_type", AsyncMock()):
            response = await self.resume_fixture("positional", "resume through argv")
        receipt = response["steer_delivery"]
        self.assertEqual((receipt["state"], receipt["reason"]), ("landed", "argv_launch"))
        self.assertEqual(receipt["submit_id"], self.sess.last_injection["submit_id"])
        self.assertTrue(self.hub.parent_messages[self.sid][-1]["read_by_worker"])
        self.assertEqual((await self.transcript())["steer_deliveries"][0]["state"], "landed")
        await self.hub.note_native_user_prompt(self.sess, self.sess.args[-1])
        await self.settled(receipt["submit_id"], "acknowledged")

    async def test_tool_evidence_survives_clipping_and_persists_confirmed_paths(self):
        patch_text = "*** Begin Patch\n*** Update File: ./src/x.py\n" + "+ fixture\n" * 1800
        await self.hub.record_telemetry(self.sid, {
            "hook_event": "PreToolUse", "tool_name": "apply_patch", "call_id": "patch",
            "tool_input": patch_text,
        })
        self.assertEqual(self.sess.files_changed, [])
        result_paths = ["src\\x.py", "./src/x.py"] + [f"./new/{i}.py" for i in range(35)]
        await self.hub.record_telemetry(self.sid, {
            "hook_event": "PostToolUse", "call_id": "patch", "tool_ok": True,
            "tool_response": {"long_payload": "y" * 7000, "metadata": {
                "duration_ms": 15, "exit_code": 0, "changed_paths": result_paths,
            }},
        })
        await self.hub.record_telemetry(self.sid, {
            "hook_event": "PreToolUse", "tool_name": "Edit", "call_id": "edit",
            "tool_input": json.dumps({"old_string": "old" * 2500, "new_string": "new" * 2500,
                                      "file_path": "failed.py"}),
        })
        await self.hub.record_telemetry(self.sid, {
            "hook_event": "PostToolUse", "tool_name": "Edit", "call_id": "edit", "tool_ok": False,
            "tool_response": {"message": "failed"},
        })
        for event in (
            {"type": "tool_call", "data": {"tool": "shell", "call_id": "shell", "started_at": 20,
                                         "input": {"cmd": "write unknown.txt"}}},
            {"type": "tool_result", "data": {"call_id": "shell", "ended_at": 20.25,
                                           "output": "exit code 9 is printed text"}},
        ):
            await self.hub.record_worker_event(self.sid, event)
        await self.hub.record_telemetry(self.sid, {
            "hook_event": "PostToolUse", "tool_name": "exec_command", "source": "codex_jsonl",
            "tool_response": "Chunk ID: x\nWall time: 0.125 seconds\nProcess exited with code 2\nOutput:\n",
        })
        tools = {item["tool"]["name"]: item["tool"]
                 for item in (await self.transcript())["entries"] if item["kind"] == "tool"}
        patch_tool = tools["apply_patch"]
        self.assertEqual((patch_tool["duration_ms"], patch_tool["exit_code"]), (15, 0))
        self.assertEqual(patch_tool["diff"], {"kind": "unified", "text": patch_text[:TOOL_DIFF_LIMIT]})
        self.assertIn("已截断", patch_tool["input"])
        self.assertIn("已截断", patch_tool["output"])
        self.assertEqual(tools["Edit"]["diff"], {"kind": "edit", "before": ("old" * 2500)[:6000],
                                                "after": ("new" * 2500)[:6000]})
        # A failed tool result never claims the paths it meant to change (session-level gating).
        self.assertEqual((tools["Edit"]["status"], tools["Edit"].get("files_changed")), ("error", None))
        self.assertEqual(tools["shell"]["duration_ms"], 250)
        self.assertIsNone(tools["shell"].get("exit_code"))
        self.assertFalse(tools["shell"].get("files_changed"))
        self.assertEqual((tools["exec_command"]["duration_ms"], tools["exec_command"]["exit_code"]), (125, 2))
        files = ["src/x.py"] + [f"new/{i}.py" for i in range(29)]
        self.assertEqual(patch_tool["files_changed"], files)
        self.assertEqual((await self.view())["files_changed"], files)
        self.assertEqual((await self.hub.db.get_session_record(self.sid))["files_changed"], files)

    async def test_agy_late_proof_updates_only_the_matching_receipt(self):
        self.sess.engine = "agy"
        rule = "─" * 30
        self.screen = f"{rule}\n> \n{rule}\n  status"
        original = "first steer — now"
        historical = "second steer"
        self.native.write_text(json.dumps({"type": "USER_INPUT", "content": historical}) + "\n",
                               encoding="utf-8")
        with (
            patch.object(self.hub, "_await_typed_text_settled",
                         AsyncMock(return_value=(self.screen, True, True, .1))),
            patch("session_manager.TUI_SUBMIT_EVIDENCE_SEC", .005),
        ):
            ids = []
            for message in (original, historical):
                ids.append((await self.send(message)).json()["steer_delivery"]["submit_id"])
                await self.settled(ids[-1], "unconfirmed")
        feed = await self.transcript()
        await self.hub.note_native_user_prompt(self.sess, historical, native_position=(self.native, 0))
        self.assertTrue((await self.transcript(since=feed["version"]))["unchanged"])
        offset = self.native.stat().st_size
        with self.native.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "USER_INPUT", "content": "first steer  now"}) + "\n")
        await self.hub.note_native_user_prompt(self.sess, "first steer  now", native_position=(self.native, offset))
        updated = await self.transcript(since=feed["version"])
        self.assertEqual([(row["submit_id"], row["state"]) for row in updated["steer_deliveries"]],
                         [(ids[0], "acknowledged"), (ids[1], "unconfirmed")])

    async def test_one_native_record_cannot_acknowledge_two_identical_steers(self):
        self.sess.engine = "agy"
        rule = "─" * 30
        self.screen = f"{rule}\n> \n{rule}\n  status"
        with (
            patch.object(self.hub, "_await_typed_text_settled",
                         AsyncMock(return_value=(self.screen, True, True, .1))),
            patch("session_manager.TUI_SUBMIT_EVIDENCE_SEC", .005),
        ):
            for _ in range(2):
                row = (await self.send("duplicated text")).json()["steer_delivery"]
                await self.settled(row["submit_id"], "unconfirmed")
        self.native.write_text(json.dumps({"type": "USER_INPUT", "content": "duplicated text"}) + "\n",
                               encoding="utf-8")
        await self.hub.note_native_user_prompt(self.sess, "duplicated text", native_position=(self.native, 0))
        # The newest open receipt owns the native record; the older identical one stays unconfirmed.
        self.assertEqual([row["state"] for row in (await self.transcript())["steer_deliveries"]],
                         ["unconfirmed", "acknowledged"])

    def test_receipts_separate_retryable_failures_from_text_left_behind(self):
        settle = HubSessionManager._settle_steer

        def settled(reason, ok, state="pending", **result):
            steer = SteerDelivery(text="fixture")
            steer.state = state
            settle(steer, {"ok": ok, "reason": reason, **result})
            return steer

        # Nothing was typed before the session was replaced/closed: resending is safe.
        for reason in ("session_superseded", "session_terminated"):
            steer = settled(reason, False)
            self.assertEqual((steer.state, steer.retryable, steer.recovery_required),
                             ("failed", True, False))
        # The same reason after the paste leaves the composer occupied: not retryable.
        steer = settled("session_superseded", False, recovery_required=True)
        self.assertEqual((steer.state, steer.recovery_required, steer.retryable),
                         ("failed", True, False))
        # A submit that raised after the text landed still owes a composer cleanup.
        steer = settled("submit_error", None, state="landed")
        self.assertEqual((steer.state, steer.recovery_required, steer.retryable),
                         ("unconfirmed", True, False))

    async def test_agy_paste_that_never_settles_stays_unconfirmed(self):
        self.sess.engine = "agy"
        rule = "─" * 30
        self.screen = f"{rule}\n> \n{rule}\n  status"
        steer = SteerDelivery(text="  delayed text  ")
        with patch.object(self.hub, "_await_typed_text_settled",
                          AsyncMock(return_value=(self.screen, False, False, .3))):
            result = await self.hub._submit_text_to_tui(self.sess, "delayed text", "\r", steer=steer)
        self.assertIsNone(result["ok"])
        self.assertEqual(result["reason"], "typed_text_not_settled")
        self.assertTrue(result["recovery_required"])
        # Pasted, never submitted: the receipt stays landed rather than dropping to failed.
        self.assertEqual(steer.state, "landed")
        self.hub._settle_steer(steer, dict(result))
        self.assertEqual((steer.state, steer.recovery_required, steer.retryable),
                         ("unconfirmed", True, False))

    async def test_late_pending_interaction_never_retries_a_pasted_steer(self):
        self.sess.engine = "claude"
        steer = SteerDelivery(text="queued while asking")
        guard = {"ok": False, "reason": "interaction_pending", "recovery_required": True,
                 "attempts": 0, "label": "失败"}
        state = {"asked": False}
        enters = []

        def steer_guard(*args, **kwargs):
            # The worker starts asking only after the paste and the first Enter (a mid-turn prompt).
            return dict(guard) if state["asked"] else None

        async def confirm(*args, **kwargs):
            state["asked"] = True
            enters.append(1)
            return ("unsubmitted", "")

        with (
            patch.object(self.hub, "_await_typed_text_settled",
                         AsyncMock(return_value=(self.screen, True, True, .1))),
            patch.object(self.hub, "_steer_guard_result", side_effect=steer_guard),
            patch.object(self.hub, "_confirm_tui_submit", side_effect=confirm),
            patch("session_manager.TUI_SUBMIT_RETRY_STEP_SEC", 0),
        ):
            result = await self.hub._submit_text_to_tui(self.sess, "queued while asking", "\r", steer=steer)
        self.assertEqual(len(enters), 1)
        self.assertIsNone(result["ok"])
        self.assertEqual(result["reason"], "unconfirmed")
        self.assertTrue(result["recovery_required"])
        self.hub._settle_steer(steer, dict(result))
        self.assertEqual((steer.state, steer.recovery_required, steer.retryable),
                         ("unconfirmed", True, False))

    async def test_codex_refused_enter_is_not_counted_as_an_attempt(self):
        self.sess.engine = "codex"
        writes = []

        def write(data):
            writes.append(data)
            return data != "\r"  # the paste lands, the Enter is refused

        with (
            patch.object(self.sess, "write_input", side_effect=write),
            patch.object(self.hub, "_await_typed_text_settled",
                         AsyncMock(return_value=(self.screen, True, True, .1))),
            patch.object(self.hub, "_capture_submit_diagnostic", return_value=None),
        ):
            result = await self.hub._submit_codex_text(self.sess, "keep me", "\r",
                                                       steer=SteerDelivery(text="  keep me  "))
        self.assertEqual(writes, ["\x1b[200~keep me\x1b[201~", "\r"])
        self.assertIsNone(result["ok"])
        self.assertEqual((result["reason"], result["attempts"]), ("submit_write_failed", 0))
        self.assertTrue(result["enter_failed"])
        # The draft keeps the text and the failed press, without claiming a submit attempt.
        self.assertEqual(self.sess._tui_draft_pending["attempts"], 0)
        self.assertTrue(self.sess._tui_draft_pending["enter_failed"])

    async def test_refused_codex_enter_never_arms_the_native_proof(self):
        def write(data):
            self.inputs.append(data)
            return data != "\r"  # the paste lands, the Enter is refused

        steer = SteerDelivery(text="  refused then typed natively  ")
        with (
            patch.object(self.sess, "write_input", side_effect=write),
            patch.object(self.hub, "_await_typed_text_settled",
                         AsyncMock(return_value=(self.screen, True, True, .1))),
            patch.object(self.hub, "_capture_submit_diagnostic", return_value=None),
        ):
            result = await self.hub._submit_codex_text(
                self.sess, "refused then typed natively", "\r", steer=steer)
        self.assertTrue(result["enter_failed"])
        self.assertEqual(result["attempts"], 0)
        # No Enter reached the PTY, so nothing was submitted and no proof may be armed.
        self.assertIsNone(steer.expected_text)
        self.assertIsNone(steer.armed_at)
        self.hub._settle_steer(steer, dict(result))
        self.assertEqual((steer.state, steer.recovery_required), ("unconfirmed", True))
        # The user typing those exact words themselves proves nothing about this receipt.
        await self.native_prompt("refused then typed natively")
        self.assertEqual((steer.state, steer.reason), ("unconfirmed", "submit_write_failed"))
        self.assertIsNone(steer.native_ack)

    async def test_cancel_before_the_paste_keeps_the_receipt_retryable(self):
        ahead = self.hub._tui_writer_queue(self.sess).claim("fixture")
        steer = SteerDelivery(text="  cancelled while queued  ")
        claim = self.hub._tui_writer_queue(self.sess).claim("parent_message")
        parked = asyncio.Event()
        wait_turn = TuiWriterClaim.wait_turn

        async def record_park(writer_claim):
            parked.set()
            await wait_turn(writer_claim)

        with patch.object(TuiWriterClaim, "wait_turn", record_park):
            task = asyncio.create_task(self.hub._submit_queued_live_text(
                self.sess, "cancelled while queued", "\r", claim, None, steer.submit_id,
                None, "Message from the console", steer,
            ))
            await asyncio.wait_for(parked.wait(), 3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        ahead.release()
        # Nothing was typed: the cancellation is a clean failure and resending is safe.
        self.assertEqual(self.inputs, [])
        self.assertEqual((steer.state, steer.reason), ("failed", "session_terminated"))
        self.assertTrue(steer.retryable)
        self.assertFalse(steer.recovery_required)

    async def test_codex_superseded_after_the_paste_owes_a_recovery(self):
        async def settle(*args, **kwargs):
            # A Doubao recovery installed a successor under this id while the text settled.
            self.sess.superseded = True
            return self.screen, True, True, .1

        steer = SteerDelivery(text="  landed before the swap  ")
        with patch.object(self.hub, "_await_typed_text_settled", side_effect=settle):
            result = await self.hub._submit_codex_text(
                self.sess, "landed before the swap", "\r", steer=steer)
        # The text is in the composer and the Enter never reached the successor's PTY.
        self.assertEqual(self.inputs, ["\x1b[200~landed before the swap\x1b[201~"])
        self.assertIsNone(result["ok"])
        self.assertEqual((result["reason"], result["recovery_required"]),
                         ("session_superseded", True))
        self.hub._settle_steer(steer, dict(result))
        self.assertEqual((steer.state, steer.recovery_required, steer.retryable),
                         ("unconfirmed", True, False))

    async def test_agy_superseded_after_the_paste_owes_a_recovery(self):
        self.sess.engine = "agy"
        rule = "─" * 30
        self.screen = f"{rule}\n> \n{rule}\n  status"

        async def settle(*args, **kwargs):
            self.sess.superseded = True
            return self.screen, True, True, .1

        steer = SteerDelivery(text="agy landed before the swap")
        with patch.object(self.hub, "_await_typed_text_settled", side_effect=settle):
            result = await self.hub._submit_text_to_tui(
                self.sess, "agy landed before the swap", "\r", steer=steer)
        self.assertEqual(self.inputs, ["\x1b[200~agy landed before the swap\x1b[201~"])
        self.assertIsNone(result["ok"])
        self.assertEqual((result["reason"], result["recovery_required"]),
                         ("session_superseded", True))
        self.hub._settle_steer(steer, dict(result))
        self.assertEqual((steer.state, steer.recovery_required, steer.retryable),
                         ("unconfirmed", True, False))

    async def test_archive_detail_from_existing_columns_and_older_row(self):
        self.sess.conversation_ref = {"session_id": "native-id", "rollout_path": "E:/private/log",
                                      "token": "canary-token", "env": {"SECRET": "value"}}
        git = (str(self.root), "topic", "fixture")
        self.sess.profile_snapshot["spawned_by"] = {"process": r"E:\bin\parent.exe", "pid": 42, "token": "secret"}
        self.sess.files_changed = ["./src/thing.py", "src\\thing.py"] + [f"file-{i}" for i in range(35)]
        with patch.object(self.server.git_identity_cache, "lookup", return_value=git):
            live = await self.view()
            self.assertEqual(live["conversation_ref"], {"session_id": "native-id"})
            listing = (await self.client.get("/api/sessions")).json()
            self.assertEqual(listing["sessions"][0]["conversation_ref"], live["conversation_ref"])
            self.assertNotIn("steer_deliveries", self.sess.to_dict())
            self.sess.archived_at = 1.0
            self.sess.end_reason = "exited"
            self.sess.status = "exited"
            await self.hub.persist_session(self.sess, final=True)
            self.hub.sessions.pop(self.sid)
            detail = await self.view()
            self.assertEqual(detail["turn_id"], live["turn_id"])
            self.assertEqual(detail["spawned_by"], {"process": "parent.exe", "pid": 42})
            self.assertEqual(detail["files_changed"][0], "src/thing.py")
            self.assertEqual(len(detail["files_changed"]), 30)
            self.assertEqual(tuple(detail[key] for key in ("git_root", "worktree_name", "git_repo_label")), git)
            with patch.object(self.hub.db, "get_session_record", AsyncMock(return_value={
                "session_id": self.sid, "status": "exited", "archived_at": 1.0,
            })):
                old = await self.view()
            self.assertEqual((old["turn_id"], old["files_changed"], old["spawned_by"]), (None, [], None))

    async def test_approval_review_inspector_accepts_limit_50(self):
        review = {"review_id": "review-fixture", "session_id": self.sid, "turn_id": self.sess.turn_id,
                  "request_id": "request-fixture", "subject_hash": "fixture", "state": "decided",
                  "risk_tags_json": "[]", "created_at": 1.0, "executed_state": "confirmed",
                  "actor": "approval_reviewer"}
        await self.hub.db.save_approval_review(review)
        response = await self.client.get(self.url + "/approval-reviews", params={"limit": 50})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["session_id"], self.sid)
        self.assertEqual([item["review_id"] for item in response.json()["reviews"]], ["review-fixture"])
