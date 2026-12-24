import asyncio
import importlib
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastmcp import Client

from session_manager import AgentSession


class WaitToolContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_tools_are_listed_with_parameters(self):
        data_dir = tempfile.TemporaryDirectory(prefix="wait-tools-")
        self.addCleanup(data_dir.cleanup)
        os.environ["HUB_DATA_DIR"] = data_dir.name
        server = importlib.import_module("server")
        async with Client(server.mcp) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        self.assertIn("wait_for_hub", tools)
        self.assertIn("respond_to_subagents", tools)
        for name, required in {
            "wait_for_hub": {"wait_handle", "timeout_seconds", "ask_coalesce_ms"},
            "respond_to_subagents": {"responses"},
        }.items():
            schema = getattr(tools[name], "input_schema", None) or getattr(tools[name], "inputSchema")
            self.assertTrue(required <= set(schema.get("properties", {})), name)

    def test_guidance_mentions_both_paths(self):
        from agent_guidance import SERVER_INSTRUCTIONS
        self.assertIn("wait_for_hub", SERVER_INSTRUCTIONS)
        self.assertIn("respond_to_subagents", SERVER_INSTRUCTIONS)

    def test_guidance_documents_the_respond_and_wait_flags(self):
        from agent_guidance import SERVER_INSTRUCTIONS
        self.assertIn("--respond-session", SERVER_INSTRUCTIONS)
        self.assertIn("--request-id", SERVER_INSTRUCTIONS)
        self.assertIn("--respond-file", SERVER_INSTRUCTIONS)
        self.assertIn("--respond-json", SERVER_INSTRUCTIONS)
        self.assertIn("--option-index", SERVER_INSTRUCTIONS)
        self.assertIn("responded_multiple_handles", SERVER_INSTRUCTIONS)
        self.assertIn("respond_error", SERVER_INSTRUCTIONS)
        # The rule that keeps a waiter honest about repeated asks survives the rewrite.
        self.assertIn("never make a waiter skip, filter or dedupe asks by request_id", SERVER_INSTRUCTIONS)
        # Both approve and deny on principle_required escalations require approval_principle.
        self.assertIn("BOTH approve and deny/decline", SERVER_INSTRUCTIONS)
        self.assertNotIn("deny needs none", SERVER_INSTRUCTIONS)

    async def test_batch_response_keeps_good_entries_when_one_fails(self):
        data_dir = tempfile.TemporaryDirectory(prefix="wait-tools-batch-")
        self.addCleanup(data_dir.cleanup)
        os.environ["HUB_DATA_DIR"] = data_dir.name
        server = importlib.import_module("server")
        with patch.object(server, "_respond_to_subagent_impl", new=AsyncMock(side_effect=[
            {"wait_handle": "wh_good"}, ValueError("bad request")
        ])):
            result = await server.respond_to_subagents([
                {"session_id": "good", "request_id": "r1", "answer": "yes"},
                {"session_id": "bad", "request_id": "r2", "answer": "no"},
            ])
        self.assertEqual([entry["ok"] for entry in result["responses"]], [True, False])
        self.assertEqual(result["wait_handles"], ["wh_good"])
        with self.assertRaises(ValueError):
            await server.respond_to_subagents([{}] * 51)

    async def test_batch_response_keeps_the_typed_refusal_fields(self):
        # Non-blocking #3: a typed refusal in a batch keeps the same machine-readable fields the
        # single HTTP respond path returns (code / reason_code / detail / message).
        data_dir = tempfile.TemporaryDirectory(prefix="wait-tools-batch-typed-")
        self.addCleanup(data_dir.cleanup)
        os.environ["HUB_DATA_DIR"] = data_dir.name
        server = importlib.import_module("server")
        refusal = server.ApprovalPrincipleRequired(
            "incomplete_command_cannot_approve: clipped",
            reason_code="incomplete_command", detail="command_truncated",
            code="incomplete_command_cannot_approve")
        with patch.object(server, "_respond_to_subagent_impl",
                          new=AsyncMock(side_effect=[{"wait_handle": "wh_good"}, refusal])):
            result = await server.respond_to_subagents([
                {"session_id": "good", "request_id": "r1", "answer": "yes"},
                {"session_id": "bad", "request_id": "r2", "decision": "approve"},
            ])
        ok_entry, failed = result["responses"]
        self.assertTrue(ok_entry["ok"])
        self.assertEqual(result["wait_handles"], ["wh_good"])
        self.assertEqual(failed["ok"], False)
        self.assertEqual(failed["error"], "incomplete_command_cannot_approve")
        self.assertEqual(failed["code"], "incomplete_command_cannot_approve")
        self.assertEqual(failed["reason_code"], "incomplete_command")
        self.assertEqual(failed["detail"], "command_truncated")
        self.assertIn("incomplete_command_cannot_approve", failed["message"])

    async def test_wait_tool_timeout_and_validation(self):
        data_dir = tempfile.TemporaryDirectory(prefix="wait-tools-timeout-")
        self.addCleanup(data_dir.cleanup)
        os.environ["HUB_DATA_DIR"] = data_dir.name
        server = importlib.import_module("server")
        fake_wait = AsyncMock(return_value={"state": "waiting", "wait_handle": "wh_test"})
        with patch.object(server.hub, "wait_inbox") as inbox:
            inbox.wait = fake_wait
            result = await server.wait_for_hub("https://127.0.0.1/api/wait/wh_test", timeout_seconds=1)
        self.assertEqual(result["state"], "waiting")
        with self.assertRaises(ValueError):
            await server.wait_for_hub("bad", timeout_seconds=1)
        with self.assertRaises(ValueError):
            await server.wait_for_hub("wh_test", timeout_seconds=0)


class _StubWaitInbox:
    """Just enough of WaitInbox: a new contract mints one handle and records the call."""

    def __init__(self, handle="wh_new"):
        self.handle, self.calls = handle, []

    async def ensure_for_sessions(self, session_ids, turn_ids=None, mode="all_settled"):
        self.calls.append({"session_ids": list(session_ids), "turn_ids": dict(turn_ids or {}),
                           "mode": mode})
        return {"wait_handle": self.handle, "wait_url": f"http://127.0.0.1:4444/api/wait/{self.handle}"}


class _StubHub:
    """A hub whose respond paths return a real cash-in receipt without an engine behind them.

    Only the respond surfaces are stubbed: everything else (the restart-resume gate, the
    persistence queue and the sequence counters the route middlewares read) is delegated to the
    real hub, so the app is exercised exactly as a live one is.
    """

    def __init__(self, session, real):
        self._real = real
        self.sessions = {session.session_id: session}
        self.wait_inbox = _StubWaitInbox()
        self.calls = []

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def respond_to_interaction(self, **kwargs):
        self.calls.append(("respond_to_interaction", kwargs))
        return {"ok": True, "delivered": True, "response_state": "confirmed",
                "session_id": kwargs.get("session_id"), "engine": "codex",
                "resolved_request_id": kwargs.get("request_id"), "interaction_kind": "approval_request",
                "chosen_option_index": 2, "chosen_label": "Deny", "approval_action": "deny",
                "action_trace": [], "notes": []}

    async def deliver_parent_message(self, **kwargs):
        self.calls.append(("deliver_parent_message", kwargs))
        return {"delivered": True, "session_id": kwargs.get("session_id"), "pty_written": True,
                "injection": "written"}


class HttpRespondContractTests(unittest.IsolatedAsyncioTestCase):
    """POST /api/sessions/{id}/respond and respond_to_subagent must answer one receipt shape."""

    async def asyncSetUp(self):
        data_dir = tempfile.TemporaryDirectory(prefix="wait-tools-respond-")
        self.addCleanup(data_dir.cleanup)
        os.environ["HUB_DATA_DIR"] = data_dir.name
        self.server = importlib.import_module("server")
        self.session = AgentSession("s1", "codex", "Codex", "tui", "Test", str(data_dir.name),
                                    "unused", [])
        self.session.status = "running"
        self.stub = _StubHub(self.session, self.server.hub)
        self.patch = patch.object(self.server, "hub", self.stub)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def client(self):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app),
                                 base_url="http://127.0.0.1:4444")

    async def post(self, session_id, body):
        async with self.client() as client:
            return await client.post(f"/api/sessions/{session_id}/respond", json=body)

    async def test_http_respond_returns_the_mcp_receipt(self):
        response = await self.post("s1", {"decision": "deny", "request_id": "r1"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        for key in ("accepted", "session_id", "turn_id", "wait_handle", "wait_url", "status"):
            self.assertIn(key, body)
        self.assertTrue(body["accepted"])
        self.assertEqual(body["session_id"], "s1")
        self.assertEqual(body["wait_handle"], "wh_new", "a session without a handle mints one")
        self.assertTrue(body["wait_url"].endswith("/api/wait/wh_new"))
        self.assertEqual(body["response"]["resolved_request_id"], "r1")
        self.assertEqual(body["response"]["approval_action"], "deny")
        self.assertEqual(body["response"]["chosen_label"], "Deny")
        self.assertEqual(self.session.wait_handle, "wh_new", "the live session keeps the handle")
        self.assertEqual(self.stub.wait_inbox.calls[0]["turn_ids"], {"s1": self.session.turn_id})
        self.assertEqual(self.stub.calls[0][1]["decision"], "deny")
        self.assertEqual(self.stub.calls[0][1]["custom_input"], None)

    async def test_http_respond_keeps_the_answer_alias_and_write_through(self):
        response = await self.post("s1", {"text": "keep going", "request_id": "r2"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["accepted"])
        self.assertTrue(body["response"]["delivered"])
        kind, kwargs = self.stub.calls[0]
        self.assertEqual(kind, "deliver_parent_message", "answer-only text is a plain parent message")
        self.assertEqual(kwargs["text"], "keep going")
        self.assertIs(kwargs["also_write_pty"], True, "the HTTP answer still lands in the PTY")
        self.assertEqual(body["response"].keys() - {"delivered"}, set(), "only the reply keys are echoed")

    async def test_http_respond_refreshes_the_live_handle_after_a_session_replacement(self):
        await self.post("s1", {"decision": "deny", "request_id": "r1"})
        self.assertEqual(len(self.stub.wait_inbox.calls), 1)
        # Doubao auto-recovery: a successor object under the same id, with its own handle.
        successor = AgentSession("s1", "codex", "Codex", "tui", "Test", self.session.cwd, "unused", [])
        successor.status = "running"
        successor.wait_handle = "wh_live"
        self.stub.sessions["s1"] = successor
        response = await self.post("s1", {"decision": "approve", "request_id": "r2"})
        body = response.json()
        self.assertEqual(body["wait_handle"], "wh_live", "the successor's handle, not the abandoned one")
        self.assertTrue(body["wait_url"].endswith("/api/wait/wh_live"))
        self.assertEqual(len(self.stub.wait_inbox.calls), 1, "no second contract for a live handle")

    async def test_http_respond_rejects_a_body_that_is_not_an_object(self):
        response = await self.post("s1", ["decision"])
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("JSON object", response.json()["detail"])

    async def test_http_respond_still_404s_an_unknown_session(self):
        response = await self.post("nobody", {"text": ""})
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(self.stub.calls, [])
