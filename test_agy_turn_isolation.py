"""Synthetic AGY permission screens and turn boundaries through the real Hub persistence queue."""
import asyncio
import importlib
import json
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock, Mock, patch

import httpx

import hub_v2_store
import hub_v2_events
import terminal_core
from session_manager import (AgentSession, ApprovalPrincipleRequired, HubSessionManager,
                             agy_prompt_binding, parse_agy_approval_prompt)
from test_approval_reviewer_integration import IntegrationCase
from test_hub_v2_events import assert_command_admitted, memory_backend
from tools import hub_wait
from transcript_feed import build_transcript_feed


SCREEN = """Command
────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
Requesting permission for:
   @'
   import json, glob, os, statistics
   def load(p):
   ⋯ (33 lines hidden)
Run this command?
> 1. Yes, run command
  2. Yes, and always allow in this conversation for commands that start with '@'
import json, glob, os, statistics
def load(p):
    with open(p, encoding='ut...'
  3. Yes, and always allow for commands that start with '@'
import json, glob, os, statistics
def load(p):
    with open(p, encoding='ut...' (Persist to settings.json)
  4. No, cancel
  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command
esc to cancel                                                                                                               auto · Gemini Neon · high · ⚑ 1 needs you · alt+[ agents"""
COMMAND = """@'
import json, glob, os, statistics

def load(p):
    with open(p, encoding='utf-8') as f:
        return json.load(f)
""" + "# fixture\n" * 29 + """print(load('sample.json'))
'@ | python -"""
CALL = {"tool_name": "default_api:run_command", "call_id": "command",
        "command": COMMAND, "args": {"CommandLine": COMMAND}}
# The archive drops empty lines, even ones inside a wrapped option's quoted prefix.
LIVE = SCREEN.replace("statistics\n", "statistics\n\n")


def test_archived_screen_is_recognized():
    assert HubSessionManager._last_screen_text(None, {"screen_text": LIVE}) == SCREEN
    parsed = parse_agy_approval_prompt(SCREEN)
    assert [o["action"] for o in parsed["options"]] == ["approve_once", "approve_session", "persist", "deny"]


def test_anchored_file_permission_keeps_the_displayed_one_shot_digit():
    panel = ("╭──────╮\n│ Read: W:/fixture/notes.txt\n╰──────╯\nAllow access to this file?\n"
             "2. Yes, allow once\n3. No, deny\nesc to cancel\n")
    parsed = parse_agy_approval_prompt(panel)
    assert parsed and [(o["key"], o["action"]) for o in parsed["options"]] == [
        ("2", "approve_once"), ("3", "deny")]
    assert not parse_agy_approval_prompt(panel.replace("3. No", "2. No"))
    assert not parse_agy_approval_prompt(panel.replace("2. Yes", "0. Yes"))
    assert not parse_agy_approval_prompt(panel.replace("Allow access to this file?", "Unrelated?"))
    assert not parse_agy_approval_prompt(panel.replace("Allow access to this file?", "Run this command?"))
    assert not parse_agy_approval_prompt(panel.replace("3. No", "4. No"))


def test_quoted_command_is_not_a_persistent_grant():
    screen = ("Run this command?\n1. Yes, run command\n"
              "2. Yes, always allow in this conversation for commands that start with 'cat settings.json persist'\n"
              "3. Yes, always allow 'cat' in settings.json\n4. No, cancel\nesc to cancel")
    assert [o["action"] for o in parse_agy_approval_prompt(screen)["options"]] == [
        "approve_once", "approve_session", "persist", "deny"]
    persisted = screen.replace("'cat settings.json persist'", "'cat' (Persist to 'settings.json')")
    assert parse_agy_approval_prompt(persisted)["options"][1]["action"] == "persist"


def test_archived_screen_binds_only_one_matching_command():
    parsed = parse_agy_approval_prompt(SCREEN)
    assert agy_prompt_binding(parsed, [CALL])[1:3] == (COMMAND, CALL)
    other = dict(CALL, call_id="other", command=COMMAND + " --other")
    assert agy_prompt_binding(parsed, [CALL, other])[1:3] == (None, None)
    for change in ({"call_id": ""}, {"command": COMMAND.replace("def load", "def read")}):
        assert agy_prompt_binding(parsed, [dict(CALL, **change)])[1:3] == (None, None)


def test_live_blank_rows_and_narrow_terminal():
    core = terminal_core.Core(notify=lambda: None, log=lambda line: None)
    try:
        for cols in (200, 56, 32):
            key = f"modal-{cols}"
            core.attach_text(key, cols=cols, rows=55)
            core.feed(key, LIVE.replace("\n", "\r\n"))
            text = core.screen(key, 0)["text"]
            parsed = parse_agy_approval_prompt(text)
            assert parsed, text
            assert [o["action"] for o in parsed["options"]] == ["approve_once", "approve_session", "persist", "deny"]
            assert agy_prompt_binding(parsed, [CALL])[1] == COMMAND
    finally:
        core.kill_all(2000)
        core.shutdown()


def test_wrapped_permission_variants():
    for header in ("Allow calling this tool?", "Allow access to this file?", "Accept this file edit?"):
        text = f"{header}\n> 1. Yes, allow\n\n  2. Yes, always allow\n(Persist to settings.json)\n\n  3. No, deny\nesc to cancel"
        assert [o["action"] for o in parse_agy_approval_prompt(text)["options"]] == ["approve_once", "persist", "deny"]
    assert parse_agy_approval_prompt("Allow access to this file?\nYes, allow\nNo, deny")
    assert not parse_agy_approval_prompt("ordinary output\n1. Yes\n\n2. No\nesc to cancel")
    assert not parse_agy_approval_prompt("Run this command?\n1. Yes\n\nother output\n2. No")
    scrolled = LIVE[LIVE.index("> 1."):]
    assert parse_agy_approval_prompt(scrolled)["command"] == ""
    tail = LIVE[LIVE.index("  4."):].replace("expand", "exp\nand")
    assert parse_agy_approval_prompt(tail)["options"] == [{"action": "deny", "label": "No, cancel", "key": "4"}]
    assert not parse_agy_approval_prompt(tail.split("esc to cancel")[0])
    assert not parse_agy_approval_prompt(scrolled.split("↑/↓")[0])
    assert not parse_agy_approval_prompt(LIVE.replace("def load(p):\n    with", "1. Yes\n    with"))
    for marker in ("⋯ (1 line hidden)", "… (37 lines hidden)", "... (256 lines hidden)"):
        parsed = parse_agy_approval_prompt(LIVE.replace("⋯ (33 lines hidden)", marker))
        assert agy_prompt_binding(parsed, [CALL])[1] == COMMAND


def test_ambiguous_output_stays_separate_in_feed():
    events = [
        {"seq": 1, "type": "tool_call", "data": {"tool": "run_command", "call_id": "a"}},
        {"seq": 2, "type": "tool_call", "data": {"tool": "read_file", "call_id": "b"}},
        {"seq": 3, "type": "tool_result", "data": {"unattributed": True, "output": "unknown"}},
    ]
    def outputs():
        feed = build_transcript_feed(session_id="fixture", events=events, meta={"status": "running"})
        return [e["tool"]["output"] for e in feed["entries"] if e["kind"] == "tool"]
    assert outputs() == ["", "", "unknown"]
    events.append({"seq": 4, "type": "tool_result",
                   "data": {"call_id": "a", "output": "known", "closed_call_ids": ["a", "b"]}})
    assert outputs() == ["known", "", "unknown"]


def test_new_turn_does_not_claim_previous_answer():
    sess = AgentSession("test", "agy", "test", "tui", "test", ".", "unused", [])
    sess.set_final_response("historic", "report_complete_mcp")
    previous = sess.turn_id
    owner = Mock(_doubao_recovery={})
    HubSessionManager.begin_new_turn(owner, sess, "running")
    view = sess.to_dict()
    assert view["final_response"] is view["final_response_source"] is None
    assert (view["previous_turn_answer"], view["previous_turn_id"]) == ("historic", previous)
    assert not view["completion_reported"]
    feed = build_transcript_feed(session_id="test", events=[], meta=view)
    assert feed["final_response"] is None
    historical, = [e for e in feed["entries"] if e["kind"] == "final"]
    assert historical["previous_turn"] and historical["text"] == "historic"
    sess.set_final_response("fresh", "native_transcript")
    assert sess.to_dict()["final_response"] == "fresh"


def test_failed_wait_does_not_claim_completion():
    hub = HubSessionManager.__new__(HubSessionManager)
    sess = AgentSession("test", "agy", "test", "tui", "test", ".", "unused", [])
    hub.sessions = {"test": sess}
    for status in ("terminated", "failed", "interrupted", "crashed", "exited"):
        sess.status = status
        result = asyncio.run(hub._wait_state_snapshot(["test"]))
        assert result["state"] == "failed"
        assert result["results"][0]["outcome"] == status


def assert_restored(conn, hub, sess, original):
    task = hub_v2_store.task_for(conn, sess.session_id)["payload"]
    assert (task["turn_id"], task["state"]) == (original, "completed")
    assert_command_admitted(conn, hub, sess, original, "send_message",
                            dict(text="retry", intent="message", allow_wake=False))


def test_failed_queued_submit_rolls_back_v2_without_accepting_late_events():
    async def check(conn):
        db = memory_backend(conn)
        sess = AgentSession("s", "agy", "test", "tui", "test", ".", "unused", [])
        sess.engine, sess.status, sess.completion_reported = "agy", "completed", True
        sess.profile_snapshot = {"v2_context": {"scope_refs": ["fixture"]}}
        sess.set_final_response("historic", "report_complete_mcp")
        sess.is_process_alive = lambda: True
        hub = HubSessionManager.__new__(HubSessionManager)
        hub.sessions, hub._doubao_recovery = {"s": sess}, {}
        hub.queued_launches, hub._launching_queued = {}, {}
        hub.wait_inbox, hub._kick_queue = Mock(), Mock()
        hub.db = Mock(upsert_session=AsyncMock(side_effect=db.upsert_session))
        hub._archive_payload = Mock(return_value={})
        hub._publish_undelivered = hub.record_worker_event = AsyncMock()
        hub._submit_text_to_tui = AsyncMock(return_value=dict(ok=False, reason="composer_unavailable", attempts=0))
        original = sess.turn_id
        before = dict(sess.to_dict(), turn_completion_emitted=True, from_previous_turn=False)
        hub_v2_events.transition(conn, "s", "completed", turn_id="older", context=hub_v2_events.context(sess))
        await hub.persist_session(sess)
        hub.begin_new_turn(sess, status="running")
        before["opened_turn_id"] = sess.turn_id
        await hub.persist_session(sess)
        speculative, ctx = sess.to_dict(), hub_v2_events.context(sess)
        assert hub_v2_store.task_for(conn, "s")["payload"]["turn_id"] == sess.turn_id != original
        rollback = dict(ctx, rollback_from_turn_id=sess.turn_id)
        for target, provenance in (("older", rollback), (original, dict(rollback, session_instance="stale"))):
            hub_v2_events.transition(conn, "s", "completed", turn_id=target, context=provenance)
            assert hub_v2_store.task_for(conn, "s")["payload"]["turn_id"] == sess.turn_id
        await hub._submit_queued_live_text(sess, "follow up", "\r", hub._tui_writer_queue(sess).claim("test"), before)
        assert db.get_session_record("s")["turn_id"] == sess.turn_id == original
        assert_restored(conn, hub, sess, original)
        hub_v2_events.observe(conn, speculative, ctx)
        assert hub_v2_store.task_for(conn, "s")["payload"]["turn_id"] == original

    with closing(sqlite3.connect(":memory:")) as conn:
        asyncio.run(check(conn))


def test_legacy_exit_quarantine_distinguishes_false_from_null():
    with closing(sqlite3.connect(":memory:")) as conn:
        db = memory_backend(conn)
        hub = HubSessionManager.__new__(HubSessionManager)
        hub.sessions, hub.queued_launches, hub._launching_queued = {}, {}, {}
        hub.db = Mock(get_session_record=AsyncMock(side_effect=db.get_session_record))
        for flag in (None, 0):
            sid = f"legacy-{flag}"
            conn.execute("""INSERT INTO sessions(session_id, status, completion_reported, final_response,
                         final_response_source, previous_turn_id, turn_id, archived_at)
                         VALUES(?, 'exited', ?, 'historic', 'native_transcript', 'new', 'new', 1)""", (sid, flag))
            record = db.get_session_record(sid)
            expected = "historic" if flag is None else None
            assert record["final_response"] == expected
            if flag == 0:
                assert record["previous_turn_answer"] == "historic"
                assert record["previous_turn_id"] is None
            for rows in (db.list_persisted_sessions(include_archived=True), db.list_archived()):
                compact = next(row for row in rows if row["session_id"] == sid)
                assert compact["has_final_response"] == int(flag is None)
            wait = asyncio.run(hub._wait_state_snapshot([sid]))
            assert wait["results"][0]["final_response"] == expected
            assert wait["results"][0]["outcome"] == ("answered" if flag is None else "exited")


def test_sparse_update_preserves_answer_when_both_turn_ids_are_null():
    with closing(sqlite3.connect(":memory:")) as conn:
        db = memory_backend(conn)
        row = AgentSession("s", "agy", "test", "tui", "test", ".", "unused", []).to_dict()
        row.update(turn_id=None, final_response="historic", status="completed", completion_reported=True)
        db.upsert_session(row)
        conn.execute("UPDATE sessions SET turn_id=NULL WHERE session_id='s'")
        del row["final_response"]
        db.upsert_session(row)
        assert db.get_session_record("s")["final_response"] == "historic"


def test_recovery_during_summary_does_not_promote_old_answer():
    hub = HubSessionManager.__new__(HubSessionManager)
    sess = AgentSession("s", "doubao", "test", "tui", "test", ".", "unused", [])
    sess.status, sess.completion_reported = "completed", True
    sess.set_final_response("historic", "transcript_summarizer")
    hub.sessions, hub._release_death_slot, hub.persist_session = {"s": sess}, Mock(), AsyncMock()
    hub.db = Mock(get_recent_tool_calls=AsyncMock(return_value=[]),
                  get_recent_intermediate_messages=AsyncMock(return_value=[]))
    hub.summarizer_registry = Mock()

    async def recover(*args, **kwargs):
        hub._begin_recovered_turn(sess)
        return {"latest_conclusion": "historic", "last_assistant_text": "historic"}

    with patch("session_manager.asyncio.to_thread", recover):
        summary = asyncio.run(hub.summarize_transcript("s"))
    assert sess.final_response is summary["latest_conclusion"] is summary["last_assistant_text"] is None
    assert sess.previous_turn_answer == "historic"


class HubRegressionTests(IntegrationCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        with patch("session_manager.HubSessionManager", return_value=self.hub):
            self.server = importlib.import_module("server")
        self.enterContext(patch.object(self.server, "hub", self.hub))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.server.app), base_url="http://127.0.0.1"))

    async def get(self, route):
        response = await self.client.get("/api/" + route)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def wait(self, handle):
        return await self.get(f"wait/{handle}?timeout=0.1&ask_coalesce_ms=0")

    async def parallel(self):
        sess = self.make_session("agy")
        path = self.work / ".system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)
        path.touch()
        sess.resume_attach = True
        sess.conversation_ref = {"brain_dir": str(self.work)}
        watch = self.hub._schedule(self.hub._watch_agy_transcript(sess, self.root))

        async def stop_watch():
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)

        self.addAsyncCleanup(stop_watch)
        self.append_record(path, {"type": "PLANNER_RESPONSE", "tool_calls": json.dumps([
            {"id": "read", "name": "read_file", "args": {"Path": json.dumps("sample.json")}},
            {"id": "command", "name": CALL["tool_name"], "args": {"CommandLine": json.dumps(COMMAND)}},
        ])})
        self.append_record(path, {"type": "GENERIC", "call_id": "", "content": "synthetic read output"})
        async with asyncio.timeout(5):
            while not any(ev["type"] == "tool_result" for ev in self.hub.worker_events):
                await asyncio.sleep(.02)
        return sess, path

    async def test_parallel_result_never_guesses_the_latest_call(self):
        sess, path = await self.parallel()
        sid = sess.session_id
        read, command = await self.hub.db.get_recent_tool_calls(sid)
        self.assertEqual(command["tool_name"], CALL["tool_name"])
        self.assertEqual(command["status"], "running")
        self.assertFalse(command["output_summary"])
        self.assertEqual(len(sess._agy_response_tools), 2)
        self.append_record(path, {"type": "GENERIC", "call_id": "command", "content": "command output"})
        async with asyncio.timeout(5):
            while len([ev for ev in self.hub.worker_events if ev["type"] == "tool_result"]) < 2:
                await asyncio.sleep(.02)
        read, command = await self.hub.db.get_recent_tool_calls(sid)
        self.assertEqual((command["status"], command["output_summary"]), ("completed", "command output"))
        self.assertEqual(read["status"], "completed")
        self.assertFalse(sess._agy_response_tools)

    async def test_reviewer_wait_and_resolution(self):
        sess, _ = await self.parallel()
        self.backend.decision = "escalate"
        sid = sess.session_id
        handle = (await self.hub.wait_inbox.create([self.sess.session_id, sid]))["wait_handle"]
        self.screen[sid] = LIVE
        inter = await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIsNotNone(inter)
        rid = inter["request_id"]
        self.assertEqual(inter["metadata"]["command"], COMMAND)
        self.assertEqual(inter["metadata"]["call_id"], "command")
        self.assertFalse(inter["metadata"]["command_truncated"])
        await self.finish(sess)
        self.assertFalse(self.inputs(sess))
        await self.hub.record_worker_event(self.sess.session_id, {"type": "turn_completed", "content": "other"})
        for _ in range(2):
            wake = await self.wait(handle)
            self.assertEqual(wake["state"], "ask")
            self.assertEqual([req["request_id"] for req in wake["requests"]], [rid])
        self.assertEqual([e["request_id"] for e in self.approvals(sess)], [rid])
        self.assertEqual((await self.hub.db.list_approval_reviews(sid))[0]["request_id"], rid)
        # A full native command is available for human review. The existing L1
        # policy still rejects an agent approval of a literal newline.
        with self.assertRaisesRegex(ApprovalPrincipleRequired, "incomplete_command"):
            await self.hub.respond_to_interaction(
                sid, decision="approve_once", request_id=rid, require_principle=True,
                approval_principle="Allow only this read of the local synthetic JSON fixture.")
        self.assertFalse(self.inputs(sess))
        await self.hub.respond_to_interaction(sid, decision="approve_once", request_id=rid)
        self.assertEqual(self.inputs(sess), ["1"])
        self.screen[sid] = "Generating..."
        await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIsNone(sess.pending_interaction)
        self.assertEqual((await self.wait(handle))["state"], "waiting")
        await self.hub.db.flush()
        with closing(sqlite3.connect(self.hub.db.db_path)) as conn:
            obj = hub_v2_store.current(conn, inter["v2_request_id"])["payload"]
            self.assertEqual(obj["native_request_id"], rid)
            self.assertEqual(obj["state"], "resolved")

    async def test_missing_command_cannot_be_approved(self):
        sess = self.make_session("agy")
        sid = sess.session_id
        self.screen[sid] = LIVE[LIVE.index("> 1."):]
        with patch("session_manager.AGY_BOX_CALL_WAIT_SEC", .01):
            inter = await self.hub.poll_tui_screen_interactions_once(sess)
        await self.finish(sess)
        self.assertTrue(inter["metadata"]["command_truncated"])
        with self.assertRaisesRegex(ApprovalPrincipleRequired, "incomplete_command"):
            await self.hub.respond_to_interaction(
                sid, decision="approve_once", request_id=inter["request_id"], require_principle=True,
                approval_principle="Allow only this read of the local synthetic JSON fixture.")
        self.assertFalse(self.inputs(sess))

    async def test_scrolled_panel_without_allow_key_can_only_be_cancelled(self):
        sess = self.make_session("agy")
        sid = sess.session_id
        self.screen[sid] = LIVE[LIVE.index("  3."):]
        inter = await self.hub.poll_tui_screen_interactions_once(sess)
        await self.finish(sess)
        self.assertEqual(inter["metadata"]["option_actions"], ["deny"])
        self.assertFalse(self.inputs(sess))
        await self.hub.respond_to_interaction(sid, decision="deny", request_id=inter["request_id"])
        self.assertEqual(self.inputs(sess), ["4"])

    async def test_delivery_context(self):
        self.backend.decision = "escalate"
        for text, expected in ((LIVE, "pending_approval"), ("Generating...", "executing"),
                               ("Worked for 4s\nesc to cancel", "composer_unavailable")):
            with self.subTest(expected=expected):
                sess = self.make_session("agy", "agy-" + expected)
                sid = sess.session_id
                sess._agy_response_tools = [CALL]
                self.screen[sid] = text
                handle = (await self.hub.wait_inbox.create([sid]))["wait_handle"]
                sess.wait_handle = handle
                with patch.object(self.server, "ensure_profiles_loaded"):
                    receipt = await self.server.send_to_subagent(sid, "only one attempt")
                self.assertTrue(receipt["accepted"])
                async with asyncio.timeout(5):
                    while not sess.undelivered_messages:
                        await asyncio.sleep(.02)
                item, = sess.undelivered_messages
                self.assertEqual(item["message_id"], receipt["delivery"]["submit_id"])
                self.assertEqual(item["delivery_context"], expected)
                self.assertTrue(item["confirmed_failure"])
                self.assertFalse(self.inputs(sess))
                if expected == "pending_approval":
                    await self.finish(sess)
                    rid = sess.pending_interaction["request_id"]
                    self.assertEqual(item["interaction"]["request_id"], rid)
                    failure, = (e for e in self.hub.worker_events if e["type"] == "delivery_failed"
                                and e["session_id"] == sid)
                    self.assertEqual(failure["interaction"]["request_id"], rid)
                    self.assertEqual((await self.wait(handle))["requests"][0]["request_id"], rid)
                    await self.hub.clear_pending_interaction(sess)
                else:
                    self.assertEqual(item["reason"], "composer_unavailable")
                woke = await self.wait(handle)
                self.assertEqual(woke["messages"][0]["delivery_context"], expected)

    async def test_failed_idle_send_restores_the_original_turn(self):
        sess = self.make_session("agy")
        sess.profile_snapshot["v2_context"] = {"scope_refs": ["fixture"]}
        sid, original = sess.session_id, sess.turn_id
        handle = (await self.hub.wait_inbox.create([sid], turn_ids={sid: original}))["wait_handle"]
        await self.hub.record_telemetry(sid, {"hook_event": "TurnComplete", "final_assistant_text": "historic"})
        self.assertEqual((await self.wait(handle))["final_response"], "historic")
        await self.hub.deliver_parent_message(sid, "follow up")
        async with asyncio.timeout(5):
            while not sess.undelivered_messages:
                await asyncio.sleep(.02)
        self.assertEqual((sess.turn_id, sess.final_response), (original, "historic"))
        self.assertEqual((await self.wait(handle))["state"], "undelivered")
        self.assertEqual((await self.wait(handle))["results"][0]["turn_id"], original)
        claim = self.hub._tui_writer_queue(sess).claim("check")
        try:
            await asyncio.wait_for(claim.wait_turn(), 5)
        finally:
            claim.release()
        await self.hub.db.flush()
        with closing(sqlite3.connect(self.hub.db.db_path)) as conn:
            assert_restored(conn, self.hub, sess, original)

    async def resumed(self, engine="agy"):
        old = self.sess if self.sess.engine == engine else self.make_session(engine, "resume-" + engine)
        sid = old.session_id
        old.profile_snapshot.update(engine=engine, cwd=str(self.work))
        handle = (await self.hub.wait_inbox.create([sid], turn_ids={sid: old.turn_id}))["wait_handle"]
        old.wait_handle = handle
        await self.hub.record_telemetry(sid, {"hook_event": "TurnComplete", "final_assistant_text": "historic"})
        self.assertEqual((await self.wait(handle))["final_response"], "historic")
        self.hub.sessions.pop(sid)
        launch = {"engine": engine, "command": "unused", "args": [], "env": {}, "cwd": str(self.work),
                  "message_mode": "agy_interactive_flag" if engine == "agy" else "positional"}

        async def fake_start(*args, **kwargs):
            # The fixture terminal already owns this id. No engine or background
            # watcher is started, and only the test can produce the next answer.
            self.hub.sessions[sid].status = "running"
            self.hub._on_core_tick()

        with (patch.object(self.hub, "compute_resumable", return_value=(True, "")),
              patch.object(self.hub, "build_resume_launch", return_value=launch),
              patch.object(self.hub, "_pretrust_claude_folders"),
              patch.object(self.hub, "_start_with_claim_retry", fake_start),
              patch.object(self.hub, "_schedule", lambda coro: coro.close())):
            receipt = await self.hub.resume_subagent(sid, text="second task")
        self.assertTrue(receipt["resumed"])
        sess = receipt["session"]
        self.assertNotEqual(old.turn_id, sess.turn_id)
        return sess, handle

    async def test_terminated_resume_sqlite_and_public_reads(self):
        sess, handle = await self.resumed()
        sid = sess.session_id
        with patch.object(self.hub, "summarize_transcript", return_value={"latest_conclusion": "historic"}):
            stopped = await self.server.terminate_subagent(sid)
            self.assertTrue(stopped["interrupted"])
            self.assertIsNone(stopped["final_response"])
            self.assertEqual(stopped["progress"]["previous_turn_answer"], "historic")
            with self.subTest(surface="commit"):
                self.assertTrue(stopped["persisted_in_sqlite"])
            await self.hub.db.flush()
            with closing(sqlite3.connect(self.hub.db.db_path)) as conn, self.subTest(surface="raw"):
                self.assertEqual(conn.execute("SELECT final_response,final_response_source FROM sessions WHERE session_id=?",
                                              (sid,)).fetchone(), (None, None))
            for live in (True, False):
                if live:
                    # close_session removes its object. Also exercise the phase
                    # where a stopped object is still present during exit drain.
                    self.hub.sessions[sid] = sess
                else:
                    self.hub.sessions.pop(sid)
                with self.subTest(live=live, surface="wait"):
                    result = await self.wait(handle)
                    if "results" not in result:
                        result = await self.wait(handle)
                    self.assertEqual(result["state"], "failed")
                    with patch.object(hub_wait, "poll_once", return_value=result):
                        _, result = hub_wait.wait_until_settled("http://127.0.0.1/fixture", 1, .01)
                    row, = result["results"]
                    self.assertEqual(row["turn_id"], sess.turn_id)
                    self.assertEqual((row["outcome"], row["final_response"]), ("terminated", None))
                for name, view in (
                    ("record", await self.hub.db.get_session_record(sid)),
                    ("trace", await self.server.get_subagent_status_and_trace(sid)),
                    ("feed", await self.hub.get_transcript_view(sid)),
                    ("final", await self.server.get_subagent_final_response(sid)),
                    ("screen", await self.server.read_subagent_screen(sid)),
                    ("session", await self.get("sessions/" + sid)),
                    ("archive", await self.get("archive/" + sid)),
                ):
                    with self.subTest(live=live, surface=name):
                        self.assertIsNone(view["final_response"])
                        self.assertIsNone(view.get("final_response_source"))
                        self.assertNotEqual(view.get("outcome"), "answered")
                        if name in ("record", "final", "archive"):
                            self.assertEqual(view["previous_turn_answer"], "historic")

    async def test_crash_is_not_an_answer(self):
        sess, _ = await self.resumed("claude")
        sess.status = "crashed"
        await self.hub.persist_session(sess)
        snap = await self.hub._wait_state_snapshot([sess.session_id])
        self.assertEqual(snap["results"][0]["outcome"], "crashed")
        self.assertIsNone(snap["results"][0]["final_response"])

    async def test_legacy_terminated_answer_is_history_only(self):
        sess, handle = await self.resumed()
        sid = sess.session_id
        await self.hub.db.flush()
        self.hub.sessions.pop(sid)
        with closing(sqlite3.connect(self.hub.db.db_path)) as conn:
            # Recreate the fields available in a pre-fix interrupted row.
            conn.execute("""UPDATE sessions SET status='terminated', completion_reported=0,
                         final_response='historic', final_response_source='native_transcript',
                         previous_turn_answer=NULL, previous_turn_answer_source=NULL, previous_turn_id=NULL
                         WHERE session_id=?""", (sid,))
            conn.commit()
        view = await self.server.get_subagent_final_response(sid)
        self.assertIsNone(view["final_response"])
        self.assertIsNone(view["final_response_source"])
        self.assertEqual(view["previous_turn_answer"], "historic")
        result = await self.wait(handle)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["results"][0]["outcome"], "terminated")
        self.assertIsNone(result["results"][0]["final_response"])
        for reported in (0, None):
            with closing(sqlite3.connect(self.hub.db.db_path)) as conn:
                conn.execute("""UPDATE sessions SET status='exited', completion_reported=?,
                             previous_turn_id=turn_id WHERE session_id=?""", (reported, sid))
                conn.commit()
            expected = "historic" if reported is None else None
            for read in (self.server.get_subagent_final_response, self.server.get_subagent_status_and_trace,
                         self.server.read_subagent_screen):
                self.assertEqual((await read(sid))["final_response"], expected)
            record = await self.hub.db.get_session_record(sid)
            if reported == 0:
                self.assertIsNone(record["previous_turn_id"])
                self.assertEqual(record["previous_turn_answer"], "historic")
            rows = await self.hub.db.list_persisted_sessions(include_archived=True)
            self.assertEqual(next(r for r in rows if r["session_id"] == sid)["has_final_response"],
                             int(reported is None))
            new = await self.hub.wait_inbox.create([sid], turn_ids={sid: sess.turn_id})
            result = (await self.wait(new["wait_handle"]))["results"][0]
            self.assertEqual(result["outcome"], "answered" if reported is None else "exited")
            self.assertEqual(result["final_response"], expected)

    async def test_completed_resume(self):
        sess, handle = await self.resumed("omp")
        sid = sess.session_id
        await self.hub.record_telemetry(sid, {"hook_event": "TurnComplete", "final_assistant_text": "fresh"})
        for live in (True, False):
            if not live:
                self.hub.sessions.pop(sid)
            result = await self.wait(handle)
            self.assertEqual((result["state"], result["final_response"]), ("done", "fresh"))
            self.assertEqual(result["results"][0]["outcome"], "answered")
            self.assertEqual((await self.server.get_subagent_final_response(sid))["final_response"], "fresh")
            self.assertEqual((await self.server.get_subagent_status_and_trace(sid))["final_response"], "fresh")
            self.assertEqual((await self.hub.db.get_session_record(sid))["previous_turn_answer"], "historic")
