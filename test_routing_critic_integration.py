"""Routing critic at the Hub boundary, with a real local HTTP peer and a fake terminal.

The critic is a synchronous pre-launch gate: a work-bearing agent spawn is audited before any
slot, queue ticket, brief file or process exists; WARNING / HIGH_RISK refuse it.
"""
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
from fastmcp import Client
from fastmcp.exceptions import ToolError

import approval_reviewer_config
import mcp_session_pool
from fake_terminal_core import FakeTerminal
from hub_database import _ROUTING_REVIEWS_DDL, HubDatabase
from hub_persistence import PersistenceUnavailable
from routing_critic_backend import MAX_RESPONSE_BYTES
from session_manager import HubSessionManager
from test_engine_concurrency import DISCOVERY, PROFILES, _test_schedule


KEY = "HUB_ROUTING_CRITIC_API_KEY"
SECRET = "private-critic-token-987654"
MATCH = {"verdict": "MATCH", "reason": "", "recommendation": "", "basis": ""}
CALLER = {"hub_session_id": "parent-1", "pid": 4242}


class Reply:
    def __init__(self, verdict="MATCH", *, status=200, basis="", raw=None, hold=False,
                 reason=None, recommendation=None):
        self.request_started = threading.Event()
        self.release_response = threading.Event()
        self.status = status
        self.body = None
        decision = dict(MATCH, verdict=verdict, basis=basis)
        if verdict != "MATCH":
            decision["reason"] = reason or "A specialist could help"
        if verdict in ("WARNING", "HIGH_RISK"):
            decision["recommendation"] = recommendation or "Check the choice"
        self.data = raw if raw is not None else json.dumps({
            "choices": [{"message": {"content": json.dumps(decision)}}]}).encode()
        if not hold:
            self.release_response.set()

    async def started(self):
        assert await asyncio.to_thread(self.request_started.wait, 4)


def dispatch_of(body):
    return json.loads(body["messages"][1]["content"])["untrusted_dispatch_data"]


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.server.lock:
            self.server.calls.append(body)
            try:
                task = dispatch_of(body)["task"]
            except (KeyError, IndexError, TypeError, ValueError):
                task = None
            reply = self.server.by_task.get(task)
            if reply is None:
                index = self.server.sequential
                self.server.sequential += 1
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

    def test_pre_gate_schema_migrates_preserving_rows(self):
        """A database from before the gate (HIGH_RISK-only disposition, no launched_session_id)."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = HubDatabase(root / "pregate.db")
        current = _ROUTING_REVIEWS_DDL.format(table="routing_reviews")
        legacy = current
        for old, new in (
            ("    launched_session_id TEXT,\n    launched_turn_id TEXT,\n", ""),
            ("    CHECK (launched_session_id IS NULL OR (length(launched_session_id) > 0 "
             "AND COALESCE(disposition, '') = 'kept_with_reason')),\n", ""),
            ("verdict IN ('WARNING', 'HIGH_RISK')\n            AND disposition_at IS NOT NULL",
             "verdict = 'HIGH_RISK' AND disposition_at IS NOT NULL"),
        ):
            self.assertIn(old, legacy)
            legacy = legacy.replace(old, new)
        with db._conn() as conn:
            columns = [row["name"] for row in conn.execute("PRAGMA table_info(routing_reviews)")]
            kept = [name for name in columns if name not in ("launched_session_id", "launched_turn_id")]
            conn.execute("DROP TABLE routing_reviews")
            conn.execute(legacy)
            conn.executemany(f"""
                INSERT INTO routing_reviews (
                    session_id, turn_id, agent_type, engine, effective_model, effective_thinking_level,
                    critic_model, prompt_version, status, verdict, reason, recommendation,
                    created_at, finished_at, updated_at, disposition, disposition_at, reason_code
                ) VALUES (?,?,'agent','engine','model','high','critic','v1',?,?,?,?,?,?,?,?,?,?)
            """, [
                ("s1", "t1", "complete", "HIGH_RISK", "reason", "advice", 1, 2, 3, "adopted", 3, None),
                ("s2", "t2", "complete", "MATCH", None, None, 4, 5, 6, None, None, None),
                ("s3", "t3", "unreviewed", None, None, None, 7, 8, 9, None, None, "timeout"),
            ])
            conn.executemany("""
                INSERT INTO routing_reviews (
                    session_id, turn_id, agent_type, engine, effective_model, effective_thinking_level,
                    critic_model, prompt_version, status, verdict, reason, recommendation,
                    created_at, finished_at, updated_at, disposition, disposition_reason, disposition_at
                ) VALUES (?,?,'agent','engine','model','high','critic','v1',?,?,?,?,?,?,?,?,?,?)
            """, [
                # A historical HIGH_RISK the parent kept with a reason, before overrides launched anything.
                ("s4", "t4", "complete", "HIGH_RISK", "reason", "advice", 10, 11, 12,
                 "kept_with_reason", "parent knew", 12),
                ("s5", "t5", "pending", None, None, None, 13, None, 14, None, None, None),
            ])
            before = [tuple(row) for row in conn.execute(
                f"SELECT {', '.join(kept)} FROM routing_reviews ORDER BY session_id")]
            self.assertNotIn("launched_session_id",
                             [row["name"] for row in conn.execute("PRAGMA table_info(routing_reviews)")])

        db._init_db()
        with db._conn() as conn:
            after = [tuple(row) for row in conn.execute(
                f"SELECT {', '.join(kept)} FROM routing_reviews ORDER BY session_id")]
            self.assertEqual(after, before)
            self.assertEqual(len(after), 5)
            names = [row["name"] for row in conn.execute("PRAGMA table_info(routing_reviews)")]
            self.assertIn("launched_session_id", names)
            indexes = {row["name"] for row in conn.execute("PRAGMA index_list(routing_reviews)")}
            self.assertTrue({"idx_routing_reviews_launched_session",
                             "idx_routing_reviews_created_at"} <= indexes)
            # The widened check: a WARNING row may now carry the override disposition.
            conn.execute("""
                INSERT INTO routing_reviews (
                    session_id, turn_id, agent_type, engine, effective_model, effective_thinking_level,
                    critic_model, prompt_version, status, verdict, reason, recommendation,
                    created_at, finished_at, updated_at, disposition, disposition_reason, disposition_at,
                    launched_session_id, launched_turn_id
                ) VALUES ('prelaunch-x','gate','agent','engine','model','high','critic','v1','complete',
                          'WARNING','reason','advice',1,2,3,'kept_with_reason','why',3,'worker','turn')
            """)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "CHECK constraint failed"):
                conn.execute("UPDATE routing_reviews SET disposition='adopted' WHERE session_id='s2'")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "CHECK constraint failed"):
                conn.execute("UPDATE routing_reviews SET launched_session_id='w' WHERE session_id='s2'")
        alias = db.get_latest_routing_review("worker")
        self.assertEqual((alias["session_id"], alias["turn_id"], alias["review_id"]),
                         ("worker", "turn", "prelaunch-x"))
        self.assertEqual([row["session_id"] for row in db.get_routing_reviews([("worker", "turn")])],
                         ["worker"])
        # Migrating again is a no-op: same rows, no second rebuild.
        with db._conn() as conn:
            snapshot = [tuple(row) for row in conn.execute("SELECT * FROM routing_reviews ORDER BY session_id")]
        db._init_db()
        with db._conn() as conn:
            self.assertEqual(
                [tuple(row) for row in conn.execute("SELECT * FROM routing_reviews ORDER BY session_id")],
                snapshot)
        # Historical refusals are not pre-launch interceptions: the stats leave them out.
        stats = db.get_routing_review_stats(0, 50)
        self.assertEqual((stats["intercepted_count"], stats["overridden_count"]), (1, 1))
        self.assertEqual([item["session_id"] for item in stats["items"]], ["prelaunch-x"])

    def test_override_persists_the_refusal_and_its_override_atomically(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = HubDatabase(root / "atomic.db")
        refusal = {
            "session_id": "prelaunch-aaaaaaaaaaaa", "turn_id": "gate", "agent_type": "codex-a",
            "engine": "codex", "effective_model": "gpt-5", "effective_thinking_level": "low",
            "critic_model": "critic", "prompt_version": "v1", "status": "complete", "verdict": "WARNING",
            "reason": "Too small.", "recommendation": "Bigger.", "created_at": 1.0, "finished_at": 2.0,
            "updated_at": 2.0,
        }
        # The override half fails (an empty launched id breaks a CHECK): the refusal is not left behind.
        with self.assertRaisesRegex(sqlite3.IntegrityError, "CHECK constraint failed"):
            db.persist_routing_review_override(dict(refusal), "Parent verified.", 3.0, "", "turn-1")
        self.assertIsNone(db.get_routing_review("prelaunch-aaaaaaaaaaaa", "gate"))

        db.persist_routing_review_override(dict(refusal), "Parent verified.", 3.0, "codex-a-1", "turn-1")
        stored = db.get_routing_review("prelaunch-aaaaaaaaaaaa", "gate")
        self.assertEqual((stored["verdict"], stored["disposition"], stored["disposition_reason"],
                          stored["launched_session_id"], stored["launched_turn_id"]),
                         ("WARNING", "kept_with_reason", "Parent verified.", "codex-a-1", "turn-1"))
        # Already stored and overridden: a replay changes nothing.
        db.persist_routing_review_override(dict(refusal), "Other.", 9.0, "codex-a-2", "turn-2")
        self.assertEqual(db.get_routing_review("prelaunch-aaaaaaaaaaaa", "gate"), stored)
        self.assertFalse(hasattr(db, "record_routing_review_override"))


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
        self.peer.by_task = {}
        self.peer.sequential = 0
        self.peer.calls = []
        thread = threading.Thread(target=self.peer.serve_forever, args=(0.01,), daemon=True)
        thread.start()

        def stop():
            for reply in [*self.peer.replies, *self.peer.by_task.values()]:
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
        self.caller = AsyncMock(return_value=CALLER)
        self.enterContext(patch.object(self.server, "_spawn_caller", self.caller))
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
        for reply in [*self.peer.replies, *self.peer.by_task.values()]:
            reply.release_response.set()
        if not self.hub._shutting_down:
            await self.hub.archive_all_sessions_on_shutdown()

    def enable(self, **kwargs):
        self.hub.save_routing_critic_config({**self.config, **kwargs})

    def limit(self, maximum=1):
        self.hub.set_engine_concurrency("codex", maximum, {})

    def reply(self, *args, task=None, **kwargs):
        reply = Reply(*args, **kwargs)
        if task is None:
            self.peer.replies.append(reply)
        else:
            self.peer.by_task[task] = reply
        return reply

    def spec(self, **kwargs):
        return {"agent_type": "codex-a", "leaf_worker": True, "task": "work",
                "cwd": str(self.root), "title": "test", **kwargs}

    async def spawn(self, **kwargs):
        return await self.server.spawn_subagent(**self.spec(**kwargs))

    async def refused(self, awaitable):
        with self.assertRaises(ToolError) as caught:
            await awaitable
        return json.loads(str(caught.exception))

    def footprint(self):
        """Everything a launch would leave behind: sessions, slots, queue tickets, briefs, PTYs."""
        briefs = self.root / "briefs"
        return {
            "sessions": sorted(self.hub.sessions),
            "queued": sorted(self.hub.queued_launches),
            "launching": sorted(self.hub._launching_queued),
            "starting": sorted(self.hub._starting_queued),
            "counts": json.dumps(self.hub._concurrency_counts(), sort_keys=True, default=str),
            "briefs": sorted(p.name for p in briefs.iterdir()) if briefs.exists() else [],
        }

    async def persisted(self):
        """Wait for the critic outbox to hand every row to the database, then flush it."""
        critic = self.hub.routing_critic
        async with asyncio.timeout(6):
            while critic._outbox or critic._outbox_inflight_key or (
                    critic._drain_task is not None and not critic._drain_task.done()):
                await asyncio.sleep(0.01)
        await self.hub.db.flush()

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

    # ------------------------------------------------------------------ configuration and plumbing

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
        review = await self.terminal(await self.spawn(task="other work"))  # not the cached pass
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
            await self.hub._queue_idle()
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
        self.reply("UNCERTAIN")
        first = await self.spawn()
        a = await self.terminal(first)
        self.reply()
        last = await self.spawn(task="other work")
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

    async def test_persistence_backpressure_never_blocks_a_launch(self):
        self.enable()
        self.reply("UNCERTAIN")
        db = self.hub.db
        with patch.object(db, "max_units", 4), patch.object(db, "_units", 4):
            self.assertFalse(await db.enqueue_routing_review_save({}))
        with patch.object(db, "enqueue_routing_review_save", return_value=False):
            live = await self.spawn()
            sid, turn = live["session_id"], live["turn_id"]
            self.assertEqual(live["routing_review"]["verdict"], "UNCERTAIN")
            await self.finish(live)
            await db.flush()
            self.assertEqual((await db.get_session_record(sid))["final_response"], "original answer")
        row = self.hub.routing_critic.peek(sid, turn)
        pending = dict(row, turn_id="abandoned", status="pending", verdict=None, reason=None,
                       recommendation=None, basis=None, reason_code=None, finished_at=None)
        await db.save_routing_review(pending)
        await db.save_routing_review(dict(row, turn_id="bad", status="malformed"))
        await db.flush()
        keys = [(sid, str(i)) for i in range(805)] + [(sid, "abandoned")]
        self.assertEqual(len(await db.get_routing_reviews(keys)), 1)
        await self.hub.archive_all_sessions_on_shutdown()
        await self.start_manager()
        self.assertEqual((await self.hub.db.get_routing_review(sid, "abandoned"))["reason_code"], "hub_restarted")
        self.assertIsNone(await self.hub.db.get_routing_review(sid, "bad"))

    # ------------------------------------------------------------------ pass verdicts (item 2)

    async def test_pass_review_is_synchronous_and_survives_restart(self):
        self.enable()
        self.reply()
        inputs = {k: f"sentinel-{k}-987654" for k in ("task", "brief_markdown", "routing_reason", "user_directive")}
        receipt = await self.spawn(**inputs)
        review = receipt["routing_review"]
        self.assertEqual((review["status"], review["verdict"]), ("complete", "MATCH"))
        sid, handle = receipt["session_id"], receipt["wait_handle"]
        dispatch = dispatch_of(self.peer.calls[0])
        for key, value in inputs.items():
            self.assertEqual(dispatch[key], value)
        for forbidden in ("hub_wait.py", "bypass_approvals", "concurrency_usage", "LEAF_WORKER_NOTE", SECRET):
            self.assertNotIn(forbidden, str(self.peer.calls[0]))
        await self.finish(receipt)
        first = await self.server.wait_for_hub(handle, timeout_seconds=1)
        self.assertEqual((first["state"], first["final_response"]), ("done", "original answer"))
        self.assertEqual(first["routing_review"], review)
        again = (await self.client.get(f"/api/wait/{handle}")).json()
        self.assertEqual(again["results"][0]["routing_review"], review)
        self.assertEqual((await self.server.get_subagent_status_and_trace(sid))["routing_review"], review)
        self.assertEqual((await self.client.get(f"/api/sessions/{sid}/trace")).json()["routing_review"], review)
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

    async def test_pass_verdicts_launch_with_a_complete_review(self):
        self.enable()
        for verdict, basis in [("MATCH", ""), ("OVERRIDE", "parent_relayed"),
                               ("OVERRIDE", "reasonable_exception"), ("UNCERTAIN", "")]:
            self.reply(verdict, basis=basis)
            spawn = await self.spawn(task=f"work {verdict} {basis}",
                                     user_directive="parent choice" if basis else None)
            review = spawn["routing_review"]
            self.assertEqual((review["status"], review["verdict"]), ("complete", verdict))
            self.assertEqual(review, await self.terminal(spawn))
            if basis:
                self.assertEqual(review["basis"], basis)
                self.assertEqual(review["directive_source"], "parent_relayed")
            self.assertTrue(self.hub.sessions[spawn["session_id"]].turn_open)

    # ------------------------------------------------------------------ refusal (items 1, 3, 4)

    async def test_refusal_happens_before_any_slot_queue_brief_or_process(self):
        self.enable()
        self.limit(1)
        decision = dict(MATCH, verdict="HIGH_RISK", reason="需要更强的模型 " + "r" * 280,
                        recommendation="a" * 250)
        self.reply(raw=json.dumps({"choices": [{"message": {"content": json.dumps(decision)}}]}).encode())
        before = self.footprint()
        with patch.object(self.hub.core, "spawn", wraps=self.hub.core.spawn) as pty:
            error = await self.refused(self.spawn(brief_markdown="# Brief\nDo the thing."))
            pty.assert_not_called()
        self.assertEqual(self.footprint(), before)
        self.assertEqual(list(error), ["error", "verdict", "reason", "recommendation", "review_id",
                                       "review_token", "selected", "next_actions"])
        self.assertEqual((error["error"], error["verdict"]), ("routing_audit_rejected", "HIGH_RISK"))
        self.assertEqual((error["reason"], error["recommendation"]), (decision["reason"], decision["recommendation"]))
        self.assertTrue(error["review_id"].startswith("prelaunch-"))
        self.assertRegex(error["review_token"], r"^rtok_[A-Za-z0-9_-]{16,64}$")
        self.assertEqual(error["selected"]["agent_type"], "codex-a")
        self.assertEqual(set(error["selected"]), {"agent_type", "engine", "effective_model",
                                                  "effective_thinking_level"})
        self.assertIn("review_token", error["next_actions"])
        await self.persisted()
        row = await self.hub.db.get_routing_review(error["review_id"], "gate")
        self.assertEqual((row["status"], row["verdict"], row["reason"]), ("complete", "HIGH_RISK", decision["reason"]))
        self.assertIsNone(row["disposition"])
        self.assertEqual(len(self.peer.calls), 1)

        # HTTP shape of the same refusal: 409 with the same body (mapped by the endpoint).
        self.reply("WARNING")
        with patch.object(self.hub, "create_session", side_effect=self.server.RoutingAuditRejected(error)):
            response = await self.client.post("/api/sessions", json={"profile_id": "codex-a", "task": "x"})
        self.assertEqual((response.status_code, response.json()), (409, error))

    async def test_override_launches_once_and_is_visible_everywhere(self):
        self.enable()
        self.reply("WARNING", reason="Tier too small.", recommendation="Use the larger tier.")
        error = await self.refused(self.spawn())
        token = error["review_token"]
        receipt = await self.spawn(review_token=token, routing_override_reason="  User insists on this tier.  ")
        self.assertEqual(len(self.peer.calls), 1)  # no second critic call
        sid, turn = receipt["session_id"], receipt["turn_id"]
        review = receipt["routing_review"]
        self.assertEqual((review["status"], review["verdict"], review["overridden"]), ("complete", "WARNING", True))
        self.assertEqual(review["session_id"], sid)
        self.assertEqual(review["review_id"], error["review_id"])
        self.assertEqual(review["disposition"]["value"], "kept_with_reason")
        self.assertEqual(review["disposition"]["reason"], "User insists on this tier.")
        self.assertIsInstance(review["disposition"]["recorded_at"], float)
        self.assertEqual((review["reason"], review["recommendation"]), ("Tier too small.", "Use the larger tier."))

        api = (await self.client.get(f"/api/sessions/{sid}/routing-review")).json()["routing_review"]
        self.assertEqual(api, review)
        self.assertEqual((await self.server.get_subagent_status_and_trace(sid))["routing_review"], review)
        full = (await self.server.list_active_sessions(view="full"))["active_sessions"]
        self.assertEqual(next(item for item in full if item["session_id"] == sid)["routing_review"], review)
        await self.finish(receipt)
        waited = await self.hub.wait_with_routing_reviews(receipt["wait_handle"], 1)
        self.assertEqual(waited["routing_review"], review)

        await self.persisted()
        stored = await self.hub.db.get_routing_review(error["review_id"], "gate")
        self.assertEqual((stored["disposition"], stored["launched_session_id"], stored["launched_turn_id"]),
                         ("kept_with_reason", sid, turn))
        # A token is one-time.
        with self.assertRaisesRegex(ValueError, "already used"):
            await self.spawn(review_token=token, routing_override_reason="again")

        # After a restart the overridden review is read back under the launched session.
        await self.hub.archive_all_sessions_on_shutdown()
        await self.start_manager()
        saved = (await self.client.get(f"/api/sessions/{sid}/routing-review")).json()["routing_review"]
        self.assertEqual({k: saved[k] for k in ("session_id", "verdict", "overridden", "review_id", "disposition")},
                         {k: review[k] for k in ("session_id", "verdict", "overridden", "review_id", "disposition")})

    async def test_override_validation_failures_never_launch(self):
        self.enable()
        self.reply("HIGH_RISK")
        error = await self.refused(self.spawn())
        token = error["review_token"]
        before = self.footprint()
        cases = [
            ({"routing_override_reason": "keep"}, "needs review_token"),
            ({"review_token": token}, "needs a non-empty"),
            ({"review_token": token, "routing_override_reason": "   "}, "needs a non-empty"),
            ({"review_token": "bogus", "routing_override_reason": "keep"}, "is invalid"),
            ({"review_token": "rtok_" + "x" * 32, "routing_override_reason": "keep"}, "unknown or expired"),
            ({"review_token": token, "routing_override_reason": "line\nbreak"}, "one line"),
            ({"review_token": token, "routing_override_reason": "x" * 301}, "too long"),
            ({"review_token": token, "routing_override_reason": "keep", "task": "changed"}, "does not match"),
            ({"review_token": token, "routing_override_reason": "keep", "thinking_level": "low"}, "does not match"),
            ({"review_token": token, "routing_override_reason": "keep", "extra_args": ["--verbose"]},
             "does not match"),
        ]
        for extra, message in cases:
            with self.assertRaisesRegex(ValueError, message):
                await self.spawn(**extra)
        self.caller.return_value = {"hub_session_id": "someone-else"}
        with self.assertRaisesRegex(ValueError, "different caller"):
            await self.spawn(review_token=token, routing_override_reason="keep")
        self.caller.return_value = CALLER
        grant = self.hub.routing_critic.tokens._grants[token]
        expires = grant.expires_at
        grant.expires_at = 0.0
        with self.assertRaisesRegex(ValueError, "expired"):
            await self.spawn(review_token=token, routing_override_reason="keep")
        self.assertEqual(self.footprint(), before)
        self.assertEqual(len(self.peer.calls), 1)
        # The HTTP endpoint answers the same validation with 400.
        response = await self.client.post("/api/sessions", json={
            "profile_id": "codex-a", "task": "work", "routing_override_reason": "keep"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("review_token", response.json()["detail"])
        self.assertTrue(expires)

    async def test_failed_launch_gives_the_override_token_back(self):
        self.enable()
        self.reply("WARNING")
        error = await self.refused(self.spawn())
        with patch.object(self.hub.core, "spawn", side_effect=OSError("no pty")):
            with self.assertRaises(Exception):
                await self.spawn(review_token=error["review_token"], routing_override_reason="keep")
        receipt = await self.spawn(review_token=error["review_token"], routing_override_reason="keep")
        self.assertTrue(receipt["routing_review"]["overridden"])
        self.assertEqual(len(self.peer.calls), 1)

    async def test_reroute_after_refusal_is_audited_again(self):
        self.enable()
        self.reply("HIGH_RISK", recommendation="Use high thinking.")
        error = await self.refused(self.spawn(thinking_level="low"))
        self.assertEqual(error["selected"]["effective_thinking_level"], "low")
        self.reply()
        receipt = await self.spawn(thinking_level="high")
        self.assertEqual(receipt["routing_review"]["verdict"], "MATCH")
        self.assertNotIn("overridden", receipt["routing_review"])
        self.assertEqual(len(self.peer.calls), 2)
        self.assertEqual(dispatch_of(self.peer.calls[1])["effective_selection"]["thinking_level"], "high")

    # ------------------------------------------------------------------ batch (item 5)

    async def test_batch_launch_failure_gives_unlaunched_override_tokens_back(self):
        self.enable()
        self.reply("WARNING", task="kept")
        error = await self.refused(self.spawn(task="kept"))
        token = error["review_token"]
        override = self.spec(task="kept", review_token=token, routing_override_reason="keep")
        self.reply(task="bad")
        self.reply(task="other")
        calls = len(self.peer.calls)

        # The spec before it fails inside create_session (codex takes no auto-approve prefixes).
        bad = self.spec(task="bad", auto_approve_once_prefixes=["git status"])
        with self.assertRaisesRegex(ValueError, "auto_approve_once_prefixes|auto-approve|prefix"):
            await self.server.spawn_subagents([bad, override])
        self.assertFalse(self.hub.sessions)
        self.assertNotIn(token, self.hub.routing_critic.tokens._spent)

        # The first launch fails at the process: the override after it never started either.
        with patch.object(self.hub.core, "spawn", side_effect=OSError("no pty")):
            with self.assertRaises(OSError):
                await self.server.spawn_subagents([self.spec(task="other"), override])
        self.assertFalse(self.hub.sessions)
        self.assertNotIn(token, self.hub.routing_critic.tokens._spent)

        # A pre-gate failure of the override spec itself gives the token back inside create_session.
        gates = await self.hub.prelaunch_routing_batch(
            [dict(override, auto_approve_once_prefixes=["git status"])], spawned_by=CALLER)
        self.assertTrue(gates[0].consumed)
        item = dict(override, auto_approve_once_prefixes=["git status"])
        agent_type = item.pop("agent_type")
        with self.assertRaises(ValueError):
            await self.hub.create_session(profile_id=agent_type, launch_source="agent", spawned_by=CALLER,
                                          _routing_gate=gates[0], **item)
        self.assertFalse(gates[0].consumed)

        receipt = await self.spawn(task="kept", review_token=token, routing_override_reason="keep")
        self.assertTrue(receipt["routing_review"]["overridden"])
        self.assertEqual(len(self.peer.calls), calls + 2)  # only "bad" and "other" were ever audited

    async def test_batch_refuses_a_token_used_twice_before_any_audit(self):
        self.enable()
        self.reply("WARNING", task="kept")
        error = await self.refused(self.spawn(task="kept"))
        override = self.spec(task="kept", review_token=error["review_token"], routing_override_reason="keep")
        calls = len(self.peer.calls)
        with self.assertRaisesRegex(ValueError, r"specs\[2\]: review_token is used by more than one spec"):
            await self.server.spawn_subagents([override, self.spec(task="fresh"), override])
        self.assertEqual(len(self.peer.calls), calls)  # no audit was spent on the doomed batch
        self.assertFalse(self.hub.sessions)
        receipt = await self.spawn(task="kept", review_token=error["review_token"], routing_override_reason="keep")
        self.assertTrue(receipt["routing_review"]["overridden"])

    async def test_batch_is_all_or_nothing_and_reuses_passing_reviews(self):
        self.enable()
        tasks = [f"task-{i}" for i in range(5)]
        for task in tasks:
            self.reply("WARNING" if task == "task-3" else "MATCH", task=task)
        specs = [self.spec(task=task, title=f"title {task}") for task in tasks]
        before = self.footprint()
        with patch.object(self.hub.core, "spawn", wraps=self.hub.core.spawn) as pty:
            error = await self.refused(self.server.spawn_subagents(specs))
            pty.assert_not_called()
        self.assertEqual(self.footprint(), before)
        self.assertEqual(list(error), ["error", "rejected_count", "passed_count", "rejected_specs", "next_actions"])
        self.assertEqual((error["rejected_count"], error["passed_count"]), (1, 4))
        rejected = error["rejected_specs"][0]
        self.assertEqual(list(rejected), ["index", "title", "verdict", "reason", "recommendation", "review_id",
                                          "review_token", "selected"])
        self.assertEqual((rejected["index"], rejected["title"], rejected["verdict"]), (3, "title task-3", "WARNING"))
        self.assertEqual(len(self.peer.calls), 5)
        self.assertEqual(self.hub.routing_critic.pass_cache_size(), 4)

        # A token on spec 3 is not spent while another spec of the batch is still refused.
        self.reply("HIGH_RISK", task="task-4b")
        override = dict(specs[3], review_token=rejected["review_token"], routing_override_reason="Checked.")
        mixed = [*specs[:3], override, self.spec(task="task-4b")]
        again = await self.refused(self.server.spawn_subagents(mixed))
        self.assertEqual([item["index"] for item in again["rejected_specs"]], [4])
        self.assertEqual(again["passed_count"], 4)
        self.assertEqual(len(self.peer.calls), 6)  # only the new spec was reviewed
        self.assertEqual(self.footprint(), before)

        result = await self.server.spawn_subagents([*specs[:3], override, specs[4]])
        self.assertEqual(len(self.peer.calls), 6)  # cached passes and a token: no new critic call
        sessions = result["sessions"]
        self.assertEqual(len(sessions), 5)
        self.assertEqual([s["routing_review"]["verdict"] for s in sessions],
                         ["MATCH", "MATCH", "MATCH", "WARNING", "MATCH"])
        self.assertTrue(sessions[3]["routing_review"]["overridden"])
        self.assertEqual(sessions[3]["routing_review"]["review_id"], rejected["review_id"])
        for receipt in sessions:
            self.assertEqual(await self.terminal(receipt), receipt["routing_review"])
        with self.assertRaisesRegex(ValueError, r"specs\[0\]: review_token was already used"):
            await self.server.spawn_subagents([override])

    async def test_batch_validates_token_pairs_before_any_review(self):
        self.enable()
        with self.assertRaisesRegex(ValueError, r"specs\[1\]: routing_override_reason needs review_token"):
            await self.server.spawn_subagents([self.spec(), self.spec(routing_override_reason="keep")])
        with self.assertRaisesRegex(ValueError, r"specs\[0\]"):
            await self.server.spawn_subagents([self.spec(review_token="rtok_" + "q" * 30,
                                                         routing_override_reason="keep")])
        self.assertFalse(self.peer.calls)
        self.assertFalse(self.hub.sessions)

    # ------------------------------------------------------------------ fail-open (item 6)

    async def test_critic_faults_fail_open(self):
        self.enable()
        for index, (expected, kwargs) in enumerate([
            ("auth_error", {"status": 401}), ("quota_exhausted", {"status": 429}),
            ("http_error", {"status": 500}), ("invalid_json", {"raw": b"not-json"}),
            ("response_too_large", {"raw": b"x" * (MAX_RESPONSE_BYTES + 1)}),
            ("invalid_schema", {"verdict": "UNKNOWN"}),
        ]):
            self.reply(**kwargs)
            spawn = await self.spawn(task=f"fault {index}")
            self.assertEqual((spawn["routing_review"]["status"], spawn["routing_review"]["reason_code"]),
                             ("unreviewed", expected))
            self.assertTrue(self.hub.sessions[spawn["session_id"]].turn_open)
        self.enable(timeout_sec=0.5)
        slow = self.reply(hold=True)
        begin = time.monotonic()
        self.assertEqual((await self.spawn(task="slow"))["routing_review"]["reason_code"], "timeout")
        self.assertLess(time.monotonic() - begin, 3)
        slow.release_response.set()
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            self.enable(base_url=f"http://127.0.0.1:{unused.getsockname()[1]}")
            self.assertEqual((await self.spawn(task="net"))["routing_review"]["reason_code"], "network_error")
        self.enable(api_key_env="ABSENT_CRITIC_KEY")
        self.assertEqual((await self.spawn(task="key"))["routing_review"]["reason_code"], "missing_key")
        self.enable(extra_headers={"X-Org": {"env": "ABSENT_CRITIC_HEADER"}})
        self.assertEqual((await self.spawn(task="hdr"))["routing_review"]["reason_code"], "missing_header")
        self.enable()
        with patch.object(self.hub.routing_critic, "review", side_effect=RuntimeError("boom")):
            crashed = await self.spawn(task="crash")
        self.assertEqual(crashed["routing_review"]["reason_code"], "internal_error")
        with patch.object(self.hub, "_routing_critic_context", side_effect=RuntimeError("ctx")):
            no_context = await self.spawn(task="context")
        self.assertEqual(no_context["routing_review"]["reason_code"], "internal_error")
        self.assertNotIn(SECRET, str((self.peer.calls, crashed)))

    async def test_full_critic_slots_wait_within_the_budget(self):
        self.enable(max_concurrency=1, timeout_sec=5.0)
        gate = self.reply(hold=True, task="first")
        self.reply(task="second")
        first = asyncio.create_task(self.spawn(task="first"))
        await gate.started()
        second = asyncio.create_task(self.spawn(task="second"))
        await asyncio.sleep(0.1)
        self.assertFalse(second.done())
        self.assertEqual(len(self.peer.calls), 1)
        gate.release_response.set()
        receipts = await asyncio.wait_for(asyncio.gather(first, second), 5)
        self.assertEqual([r["routing_review"]["verdict"] for r in receipts], ["MATCH", "MATCH"])
        self.assertEqual(len(self.peer.calls), 2)

    async def test_reconfiguration_during_review_fails_open(self):
        self.enable()
        for change, reason in [({"model": "changed"}, "config_changed"),
                               ({"enabled": False}, "disabled_during_review")]:
            gate = self.reply(hold=True)
            pending = asyncio.create_task(self.spawn(task=f"reconfigure {reason}"))
            await gate.started()
            self.enable(**change)
            receipt = await asyncio.wait_for(pending, 5)
            gate.release_response.set()
            self.assertEqual(receipt["routing_review"]["reason_code"], reason)
            self.assertTrue(self.hub.sessions[receipt["session_id"]].turn_open)
            self.enable()

    # ------------------------------------------------------------------ queue (item 7)

    async def test_queued_launch_is_audited_once_before_enqueueing(self):
        self.enable()
        self.limit()
        self.reply()
        live = await self.spawn(task="live")
        self.reply("UNCERTAIN")
        ticket = await self.spawn(task="queued")
        self.assertEqual(ticket["status"], "queued")
        self.assertEqual((ticket["routing_review"]["status"], ticket["routing_review"]["verdict"]),
                         ("complete", "UNCERTAIN"))
        sid = ticket["session_id"]
        self.assertIn(sid, self.hub.queued_launches)
        self.assertEqual((await self.server.get_subagent_status_and_trace(sid))["routing_review"],
                         ticket["routing_review"])
        # A refused spawn never takes a queue ticket.
        self.reply("WARNING")
        queued_before = sorted(self.hub.queued_launches)
        await self.refused(self.spawn(task="refused while full"))
        self.assertEqual(sorted(self.hub.queued_launches), queued_before)
        calls = len(self.peer.calls)
        await self.finish(live)
        await self.hub._queue_idle()
        self.assertIn(sid, self.hub.sessions)
        self.assertEqual(len(self.peer.calls), calls)  # the dequeue did not audit again
        self.assertEqual(await self.terminal(ticket), ticket["routing_review"])
        # An overridden queued spawn keeps its override through the dequeue.
        self.reply("HIGH_RISK")
        error = await self.refused(self.spawn(task="override queued"))
        override = await self.spawn(task="override queued", review_token=error["review_token"],
                                    routing_override_reason="Parent checked.")
        self.assertEqual(override["status"], "queued")
        self.assertTrue(override["routing_review"]["overridden"])
        await self.finish(ticket)
        await self.hub._queue_idle()
        self.assertEqual((await self.terminal(override))["overridden"], True)
        self.assertEqual(len(self.peer.calls), calls + 1)

    # ------------------------------------------------------------------ scope (item 8)

    async def test_only_agent_work_spawns_are_gated(self):
        self.enable()
        self.reply("HIGH_RISK")  # would refuse anything it reviewed
        console = await self.client.post("/api/sessions", json={"profile_id": "codex-a", "task": "work"})
        self.assertEqual(console.status_code, 200)
        self.assertNotIn("routing_review", console.json()["session"])
        spoof = await self.client.post("/api/sessions", json={
            "profile_id": "codex-a", "task": "work", "launch_source": "agent"})
        self.assertEqual(spoof.status_code, 200)
        self.assertNotIn("routing_review", spoof.json()["session"])
        token_on_console = await self.client.post("/api/sessions", json={
            "profile_id": "codex-a", "task": "work", "review_token": "rtok_" + "a" * 32,
            "routing_override_reason": "keep"})
        self.assertEqual(token_on_console.status_code, 400)
        empty = await self.server.spawn_subagent(agent_type="codex-a", leaf_worker=False, cwd=str(self.root))
        self.assertNotIn("routing_review", empty)
        with self.assertRaisesRegex(ValueError, "only apply"):
            await self.server.spawn_subagent(agent_type="codex-a", leaf_worker=False, cwd=str(self.root),
                                             review_token="rtok_" + "a" * 32, routing_override_reason="keep")
        self.assertFalse(self.peer.calls)
        live = console.json()["session"]
        with (patch.object(self.hub.routing_critic, "review", AsyncMock()) as review):
            try:
                await self.server.send_to_subagent(live["session_id"], "more work")
            except Exception:
                pass
            review.assert_not_awaited()
        # Disabled: no gate, no row, GET says disabled.
        self.enable(enabled=False)
        off = await self.spawn(task="off")
        self.assertNotIn("routing_review", off)
        body = (await self.client.get(f"/api/sessions/{off['session_id']}/routing-review")).json()
        self.assertEqual(body["routing_review"]["status"], "disabled")
        self.assertFalse(self.peer.calls)

    # ------------------------------------------------------------------ tool removal and stats (item 10)

    async def test_disposition_tool_is_retired_and_recent_endpoint_reports(self):
        async with Client(self.server.mcp) as client:
            names = {tool.name for tool in await client.list_tools()}
        self.assertNotIn("record_routing_review_disposition", names)
        self.assertIn("record_routing_review_disposition", self.server.RETIRED_TOOL_HINTS)
        self.assertFalse(hasattr(self.server, "api_routing_review_disposition"))
        missing = await self.client.post("/api/sessions/x/routing-review/disposition", json={})
        self.assertIn(missing.status_code, (404, 405))

        path = "/api/routing-critic/recent"
        empty = (await self.client.get(path)).json()
        self.assertEqual(empty["items"], [])
        self.assertEqual((empty["summary"]["total"], empty["summary"]["coverage_rate"],
                          empty["summary"]["timeout_rate"]), (0, None, None))

        self.enable(timeout_sec=0.5)
        self.reply()
        await self.spawn(task="pass")
        slow = self.reply(hold=True)
        await self.spawn(task="slow")
        slow.release_response.set()
        self.reply("WARNING", reason="Too small.", recommendation="Bigger.")
        refused = await self.refused(self.spawn(task="refused"))
        self.reply("HIGH_RISK")
        kept = await self.refused(self.spawn(task="kept"))
        launched = await self.spawn(task="kept", review_token=kept["review_token"],
                                    routing_override_reason="Parent verified.")
        await self.persisted()

        denied = await self.client.get(path, headers={"Forwarded": "for=external"})
        self.assertEqual(denied.status_code, 403)
        for query in ("limit=0", "limit=201", "window_hours=0", "window_hours=721", "limit=x"):
            self.assertEqual((await self.client.get(f"{path}?{query}")).status_code, 422, query)
        body = (await self.client.get(f"{path}?limit=50&window_hours=168")).json()
        summary = body["summary"]
        self.assertEqual(summary["window_hours"], 168)
        self.assertEqual((summary["total"], summary["complete"], summary["unreviewed"]), (4, 3, 1))
        self.assertEqual((summary["timeout_count"], summary["timeout_rate"]), (1, 0.25))
        self.assertEqual(summary["coverage_rate"], 0.75)
        self.assertEqual(summary["verdicts"], {"MATCH": 1, "OVERRIDE": 0, "UNCERTAIN": 0,
                                               "WARNING": 1, "HIGH_RISK": 1})
        self.assertEqual((summary["intercepted_count"], summary["overridden_count"],
                          summary["unoverridden_count"]), (2, 1, 1))
        items = body["items"]
        self.assertEqual([item["review_id"] for item in items], [kept["review_id"], refused["review_id"]])
        self.assertEqual(set(items[0]), {
            "review_id", "turn_id", "created_at", "finished_at", "agent_type", "engine", "effective_model",
            "effective_thinking_level", "verdict", "reason", "recommendation", "disposition",
            "disposition_reason", "disposition_at", "launched_session_id", "overridden"})
        self.assertEqual((items[0]["overridden"], items[0]["launched_session_id"], items[0]["disposition_reason"]),
                         (True, launched["session_id"], "Parent verified."))
        self.assertEqual((items[1]["overridden"], items[1]["disposition"], items[1]["reason"]),
                         (False, None, "Too small."))
        limited = (await self.client.get(f"{path}?limit=1")).json()
        self.assertEqual(len(limited["items"]), 1)
        self.assertEqual(limited["summary"]["total"], 4)

        # A historical (pre-gate) refusal counts as a review but never as an interception.
        await self.hub.db.save_routing_review({
            "session_id": "legacy-worker", "turn_id": "t", "agent_type": "codex-a", "engine": "codex",
            "effective_model": "gpt-5", "effective_thinking_level": "low", "critic_model": "review-test",
            "prompt_version": "v1", "status": "complete", "verdict": "HIGH_RISK", "reason": "old",
            "created_at": time.time(), "finished_at": time.time(), "updated_at": time.time()})
        await self.hub.db.flush()
        mixed = (await self.client.get(path)).json()
        self.assertEqual((mixed["summary"]["total"], mixed["summary"]["verdicts"]["HIGH_RISK"]), (5, 2))
        self.assertEqual((mixed["summary"]["intercepted_count"], mixed["summary"]["overridden_count"]), (2, 1))
        self.assertEqual([item["review_id"] for item in mixed["items"]], [kept["review_id"], refused["review_id"]])

        with patch.object(self.hub, "routing_critic_recent",
                          AsyncMock(side_effect=PersistenceUnavailable("busy"))):
            unavailable = await self.client.get(path)
        self.assertEqual(unavailable.status_code, 503)
