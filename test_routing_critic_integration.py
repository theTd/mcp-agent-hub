"""Routing critic at the Hub boundary, with a real local HTTP peer and a fake terminal."""
import asyncio
import importlib
import json
import os
import socket
import sqlite3
from dataclasses import replace
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

import approval_reviewer_config
import mcp_session_pool
from fake_terminal_core import FakeTerminal
from hub_database import HubDatabase
from routing_critic_backend import MAX_RESPONSE_BYTES
from session_manager import HubSessionManager
from test_engine_concurrency import DISCOVERY, PROFILES, _test_schedule


KEY = "HUB_ROUTING_CRITIC_API_KEY"
SECRET = "private-critic-token-987654"
MATCH = {"verdict": "MATCH", "reason": "", "recommendation": "", "basis": ""}


class Reply:
    def __init__(self, verdict="MATCH", *, status=200, basis="", raw=None, hold=False):
        self.request_started = threading.Event()
        self.release_response = threading.Event()
        self.status = status
        self.body = None
        decision = dict(MATCH, verdict=verdict, basis=basis)
        if verdict != "MATCH":
            decision["reason"] = "A specialist could help"
        if verdict in ("WARNING", "HIGH_RISK"):
            decision["recommendation"] = "Check the choice"
        self.data = raw if raw is not None else json.dumps({
            "choices": [{"message": {"content": json.dumps(decision)}}]}).encode()
        if not hold:
            self.release_response.set()

    async def started(self):
        assert await asyncio.to_thread(self.request_started.wait, 4)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.server.lock:
            index = len(self.server.calls)
            self.server.calls.append(body)
            if index >= len(self.server.replies):
                self.send_error(500)
                return
            reply = self.server.replies[index]
        reply.authorization = self.headers.get("Authorization")
        reply.body = body
        reply.request_started.set()
        try:
            self.send_response(reply.status)
            self.send_header("Content-Length", str(len(reply.data)))
            self.end_headers()
            reply.release_response.wait(12)
            self.wfile.write(reply.data)
        except OSError:
            pass  # client timed out or cancelled


class RoutingMigration(unittest.TestCase):
    def test_legacy_review_limits(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = HubDatabase(root / "legacy.db")
        with db._conn() as conn:
            schema = conn.execute("SELECT sql FROM sqlite_master WHERE name='routing_reviews'").fetchone()[0]
            legacy = schema.replace("length(reason) <= 480", "length(reason) <= 240").replace(
                "length(recommendation) <= 360", "length(recommendation) <= 200")
            self.assertIn("length(reason) <= 240", legacy)
            self.assertIn("length(recommendation) <= 200", legacy)
            conn.execute("DROP TABLE routing_reviews")
            conn.execute(legacy)
            conn.execute("""
                INSERT INTO routing_reviews (
                    session_id, turn_id, agent_type, engine, effective_model, effective_thinking_level,
                    critic_model, prompt_version, status, verdict, reason, recommendation,
                    created_at, finished_at, updated_at, disposition, disposition_at
                ) VALUES ('s','t','agent','engine','model','high','critic','v1','complete','HIGH_RISK',
                          'reason','advice',1,2,3,'adopted',3)
            """)
            original = tuple(conn.execute("SELECT * FROM routing_reviews").fetchone())

        db._init_db()
        with db._conn() as conn:
            self.assertEqual([tuple(row) for row in conn.execute("SELECT * FROM routing_reviews")], [original])
            indexes = {row["name"] for row in conn.execute("PRAGMA index_list(routing_reviews)")}
            self.assertTrue({"idx_routing_reviews_session_created", "idx_routing_reviews_pending"} <= indexes)
            values = ("r" * 300, "a" * 250)
            conn.execute("UPDATE routing_reviews SET reason=?, recommendation=?", values)
            for field, size in (("reason", 481), ("recommendation", 361)):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "CHECK constraint failed"):
                    conn.execute(f"UPDATE routing_reviews SET {field}=?", ("x" * size,))
            version = conn.execute("PRAGMA schema_version").fetchone()[0]
        db._init_db()
        with db._conn() as conn:
            self.assertEqual(conn.execute("PRAGMA schema_version").fetchone()[0], version)
            row = conn.execute("SELECT reason, recommendation FROM routing_reviews").fetchone()
            self.assertEqual(tuple(row), values)


class RoutingIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.profiles = self.root / "profiles.json"
        self.profiles.write_text(json.dumps(PROFILES), encoding="utf8")
        self.enterContext(patch.dict(os.environ, {
            "HUB_DATA_DIR": str(self.root), "HUB_PROFILES_PATH": str(self.profiles),
            KEY: SECRET, "HUB_REVIEWER_API_KEY": "reviewer-only-key",
        }))
        self.peer = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.peer.lock = threading.Lock()
        self.peer.replies = []
        self.peer.calls = []
        thread = threading.Thread(target=self.peer.serve_forever, args=(0.01,), daemon=True)
        thread.start()

        def stop():
            for reply in self.peer.replies:
                reply.release_response.set()
            self.peer.shutdown()
            self.peer.server_close()
            thread.join(2)

        self.addCleanup(stop)
        self.config = {"enabled": True, "base_url": f"http://127.0.0.1:{self.peer.server_port}",
                       "model": "review-test"}
        self.enterContext(patch.object(HubSessionManager, "_initial_discovery",
                                       lambda h: h._discovery_ready.set()))
        self.enterContext(patch.object(HubSessionManager, "_schedule", _test_schedule))
        self.server = importlib.import_module("server")
        self.enterContext(patch.object(self.server, "ensure_profiles_loaded", AsyncMock()))
        self.enterContext(patch.object(self.server, "_spawn_caller", AsyncMock(return_value=None)))
        await self.start_manager()
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.server.app), base_url="http://127.0.0.1"))

    async def start_manager(self):
        self.hub = HubSessionManager(self.profiles, data_dir=self.root)
        self.hub.core = FakeTerminal()
        self.hub._test_extra_tasks = []
        self.enterContext(patch.object(self.server, "hub", self.hub))
        await self.hub.start()
        self.hub.load_profiles(discovery=DISCOVERY)

    async def asyncTearDown(self):
        for reply in self.peer.replies:
            reply.release_response.set()
        if not self.hub._shutting_down:
            await self.hub.archive_all_sessions_on_shutdown()

    def enable(self, **kwargs):
        self.hub.save_routing_critic_config({**self.config, **kwargs})

    def limit(self, maximum=1):
        self.hub.set_engine_concurrency("codex", maximum, {})

    def reply(self, *args, **kwargs):
        reply = Reply(*args, **kwargs)
        self.peer.replies.append(reply)
        return reply

    def spec(self, **kwargs):
        return {"agent_type": "codex-a", "leaf_worker": True, "task": "work",
                "cwd": str(self.root), "title": "test", **kwargs}

    async def spawn(self, **kwargs):
        return await self.server.spawn_subagent(**self.spec(**kwargs))

    async def terminal(self, receipt):
        async with asyncio.timeout(6):
            while True:
                review = self.hub.peek_routing_review_projection(receipt["session_id"], receipt["turn_id"])
                if review and review["status"] != "pending":
                    return review
                await asyncio.sleep(0.01)

    async def finish(self, receipt):
        sid = receipt["session_id"]
        await self.hub.record_worker_event(sid, {"type": "turn_completed", "content": "original answer"})

    async def test_off_and_invalid_batch(self):
        os.environ.pop(KEY)
        one = await self.spawn()
        batch = await self.server.spawn_subagents([self.spec()])
        post = await self.client.post("/api/sessions", json={"profile_id": "codex-a", "task": "work"})
        for receipt in (one, batch["sessions"][0], post.json()["session"]):
            self.assertNotIn("routing_review", receipt)
        path = f"/api/sessions/{one['session_id']}/routing-review"
        self.assertEqual((await self.client.get(path)).json()["routing_review"]["status"], "disabled")
        self.assertEqual((await self.client.get(path + "?turn_id=no")).status_code, 404)
        self.assertEqual((await self.client.get("/api/sessions/unknown/routing-review")).status_code, 404)
        self.enable()
        empty = await self.client.post("/api/sessions", json={"profile_id": "codex-a"})
        self.assertNotIn("routing_review", empty.json()["session"])
        count = len(self.hub.sessions)
        for bad in ({"_session_id": "other"}, {"_skip_admission": True}, {"user_directive": 2},
                    {"routing_reason": "bad\0"}, {"routing_reason": "\ud800"}):
            with self.assertRaises(ValueError):
                await self.server.spawn_subagents([self.spec(), self.spec(**bad)])
        for field in ("routing_reason", "user_directive"):
            for value in (42, "bad\0"):
                with self.assertRaises(ValueError):
                    await self.spawn(**{field: value})
        self.assertEqual(len(self.hub.sessions), count)
        self.assertFalse(self.peer.calls)

    async def test_config(self):
        path = "/api/routing-critic"
        self.assertFalse((await self.client.get(path)).json()["configured"])
        denied = await self.client.put(path, json=self.config, headers={"Forwarded": "for=foo"})
        self.assertEqual(denied.status_code, 403)
        saved = (await self.client.put(path, json=self.config)).json()
        self.assertTrue(saved["ok"] and saved["configured"] and saved["credential_available"])
        self.assertEqual(self.hub.routing_critic.config.max_output_tokens, 2048)
        for tokens in (128, 8192):
            body = {**self.config, "reasoning_effort": "none", "max_output_tokens": tokens}
            self.assertTrue((await self.client.put(path, json=body)).json()["ok"])
            self.assertEqual(self.hub.routing_critic.config.reasoning_effort, "none")
            self.assertEqual(self.hub.routing_critic.config.max_output_tokens, tokens)
        before = self.profiles.read_bytes()
        for body in (b'{"enabled":true,"enabled":false}', b'[]', b'{"api_key":" bad"}', b'{"api_key":null}',
                     b'{"api_key":"bad","base_url":""}', b'{"api_key":"bad","clear_saved_key":true}',
                     b'{"unknown":false}', b'{"max_output_tokens":8193}',
                     b'{"clear_saved_key":1}', b'{"api_key_env":"HUB_REVIEWER_API_KEY"}'):
            self.assertEqual((await self.client.put(path, content=body)).status_code, 400)
        self.assertEqual(self.profiles.read_bytes(), before)
        reviewer = approval_reviewer_config.serialize_config(self.hub.approval_reviews.config)
        reviewer["backend"]["api_key_env"] = KEY
        with self.assertRaises(ValueError):
            self.hub.save_approval_reviewer_config(reviewer)
        data = json.loads(before)
        data["routing_critic"]["api_key_env"] = "HUB_REVIEWER_API_KEY"
        self.hub._apply_profile_data(data, DISCOVERY)
        self.assertFalse(self.hub.routing_critic.config.enabled)

    @unittest.skipUnless(os.name == "nt", "requires Windows DPAPI")
    async def test_saved_credential_isolation_and_rollback(self):
        path = "/api/routing-critic"
        saved = "private-saved-critic-12345"
        os.environ.pop(KEY)
        response = await self.client.put(path, json={**self.config, "api_key": saved})
        self.assertTrue(response.json()["credential_available"])
        self.assertEqual(response.headers["cache-control"], "no-store")
        original = response.json()["routing_critic"]
        self.assertNotIn(saved, response.text)
        self.assertNotIn(saved, self.profiles.read_text(encoding="utf8"))
        self.assertNotIn(saved, (await self.client.get(path)).text)
        self.assertEqual((await self.client.put(path, json={"base_url": "https://other.invalid"})).status_code, 400)
        with patch.object(self.hub, "_write_profiles_file", side_effect=OSError()):
            for payload in ({"api_key": "replacement"}, {"clear_saved_key": True}):
                self.assertEqual((await self.client.put(path, json=payload)).status_code, 503)
                self.assertEqual(self.hub.routing_critic_secrets.saved_key_value(), saved)
        reply = self.reply()
        store = self.hub.routing_critic_secrets
        with patch.object(store, "saved_key_value", wraps=store.saved_key_value) as saved_lookup:
            review = await self.terminal(await self.spawn())
            saved_lookup.assert_not_called()
        self.assertEqual(review["verdict"], "MATCH")
        self.assertEqual(reply.authorization, "Bearer " + saved)
        os.environ[KEY] = SECRET
        self.assertEqual((await self.client.get(path)).json()["secret_status"]["active_key_source"], "env")
        reply = self.reply("WARNING", basis=saved)
        review = await self.terminal(await self.spawn())
        self.assertEqual(reply.authorization, "Bearer " + SECRET)
        self.assertEqual(review["reason_code"], "unsafe_output")
        self.assertNotIn(saved, str(review))
        child = self.hub.resolve_launch("codex-a", cwd=str(self.root))["env"]
        for key in (saved, SECRET):
            self.assertNotIn(key, child.values())
        cleared = (await self.client.put(path, json={"clear_saved_key": True})).json()
        self.assertEqual(cleared["routing_critic"], original)
        self.assertFalse(cleared["secret_status"]["has_saved_key"])

    async def test_key_only_put_preserves_invalid_section(self):
        self.enable()
        store = self.hub.routing_critic_secrets
        store.path.write_bytes(b"original")
        data = json.loads(self.profiles.read_bytes())
        for invalid in (None, {"api_key_env": "HUB_REVIEWER_API_KEY"}, {"unknown": True}):
            data["routing_critic"] = invalid
            before = json.dumps(data).encode()
            self.profiles.write_bytes(before)
            for payload in ({"clear_saved_key": True}, {"api_key": "replacement"}):
                response = await self.client.put("/api/routing-critic", json=payload)
                self.assertEqual(response.status_code, 400)
                self.assertIn("路由审查配置无效，请先修正后再修改密钥。", response.text)
                self.assertEqual(self.profiles.read_bytes(), before)
                self.assertEqual(store.snapshot(), b"original")

    async def test_saved_probe(self):
        path = "/api/routing-critic/test"
        denied = await self.client.post(path, json={}, headers={"Forwarded": "for=foo"})
        self.assertEqual(denied.status_code, 403)
        bad = await self.client.post(path, json={"api_key": SECRET})
        self.assertEqual((bad.status_code, bad.json()["error_code"]), (400, "invalid_request"))

        async def check(code):
            result = await self.client.post(path, json={})
            self.assertEqual(result.headers["cache-control"], "no-store")
            self.assertNotIn(SECRET, result.text)
            self.assertNotIn("upstream-private-text", result.text)
            self.assertEqual(result.json()["error_code"], code)
            self.assertEqual(result.json()["ok"], code == "ok")
            self.assertIsInstance(result.json()["latency_ms"], int)

        await check("not_configured")
        self.enable(timeout_sec=0.5, enabled=False)
        os.environ.pop(KEY)
        await check("missing_credentials")
        os.environ[KEY] = SECRET
        self.reply(status=401)
        await check("auth_failed")
        self.reply(hold=True)
        await check("timeout")
        reply = self.reply(raw=b'{"choices":[{"message":{"content":"upstream-private-text"}}]}')
        await check("ok")
        messages = [{"role": "user", "content": "Reply with OK."}]
        self.assertEqual(reply.body, {"model": "review-test", "messages": messages})
        self.enable(protocol="responses")
        reply = self.reply(raw=b'{"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"OK"}]}]}')
        await check("ok")
        self.assertEqual(reply.body, {"model": "review-test", "input": messages, "store": False})

    async def test_worker_finishes_first_and_restart(self):
        self.enable()
        gate = self.reply(hold=True)
        inputs = {k: f"sentinel-{k}-987654" for k in ("task", "brief_markdown", "routing_reason", "user_directive")}
        receipt = await self.spawn(**inputs)
        await gate.started()
        self.assertEqual(receipt["routing_review"]["status"], "pending")
        self.assertFalse(gate.release_response.is_set())
        sid, handle = receipt["session_id"], receipt["wait_handle"]
        dispatch = json.loads(gate.body["messages"][1]["content"])["untrusted_dispatch_data"]
        for key, value in inputs.items():
            self.assertEqual(dispatch[key], value)
        for forbidden in ("hub_wait.py", "bypass_approvals", "concurrency_usage", "LEAF_WORKER_NOTE", SECRET):
            self.assertNotIn(forbidden, str(gate.body))
        await self.finish(receipt)
        first = await self.server.wait_for_hub(handle, timeout_seconds=1)
        self.assertEqual((first["state"], first["final_response"]), ("done", "original answer"))
        self.assertEqual(first["routing_review"]["status"], "pending")
        gate.release_response.set()
        review = await self.terminal(receipt)
        self.assertEqual(review["verdict"], "MATCH")
        again = (await self.client.get(f"/api/wait/{handle}")).json()
        self.assertEqual(first["result_id"], again["result_id"])
        self.assertEqual(again["routing_review"], review)
        self.assertEqual(again["results"][0]["routing_review"], review)
        self.assertEqual(again["final_response"], "original answer")
        self.assertEqual((await self.server.get_subagent_status_and_trace(sid))["routing_review"], review)
        self.assertEqual((await self.client.get(f"/api/sessions/{sid}/trace")).json()["routing_review"], review)
        result = await self.server.collect_and_terminate(wait_handle=handle)
        self.assertEqual(result["collected"][0]["routing_review"], review)
        path = f"/api/sessions/{sid}/routing-review"
        self.assertEqual((await self.client.get(path)).json()["routing_review"], review)
        await self.hub.archive_all_sessions_on_shutdown()
        await self.start_manager()
        saved = (await self.client.get(path)).json()
        self.assertEqual(saved["routing_review"], review)
        self.assertTrue(saved["audit"]["routing_context_digest"])
        row = await self.hub.db.get_latest_routing_review(sid)
        for sentinel in (*inputs.values(), SECRET):
            self.assertNotIn(sentinel, str((row, receipt, saved)))
        await self.hub.db.delete_session_record(sid)
        self.assertEqual((await self.client.get(path)).json(), saved)

    async def test_fast_review_and_effective_selection(self):
        self.enable()
        self.hub.engines_catalog["agy"] = {"models": []}
        self.hub.profiles["agy"] = {"engine": "agy", "command": "unused", "kind": "tui",
                                    "default_model": "example", "default_thinking_level": "high"}
        gate = self.reply()
        original = self.hub.persist_session

        async def persist(session):
            await original(session)
            await self.terminal(session.to_dict())

        with patch.object(self.hub, "persist_session", persist):
            receipt = await self.spawn(agent_type="agy")
        self.assertEqual(receipt["routing_review"]["status"], "complete")
        dispatch = json.loads(gate.body["messages"][1]["content"])["untrusted_dispatch_data"]
        model = dispatch["effective_selection"]["model"]
        self.assertEqual(model, "example-high")
        self.assertEqual(receipt["effective_model"], model)
        context = self.hub._routing_critic_context()
        await self.server.list_active_sessions()
        self.assertIs(context, self.hub._routing_critic_context())
        self.limit()
        self.assertIsNot(context, self.hub._routing_critic_context())

    async def test_long_high_risk_disposition(self):
        self.enable()
        decision = dict(MATCH, verdict="HIGH_RISK", reason="r" * 300, recommendation="a" * 250)
        self.reply(raw=json.dumps({"choices": [{"message": {"content": json.dumps(decision)}}]}).encode())
        spawn = await self.spawn()
        sid, turn = spawn["session_id"], spawn["turn_id"]
        self.assertEqual((await self.terminal(spawn))["verdict"], "HIGH_RISK")
        await self.hub.db.flush()
        review = await self.hub.db.get_routing_review(sid, turn)
        for field in ("verdict", "reason", "recommendation"):
            self.assertEqual(review[field], decision[field])
        response = await self.client.post(f"/api/sessions/{sid}/routing-review/disposition",
                                          json={"turn_id": turn, "disposition": "adopted"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((await self.hub.db.get_routing_review(sid, turn))["disposition"], "adopted")
        await self.finish(spawn)

    async def test_verdicts_and_dispositions(self):
        self.enable()
        for verdict, basis in [("MATCH", ""), ("OVERRIDE", "parent_relayed"),
                               ("OVERRIDE", "reasonable_exception"), ("UNCERTAIN", ""), ("WARNING", "")]:
            self.reply(verdict, basis=basis)
            spawn = await self.spawn(user_directive="parent choice" if basis else None)
            review = await self.terminal(spawn)
            self.assertEqual(review["verdict"], verdict)
            if basis:
                self.assertEqual(review["basis"], basis)
                self.assertEqual(review["directive_source"], "parent_relayed")
            self.assertTrue(self.hub.sessions[spawn["session_id"]].turn_open)
            path = f"/api/sessions/{spawn['session_id']}/routing-review/disposition"
            body = {"turn_id": spawn["turn_id"], "disposition": "adopted"}
            self.assertEqual((await self.client.post(path, json=body)).status_code, 409)
        for choice in ("adopted", "kept_with_reason", "extra_verification"):
            self.reply("HIGH_RISK")
            spawn = await self.spawn()
            self.assertEqual((await self.terminal(spawn))["verdict"], "HIGH_RISK")
            sid = spawn["session_id"]
            path = f"/api/sessions/{sid}/routing-review/disposition"
            body = {"turn_id": spawn["turn_id"], "disposition": choice}
            for invalid, status in [({"reason": " ", "disposition": "kept_with_reason"}, 400),
                                    ({"unknown": True}, 400), ({"turn_id": "missing", "disposition": "adopted"}, 404)]:
                self.assertEqual((await self.client.post(path, json={**body, **invalid})).status_code, status)
            denied = await self.client.post(path, json=body, headers={"Forwarded": "for=external"})
            self.assertEqual(denied.status_code, 403)
            if choice != "adopted":
                body["reason"] = " check manually "
            with (patch.object(self.hub, "create_session") as create,
                  patch.object(self.hub, "resume_subagent") as resume,
                  patch.object(self.hub, "close_session") as close,
                  patch.object(self.hub, "cancel_queued_launch") as cancel,
                  patch.object(self.hub, "respond_to_interaction") as approve,
                  patch.object(self.hub, "deliver_parent_message") as send):
                result = await self.server.record_routing_review_disposition(sid, **body)
                self.assertFalse(result["idempotent"])
                replay = await self.client.post(path, json=body)
                self.assertTrue(replay.json()["idempotent"])
                self.assertEqual(replay.json()["disposition"]["reason"],
                                 None if choice == "adopted" else "check manually")
                body["reason"] = "other"
                self.assertEqual((await self.client.post(path, json=body)).status_code, 409)
                for spy in (create, resume, close, cancel, approve, send):
                    spy.assert_not_called()
            self.assertTrue(self.hub.sessions[sid].turn_open)

    async def test_errors_and_overload(self):
        self.enable()
        for expected, kwargs in [
            ("auth_error", {"status": 401}), ("quota_exhausted", {"status": 429}),
            ("http_error", {"status": 500}), ("invalid_json", {"raw": b"not-json"}),
            ("response_too_large", {"raw": b"x" * (MAX_RESPONSE_BYTES + 1)}),
            ("invalid_schema", {"verdict": "UNKNOWN"}),
        ]:
            self.reply(**kwargs)
            spawn = await self.spawn()
            review = await self.terminal(spawn)
            self.assertEqual(review["reason_code"], expected)
            self.assertTrue(self.hub.sessions[spawn["session_id"]].turn_open)
        self.enable(timeout_sec=0.5)
        slow = self.reply(hold=True)
        self.assertEqual((await self.terminal(await self.spawn()))["reason_code"], "timeout")
        slow.release_response.set()
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            self.enable(base_url=f"http://127.0.0.1:{unused.getsockname()[1]}")
            self.assertEqual((await self.terminal(await self.spawn()))["reason_code"], "network_error")
        self.enable(api_key_env="ABSENT_CRITIC_KEY")
        self.assertEqual((await self.terminal(await self.spawn()))["reason_code"], "missing_key")
        self.enable(extra_headers={"X-Org": {"env": "ABSENT_CRITIC_HEADER"}})
        self.assertEqual((await self.terminal(await self.spawn()))["reason_code"], "missing_header")
        self.enable(max_concurrency=1)
        gate = self.reply(hold=True)
        first = await self.spawn()
        await gate.started()
        second = await self.spawn()
        self.assertEqual(second["routing_review"]["reason_code"], "overloaded")
        self.assertTrue(self.hub.sessions[second["session_id"]].turn_open)
        gate.release_response.set()
        self.assertEqual((await self.terminal(first))["verdict"], "MATCH")
        self.assertEqual(len(self.peer.calls), len(self.peer.replies))
        self.assertNotIn(SECRET, str((self.peer.calls, first, second)))

    async def test_batch_queue_order_and_rejected(self):
        self.enable()
        self.limit(2)
        self.hub.set_global_concurrency({"max_queue": 1})
        first, second = self.reply("WARNING", hold=True), self.reply(hold=True)
        third = self.reply("UNCERTAIN")
        result = await self.server.spawn_subagents([self.spec(task=f"task-{i}") for i in range(4)])
        a, b, c = result["sessions"]
        self.assertNotIn("routing_review", result["rejected"][0])
        self.assertEqual(c["status"], "queued")
        self.assertEqual(c["routing_review"]["status"], "pending")
        await first.started()
        await second.started()
        self.assertEqual(len(self.peer.calls), 2)
        second.release_response.set()
        by_task = {json.loads(r.body["messages"][1]["content"])["untrusted_dispatch_data"]["task"]: r
                   for r in (first, second)}
        done, held = (a, b) if by_task["task-0"] is second else (b, a)
        self.assertEqual((await self.terminal(done))["verdict"], "MATCH")
        await self.finish(done)
        await third.started()
        self.assertEqual((await self.terminal(c))["verdict"], "UNCERTAIN")
        first.release_response.set()
        self.assertEqual((await self.terminal(held))["verdict"], "WARNING")
        for member in (held, c):
            await self.finish(member)
        group = await self.server.wait_for_hub(result["wait_handle"], timeout_seconds=1)
        self.assertEqual([v["session_id"] for v in group["routing_reviews"]], [v["session_id"] for v in (a, b, c)])
        for item in group["results"]:
            self.assertEqual(item["session_id"], item["routing_review"]["session_id"])
        self.assertEqual(len(self.peer.calls), 3)

    async def test_queue_terminal_paths(self):
        self.enable()
        self.limit()
        self.reply()
        live = await self.spawn()
        await self.terminal(live)
        post = await self.client.post("/api/sessions", json={
            "profile_id": "codex-a", "task": "later", "queue_if_full": True, "routing_reason": "private"})
        self.assertEqual(post.status_code, 202)
        ticket = post.json()["session"]
        self.assertEqual(ticket["routing_review"]["status"], "pending")
        sid = ticket["session_id"]
        self.assertNotIn("routing_reason", self.hub.queued_launches[sid].profile_snapshot)
        self.assertEqual((await self.server.get_subagent_status_and_trace(sid))["routing_review"]["status"], "pending")
        await self.hub.close_session(sid)
        self.assertEqual((await self.terminal(ticket))["reason_code"], "cancelled")
        expired = await self.spawn()
        await self.hub._expire_queued(1, now=time.time() + 10)
        self.assertEqual((await self.terminal(expired))["reason_code"], "queue_expired")
        failure = await self.spawn()
        with patch.object(self.hub.core, "spawn", side_effect=OSError("test")):
            await self.finish(live)
            self.assertEqual((await self.terminal(failure))["reason_code"], "launch_failed")
            await self.hub._queue_idle()
        self.assertEqual(len(self.peer.calls), 1)

    async def test_cancel_during_dequeue(self):
        self.enable()
        self.limit()
        self.reply()
        live = await self.spawn()
        await self.terminal(live)
        ticket = await self.spawn()
        started, release = asyncio.Event(), asyncio.Event()

        async def delay(*args, **kwargs):
            started.set()
            await release.wait()

        with patch.object(self.hub, "_prepare_shared_codex", delay):
            try:
                await self.finish(live)
                await asyncio.wait_for(started.wait(), 3)
                sid = ticket["session_id"]
                trace = await self.server.get_subagent_status_and_trace(sid)
                self.assertEqual(trace["routing_review"]["status"], "pending")
                await self.hub.close_session(sid)
            finally:
                release.set()
            await self.hub._queue_idle()
        self.assertEqual((await self.terminal(ticket))["reason_code"], "cancelled")
        self.assertEqual(len(self.peer.calls), 1)

    async def test_reconfiguration_and_archive(self):
        self.enable()
        for change, reason in [({"model": "changed"}, "config_changed"),
                               ({"enabled": False}, "disabled_during_review")]:
            gate = self.reply(hold=True)
            receipt = await self.spawn()
            await gate.started()
            self.enable(**change)
            gate.release_response.set()
            self.assertEqual((await self.terminal(receipt))["reason_code"], reason)
        self.enable()
        gate = self.reply(hold=True)
        receipt = await self.spawn()
        await gate.started()
        sid = receipt["session_id"]
        await self.hub.close_session(sid)
        gate.release_response.set()
        self.assertEqual((await self.terminal(receipt))["verdict"], "MATCH")
        self.assertEqual((await self.server.get_subagent_status_and_trace(sid))["routing_review"]["verdict"], "MATCH")

    async def test_backpressure_isolation_and_shutdown(self):
        self.enable()
        gate = self.reply("HIGH_RISK", hold=True)
        db = self.hub.db
        with patch.object(db, "max_units", 4), patch.object(db, "_units", 4):
            self.assertFalse(await db.enqueue_routing_review_save({}))
        with patch.object(db, "enqueue_routing_review_save", return_value=False):
            live = await self.spawn()
            await gate.started()
            sid, turn = live["session_id"], live["turn_id"]
            pending = self.hub.routing_critic.peek(sid, turn)
            await db.save_routing_review(dict(pending, turn_id="abandoned"))
            await db.save_routing_review(dict(pending, status="malformed"))
            await self.finish(live)
            await db.flush()
            self.assertEqual((await db.get_session_record(sid))["final_response"], "original answer")
            gate.release_response.set()
            await self.terminal(live)
            path = f"/api/sessions/{sid}/routing-review/disposition"
            body = {"turn_id": turn, "disposition": "adopted"}
            with patch.object(db, "record_routing_review_disposition", side_effect=OSError):
                self.assertEqual((await self.client.post(path, json=body)).status_code, 503)
            self.assertEqual((await self.client.post(path, json=body)).status_code, 200)
        await db.save_routing_review(pending)
        await db.save_routing_review(dict(pending, status="unreviewed", reason_code="timeout", finished_at=1))
        await db.flush()
        self.assertEqual((await db.get_routing_review(sid, turn))["disposition"], "adopted")
        keys = [(sid, str(i)) for i in range(805)] + [(sid, turn)]
        self.assertEqual(len(await db.get_routing_reviews(keys)), 1)
        blocked = self.reply(hold=True)
        later = await self.spawn()
        await blocked.started()
        await self.hub.archive_all_sessions_on_shutdown()
        self.assertFalse(await db.enqueue_routing_review_save({}))
        blocked.release_response.set()
        await self.start_manager()
        self.assertEqual((await self.hub.db.get_routing_review(sid, "abandoned"))["reason_code"], "hub_restarted")
        self.assertEqual((await self.hub.db.get_routing_review(sid, turn))["disposition"], "adopted")
        row = await self.hub.db.get_latest_routing_review(later["session_id"])
        self.assertEqual(row["reason_code"], "cancelled")

    async def test_list_and_resume(self):
        self.enable()
        self.reply()
        receipt = await self.spawn()
        sid = receipt["session_id"]
        review = await self.terminal(receipt)
        compact = (await self.server.list_active_sessions())["active_sessions"][0]
        self.assertEqual(compact["routing_review_verdict"], "MATCH")
        self.assertNotIn("routing_review", compact)
        full = (await self.server.list_active_sessions(view="full"))["active_sessions"][0]
        self.assertEqual(full["routing_review"], review)
        await self.finish(receipt)
        os.environ[KEY] = SECRET
        with patch.object(self.hub.core, "spawn", wraps=self.hub.core.spawn) as spawn:
            for restart in (False, True):
                record = await self.hub.db.get_session_record(sid)
                record["conversation_ref"] = {"session_id": "fixture"}
                record["profile_snapshot"]["env"] = {KEY.lower(): SECRET}
                self.hub.core.kill(sid)
                await self.hub._resume_process_session(
                    sid, record, "next turn", over_capacity=restart,
                    source="restart" if restart else "parent")
                self.assertNotEqual(self.hub.sessions[sid].turn_id, receipt["turn_id"])
                self.assertNotIn(SECRET, spawn.call_args.kwargs["env"].values())
                self.assertNotIn("routing_review", await self.server.get_subagent_status_and_trace(sid))
                await self.hub.wait_inbox.update_turn(receipt["wait_handle"], sid, self.hub.sessions[sid].turn_id)
                waiting = await self.hub.wait_with_routing_reviews(receipt["wait_handle"], 0.1)
                self.assertNotIn("routing_review", waiting)
                old = await self.server.get_subagent_status_and_trace(sid, routing_turn_id=receipt["turn_id"])
                self.assertEqual(old["routing_review"], review)
                self.assertNotIn("routing_review", (await self.client.get(f"/api/sessions/{sid}/trace")).json())
                await self.finish(receipt)
        self.assertEqual(len(self.peer.calls), 1)

    async def test_doubao_recovery(self):
        self.enable()
        self.hub.profiles["doubao"] = {"engine": "doubao", "name": "doubao", "kind": "tui",
                                       "command": "unused", "args": []}
        self.reply()
        receipt = await self.spawn(agent_type="doubao")
        await self.terminal(receipt)
        sid = receipt["session_id"]
        self.hub.core.kill(sid)
        with (patch.object(self.hub.core, "spawn", wraps=self.hub.core.spawn) as spawn,
              patch.object(self.hub, "compute_resumable", return_value=(False, "fixture")),
              patch("session_manager.find_doubao_session_by_marker", return_value=None)):
            await self.hub._recover_doubao_once(sid, 1)
        self.assertNotIn(KEY, spawn.call_args.kwargs["env"])
        self.assertEqual(self.hub.sessions[sid].turn_id, receipt["turn_id"])
        self.assertEqual(len(self.peer.calls), 1)

    async def test_subprocess_environments(self):
        from claude_trust import resolve_git_common_root
        from codex_daemon_client import _merged_env
        from cwd_git_status import _run_git
        from doubao_session_record import export_doubao_session
        from model_discovery import AgentModelDiscovery

        self.limit()
        self.enable(api_key_env="TEST_ROTATED_KEY", extra_headers={"X-Org": {"env": "TEST_ORG_HEADER"}})
        self.enable()
        names = {KEY, "HUB_REVIEWER_API_KEY", "TEST_ROTATED_KEY", "TEST_ORG_HEADER"}
        os.environ.update(dict.fromkeys(names, SECRET))
        overrides = {name.lower(): SECRET for name in names}
        overrides["SAFE_NAME"] = "safe"

        def check(env):
            self.assertIsInstance(env, dict)
            self.assertFalse(names.intersection(k.upper() for k in env))
            self.assertNotIn(SECRET, env.values())

        check(_merged_env(None))
        check(_merged_env(overrides))
        mcp = {"stdio": {"command": "fake.exe", "env": overrides}}
        launch = self.hub.resolve_launch("codex-a", env=overrides, cwd=str(self.root), mcp_servers=mcp)
        check(launch["env"])
        check(launch["mcp_servers"]["stdio"]["env"])
        self.assertNotIn(SECRET, str(launch["args"]))
        # Simulate a Claude snapshot created before rotation, including the old JSON argument.
        snapshot = self.hub.resolve_launch("claude", cwd=str(self.root), mcp_servers=mcp)
        snapshot["mcp_servers"] = mcp
        archived = "--mcp-config=" + json.dumps({"mcpServers": mcp})
        snapshot["args"] = [archived if a.startswith("--mcp-config=") else a for a in snapshot["args"]]
        resumed = self.hub.build_resume_launch({
            "engine": "claude", "profile_snapshot": snapshot, "conversation_ref": {"session_id": "test"}})
        self.assertNotIn(SECRET, str(resumed["args"]))
        self.assertIn("SAFE_NAME", str(resumed["args"]))
        actor = SimpleNamespace(transport_kind="stdio", spec=mcp["stdio"], cwd=str(self.root))
        with patch.object(mcp_session_pool, "StdioTransport") as transport:
            mcp_session_pool.ServerActor._build_transport(actor)
            check(transport.call_args.kwargs["env"])
        with patch("subprocess.run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="")) as run:
            resolve_git_common_root(str(self.root))
            export_doubao_session("fixture", "id")
            discovery = AgentModelDiscovery()
            discovery.home = self.root
            with (patch("shutil.which", return_value=str(self.profiles)),
                  patch("model_discovery.resolve_doubao_binary", return_value=str(self.profiles))):
                discovery._discover_omp()
                discovery._discover_agy()
                discovery._discover_doubao()
            mcp_session_pool._windows_command_lines([1234])
            self.assertGreaterEqual(run.call_count, 6)
            for call in run.call_args_list:
                check(call.kwargs["env"])
        process = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", None)))
        with patch("asyncio.create_subprocess_exec", return_value=process) as git:
            await _run_git(str(self.root), "status")
            check(git.call_args.kwargs["env"])
        self.reply()
        self.reply()
        with patch.object(self.hub.core, "spawn", wraps=self.hub.core.spawn) as spawn:
            first = await self.spawn(env=overrides)
            second = await self.spawn(env=overrides)
            await self.finish(first)
            await self.terminal(second)
            self.assertEqual(spawn.call_count, 2)
            for call in spawn.call_args_list:
                check(call.kwargs["env"])
                self.assertEqual(call.kwargs["env"]["SAFE_NAME"], "safe")


    async def test_dispatch_does_not_wait_for_profile_writer(self):
        self.enable()
        self.reply()
        entered, release, expired = threading.Event(), threading.Event(), threading.Event()

        def writer():
            with self.hub._profiles_lock:
                entered.set()
                if not release.wait(5):
                    expired.set()

        worker = threading.Thread(target=writer)
        worker.start()
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            self.assertIsNotNone(self.hub._routing_context)
            receipt = await self.spawn()
            self.assertFalse(expired.is_set())
        finally:
            release.set()
            worker.join()
        self.assertEqual((await self.terminal(receipt))["verdict"], "MATCH")

    async def test_live_reviewer_env_rejected_before_read(self):
        self.enable()
        name = "CUSTOM_REVIEWER_KEY"
        reviewer = self.hub.approval_reviews.config
        self.hub._desired_reviewer_config = replace(reviewer, backend=replace(reviewer.backend, api_key_env=name))
        critic = self.hub.routing_critic
        critic.configure(replace(critic.config, api_key_env=name))
        with patch("routing_critic_backend.os", new=SimpleNamespace(environ=unittest.mock.Mock())) as fake:
            receipt = await self.spawn()
            self.assertEqual((await self.terminal(receipt))["reason_code"], "invalid_config")
            fake.environ.get.assert_not_called()
        self.assertFalse(self.peer.calls)

    async def test_disabled_no_review_reads(self):
        receipt = await self.spawn()
        await self.finish(receipt)
        db = self.hub.db
        with (patch.object(db, "get_routing_reviews", AsyncMock()) as bulk,
              patch.object(db, "get_routing_review", AsyncMock()) as single,
              patch.object(db, "get_session_turn_ids", AsyncMock()) as turns,
              patch.object(db, "get_latest_routing_review", AsyncMock()) as latest):
            await self.server.list_active_sessions()
            await self.server.get_subagent_status_and_trace(receipt["session_id"])
            await self.hub.wait_with_routing_reviews(receipt["wait_handle"], 1)
            await self.hub.get_routing_review_record(receipt["session_id"])
            for spy in (bulk, single, latest, turns):
                spy.assert_not_awaited()

    async def test_transient_review_write_retry(self):
        self.enable()
        self.reply()
        backend = self.hub.db._backend
        save = backend.save_routing_review
        attempts = []

        def flaky(record):
            if record["status"] == "complete":
                attempts.append(record)
                if len(attempts) == 1:
                    raise sqlite3.OperationalError("busy")
            save(record)

        with patch.object(backend, "save_routing_review", flaky):
            receipt = await self.spawn()
            await self.terminal(receipt)
            await self.finish(receipt)
            async with asyncio.timeout(5):
                while len(attempts) < 2:
                    await asyncio.sleep(0.02)
            await self.hub.db.flush()
            sid = receipt["session_id"]
            self.assertEqual((await self.hub.db.get_latest_routing_review(sid))["verdict"], "MATCH")
            self.assertEqual((await self.hub.db.get_session_record(sid))["final_response"], "original answer")
            self.assertEqual(len(attempts), 2)
        with patch.object(self.hub.db, "on_review_retry") as retry:
            await self.hub.db.save_routing_review(dict(attempts[0], turn_id="bad", status="malformed"))
            await self.hub.db.flush()
            retry.assert_not_called()
        critic = self.hub.routing_critic
        critic.retry_failed_save(dict(attempts[0], status="pending"))
        self.assertNotIn((sid, receipt["turn_id"]), critic._outbox)

    async def test_group_wait_partial_and_restarting(self):
        plain = await self.spawn()
        self.enable()
        self.reply("WARNING")
        first = await self.spawn()
        a = await self.terminal(first)
        self.reply()
        last = await self.spawn()
        b = await self.terminal(last)
        turns = {r["session_id"]: r["turn_id"] for r in (last, plain, first)}
        for receipt in (first, plain, last):
            await self.finish(receipt)
        for mode in ("all_settled", "any_settled"):
            contract = await self.server._wait_contract(list(turns), turn_ids=turns, mode=mode)
            handle = contract["wait_handle"]
            for result in (await self.server.wait_for_hub(handle, timeout_seconds=1),
                           (await self.client.get(f"/api/wait/{handle}")).json()):
                self.assertEqual(result["routing_reviews"], [b, a])
                self.assertTrue(result["results"])
                for item in result["results"]:
                    expected = {first["session_id"]: a, last["session_id"]: b}
                    self.assertEqual(item.get("routing_review"), expected.get(item["session_id"]))
            with patch.object(self.hub.wait_inbox, "wait", return_value={"hub_restarting": True}):
                self.assertEqual(await self.server.wait_for_hub(handle, timeout_seconds=1),
                                 {"hub_restarting": True})

    async def test_legacy_claude_scrub(self):
        payload = json.dumps({"mcpServers": {"demo": {"command": "cmd", "env": {
            KEY.lower(): SECRET, "SAFE": "kept"}}}})
        runtime = self.hub.runtime_configs_dir / "legacy.json"
        runtime.write_text(payload, encoding="utf8")
        for args in (["--mcp-config=" + payload], ["--mcp-config", payload], ["--mcp-config", str(runtime)]):
            built = self.hub.build_resume_launch({
                "engine": "claude", "conversation_ref": {"session_id": "fixture"},
                "profile_snapshot": {"command": "claude", "args": args, "cwd": str(self.root)}})
            self.assertNotIn(SECRET, str(built["args"]))
            self.assertIn("kept", str(built["args"]))

    async def test_legacy_claude_malformed_config_does_not_skip_later_scrubbing(self):
        runtime = self.hub.runtime_configs_dir / "array.json"
        runtime.write_text("[]", encoding="utf8")
        valid = json.dumps({"mcpServers": {"demo": {"env": {KEY: SECRET, "SAFE": "kept"}}}})
        for bad in ("{broken", str(runtime), '{"mcpServers": null}'):
            args = ["--mcp-config", bad, "--mcp-config=" + valid]
            built = self.hub.build_resume_launch({
                "engine": "claude", "conversation_ref": {"session_id": "fixture"},
                "profile_snapshot": {"command": "claude", "args": args, "cwd": str(self.root)}})
            self.assertIn(bad, built["args"])
            self.assertNotIn(SECRET, str(built["args"]))
            self.assertIn("kept", str(built["args"]))

    async def test_review_get_storage_and_bad_audit(self):
        self.enable()
        self.reply()
        receipt = await self.spawn()
        await self.terminal(receipt)
        sid = receipt["session_id"]
        row = self.hub.routing_critic.peek(sid, receipt["turn_id"])
        for value in (None, "broken", "{}"):
            with patch.object(self.hub, "get_routing_review_record",
                              return_value=dict(row, truncated_fields_json=value)):
                result = await self.client.get(f"/api/sessions/{sid}/routing-review")
                self.assertEqual(result.json()["audit"]["truncated_fields"], [])
        for method in ("get_latest_routing_review", "get_session_record"):
            with patch.object(self.hub.db, method, side_effect=self.server.PersistenceUnavailable("busy")):
                result = await self.client.get("/api/sessions/unknown/routing-review")
                self.assertEqual(result.status_code, 503)
