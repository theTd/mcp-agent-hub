import asyncio
import importlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from approval_reviewer_config import validate_config
from fake_terminal_core import FakeTerminal
from hub_persistence import PersistenceUnavailable
from session_manager import AgentSession, HubSessionManager, ScreenRead, omp_approval_request_id
import test_session_approvals as approval_fixtures
import test_doubao_integration as doubao_fixtures
from wait_inbox import WAKE_EVENT_TYPES


class FakeReviewer:
    def __init__(self, decision="approve_once", *, hold=False):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        if not hold:
            self.release.set()
        self.calls = 0
        self.decision = decision

    async def review(self, config, payload, timeout):
        self.calls += 1
        package = json.loads(payload)
        self.entered.set()
        await self.release.wait()
        return json.dumps({
            "nonce": package["nonce"], "subject_hash": package["hub_facts"]["subject_hash"],
            "decision": self.decision, "confidence": 0.99,
            "reason_code": "approved" if self.decision == "approve_once" else "unsafe",
            "summary": "Model verdict",
            **({"suggestion": "deny"} if self.decision == "escalate" else {}),
        })


class IntegrationCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent, prefix="review-integration-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        data = self.root / "data"
        data.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        self.config = {
            "enabled": True, "backend": {"base_url": "https://stub.invalid/v1", "model": "review-test"},
        }
        profiles = data / "agent_profiles.json"
        profiles.write_text(json.dumps({"approval_reviewer": self.config, "concurrency": {"engines": {"omp": 1}}}),
                            encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda hub: hub._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=data)
        self.fake = self.hub.core = FakeTerminal()
        self.hub.review_host.key_guards = {}
        await self.hub.start()
        self.addAsyncCleanup(self.hub.archive_all_sessions_on_shutdown)
        self.backend = self.hub.approval_reviews.backend = FakeReviewer()
        self.screen = {}
        self.sess = self.make_session()

    def make_session(self, engine="omp", sid=None):
        sid = sid or f"{engine}-test"
        sess = AgentSession(sid, engine, engine, "tui", "Test", str(self.work), "unused", [], core=self.fake)
        sess.engine = engine
        sess.status = "running"
        sess.turn_open = True
        sess.profile_snapshot = {"approval_reviewer": {"enabled": True}, "approval_mode": "ask"}
        sess._loop = asyncio.get_running_loop()
        sess.read_screen = lambda **_: ScreenRead(self.screen.get(sid, ""), 0, 0, 120, 36, 0)
        if sid not in self.hub.sessions:
            self.fake.spawn(sid, ["fixture"])
        self.hub.sessions[sid] = sess
        self.hub._on_core_tick()
        return sess

    async def omp(self, command="rm trial.txt", call_id="call", session=None):
        session = session or self.sess
        self.screen[session.session_id] = approval_fixtures.omp_box(f"Command: {command}")
        call = {"tool_name": "bash", "command": command, "args": {"command": command}, "call_id": call_id}
        session._open_transcript_tools[call_id] = call
        return await self.hub.poll_tui_screen_interactions_once(session)

    def task(self, session=None):
        return self.hub.approval_reviews.instances[(session or self.sess).session_id].task

    async def finish(self, session=None):
        if task := self.task(session):
            await asyncio.wait_for(task, 3)
        await self.hub.db.flush()

    def approvals(self, session=None):
        return [ev for ev in self.hub.get_worker_events((session or self.sess).session_id, 0)
                if ev["type"] == "approval_request"]

    def inputs(self, session=None):
        return self.fake.inputs_of((session or self.sess).session_id)



class IntegrationTests(IntegrationCase):
    async def test_wait_hides_review_and_approval_uses_only_one_key(self):
        self.backend.release.clear()
        sid = self.sess.session_id
        handle = (await self.hub.wait_inbox.create([sid]))["wait_handle"]
        inter = await self.omp()
        self.assertEqual(inter["waiting_on"], "reviewer")
        await asyncio.wait_for(self.backend.entered.wait(), 2)
        self.assertEqual(await self.hub.get_pending_interactions(sid), [])
        self.assertFalse(self.hub._request_awaits_parent(sid, inter["request_id"]))
        self.assertEqual(await self.hub._wait_state_snapshot([sid]), {"state": "waiting", "under_review": 1})
        result = await self.hub.wait_inbox.wait(handle, timeout=0.01)
        self.assertEqual((result["state"], result["under_review"]), ("waiting", 1))
        self.assertFalse(self.approvals())

        self.backend.release.set()
        await self.finish()
        self.assertEqual(self.inputs(), ["\x11"])
        reviews = await self.hub.db.list_approval_reviews(sid)
        self.assertEqual(reviews[0]["executed_state"], "sent")
        self.assertEqual(reviews[0]["actor"], "approval_reviewer")
        self.assertEqual(self.hub.sessions.keys(), {sid})
        self.assertFalse(any(name.startswith(("approval_review_", "approval_reviewer_")) for name in WAKE_EVENT_TYPES))
        await self.hub.clear_pending_interaction(self.sess)
        await self.hub.record_worker_event(sid, {"type": "turn_completed", "content": "done"})
        completion = [ev for ev in self.hub.get_worker_events(sid, 0) if ev["type"] == "turn_completed"][-1]
        self.assertEqual(completion["data"]["approval_review_digest"]["approved"], 1)
        messages = await self.hub.db.get_recent_intermediate_messages(sid)
        self.assertTrue(any(row["source"] == "approval_reviewer_proxy" and
                            "[Approval Reviewer -> Approve once]" in row["content"] for row in messages))

    async def test_escalation_wakes_once_with_reason(self):
        self.backend.decision = "escalate"
        handle = (await self.hub.wait_inbox.create([self.sess.session_id]))["wait_handle"]
        await self.omp()
        await self.finish()
        self.assertEqual(len(self.approvals()), 1)
        result = await self.hub.wait_inbox.wait(handle, timeout=0.02)
        self.assertEqual(result["state"], "ask")
        self.assertEqual(result["requests"][0]["review"]["suggestion"], "deny")
        self.assertIn("模型生成，请以原始命令为准", self.approvals()[0]["content"])
        self.assertEqual(self.inputs(), [])

    async def test_ordinary_message_revokes_review(self):
        self.backend.release.clear()
        inter = await self.omp()
        await asyncio.wait_for(self.backend.entered.wait(), 2)
        task = self.task()
        inter["created_at"] -= 1
        await self.hub.deliver_parent_message(self.sess.session_id, "deny", request_id=inter["request_id"])
        await asyncio.gather(task, return_exceptions=True)
        self.backend.release.set()
        self.assertEqual(self.inputs(), ["\x1b"])
        reviews = await self.hub.db.list_approval_reviews(self.sess.session_id)
        self.assertEqual(reviews[0]["actor"], "parent")
        self.assertTrue(any(row["state"] == "abandoned" for row in reviews))
        self.assertFalse(self.approvals())

    async def test_prefix_cap_is_direct_to_parent(self):
        self.sess.profile_snapshot["auto_approve_once_prefixes"] = ["rm trial.txt"]
        self.sess.profile_snapshot["auto_approve_once_uses"] = 20
        inter = await self.omp()
        self.assertTrue(inter["metadata"]["auto_approve_once_cap_reached"])
        self.assertEqual(len(self.approvals()), 1)
        self.assertEqual(self.backend.calls, 0)
        self.assertFalse(self.hub.approval_reviews.instances)

    async def test_omp_guard_rereads_changed_prompt_before_ctrl_q(self):
        self.hub.review_host.key_guards["omp"] = 0.25
        await self.omp()
        await asyncio.wait_for(self.backend.entered.wait(), 2)
        self.screen[self.sess.session_id] = approval_fixtures.omp_box("Command: rm different.txt")
        await self.finish()
        self.assertEqual(self.inputs(), [])
        self.assertEqual(self.approvals()[0]["review"]["reason_code"], "screen_changed")

    async def test_failed_commit_never_sends_key(self):
        flush = self.hub.db.flush

        async def fail_approval(ticket=None, timeout=2.0):
            if ticket is not None:
                raise PersistenceUnavailable("simulated commit failure")
            await flush(ticket, timeout)

        with patch.object(self.hub.db, "flush", side_effect=fail_approval):
            await self.omp()
            await self.finish()
        self.assertEqual(self.inputs(), [])
        self.assertEqual(self.approvals()[0]["review"]["reason_code"], "audit_failure")

    async def test_accepted_config_from_preview_and_queue_kwargs(self):
        opt = {"enabled": True, "notes": "remove the fixture", "max_auto_approvals": 2}
        preview = self.hub.resolve_launch("omp", cwd=str(self.work), approval_reviewer=opt)
        self.assertEqual(preview["approval_reviewer"], opt)
        queued = await self.hub.create_session(
            profile_id="omp", cwd=str(self.work), task="Queued test",
            launch_source="agent", approval_reviewer=opt,
        )
        self.assertEqual(queued.profile_snapshot["approval_reviewer"], opt)
        self.assertEqual(queued.launch_kwargs["approval_reviewer"], opt)
        self.assertTrue(validate_config(self.config).enabled)

    async def test_adoption_cancels_old_snapshot_and_restarts(self):
        self.backend.release.clear()
        inter = await self.omp()
        await asyncio.wait_for(self.backend.entered.wait(), 2)
        old_task = self.task()
        old_id = inter["request_id"]
        new_id = omp_approval_request_id("call")
        fields = self.hub._omp_approval_fields("bash", self.hub.review_host._screen(self.sess),
                                               self.sess._open_transcript_tools["call"])
        adopted = await self.hub.register_pending_interaction(
            self.sess, "approval_request", source="omp_approval_event", request_id=new_id, **fields,
        )
        self.assertIs(adopted, inter)
        self.assertEqual(adopted["aliases"], [old_id])
        self.assertIsNot(old_task, self.task())
        self.backend.release.set()
        await self.finish()
        self.assertEqual(self.inputs(), ["\x11"])
        self.assertFalse(self.approvals())

    async def test_doubao_opaque_and_unconfirmed_repeat(self):
        sess = self.make_session("doubao")
        sid = sess.session_id
        self.screen[sid] = doubao_fixtures.OPAQUE_CONFIRM_CARD.replace(
            "Allow access to these directories?", "Confirm the requested operation?"
        ).replace("是否允许访问以下目录？", "是否执行操作？")
        await self.hub.poll_tui_screen_interactions_once(sess)
        await self.finish(sess)
        self.assertEqual(self.backend.calls, 0)
        self.assertEqual(self.approvals(sess)[0]["review"]["reason_code"], "incomplete_command")
        await self.hub.clear_pending_interaction(sess)
        sess._prompt_quiet_until = 0
        self.screen[sid] = doubao_fixtures.CONFIRM_CARD_MODULE_5501.replace(
            "Remove-Item -Recurse -Force .\\build", "rm old.txt"
        )
        inter = await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertEqual(inter["metadata"]["command"], "rm old.txt")
        await self.finish(sess)
        self.assertEqual(self.inputs(sess), ["\r"])
        sess._doubao_unconfirmed_since[inter["request_id"]] = time.monotonic() - 100
        await self.hub.poll_tui_screen_interactions_once(sess)
        await self.finish(sess)
        self.assertEqual(self.approvals(sess)[-1]["review"]["reason_code"], "unconfirmed_repeat")
        self.assertEqual(self.inputs(sess), ["\r"])

    async def test_doubao_moves_from_persistent_button_to_approve_once(self):
        sess = self.make_session("doubao")
        sid = sess.session_id
        (self.work / "build").mkdir()
        card = doubao_fixtures.CONFIRM_CARD_MODULE_5501
        if os.name != "nt":
            card = card.replace(".\\build", "./build")
        card = card.replace("❯ Allow once\n  Reject\n  Reject and stop", "  Allow once\n❯ Always allow\n  Reject")
        self.screen[sid] = card
        write_input = sess.write_input

        def navigate(key):
            if key == "\x1b[A":
                self.screen[sid] = card.replace("  Allow once\n❯ Always allow", "❯ Allow once\n  Always allow")
            elif key == "\r":
                live = self.hub.review_host._screen(sess)
                self.assertEqual(live["option_actions"][live["selected_index"] - 1], "approve_once")
            return write_input(key)

        with patch.object(sess, "write_input", side_effect=navigate):
            inter = await self.hub.poll_tui_screen_interactions_once(sess)
            self.assertEqual(inter["metadata"]["option_actions"], ["approve_once", "persist", "deny"])
            self.assertEqual(inter["waiting_on"], "reviewer")
            await self.finish(sess)
        self.assertEqual(self.backend.calls, 1)
        self.assertEqual(self.inputs(sess), ["\x1b[A", "\r"])
        reviews = await self.hub.db.list_approval_reviews(sid)
        self.assertEqual(json.loads(reviews[0]["risk_tags_json"]),
                         ["workspace_write", "delete", "recursive_delete", "directory_delete"])

    async def test_doubao_checks_live_cursor_again_before_enter(self):
        sess = self.make_session("doubao")
        sid = sess.session_id
        pending = doubao_fixtures.CONFIRM_CARD_MODULE_5501.replace(
            "Remove-Item -Recurse -Force .\\build", "rm old.txt"
        ).replace("❯ Allow once\n  Reject\n  Reject and stop", "  Allow once\n❯ Always allow\n  Reject")
        self.screen[sid] = pending
        write_input = sess.write_input
        gate = self.hub.approval_reviews._gate

        def navigate(key):
            if key == "\x1b[A":
                self.screen[sid] = pending.replace("  Allow once\n❯ Always allow", "❯ Allow once\n  Always allow")
            return write_input(key)

        async def cursor_moves_during_final_recheck(snapshot):
            result = await gate(snapshot)
            if self.inputs(sess) == ["\x1b[A"]:
                self.screen[sid] = pending
            return result

        with patch.object(sess, "write_input", side_effect=navigate), patch.object(
            self.hub.approval_reviews, "_gate", side_effect=cursor_moves_during_final_recheck
        ):
            await self.hub.poll_tui_screen_interactions_once(sess)
            await self.finish(sess)
        self.assertEqual(self.inputs(sess), ["\x1b[A"])
        self.assertEqual(self.approvals(sess)[0]["review"]["reason_code"], "screen_changed")

    async def test_doubao_ambiguous_or_folder_cards_stay_with_parent(self):
        for index, (label, title, reason) in enumerate((
            ("Always allow", "Allow PowerShell to run a command?", "missing_approve_once"),
            ("Allow once\n  Allow once", "Allow PowerShell to run a command?", "missing_approve_once"),
            ("Allow once", "Allow access to these directories?", "special_prompt"),
        )):
            with self.subTest(label=label, title=title):
                sess = self.make_session("doubao", sid=f"doubao-special-{index}")
                self.screen[sess.session_id] = doubao_fixtures.CONFIRM_CARD_MODULE_5501.replace(
                    "Remove-Item -Recurse -Force .\\build", "rm old.txt"
                ).replace("Allow PowerShell to run a command?", title).replace("❯ Allow once", f"❯ {label}")
                await self.hub.poll_tui_screen_interactions_once(sess)
                await self.finish(sess)
                self.assertEqual(self.approvals(sess)[0]["review"]["reason_code"], reason)
                self.assertEqual(self.inputs(sess), [])
        self.assertEqual(self.backend.calls, 0)

    async def test_replaced_session_drops_late_verdict(self):
        sess = self.make_session("doubao")
        self.backend.release.clear()
        self.screen[sess.session_id] = doubao_fixtures.CONFIRM_CARD_MODULE_5501.replace(
            "Remove-Item -Recurse -Force .\\build", "rm old.txt"
        )
        await self.hub.poll_tui_screen_interactions_once(sess)
        await asyncio.wait_for(self.backend.entered.wait(), 2)
        task = self.task(sess)
        self.make_session("doubao", sess.session_id)
        self.backend.release.set()
        await task
        self.assertEqual(self.inputs(sess), [])
        self.assertFalse(self.approvals(sess))


    async def test_console_respond_cancels_worker_and_records_parent(self):
        self.backend.release.clear()
        inter = await self.omp()
        await asyncio.wait_for(self.backend.entered.wait(), 2)
        task = self.task()
        inter["created_at"] -= 1
        with patch("session_manager.HubSessionManager", return_value=self.hub):
            server = importlib.import_module("server")
        request = AsyncMock()
        request.json.return_value = {"decision": "deny", "request_id": inter["request_id"]}
        with patch.object(server, "hub", self.hub):
            status = await server.get_subagent_status_and_trace(self.sess.session_id)
            self.assertIsNone(status["pending_interaction"])
            result = await server.api_parent_respond(self.sess.session_id, request)
            self.assertTrue(result["response"]["delivered"])
        await asyncio.gather(task, return_exceptions=True)
        self.backend.release.set()
        self.assertEqual(self.inputs(), ["\x1b"])

    async def test_agy_uses_matching_transcript_and_live_digit(self):
        sess = self.make_session("agy")
        self.screen[sess.session_id] = (
            "Requesting permission for command\nrm agy.txt\nRun this command?\n"
            "1. Yes, run command\n4. No, cancel\n"
        )
        sess._agy_response_tools = [{"tool_name": "run_command", "command": "rm agy.txt",
                                     "args": {"CommandLine": "rm agy.txt"}}]
        inter = await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertEqual(inter["metadata"]["command_source"], "transcript")
        await self.finish(sess)
        self.assertEqual(self.inputs(sess), ["1"])

    async def test_start_abandons_incomplete_reviews(self):
        for state in ("queued", "reviewing", "approving"):
            await self.hub.db.save_approval_review({
                "review_id": "rv_" + state, "session_id": "restart-test", "turn_id": "turn",
                "request_id": "request", "subject_hash": "hash", "state": state,
                "executed_state": "decided", "decision": "approve_once",
                "actor": "approval_reviewer", "created_at": time.time(), "risk_tags_json": "[]",
            })
        await self.hub.db.flush()
        await self.hub.archive_all_sessions_on_shutdown()
        with patch.object(HubSessionManager, "_initial_discovery", lambda hub: hub._discovery_ready.set()):
            second = HubSessionManager(self.hub.profiles_path, base_dir=self.hub.base_dir,
                                       data_dir=self.hub.data_dir)
        second.core = FakeTerminal()
        await second.start()
        self.addAsyncCleanup(second.archive_all_sessions_on_shutdown)
        reviews = await second.db.list_approval_reviews("restart-test")
        self.assertEqual({row["state"] for row in reviews}, {"abandoned"})
        self.assertEqual({row["executed_state"] for row in reviews}, {"abandoned", "unknown"})

    async def test_worker_question_stays_with_parent(self):
        inter = await self.hub.register_pending_interaction(
            self.sess, "question", "Choose", "Answer?", ["Yes", "No"], "fixture",
        )
        self.assertEqual(inter["waiting_on"], "parent")
        self.assertEqual((await self.hub._wait_state_snapshot([self.sess.session_id]))["state"], "ask")
        self.assertFalse(self.hub.approval_reviews.instances)

    async def test_pending_intent_is_committed_when_the_key_is_written(self):
        write = self.sess.write_input

        def assert_committed(key):
            with closing(sqlite3.connect(self.hub.db.db_path)) as connection:
                row = connection.execute(
                    "SELECT state, decision FROM approval_reviews WHERE session_id=?",
                    (self.sess.session_id,),
                ).fetchone()
            self.assertEqual(row, ("approving", "approve_once"))
            return write(key)

        with patch.object(self.sess, "write_input", side_effect=assert_committed):
            await self.omp()
            await self.finish()
        self.assertEqual(self.inputs(), ["\x11"])

    async def test_live_launch_and_resume_keep_opt_in(self):
        opt = {"enabled": True, "notes": "Bounded task", "max_auto_approvals": 3}
        with patch.object(AgentSession, "start_pty"), patch.object(self.hub, "_schedule", lambda coro: coro.close()):
            launched = await self.hub.create_session(
                "omp", cwd=str(self.work), approval_reviewer=opt,
            )
        await self.hub.db.flush()
        record = await self.hub.db.get_session_record(launched.session_id)
        resumed = await self.hub._make_resumed_session(
            launched.session_id, record, record["profile_snapshot"], {}, {},
        )
        self.assertEqual(resumed.profile_snapshot["approval_reviewer"], opt)
