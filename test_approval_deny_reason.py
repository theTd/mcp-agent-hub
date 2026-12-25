"""Comprehensive tests for approval deny_reason policy (Agent required, human optional),
auto-send across engines, unified turn-completion hold, entry-point wiring, and related fixes."""
import asyncio
import importlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastmcp import Client

import agent_guidance
from fake_terminal_core import FakeTerminal
from session_manager import (
    AgentSession,
    ApprovalDenyReasonRequired,
    ApprovalPrincipleRequired,
    DENY_REASON_FILLERS,
    HubSessionManager,
    ScreenRead,
    deny_reason_is_usable,
)
from test_doubao_integration import _FakeDoubaoConfirmCard
from test_session_approvals import MODAL as CODEX_MCP_MODAL


def _mcp_data(result):
    if getattr(result, "data", None) is not None:
        return result.data
    return json.loads(result.content[0].text)


class DenyReasonValidatorAndGuidanceTests(unittest.TestCase):
    def test_deny_reason_is_usable_rejects_empty_single_char_and_all_fillers(self):
        for bad in ("", "   ", None, "x", ".", "!", "不", "a!", "  ?  "):
            with self.subTest(bad=bad):
                self.assertFalse(deny_reason_is_usable(bad))
        for filler in DENY_REASON_FILLERS:
            for variant in (filler, filler.upper(), f"  {filler}!  ", f"{filler}。"):
                with self.subTest(variant=variant):
                    self.assertFalse(deny_reason_is_usable(variant))
        for good in ("不要删", "先别推", "改用只读", "use rg", "别删", "不要修改主分支，改用临时工作树"):
            with self.subTest(good=good):
                self.assertTrue(deny_reason_is_usable(good))

    def test_exception_hierarchy_and_guidance_fixes(self):
        exc = ApprovalDenyReasonRequired("missing", reason_code="deny_reason_required", detail="empty")
        self.assertIsInstance(exc, ApprovalPrincipleRequired)
        self.assertIsInstance(exc, ValueError)
        self.assertEqual(exc.code, "deny_reason_required")
        self.assertEqual(exc.reason_code, "deny_reason_required")

        instructions = agent_guidance.SERVER_INSTRUCTIONS
        self.assertIn("deny_reason", instructions)
        self.assertIn("deny_reason_required", instructions)
        self.assertIn("--deny-reason", instructions)
        self.assertIn("principle_recorded", instructions)
        self.assertNotIn("approval_principle_recorded", instructions)
        self.assertIn("DELETE /api/sessions/{id}/approval-principles/{principle_id}", instructions)


class ApprovalDenyReasonEngineAndHoldTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="hub-deny-reason-")
        self.root = Path(self.temp.name)
        profiles = self.root / "profiles.json"
        profiles.write_text('{"profiles":{}}', encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        self.fake = FakeTerminal()
        self.hub.core = self.fake
        await self.hub.start()
        with patch("session_manager.HubSessionManager", return_value=self.hub):
            self.server = importlib.import_module("server")
        self.hub_patch = patch.object(self.server, "hub", self.hub)
        self.hub_patch.start()
        self.screens = {}

    async def asyncTearDown(self):
        self.hub_patch.stop()
        await self.hub.archive_all_sessions_on_shutdown()
        self.temp.cleanup()

    def make_session(self, engine: str, sid: str, *, screen: str = ""):
        sess = AgentSession(
            sid, engine, engine, "tui", "DenyTest", str(self.root), "unused", [], core=self.fake
        )
        sess.engine = engine
        sess.status = "running"
        sess.turn_open = True
        sess._loop = asyncio.get_running_loop()
        self.hub.sessions[sid] = sess
        self.fake.spawn(sid, ["fixture"])
        self.hub._on_core_tick()
        self.screens[sid] = screen
        sess.read_screen = lambda **kw: ScreenRead(self.screens.get(sid, ""), 0, 0, 120, 38, 0)
        return sess

    async def register_approval(
        self,
        sess: AgentSession,
        *,
        options=None,
        option_actions=None,
        metadata=None,
        request_id=None,
        kind="approval_request",
    ):
        opts = options if options is not None else [
            "Approve once", "Approve for this session", "Reject", "Reject with feedback"
        ]
        acts = option_actions if option_actions is not None else [
            "approve_once", "approve_session", "deny", "deny_feedback"
        ]
        meta = dict(metadata or {})
        meta.setdefault("option_actions", acts)
        meta.setdefault("command", "rm -rf build")
        inter = await self.hub.register_pending_interaction(
            sess,
            kind=kind,
            title="Approve command",
            prompt="Run rm -rf build?",
            options=opts,
            source="test",
            request_id=request_id or f"req-{sess.session_id}",
            metadata=meta,
        )
        inter["created_at"] = time.time() - 5.0
        return inter

    async def test_conflict_rules_and_standalone_deny_reason_never_approves(self):
        sess = self.make_session("claude", "claude-conflict")
        inter = await self.register_approval(sess)

        # Mismatched deny_reason and custom_input -> ValueError
        with self.assertRaisesRegex(ValueError, "不一致"):
            await self.hub.respond_to_interaction(
                sess.session_id, decision="deny", deny_reason="不要删文件", custom_input="改用只读",
                request_id=inter["request_id"],
            )

        # Approving decision or approving option_index with deny_reason -> ValueError (both human & Agent)
        for req_flag in (False, True):
            for kwargs in (
                {"decision": "approve", "deny_reason": "不要删文件"},
                {"decision": "approve_session", "deny_reason": "不要删文件"},
                {"option_index": 1, "deny_reason": "不要删文件"},
                {"option_index": 2, "deny_reason": "不要删文件"},
            ):
                with self.subTest(require_principle=req_flag, kwargs=kwargs), \
                        self.assertRaisesRegex(ValueError, "允许类决定不能携带 deny_reason"):
                    await self.hub.respond_to_interaction(
                        sess.session_id, request_id=inter["request_id"],
                        require_principle=req_flag, **kwargs,
                    )

        # Agent entry (require_principle=True): bare deny and filler deny_reason ->
        # ApprovalDenyReasonRequired, zero keys written, pending interaction intact.
        for kwargs in (
            {"decision": "deny"},
            {"decision": "deny", "deny_reason": ""},
            {"decision": "deny", "deny_reason": "拒绝"},
            {"decision": "deny", "custom_input": "no"},
            {"option_index": 3},
            {"deny_reason": "   "},
            {"deny_reason": "不行"},
        ):
            with self.subTest(refused=kwargs), self.assertRaises(ApprovalDenyReasonRequired):
                await self.hub.respond_to_interaction(
                    sess.session_id, request_id=inter["request_id"],
                    require_principle=True, **kwargs,
                )
        self.assertEqual(self.fake.inputs_of(sess.session_id), [])
        self.assertIs(sess.pending_interaction, inter)

        # Standalone deny_reason whose text happens to say "Approve once" STILL denies and never approves!
        delivered = []
        async def capture(sid, text, **kw):
            delivered.append((sid, text, kw))
            return {"delivered": True}

        with patch.object(self.hub, "deliver_parent_message", capture), \
                patch("session_manager.AGY_DENY_FEEDBACK_DELAY_SEC", 0.01):
            res = await self.hub.respond_to_interaction(
                sess.session_id, deny_reason="Approve once", request_id=inter["request_id"]
            )
            await asyncio.sleep(0.05)
        self.assertEqual(res["approval_action"], "deny_feedback")
        self.assertEqual(res["deny_reason_delivery"], "scheduled")
        self.assertEqual(self.fake.inputs_of(sess.session_id), ["\x1b"])
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][1], "Approve once")
        self.assertTrue(delivered[0][2].get("bypass_capacity"))

    async def test_question_interactions_are_never_blocked_by_deny_reason_gate(self):
        sess = self.make_session("claude", "claude-question")
        inter = await self.register_approval(
            sess,
            kind="question",
            options=["Yes", "No"],
            option_actions=["other", "other"],
            metadata={"raw_options_count": 2},
        )
        res = await self.hub.respond_to_interaction(
            sess.session_id, decision="deny", request_id=inter["request_id"]
        )
        self.assertTrue(res["delivered"])
        self.assertNotIn("deny_reason_delivery", res)

    async def test_inline_engines_kimi_and_omp_tool_box(self):
        # Kimi: key 4 + 0.25s feedback + \r
        kimi = self.make_session("kimi", "kimi-inline")
        k_inter = await self.register_approval(kimi)
        k_res = await self.hub.respond_to_interaction(
            kimi.session_id, decision="deny", deny_reason="先保留 build 目录，改查日志",
            request_id=k_inter["request_id"],
        )
        self.assertEqual(k_res["deny_reason_delivery"], "inline")
        await asyncio.sleep(0.35)
        self.assertEqual(self.fake.inputs_of(kimi.session_id), ["4", "先保留 build 目录，改查日志\r"])

        # OMP tool approval box: typed text + 0.4s \r
        omp = self.make_session("omp", "omp-inline")
        o_inter = await self.register_approval(
            omp,
            options=["Approve", "Deny"],
            option_actions=["approve_once", "deny"],
        )
        o_res = await self.hub.respond_to_interaction(
            omp.session_id, decision="deny", deny_reason="不要删文件，用 git status 检查",
            request_id=o_inter["request_id"],
        )
        self.assertEqual(o_res["deny_reason_delivery"], "inline")
        await asyncio.sleep(0.5)
        self.assertEqual(self.fake.inputs_of(omp.session_id), ["不要删文件，用 git status 检查", "\r"])

    async def test_scheduled_follow_up_across_omp_settings_agy_claude_codex_overlay_and_generic(self):
        cases = (
            ("omp", "omp-settings", {"omp_prompt": "settings"}, ["\x1b"]),
            ("agy", "agy-sched", {"agy_options": [
                {"key": "1", "label": "Yes, run command", "action": "approve_once"},
                {"key": "4", "label": "No, cancel", "action": "deny"},
            ]}, ["4"]),
            ("claude", "claude-sched", {}, ["\x1b"]),
            ("codex", "codex-overlay", {"codex_prompt": "network"}, ["\x1b"]),
            ("pwsh", "generic-sched", {}, ["Reject"]),
        )
        for engine, sid, meta, expected_key_prefix in cases:
            with self.subTest(engine=engine, sid=sid):
                sess = self.make_session(engine, sid)
                inter = await self.register_approval(
                    sess,
                    options=["Allow once", "Reject"],
                    option_actions=["approve_once", "deny"],
                    metadata=meta,
                )
                delivered = []

                async def capture(target_sid, text, **kw):
                    delivered.append((target_sid, text, kw))
                    return {"delivered": True}

                with patch.object(self.hub, "deliver_parent_message", capture), \
                        patch("session_manager.AGY_DENY_FEEDBACK_DELAY_SEC", 0.01):
                    res = await self.hub.respond_to_interaction(
                        sid, decision="deny", deny_reason=f"改用只读检查 ({sid})",
                        request_id=inter["request_id"],
                    )
                    self.assertEqual(res["deny_reason_delivery"], "scheduled")
                    self.assertGreater(getattr(sess, "_deny_feedback_hold_until", 0.0), time.monotonic())
                    if engine == "codex":
                        self.assertGreater(getattr(sess, "_codex_abort_hold_until", 0.0), time.monotonic())
                    await asyncio.sleep(0.08)
                self.assertEqual(self.fake.inputs_of(sid)[:len(expected_key_prefix)], expected_key_prefix)
                self.assertEqual(len(delivered), 1)
                self.assertEqual(delivered[0][1], f"改用只读检查 ({sid})")
                self.assertTrue(delivered[0][2].get("bypass_capacity"))

    async def test_codex_mcp_unconfirmed_defers_deny_feedback_until_confirmed(self):
        sess = self.make_session("codex", "codex-mcp-defer", screen=CODEX_MCP_MODAL)
        inter = await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIsNotNone(inter)
        delivered = []

        async def capture(sid, text, **kw):
            delivered.append((sid, text))
            return {"delivered": True}

        with patch.object(self.hub, "deliver_parent_message", capture), \
                patch("session_manager.AGY_DENY_FEEDBACK_DELAY_SEC", 0.01):
            res = await self.hub.respond_to_interaction(
                sess.session_id, decision="deny", deny_reason="暂不调用该 MCP，改为读取本地配置",
                request_id=inter["request_id"],
            )
            self.assertEqual(res["response_state"], "unconfirmed")
            self.assertEqual(res["deny_reason_delivery"], "pending_confirmation")
            # Modal is still visible -> NOT delivered yet!
            await asyncio.sleep(0.06)
            self.assertEqual(delivered, [])
            # Now modal disappears and _refresh_codex_mcp_response confirms dismissal -> triggers delivery!
            self.screens[sess.session_id] = "Working..."
            await self.hub._refresh_codex_mcp_response(sess)
            await asyncio.sleep(0.12)
            await self.hub._refresh_codex_mcp_response(sess)
            await asyncio.sleep(0.06)
        self.assertIsNone(sess.pending_interaction)
        self.assertEqual(delivered, [(sess.session_id, "暂不调用该 MCP，改为读取本地配置")])

    async def test_doubao_unconfirmed_defers_feedback_and_timeout_clears_it(self):
        # Case 1: unconfirmed -> confirmed by _refresh_doubao_prompt_state -> schedules feedback
        sess = self.make_session("doubao", "doubao-defer")
        card = _FakeDoubaoConfirmCard(close_after_reads=100)
        self.screens[sess.session_id] = card.render()
        sess.write_input = lambda text: (card.on_key(text), self.screens.__setitem__(sess.session_id, card.render()), True)[-1]
        sess.read_screen = lambda **kw: ScreenRead(card.render(), 0, 0, 120, 38, 0)
        inter = await self.hub.poll_tui_screen_interactions_once(sess)
        inter["created_at"] = time.time() - 5.0
        delivered = []

        async def capture(sid, text, **kw):
            delivered.append((sid, text))
            return {"delivered": True}

        with patch.object(self.hub, "deliver_parent_message", capture), \
                patch("session_manager.AGY_DENY_FEEDBACK_DELAY_SEC", 0.01):
            res = await self.hub.respond_to_interaction(
                sess.session_id, decision="deny", deny_reason="不要删除构建目录，先保留现场",
                request_id=inter["request_id"],
            )
            self.assertEqual(res["response_state"], "unconfirmed")
            self.assertEqual(res["deny_reason_delivery"], "pending_confirmation")
            self.assertTrue(any("拒绝反馈" in n for n in res["notes"]))
            await asyncio.sleep(0.05)
            self.assertEqual(delivered, [])
            # Card finally closes -> watcher confirms -> feedback scheduled & delivered!
            card.closed = True
            await self.hub._refresh_doubao_prompt_state(sess)
            await asyncio.sleep(0.06)
        self.assertEqual(delivered, [(sess.session_id, "不要删除构建目录，先保留现场")])

        # Case 2: unconfirmed timeout discards pending feedback AND clears hold
        sess2 = self.make_session("doubao", "doubao-timeout")
        card2 = _FakeDoubaoConfirmCard(close_after_reads=100)
        sess2.write_input = lambda text: (card2.on_key(text), True)[-1]
        sess2.read_screen = lambda **kw: ScreenRead(card2.render(), 0, 0, 120, 38, 0)
        inter2 = await self.hub.poll_tui_screen_interactions_once(sess2)
        inter2["created_at"] = time.time() - 5.0
        res2 = await self.hub.respond_to_interaction(
            sess2.session_id, decision="deny", deny_reason="不要执行该命令",
            request_id=inter2["request_id"],
        )
        self.assertEqual(res2["deny_reason_delivery"], "pending_confirmation")
        self.assertIn(inter2["request_id"], sess2._pending_deny_feedback_after_confirm)
        sess2._doubao_unconfirmed_since[inter2["request_id"]] = time.monotonic() - 100
        timed_out = await self.hub._doubao_unconfirmed_timeout(sess2, inter2["request_id"])
        self.assertTrue(timed_out)
        self.assertNotIn(inter2["request_id"], sess2._pending_deny_feedback_after_confirm)
        self.assertEqual(sess2._deny_feedback_hold_until, 0.0)

    async def test_unified_hold_swallows_transient_completion_and_retries_composer_unavailable(self):
        sess = self.make_session("claude", "claude-hold-retry")
        info = await self.hub.wait_inbox.ensure_for_sessions([sess.session_id], {sess.session_id: sess.turn_id})
        handle = sess.wait_handle = info["wait_handle"]
        inter = await self.register_approval(sess)

        attempts = []

        async def flaky_deliver(sid, text, **kw):
            attempts.append((sid, text, kw.get("bypass_capacity")))
            if len(attempts) < 3:
                return {"delivered": False, "reason": "composer_unavailable"}
            return {"delivered": True}

        with patch.object(self.hub, "deliver_parent_message", flaky_deliver), \
                patch("session_manager.AGY_DENY_FEEDBACK_DELAY_SEC", 0.02), \
                patch("session_manager.DENY_FEEDBACK_RETRY_DELAY_SEC", 0.02):
            await self.hub.respond_to_interaction(
                sess.session_id, decision="deny", deny_reason="改用 rg 查找文件，不要删盘",
                request_id=inter["request_id"],
            )
            # Transient turn_completed arrives BEFORE feedback lands: MUST be held!
            held_ev = await self.hub.record_worker_event(sess.session_id, {
                "type": "turn_completed", "content": "Stopped after tool deny",
            })
            self.assertTrue(held_ev.get("held_for_deny_feedback"))
            self.assertEqual(sess.status, "running")
            self.assertTrue(sess.turn_open)
            self.assertEqual((await self.hub.wait_inbox.wait(handle, 0.02))["state"], "waiting")
            # Wait for 3 attempts to succeed -> hold clears, transient completion discarded!
            await asyncio.sleep(0.15)
        self.assertEqual(len(attempts), 3)
        self.assertTrue(all(a[2] is True for a in attempts))
        self.assertEqual(sess.status, "running")
        self.assertTrue(sess.turn_open)
        self.assertEqual(sess._deny_feedback_hold_until, 0.0)
        self.assertIsNone(sess._held_deny_turn_completed)
        # Subsequent REAL turn_completed settles wait_url cleanly!
        await self.hub.record_worker_event(sess.session_id, {
            "type": "turn_completed", "content": "Used rg as requested.",
        })
        done = await self.hub.wait_inbox.wait(handle, 1.0)
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["final_response"], "Used rg as requested.")

    async def test_hold_flushes_with_feedback_missing_on_definite_failure_and_on_timeout(self):
        # Case A: definite failure flushes held completion with feedback_missing=True
        sess = self.make_session("claude", "claude-hold-fail")
        info = await self.hub.wait_inbox.ensure_for_sessions([sess.session_id], {sess.session_id: sess.turn_id})
        handle = sess.wait_handle = info["wait_handle"]
        inter = await self.register_approval(sess)

        async def fail_deliver(sid, text, **kw):
            return {"delivered": False, "reason": "input_recovery_required"}

        with patch.object(self.hub, "deliver_parent_message", fail_deliver), \
                patch("session_manager.AGY_DENY_FEEDBACK_DELAY_SEC", 0.04):
            await self.hub.respond_to_interaction(
                sess.session_id, decision="deny", deny_reason="改用只读命令排查",
                request_id=inter["request_id"],
            )
            await self.hub.record_worker_event(sess.session_id, {
                "type": "turn_completed", "content": "Aborted after deny",
            })
            self.assertEqual(sess.status, "running")
            done = await self.hub.wait_inbox.wait(handle, 1.0)
        self.assertEqual(done["state"], "done")
        self.assertTrue(done["results"][0]["data"]["feedback_missing"])

        # Case B: hold safety timeout flushes held completion with feedback_missing=True (no deadlock!)
        sess2 = self.make_session("agy", "agy-hold-timeout")
        info2 = await self.hub.wait_inbox.ensure_for_sessions([sess2.session_id], {sess2.session_id: sess2.turn_id})
        handle2 = sess2.wait_handle = info2["wait_handle"]
        with patch("session_manager.DENY_FEEDBACK_HOLD_SEC", 0.05):
            self.hub._arm_deny_feedback_hold(sess2)
            await self.hub.record_worker_event(sess2.session_id, {
                "type": "turn_completed", "content": "Transient stop",
            })
            self.assertEqual(sess2.status, "running")
            done2 = await self.hub.wait_inbox.wait(handle2, 1.0)
        self.assertEqual(done2["state"], "done")
        self.assertTrue(done2["results"][0]["data"]["feedback_missing"])

    async def test_hold_handles_async_record_tui_injection_ok_and_failure(self):
        # Async ok=True clears hold & discards held completion
        sess = self.make_session("claude", "claude-async-ok")
        self.hub._arm_deny_feedback_hold(sess)
        await self.hub.record_worker_event(sess.session_id, {"type": "turn_completed", "content": "transient"})
        self.assertIsNotNone(sess._held_deny_turn_completed)
        sess._deny_feedback_inflight = {"submit_id": "inj-1", "text": "改用只读", "attempt": 0}
        await self.hub._record_tui_injection(sess, {
            "mode": "parent_message", "ok": True, "reason": "confirmed", "submit_id": "inj-1", "attempts": 1,
        })
        self.assertEqual(sess._deny_feedback_hold_until, 0.0)
        self.assertIsNone(sess._held_deny_turn_completed)
        self.assertEqual(sess.status, "running")

        # Async ok=False flushes held completion with feedback_missing=True
        sess2 = self.make_session("claude", "claude-async-fail")
        info2 = await self.hub.wait_inbox.ensure_for_sessions([sess2.session_id], {sess2.session_id: sess2.turn_id})
        handle2 = sess2.wait_handle = info2["wait_handle"]
        self.hub._arm_deny_feedback_hold(sess2)
        await self.hub.record_worker_event(sess2.session_id, {"type": "turn_completed", "content": "transient2"})
        sess2._deny_feedback_inflight = {"submit_id": "inj-2", "text": "改用只读", "attempt": 0}
        await self.hub._record_tui_injection(sess2, {
            "mode": "parent_message", "ok": False, "reason": "write_failed", "submit_id": "inj-2", "attempts": 1,
        })
        done = await self.hub.wait_inbox.wait(handle2, 1.0)
        self.assertEqual(done["state"], "done")
        self.assertTrue(done["results"][0]["data"]["feedback_missing"])

    async def test_bypass_capacity_prevents_concurrency_drop_for_deny_feedback(self):
        sess = self.make_session("claude", "claude-cap")
        sess.turn_open = False  # Simulate turn slot temporarily free while cap is at limit
        with patch.object(self.hub, "_concurrency_state", return_value={
            "at_capacity": True, "engine": "claude", "engine_limit": 1, "engine_active": 1,
        }):
            # Normal message is rejected by capacity_full
            blocked = await self.hub.deliver_parent_message(sess.session_id, "hello", also_write_pty=True)
            self.assertFalse(blocked["delivered"])
            self.assertEqual(blocked["reason"], "capacity_full")
            # Deny feedback with bypass_capacity=True bypasses the concurrency gate
            allowed = await self.hub.deliver_parent_message(
                sess.session_id, "不要删文件，改用只读排查", also_write_pty=True, bypass_capacity=True
            )
            self.assertNotEqual(allowed.get("reason"), "capacity_full")

    async def test_mcp_batch_and_http_typed_deny_reason_refusal(self):
        s1 = self.make_session("claude", "mcp-s1")
        s2 = self.make_session("kimi", "mcp-s2")
        i1 = await self.register_approval(s1)
        i2 = await self.register_approval(s2)

        async with Client(self.server.mcp) as client:
            batch = _mcp_data(await client.call_tool("respond_to_subagents", {"responses": [
                {"session_id": s1.session_id, "request_id": i1["request_id"], "decision": "deny"},
                {
                    "session_id": s2.session_id, "request_id": i2["request_id"],
                    "decision": "deny", "deny_reason": "改用 git status 检查，不要删文件",
                },
            ]}))
        r1, r2 = batch["responses"]
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["error"], "deny_reason_required")
        self.assertEqual(r1["code"], "deny_reason_required")
        self.assertEqual(r1["reason_code"], "deny_reason_required")
        self.assertEqual(self.fake.inputs_of(s1.session_id), [])
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["result"]["response"]["deny_reason_delivery"], "inline")

        # HTTP POST /api/sessions/{id}/respond with agent_entry=True or X-Hub-Agent-Entry: 1
        # returns 400 with error/code/reason_code/message; human console (no agent_entry) is optional.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.server.app), base_url="http://127.0.0.1:4444"
        ) as http:
            bad = await http.post(f"/api/sessions/{s1.session_id}/respond", json={
                "request_id": i1["request_id"], "decision": "deny", "deny_reason": "拒绝",
                "agent_entry": True,
            })
            self.assertEqual(bad.status_code, 400)
            body = bad.json()
            self.assertEqual(body["error"], "deny_reason_required")
            self.assertEqual(body["code"], "deny_reason_required")
            self.assertEqual(body["reason_code"], "deny_reason_required")
            self.assertIn("拒绝原因", body["message"])
            self.assertEqual(self.fake.inputs_of(s1.session_id), [])

            bad_hdr = await http.post(
                f"/api/sessions/{s1.session_id}/respond",
                headers={"X-Hub-Agent-Entry": "1"},
                json={"request_id": i1["request_id"], "decision": "deny"},
            )
            self.assertEqual(bad_hdr.status_code, 400)
            self.assertEqual(bad_hdr.json()["error"], "deny_reason_required")
            self.assertEqual(self.fake.inputs_of(s1.session_id), [])

            ok = await http.post(f"/api/sessions/{s1.session_id}/respond", json={
                "request_id": i1["request_id"], "deny_reason": "不要删目录，改为检查文件列表",
                "agent_entry": True,
            })
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(ok.json()["response"]["deny_reason_delivery"], "scheduled")

    async def test_human_optional_vs_agent_required_policy_across_entries(self):
        # 1. Human console bare denials (no agent_entry / require_principle=False):
        #    bare decision="deny", empty deny_reason="", and standalone whitespace deny_reason="   "
        #    all SUCCEED with plain deny key, NO deny_reason_delivery, NO hold, NO follow-up!
        bare_cases = (
            ("human-bare-dec", "claude", {"decision": "deny"}, ["3"]),
            ("human-empty-reason", "codex", {"decision": "deny", "deny_reason": ""}, ["n"]),
            ("human-ws-standalone", "agy", {"deny_reason": "   "}, ["4"]),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.server.app), base_url="http://127.0.0.1:4444"
        ) as http:
            for sid, engine, payload, expected_keys in bare_cases:
                with self.subTest(case=sid):
                    sess = self.make_session(engine, sid)
                    meta = {}
                    if engine == "agy":
                        meta["agy_options"] = [
                            {"key": "1", "label": "Yes, run command", "action": "approve_once"},
                            {"key": "4", "label": "No, cancel", "action": "deny"},
                        ]
                    inter = await self.register_approval(sess, metadata=meta)
                    delivered = []

                    async def capture(target_sid, text, **kw):
                        delivered.append((target_sid, text))
                        return {"delivered": True}

                    with patch.object(self.hub, "deliver_parent_message", capture), \
                            patch("session_manager.AGY_DENY_FEEDBACK_DELAY_SEC", 0.01):
                        resp = await http.post(
                            f"/api/sessions/{sid}/respond",
                            json={"request_id": inter["request_id"], **payload},
                        )
                        await asyncio.sleep(0.05)
                    self.assertEqual(resp.status_code, 200, resp.text)
                    rbody = resp.json()["response"]
                    self.assertEqual(rbody["approval_action"], "deny")
                    self.assertNotIn("deny_reason_delivery", rbody)
                    self.assertEqual(self.fake.inputs_of(sid), expected_keys)
                    self.assertEqual(getattr(sess, "_deny_feedback_hold_until", 0.0), 0.0)
                    self.assertEqual(getattr(sess, "_codex_abort_hold_until", 0.0), 0.0)
                    self.assertEqual(getattr(sess, "_deny_feedback_scheduled_count", 0), 0)
                    self.assertEqual(delivered, [])

            # 2. Human console WITH optional deny_reason (including short/informal non-empty text):
            #    NOT blocked with deny_reason_required; auto-sends reason & arms hold!
            for sid, reason in (
                ("human-reason-full", "不要删共享缓存，改用只读排查"),
                ("human-reason-short", "no"),
                ("human-reason-onechar", "x"),
            ):
                with self.subTest(case=sid):
                    sess = self.make_session("claude", sid)
                    inter = await self.register_approval(sess)
                    delivered = []

                    async def capture_opt(target_sid, text, **kw):
                        delivered.append((target_sid, text, kw.get("bypass_capacity")))
                        return {"delivered": True}

                    with patch.object(self.hub, "deliver_parent_message", capture_opt), \
                            patch("session_manager.AGY_DENY_FEEDBACK_DELAY_SEC", 0.2):
                        resp = await http.post(
                            f"/api/sessions/{sid}/respond",
                            json={"request_id": inter["request_id"], "decision": "deny", "deny_reason": reason},
                        )
                        self.assertEqual(resp.status_code, 200, resp.text)
                        self.assertGreater(getattr(sess, "_deny_feedback_hold_until", 0.0), time.monotonic())
                        await asyncio.sleep(0.3)
                    self.assertEqual(resp.json()["response"]["deny_reason_delivery"], "scheduled")
                    self.assertEqual(self.fake.inputs_of(sid), ["\x1b"])
                    self.assertEqual(delivered, [(sid, reason, True)])
                    self.assertEqual(getattr(sess, "_deny_feedback_hold_until", 0.0), 0.0)

        # 3. Agent entries (MCP respond_to_subagent & deliver_parent_message require_principle=True):
        #    strictly refuse bare / filler denials on non-escalated approvals too!
        agent_sess = self.make_session("claude", "agent-strict-deny")
        agent_inter = await self.register_approval(agent_sess)
        async with Client(self.server.mcp) as client:
            for bad_args in (
                {"decision": "deny"},
                {"decision": "deny", "deny_reason": "   "},
                {"decision": "deny", "deny_reason": "拒绝"},
                {"deny_reason": "no"},
            ):
                with self.subTest(mcp_bad=bad_args), self.assertRaises(Exception) as err:
                    await client.call_tool("respond_to_subagent", {
                        "session_id": agent_sess.session_id,
                        "request_id": agent_inter["request_id"],
                        **bad_args,
                    })
                self.assertIn("deny_reason_required", str(err.exception))
        for bad_text in ("deny", "拒绝", "no"):
            with self.subTest(deliver_bad=bad_text), self.assertRaises(ApprovalDenyReasonRequired):
                await self.hub.deliver_parent_message(
                    agent_sess.session_id, bad_text, request_id=agent_inter["request_id"],
                    require_principle=True,
                )
        self.assertEqual(self.fake.inputs_of(agent_sess.session_id), [])
        self.assertIs(agent_sess.pending_interaction, agent_inter)

    async def test_approve_session_records_permit_principle(self):
        sess = self.make_session("agy", "agy-approve-session")
        inter = await self.register_approval(
            sess,
            options=["Yes, run command", "Yes, always allow in this conversation", "No, cancel"],
            option_actions=["approve_once", "approve_session", "deny"],
            metadata={
                "command": "pytest -q",
                "agy_options": [
                    {"key": "1", "label": "Yes, run command", "action": "approve_once"},
                    {"key": "2", "label": "Yes, always allow in this conversation", "action": "approve_session"},
                    {"key": "4", "label": "No, cancel", "action": "deny"},
                ],
            },
        )
        res = await self.hub.respond_to_interaction(
            sess.session_id,
            decision="approve_session",
            request_id=inter["request_id"],
            approval_principle="本会话放行仓库内 pytest 命令执行测试",
        )
        self.assertEqual(res["approval_action"], "approve_session")
        self.assertIsNotNone(res.get("principle_recorded"))
        self.assertEqual(res["principle_recorded"]["decision"], "permit")
        self.assertEqual(res["principle_recorded"]["text"], "本会话放行仓库内 pytest 命令执行测试")

    async def test_new_pending_interaction_before_feedback_drops_feedback_and_clears_hold(self):
        sess = self.make_session("claude", "claude-new-inter")
        info = await self.hub.wait_inbox.ensure_for_sessions([sess.session_id], {sess.session_id: sess.turn_id})
        handle = sess.wait_handle = info["wait_handle"]
        self.hub._arm_deny_feedback_hold(sess)
        await self.hub.record_worker_event(sess.session_id, {
            "type": "turn_completed", "content": "transient",
        })
        self.assertIsNotNone(sess._held_deny_turn_completed)
        # Before _deliver_deny_feedback runs, a brand-new interaction becomes pending.
        new_inter = await self.register_approval(sess, request_id="req-brand-new")
        deliver_mock = AsyncMock()
        with patch.object(self.hub, "deliver_parent_message", deliver_mock):
            await self.hub._deliver_deny_feedback(sess.session_id, "不要删文件，改用只读")
        deliver_mock.assert_not_called()
        self.assertEqual(sess._deny_feedback_hold_until, 0.0)
        self.assertIsNone(sess._held_deny_turn_completed)
        self.assertIs(sess.pending_interaction, new_inter)
        # Wait inbox sees the new ask (NOT a flushed stale turn_completed).
        ev = await self.hub.wait_inbox.wait(handle, 0.1)
        self.assertEqual(ev["state"], "ask")

    async def test_standalone_deny_reason_on_question_is_refused(self):
        sess = self.make_session("claude", "claude-question-deny-reason")
        inter = await self.register_approval(
            sess,
            kind="question",
            options=["Yes", "No"],
            option_actions=["other", "other"],
            metadata={"raw_options_count": 2},
        )
        for req_flag in (False, True):
            for bad_reason in ("因为不安全", "   ", ""):
                with self.subTest(require_principle=req_flag, deny_reason=bad_reason):
                    with self.assertRaisesRegex(ValueError, "deny_reason 仅用于审批拒绝"):
                        await self.hub.respond_to_interaction(
                            sess.session_id,
                            request_id=inter["request_id"],
                            deny_reason=bad_reason,
                            require_principle=req_flag,
                        )
        self.assertEqual(self.fake.inputs_of(sess.session_id), [])
        self.assertIs(sess.pending_interaction, inter)

        # decision="deny" without deny_reason on a question still works as before.
        res = await self.hub.respond_to_interaction(
            sess.session_id, decision="deny", request_id=inter["request_id"]
        )
        self.assertTrue(res["delivered"])

    async def test_codex_mcp_unconfirmed_deny_reason_not_orphaned_when_rollout_clears_interaction(self):
        async def until(condition):
            async with asyncio.timeout(5):
                while not condition():
                    await asyncio.sleep(0.02)

        def append_jsonl(path: Path, *rows):
            with path.open("a", encoding="utf-8") as handle:
                for row in rows:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")

        async def start_unconfirmed_codex_mcp(suffix: str, reason: str, *, call_id: str):
            sid = f"codex-mcp-rollout-{suffix}"
            sess = self.make_session("codex", sid, screen=CODEX_MCP_MODAL)
            work = self.root / sid
            work.mkdir(exist_ok=True)
            rollout = work / "rollout.jsonl"
            thread_id = f"thread-{sid}"
            append_jsonl(rollout, {"type": "session_meta", "payload": {"id": thread_id, "cwd": sess.cwd}})
            sess.resume_attach = True
            sess.conversation_ref = {"session_id": thread_id, "rollout_path": str(rollout)}
            sess._codex_last_tool_call_id = call_id
            watch_task = self.hub._schedule(self.hub._watch_codex_rollout(sess, work))
            await until(lambda: sess.transcript_path is not None)
            inter = await self.hub.poll_tui_screen_interactions_once(sess)
            self.assertIsNotNone(inter)
            self.assertEqual(inter["metadata"].get("native_call_id"), call_id)
            res = await self.hub.respond_to_interaction(
                sid, decision="deny", deny_reason=reason, request_id=inter["request_id"]
            )
            self.assertEqual(res["response_state"], "unconfirmed")
            self.assertEqual(res["deny_reason_delivery"], "pending_confirmation")
            self.assertIn(inter["request_id"], sess._pending_deny_feedback_after_confirm)
            return sess, rollout, watch_task

        # Case A: turn_aborted during unconfirmed Codex MCP deny clears pending map & holds and
        # wakes wait_url immediately with feedback_missing=True instead of stalling 30s.
        sess_a, rollout_a, task_a = await start_unconfirmed_codex_mcp(
            "abort", "暂不调用该 MCP，先读本地文件", call_id="mcp-call-abort"
        )
        try:
            info_a = await self.hub.wait_inbox.ensure_for_sessions(
                [sess_a.session_id], {sess_a.session_id: sess_a.turn_id}
            )
            handle_a = sess_a.wait_handle = info_a["wait_handle"]
            append_jsonl(
                rollout_a,
                {"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}},
            )
            t0 = time.monotonic()
            done_a = await self.hub.wait_inbox.wait(handle_a, 3.0)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 3.0)
            self.assertEqual(done_a["state"], "done")
            self.assertTrue(done_a["results"][0]["data"]["feedback_missing"])
            self.assertIsNone(sess_a.pending_interaction)
            self.assertEqual(sess_a._pending_deny_feedback_after_confirm, {})
            self.assertEqual(sess_a._deny_feedback_hold_until, 0.0)
            self.assertEqual(sess_a._codex_abort_hold_until, 0.0)
            await self.hub.db.flush()
            msgs_a = await self.hub.db.get_recent_intermediate_messages(sess_a.session_id, limit=20)
            self.assertTrue(any("NOT delivered" in str(m.get("content") or "") for m in msgs_a))
        finally:
            task_a.cancel()
            await asyncio.gather(task_a, return_exceptions=True)

        # Case B: message role=user during unconfirmed Codex MCP deny discards pending feedback,
        # clears holds, and records a NOT delivered transcript note.
        sess_b, rollout_b, task_b = await start_unconfirmed_codex_mcp(
            "usermsg", "不要跑这个 MCP 工具", call_id="mcp-call-user"
        )
        try:
            append_jsonl(
                rollout_b,
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "改为检查本地配置"}],
                    },
                },
            )
            await until(lambda: sess_b.pending_interaction is None)
            self.assertEqual(sess_b._pending_deny_feedback_after_confirm, {})
            self.assertEqual(sess_b._deny_feedback_hold_until, 0.0)
            self.assertEqual(sess_b._codex_abort_hold_until, 0.0)
            await self.hub.db.flush()
            msgs_b = await self.hub.db.get_recent_intermediate_messages(sess_b.session_id, limit=20)
            self.assertTrue(any("NOT delivered" in str(m.get("content") or "") for m in msgs_b))
        finally:
            task_b.cancel()
            await asyncio.gather(task_b, return_exceptions=True)

        # Case C: custom_tool_call_output matching native_call_id confirms MCP dismissal and
        # schedules/delivers the deferred deny reason exactly once (not orphaned, not duplicated).
        delivered_c = []

        async def capture_c(sid, text, **kw):
            delivered_c.append((sid, text))
            return {"delivered": True}

        with patch.object(self.hub, "deliver_parent_message", capture_c), \
                patch("session_manager.AGY_DENY_FEEDBACK_DELAY_SEC", 0.01):
            sess_c, rollout_c, task_c = await start_unconfirmed_codex_mcp(
                "output", "改读本地配置，不要调远程 MCP", call_id="mcp-call-42"
            )
            try:
                append_jsonl(
                    rollout_c,
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "custom_tool_call_output",
                            "call_id": "mcp-call-42",
                            "output": "cancelled by user",
                        },
                    },
                )
                await until(lambda: sess_c.pending_interaction is None and len(delivered_c) == 1)
                self.screens[sess_c.session_id] = "Working..."
                await self.hub._refresh_codex_mcp_response(sess_c)
                await asyncio.sleep(0.06)
                self.assertEqual(sess_c._pending_deny_feedback_after_confirm, {})
                self.assertEqual(delivered_c, [(sess_c.session_id, "改读本地配置，不要调远程 MCP")])
            finally:
                task_c.cancel()
                await asyncio.gather(task_c, return_exceptions=True)

    async def test_unrelated_parent_message_completion_does_not_clear_scheduled_deny_feedback_hold(self):
        sess = self.make_session("claude", "claude-unrelated-submit")
        info = await self.hub.wait_inbox.ensure_for_sessions(
            [sess.session_id], {sess.session_id: sess.turn_id}
        )
        handle = sess.wait_handle = info["wait_handle"]
        inter = await self.register_approval(sess)
        delivered = []

        async def capture(sid, text, **kw):
            delivered.append((sid, text))
            return {"delivered": True}

        with patch.object(self.hub, "deliver_parent_message", capture), \
                patch("session_manager.AGY_DENY_FEEDBACK_DELAY_SEC", 0.35):
            await self.hub.respond_to_interaction(
                sess.session_id,
                decision="deny",
                deny_reason="不要删文件，改用 rg 检查",
                request_id=inter["request_id"],
            )
            self.assertEqual(sess._deny_feedback_scheduled_count, 1)
            self.assertGreater(sess._deny_feedback_hold_until, time.monotonic())
            # Transient completion arrives before the 0.35s delay fires -> must be held.
            await self.hub.record_worker_event(sess.session_id, {
                "type": "turn_completed", "content": "transient stop",
            })
            self.assertIsNotNone(sess._held_deny_turn_completed)
            # An unrelated parent_message completes (ok=True) during the delay window:
            # MUST NOT clear the deny-feedback hold or drop the held completion.
            await self.hub._record_tui_injection(sess, {
                "mode": "parent_message", "ok": True, "reason": "confirmed",
                "submit_id": "unrelated-ok", "attempts": 1,
            })
            self.assertGreater(sess._deny_feedback_hold_until, time.monotonic())
            self.assertIsNotNone(sess._held_deny_turn_completed)
            self.assertEqual(sess.status, "running")
            self.assertEqual((await self.hub.wait_inbox.wait(handle, 0.02))["state"], "waiting")
            # An unrelated parent_message fails (ok=False) during the delay window:
            # MUST NOT flush the held turn_completed as feedback_missing or clear the hold.
            await self.hub._record_tui_injection(sess, {
                "mode": "parent_message", "ok": False, "reason": "write_failed",
                "submit_id": "unrelated-fail", "attempts": 1,
            })
            self.assertGreater(sess._deny_feedback_hold_until, time.monotonic())
            self.assertIsNotNone(sess._held_deny_turn_completed)
            self.assertEqual(sess.status, "running")
            unrelated_ev = await self.hub.wait_inbox.wait(handle, 0.05)
            self.assertEqual(unrelated_ev["state"], "undelivered")
            # Now let the scheduled deny feedback run and settle the hold cleanly.
            await asyncio.sleep(0.45)
        self.assertEqual(delivered, [(sess.session_id, "不要删文件，改用 rg 检查")])
        self.assertEqual(sess._deny_feedback_scheduled_count, 0)
        self.assertEqual(sess._deny_feedback_hold_until, 0.0)
        self.assertIsNone(sess._held_deny_turn_completed)

    async def test_answer_deny_with_deny_reason_and_conflicting_answer_message(self):
        # answer="deny" + deny_reason -> treated as decision="deny", no conflict
        s1 = self.make_session("claude", "claude-ans-deny")
        i1 = await self.register_approval(s1)
        res1 = await self.server._respond_to_subagent_impl(
            s1.session_id,
            answer="deny",
            deny_reason="不要删构建产物，先保留现场",
            request_id=i1["request_id"],
        )
        self.assertEqual(res1["response"]["approval_action"], "deny_feedback")
        self.assertEqual(res1["response"]["deny_reason_delivery"], "scheduled")
        self.assertEqual(self.fake.inputs_of(s1.session_id), ["\x1b"])

        # answer="拒绝" + deny_reason -> treated as decision="deny", no conflict
        s2 = self.make_session("claude", "claude-ans-zh-deny")
        i2 = await self.register_approval(s2)
        res2 = await self.server._respond_to_subagent_impl(
            s2.session_id,
            answer="拒绝",
            deny_reason="先运行单测不要清理目录",
            request_id=i2["request_id"],
        )
        self.assertEqual(res2["response"]["approval_action"], "deny_feedback")
        self.assertEqual(res2["response"]["deny_reason_delivery"], "scheduled")
        self.assertEqual(self.fake.inputs_of(s2.session_id), ["\x1b"])

        # Conflicting non-deny answer + deny_reason -> ValueError mentioning custom_input / answer
        s3 = self.make_session("claude", "claude-ans-conflict")
        i3 = await self.register_approval(s3)
        with self.assertRaisesRegex(ValueError, "deny_reason 与 custom_input / answer 内容不一致"):
            await self.server._respond_to_subagent_impl(
                s3.session_id,
                answer="另一种说明",
                deny_reason="不要删目录",
                request_id=i3["request_id"],
            )
        self.assertEqual(self.fake.inputs_of(s3.session_id), [])


if __name__ == "__main__":
    unittest.main()
