"""Shared Codex through the Hub entry points, with a fake daemon and PTY."""
import asyncio
import importlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from starlette.datastructures import Headers

from codex_daemon_client import (
    CodexDaemonClient, CodexDaemonError, DaemonEndpointInfo, format_codex_remote_unix_url,
)
from concurrency_policy import ConcurrencyConfig
from fake_terminal_core import FakeTerminal
from hub_persistence import PersistenceUnavailable
from restart_resume_request import CONTINUE_TEXT, RESULT_NAME
from session_manager import HubSessionManager, MCP_CALLER_TOKEN_HEADER, QueuedLaunch


class Daemon:
    def __init__(self, root):
        self.root = root
        self.socket = str(root / "app-server.sock")
        self.connected = False
        self.config = {"mcp_servers": {"agent-hub": {"url": "http://127.0.0.1:4444/mcp"}}}
        self.calls = []
        self.listeners = {}
        self.states = {}
        self.paths = {}
        self.cancel = {}

    async def connect(self, socket, *, expected_codex_home):
        self.calls.append(("connect", socket, expected_codex_home))
        self.connected = True

    async def config_read(self, cwd):
        self.calls.append(("config/read", cwd))
        return self.config

    async def thread_start(self, **params):
        tid = f"native-{len(self.paths) + 1}"
        self.paths[tid] = self.root / f"rollout-{tid}.jsonl"
        self.calls.append(("thread/start", tid, params))
        return {"thread_id": tid, "rollout_path": str(self.paths[tid]),
                "model": "daemon-model", "reasoning_effort": params["config"].get("model_reasoning_effort")}

    async def thread_resume(self, tid, **params):
        self.calls.append(("thread/resume", tid, params))
        return {"thread_id": tid, "rollout_path": str(self.paths[tid])}

    async def thread_unsubscribe(self, tid):
        self.calls.append(("thread/unsubscribe", tid))

    def subscribe_thread_events(self, tid, callback):
        self.listeners[tid] = callback

    def unsubscribe_thread_events(self, tid):
        self.listeners.pop(tid, None)

    def get_thread_state(self, tid):
        return self.states.get(tid, {})

    def emit(self, tid, method, **state):
        self.states.setdefault(tid, {}).update(state)
        self.listeners[tid](tid, method, {})

    async def interrupt_turn(self, tid, *, turn_id, timeout_sec):
        self.calls.append(("turn/interrupt", tid, turn_id))
        state = self.cancel.get(tid, "stopped" if turn_id else "not_needed")
        return {"state": state, "thread_id": tid, "turn_id": turn_id}

    async def close(self):
        self.connected = False

    def params(self, method, tid):
        return next(call[2] for call in reversed(self.calls) if call[:2] == (method, tid))

    def token(self, tid, method="thread/start"):
        return self.params(method, tid)["config"]["mcp_servers"]["agent-hub"]["http_headers"][MCP_CALLER_TOKEN_HEADER]


class SharedCodexTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="shared-codex-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.daemon = Daemon(self.root)
        self.profiles = self.root / "profiles.json"
        self.profiles.write_text('{"profiles":{}}', encoding="utf-8")
        self.profile = {
            "name": "Codex", "engine": "codex", "enabled": True, "kind": "tui",
            "command": "codex", "args": ["--no-daemon", "--no-alt-screen"],
            "task_mode": "codex_positional", "env": {"CODEX_HOME": str(self.root)},
        }
        self.enterContext(patch.dict(os.environ, {"HUB_API_URL": "http://127.0.0.1:4444"}))
        self.enterContext(patch.object(
            HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()))
        self.ready = self.enterContext(patch("session_manager.ensure_daemon_ready", return_value=
                                            DaemonEndpointInfo(self.daemon.socket, "0.172.0", "0.172.0")))
        self.enterContext(patch("session_manager.TRANSCRIPT_SCAN_FAST_INTERVAL_SEC", 0.02))
        self.enterContext(patch("session_manager.TRANSCRIPT_TAIL_INTERVAL_SEC", 0.02))
        self.hub = await self.make_hub()
        self.pty = self.hub.core

    async def make_hub(self, *, daemon=True):
        hub = HubSessionManager(self.profiles, base_dir=Path(__file__).parent, data_dir=self.root,
                                codex_daemon_factory=(lambda: self.daemon) if daemon else None)
        hub.core = FakeTerminal()
        await hub.start()
        hub.profiles["codex"] = dict(self.profile)
        self.addAsyncCleanup(hub.archive_all_sessions_on_shutdown)
        return hub

    async def spawn(self, **kwargs):
        return await self.hub.create_session("codex", cwd=str(self.root), **kwargs)

    async def until(self, predicate):
        deadline = time.monotonic() + 3.0
        while not predicate():
            self.assertLess(time.monotonic(), deadline)
            await asyncio.sleep(0.02)

    def assert_remote(self, sess):
        self.assertEqual(sess.args[:6], [
            "--remote", format_codex_remote_unix_url(self.daemon.socket),
            "resume", sess.codex_thread_id, "-C", str(self.root),
        ])
        self.assertEqual(self.hub.core.session(sess.session_id).flags["job_policy"],
                         "conpty_console")

    async def test_account_pinned_for_queue_and_resume(self):
        from test_engine_accounts import ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        key, home = ready(store, "codex")
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.root / "defaults")}))
        self.hub.concurrency_config = ConcurrencyConfig(engines={"codex": 1})
        self.daemon.root = home / "sessions"
        self.daemon.root.mkdir()
        self.daemon.socket = str(home / "test.sock")
        self.ready.return_value = DaemonEndpointInfo(self.daemon.socket, "1", "1")
        self.enterContext(patch.object(self.hub, "engine_model_options",
                                       return_value=[{"id": "fixture", "enabled": True}]))
        store.change("bind", "codex", account=key, model="fixture")
        first = await self.spawn(task="active", model="fixture")
        self.assertEqual(self.daemon.calls[0][2], home.resolve())
        queued = await self.spawn(task="waiting", model="fixture", launch_source="agent")
        self.assertIsInstance(queued, QueuedLaunch)
        self.assertEqual(queued.profile_snapshot["account_id"], key)
        store.change("bind", "codex", account="", model="fixture")
        self.append(self.daemon.paths[first.codex_thread_id], "session_meta", id=first.codex_thread_id)
        await self.hub.close_session(first.session_id)
        await self.until(lambda: queued.session_id in self.hub.sessions)
        live = self.hub.sessions[queued.session_id]
        self.assertEqual(live.profile_snapshot["env"]["CODEX_HOME"], str(home))
        await self.hub.close_session(live.session_id)
        result = await self.hub.resume_subagent(first.session_id, text="revive")
        self.assertTrue(result["resumed"])
        self.assertEqual(self.hub.sessions[first.session_id].profile_snapshot["account_id"], key)
        self.assertEqual(self.ready.call_args.kwargs["codex_home"], home.resolve())

    async def test_round_robin_pool_counts_only_admitted_launches(self):
        from concurrency_policy import CapacityError
        from engine_accounts import EngineAccounts
        from test_engine_accounts import ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        a, home_a = ready(store, "codex", "A")
        b, home_b = ready(store, "codex", "B")
        homes = {a: home_a, b: home_b}
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.root / "defaults")}))

        def factory():
            # One fake daemon per account home, writing rollouts inside that home.
            daemon = Daemon(self.root)
            connect = daemon.connect

            async def connect_home(socket, *, expected_codex_home):
                daemon.root = Path(expected_codex_home) / "sessions"
                daemon.root.mkdir(exist_ok=True)
                await connect(socket, expected_codex_home=expected_codex_home)
            daemon.connect = connect_home
            return daemon

        self.hub._codex_daemon_factory = factory
        self.ready.return_value = None
        self.ready.side_effect = lambda *_, codex_home, **__: DaemonEndpointInfo(
            str(Path(codex_home) / "test.sock"), "1", "1")
        self.hub.concurrency_config = ConcurrencyConfig(engines={"codex": 1})
        self.enterContext(patch.object(self.hub, "engine_model_options",
                                       return_value=[{"id": "fixture", "enabled": True}]))
        store.change("pool", "codex", members=[a, b])
        store.change("policy", "codex", model="fixture", policy="round_robin")

        def last():
            return store._read()["cursors"]["codex"]["last"]

        def home_of(sess):
            return Path(sess.profile_snapshot["env"]["CODEX_HOME"])

        first = await self.spawn(task="active", model="fixture")
        self.assertEqual(first.profile_snapshot["account_id"], a)
        self.assertEqual(home_of(first), home_a)
        self.assertEqual(first.profile_snapshot["account_routing"], {
            "strategy": "round_robin", "reason": "pool_round_robin", "rule_version": 1,
            "selected": a, "pool_size": 2, "eligible_count": 2})
        # Refused before admission: no slot, no queue, no turn taken.
        with self.assertRaises(CapacityError):
            await self.spawn(task="refused", model="fixture")
        self.assertEqual(last(), a)
        # Queued admission takes the next turn and pins it in the ticket.
        queued = await self.spawn(task="waiting", model="fixture", launch_source="agent")
        self.assertIsInstance(queued, QueuedLaunch)
        self.assertEqual(queued.profile_snapshot["account_id"], b)
        self.assertEqual(queued.profile_snapshot["account_routing"]["selected"], b)
        self.assertEqual(last(), b)
        # A cancelled ticket keeps its turn spent: the next request moves on to A.
        cancelled = await self.spawn(task="dropped", model="fixture", launch_source="agent")
        self.assertEqual(cancelled.profile_snapshot["account_id"], a)
        await self.hub.cancel_queued_launch(cancelled.session_id)
        self.assertEqual(last(), a)
        # The rule changes while the ticket waits; the dequeue still uses its pinned pick.
        store.change("bind", "codex", model="fixture", account=a)
        self.append(self.daemon_path(first), "session_meta", id=first.codex_thread_id)
        await self.hub.close_session(first.session_id)
        await self.until(lambda: queued.session_id in self.hub.sessions)
        live = self.hub.sessions[queued.session_id]
        self.assertEqual(live.profile_snapshot["account_id"], b)
        self.assertEqual(home_of(live), home_b)
        self.assertEqual(live.profile_snapshot["account_routing"],
                         queued.profile_snapshot["account_routing"])
        self.assertEqual(last(), a)
        await self.hub.close_session(live.session_id)
        # A resume keeps the original pick and does not count.
        result = await self.hub.resume_subagent(first.session_id, text="revive")
        self.assertTrue(result["resumed"])
        revived = self.hub.sessions[first.session_id]
        self.assertEqual(revived.profile_snapshot["account_id"], a)
        self.assertEqual(revived.profile_snapshot["account_routing"]["selected"], a)
        self.assertEqual(home_of(revived), home_a)
        self.assertEqual(last(), a)
        await self.hub.close_session(first.session_id)
        # A launch that fails after admission keeps its turn; the retry moves on.
        store.change("policy", "codex", model="fixture", policy="round_robin")
        with patch.object(self.hub, "_setup_mcp_bridge", side_effect=RuntimeError("bridge down")), \
                patch("session_manager.uses_mcp_bridge", return_value=True):
            with self.assertRaises(RuntimeError):
                await self.spawn(task="broken", model="fixture")
        self.assertEqual(last(), b)
        retry = await self.spawn(task="retry", model="fixture")
        self.assertEqual(retry.profile_snapshot["account_id"], a)
        self.assertEqual(home_of(retry), homes[a])
        # A Hub restart reads the persisted cursor instead of starting over.
        restarted = EngineAccounts(self.root, root=store.root)
        self.assertEqual(restarted.select("codex", "fixture").account_id, b)

    async def test_weighted_random_pick_pinned_for_queue_dequeue_and_resume(self):
        from test_engine_accounts import Scripted, ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        a, home_a = ready(store, "codex", "A")
        b, home_b = ready(store, "codex", "B")
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.root / "defaults")}))

        def factory():
            daemon = Daemon(self.root)
            connect = daemon.connect

            async def connect_home(socket, *, expected_codex_home):
                daemon.root = Path(expected_codex_home) / "sessions"
                daemon.root.mkdir(exist_ok=True)
                await connect(socket, expected_codex_home=expected_codex_home)
            daemon.connect = connect_home
            return daemon

        self.hub._codex_daemon_factory = factory
        self.ready.return_value = None
        self.ready.side_effect = lambda *_, codex_home, **__: DaemonEndpointInfo(
            str(Path(codex_home) / "test.sock"), "1", "1")
        self.hub.concurrency_config = ConcurrencyConfig(engines={"codex": 1})
        self.enterContext(patch.object(self.hub, "engine_model_options",
                                       return_value=[{"id": "fixture", "enabled": True}]))
        store.change("pool", "codex", members=[a, b])
        store.change("weight", "codex", member=a, weight=3)
        store.change("policy", "codex", model="fixture", policy="weighted_random")
        # total 4: a draw below 0.75 is A, at or above is B.
        rng = Scripted(0.1, 0.9)
        store._rng = rng

        def home_of(sess):
            return Path(sess.profile_snapshot["env"]["CODEX_HOME"])

        first = await self.spawn(task="active", model="fixture")
        self.assertEqual((first.profile_snapshot["account_id"], home_of(first)), (a, home_a))
        self.assertEqual(first.profile_snapshot["account_routing"], {
            "strategy": "weighted_random", "reason": "pool_weighted_random", "rule_version": 1,
            "selected": a, "pool_size": 2, "eligible_count": 2, "weight": 3, "total_weight": 4})
        queued = await self.spawn(task="waiting", model="fixture", launch_source="agent")
        self.assertIsInstance(queued, QueuedLaunch)
        self.assertEqual(queued.profile_snapshot["account_id"], b)
        self.assertEqual(queued.profile_snapshot["account_routing"], {
            "strategy": "weighted_random", "reason": "pool_weighted_random", "rule_version": 1,
            "selected": b, "pool_size": 2, "eligible_count": 2, "weight": 1, "total_weight": 4})
        self.assertEqual(rng.calls, 2)
        # The weights change while the ticket waits; the dequeue keeps its pinned draw, rolling nothing.
        store.change("weight", "codex", member=b, weight=0)
        self.append(self.daemon_path(first), "session_meta", id=first.codex_thread_id)
        await self.hub.close_session(first.session_id)
        await self.until(lambda: queued.session_id in self.hub.sessions)
        live = self.hub.sessions[queued.session_id]
        self.assertEqual((live.profile_snapshot["account_id"], home_of(live)), (b, home_b))
        self.assertEqual(live.profile_snapshot["account_routing"], queued.profile_snapshot["account_routing"])
        self.assertEqual(rng.calls, 2)
        await self.hub.close_session(live.session_id)
        # A resume keeps the original pick and draws nothing, even when the policy moved on.
        store.change("policy", "codex", model="fixture", policy="round_robin")
        result = await self.hub.resume_subagent(first.session_id, text="revive")
        self.assertTrue(result["resumed"])
        revived = self.hub.sessions[first.session_id]
        self.assertEqual((revived.profile_snapshot["account_id"], home_of(revived)), (a, home_a))
        self.assertEqual(revived.profile_snapshot["account_routing"], first.profile_snapshot["account_routing"])
        self.assertEqual(rng.calls, 2)
        self.assertNotIn("codex", store._read()["cursors"])
        await self.hub.close_session(first.session_id)

    def per_account_daemons(self):
        """One fake daemon per account home, writing rollouts inside that home."""
        def factory():
            daemon = Daemon(self.root)
            connect = daemon.connect

            async def connect_home(socket, *, expected_codex_home):
                daemon.root = Path(expected_codex_home) / "sessions"
                daemon.root.mkdir(exist_ok=True)
                await connect(socket, expected_codex_home=expected_codex_home)
            daemon.connect = connect_home
            return daemon

        self.hub._codex_daemon_factory = factory
        self.ready.return_value = None
        self.ready.side_effect = lambda *_, codex_home, **__: DaemonEndpointInfo(
            str(Path(codex_home) / "test.sock"), "1", "1")

    async def test_usage_balanced_pick_pinned_and_quota_error_cools_the_member(self):
        from engine_errors import classify_engine_error
        from test_engine_accounts import ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        usage = self.hub.account_usage
        a, home_a = ready(store, "codex", "A")
        b, home_b = ready(store, "codex", "B")
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.root / "defaults")}))
        self.per_account_daemons()
        self.use_fixture_model()
        store.change("pool", "codex", members=[a, b])
        store.change("policy", "codex", model="fixture", policy="usage_balanced")

        def rate(member, pct, sid):
            usage.observe_record("codex", member, "fixture", sid, {"type": "event_msg", "payload": {
                "type": "token_count", "rate_limits": {"primary": {
                    "used_percent": pct, "resets_at": time.time() + 3 * 3600}}}})

        def home_of(sess):
            return Path(sess.profile_snapshot["env"]["CODEX_HOME"])

        # No readings yet: round robin decides and says why.
        first = await self.spawn(task="active", model="fixture")
        self.assertEqual((first.profile_snapshot["account_id"], home_of(first)), (a, home_a))
        self.assertEqual(first.profile_snapshot["account_routing"], {
            "strategy": "usage_balanced", "reason": "usage_stale_fallback_rr", "rule_version": 1,
            "selected": a, "pool_size": 2, "eligible_count": 2, "fallback_strategy": "round_robin",
            "stale_members": [a, b]})
        await self.hub.close_session(first.session_id)
        rate(a, 18, "seed-a")
        rate(b, 20, "seed-b")
        second = await self.spawn(task="busy", model="fixture")
        self.assertEqual(second.profile_snapshot["account_id"], a)
        self.assertEqual(second.profile_snapshot["account_routing"], {
            "strategy": "usage_balanced", "reason": "pool_usage_balanced", "rule_version": 1,
            "selected": a, "pool_size": 2, "eligible_count": 2, "metric": "codex_rate_limit",
            "effective_load": 18.0, "inflight": 0})
        self.assertEqual(self.hub.account_inflight_counts("codex"), {a: 1})
        # A's running session counts against it (18 + 5 > 20): the queued launch pins B.
        queued = await self.spawn(task="waiting", model="fixture", launch_source="agent")
        self.assertIsInstance(queued, QueuedLaunch)
        self.assertEqual(queued.profile_snapshot["account_id"], b)
        self.assertEqual(queued.profile_snapshot["account_routing"]["effective_load"], 20.0)
        self.assertEqual(self.hub.account_inflight_counts(), {"codex": {a: 1, b: 1}})
        # The readings move while the ticket waits; the dequeue keeps its pinned pick.
        rate(a, 1, "seed-a2")
        rate(b, 99, "seed-b2")
        # The transcript's own token_count rows reach the usage store, keyed by the pinned account.
        path = self.daemon_path(second)
        self.append(path, "session_meta", id=second.codex_thread_id)
        self.append(path, "event_msg", type="token_count",
                    info={"total_token_usage": {"input_tokens": 900, "output_tokens": 100, "total_tokens": 1000}},
                    rate_limits={"primary": {"used_percent": 2, "resets_at": time.time() + 3600},
                                 "secondary": {"used_percent": 7, "resets_at": time.time() + 86400}})

        def observed():
            self.hub.flush_account_usage()
            return usage.snapshot_for_engine("codex", [a])[a]["window_tokens"] == 1000
        await self.until(observed)
        self.assertEqual(usage.snapshot_for_engine("codex", [a])[a]["secondary_used_pct"], 7.0)
        await self.hub.close_session(second.session_id)
        await self.until(lambda: queued.session_id in self.hub.sessions)
        live = self.hub.sessions[queued.session_id]
        self.assertEqual((live.profile_snapshot["account_id"], home_of(live)), (b, home_b))
        self.assertEqual(live.profile_snapshot["account_routing"], queued.profile_snapshot["account_routing"])
        # A quota error ends B's turn as an error, keeps its account and cools B for later picks.
        live.status = "running"
        info = classify_engine_error("Quota exceeded. Check your plan and billing details.",
                                     code="usage_limit_exceeded")
        self.assertEqual(info["kind"], "quota")
        self.assertTrue(await self.hub._end_engine_error_turn(live, "Codex", info))
        self.assertEqual((live.last_turn_outcome, live.profile_snapshot["account_id"]), ("error", b))
        cooldown = usage.active_cooldown("codex", b)
        self.assertEqual((cooldown["reason"], cooldown["source"]), ("quota_exhausted", "engine_error"))
        # Other engine errors cool nothing.
        usage.clear_cooldown("codex", b)
        live.status = "running"
        live.completion_reported = False
        self.assertTrue(await self.hub._end_engine_error_turn(
            live, "Codex", classify_engine_error("API Error: 429 too many requests", http_status=429)))
        self.assertIsNone(usage.active_cooldown("codex", b))
        usage.record_cooldown("codex", b)
        await self.hub.close_session(live.session_id)
        # A resume keeps the original pick even when B is cooling and A is busier.
        result = await self.hub.resume_subagent(queued.session_id, text="revive")
        self.assertTrue(result["resumed"])
        revived = self.hub.sessions[queued.session_id]
        self.assertEqual((revived.profile_snapshot["account_id"], home_of(revived)), (b, home_b))
        self.assertEqual(revived.profile_snapshot["account_routing"], queued.profile_snapshot["account_routing"])
        await self.hub.close_session(revived.session_id)
        # With every member cooling, a new launch fails before admission and names the recovery.
        usage.record_cooldown("codex", a)
        before = store.index.read_bytes()
        for source in ("console", "agent"):
            with self.subTest(source):
                with self.assertRaisesRegex(ValueError, "冷却"):
                    await self.spawn(task="nothing", model="fixture", launch_source=source)
        self.assertEqual(store.index.read_bytes(), before)
        self.assertEqual(self.hub._launch_reservations, {})
        self.assertFalse(self.hub.queued_launches)

    async def test_same_tick_usage_balanced_picks_serialize_inflight_counts(self):
        from test_engine_accounts import ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        usage = self.hub.account_usage
        a, _ = ready(store, "codex", "A")
        b, _ = ready(store, "codex", "B")
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.root / "defaults")}))
        self.per_account_daemons()

        async def thread_start(daemon, **params):
            tid = f"native-{daemon.root.parent.name}-{len(daemon.paths) + 1}"
            daemon.paths[tid] = daemon.root / f"rollout-{tid}.jsonl"
            daemon.calls.append(("thread/start", tid, params))
            return {"thread_id": tid, "rollout_path": str(daemon.paths[tid]),
                    "model": "daemon-model", "reasoning_effort": params["config"].get("model_reasoning_effort")}

        self.enterContext(patch.object(Daemon, "thread_start", thread_start))
        self.hub.concurrency_config = ConcurrencyConfig(engines={"codex": 2})
        self.enterContext(patch.object(self.hub, "engine_model_options",
                                       return_value=[{"id": "fixture", "enabled": True}]))
        store.change("pool", "codex", members=[a, b])
        store.change("policy", "codex", model="fixture", policy="usage_balanced")

        def rate(member, pct, sid):
            usage.observe_record("codex", member, "fixture", sid, {"type": "event_msg", "payload": {
                "type": "token_count", "rate_limits": {"primary": {
                    "used_percent": pct, "resets_at": time.time() + 3 * 3600}}}})

        rate(a, 10, "seed-a")
        rate(b, 12, "seed-b")
        import threading
        original, calls, entered_calls = store.select, [], []
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def select(engine, model, *, request_key="", inflight=None):
            entered_calls.append(request_key)
            if len(entered_calls) == 1:
                entered.set()
                release.wait(3)
            snapshot = dict(inflight or {})
            selection = original(engine, model, request_key=request_key, inflight=inflight)
            calls.append((snapshot, selection.account_id))
            return selection

        self.enterContext(patch.object(store, "select", select))
        first_task = asyncio.create_task(self.spawn(task="one", model="fixture"))
        second_task = asyncio.create_task(self.spawn(task="two", model="fixture"))
        await self.until(lambda: entered.is_set() and len(self.hub._launch_reservations) == 2)
        for _ in range(10):
            await asyncio.sleep(0.01)
        # Without the per-engine lock the second launch would enter select() beside the first.
        self.assertEqual(len(entered_calls), 1)
        self.assertEqual(calls, [])
        release.set()
        first, second = await asyncio.gather(first_task, second_task)
        # The second launch saw the first launch's held slot as in flight on A, so 10 + 5 > 12 picked B.
        self.assertEqual(calls, [({}, a), ({a: 1}, b)])
        accounts = sorted(s.profile_snapshot["account_id"] for s in (first, second))
        self.assertEqual(accounts, sorted([a, b]))
        by_account = {s.profile_snapshot["account_id"]: s for s in (first, second)}
        self.assertEqual(by_account[a].profile_snapshot["account_routing"]["effective_load"], 10.0)
        self.assertEqual(by_account[b].profile_snapshot["account_routing"]["effective_load"], 12.0)
        self.assertEqual(self.hub.account_inflight_counts("codex"), {a: 1, b: 1})
        await self.hub.close_session(first.session_id)
        await self.hub.close_session(second.session_id)

    async def test_shutdown_flushes_usage_observations_and_drops_later_ones(self):
        import threading
        hub = self.hub
        entered, release = threading.Event(), threading.Event()
        hub._account_usage_writer.submit(lambda: (entered.set(), release.wait(3)))
        self.assertTrue(entered.wait(2))
        session = SimpleNamespace(
            session_id="shutdown-usage", engine="codex", effective_model="fixture",
            profile_snapshot={"account_id": "default"}, args=[], _context_tracker=None)
        record = {"type": "event_msg", "payload": {
            "type": "token_count",
            "info": {"total_token_usage": {"input_tokens": 900, "output_tokens": 100, "total_tokens": 1000}},
            "rate_limits": {"primary": {"used_percent": 2, "resets_at": time.time() + 3600}}}}
        hub._observe_context_record(session, record)
        self.assertEqual(
            hub.account_usage.snapshot_for_engine("codex", ["default"])["default"]["window_tokens"], 0)
        stop = asyncio.create_task(hub.archive_all_sessions_on_shutdown())
        await asyncio.sleep(0.05)
        self.assertFalse(stop.done())
        release.set()
        await asyncio.wait_for(stop, 5)
        info = hub.account_usage.snapshot_for_engine("codex", ["default"])["default"]
        self.assertEqual((info["window_tokens"], info["primary_used_pct"]), (1000, 2.0))
        with self.assertRaises(RuntimeError):
            hub._account_usage_writer.submit(lambda: None)
        later = {"type": "event_msg", "payload": {
            "type": "token_count",
            "info": {"total_token_usage": {"input_tokens": 4500, "output_tokens": 500, "total_tokens": 5000}}}}
        self.assertIsInstance(hub._observe_context_record(session, later), bool)
        await asyncio.sleep(0.05)
        self.assertEqual(
            hub.account_usage.snapshot_for_engine("codex", ["default"])["default"]["window_tokens"], 1000)

    async def test_weighted_random_without_positive_weight_fails_before_admission(self):
        from test_engine_accounts import Scripted, ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        key, _ = ready(store, "codex")
        self.use_fixture_model()
        store.change("pool", "codex", members=[key, "default"])
        store.change("weight", "codex", member="default", weight=0)
        store.change("policy", "codex", model="fixture", policy="weighted_random")
        store.change("weight", "codex", member=key, weight=0)
        rng = Scripted()
        store._rng = rng
        for source in ("console", "agent"):
            with self.subTest(source):
                with self.assertRaisesRegex(ValueError, "权重大于 0"):
                    await self.spawn(task="nothing", model="fixture", launch_source=source)
        self.assertEqual(rng.calls, 0)
        self.assertEqual(self.hub._launch_reservations, {})
        self.assertEqual(self.hub._starting_queued, {})
        self.assertFalse(self.hub.queued_launches)

    def daemon_path(self, sess):
        return Path(sess.profile_snapshot["env"]["CODEX_HOME"]) / "sessions" / f"rollout-{sess.codex_thread_id}.jsonl"

    async def test_empty_pool_fails_before_admission(self):
        from test_engine_accounts import ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        key, _ = ready(store, "codex")
        self.hub.concurrency_config = ConcurrencyConfig(engines={"codex": 1})
        self.enterContext(patch.object(self.hub, "engine_model_options",
                                       return_value=[{"id": "fixture", "enabled": True}]))
        store.change("pool", "codex", members=[key])
        store.change("policy", "codex", model="fixture", policy="round_robin")
        store.change("disable", "codex", account=key)
        for source in ("console", "agent"):
            with self.subTest(source):
                with self.assertRaisesRegex(ValueError, "轮询账号池"):
                    await self.spawn(task="nothing", model="fixture", launch_source=source)
        self.assertEqual(self.hub._launch_reservations, {})
        self.assertEqual(self.hub._starting_queued, {})
        self.assertFalse(self.hub.queued_launches)
        self.assertNotIn("codex", store._read()["cursors"])

    def use_fixture_model(self, **limits):
        self.hub.concurrency_config = ConcurrencyConfig(engines={"codex": 1}, **limits)
        self.enterContext(patch.object(self.hub, "engine_model_options",
                                       return_value=[{"id": "fixture", "enabled": True}]))

    async def test_queued_pick_waits_on_the_account_lock_off_the_loop(self):
        import threading
        store = self.hub.engine_accounts
        self.use_fixture_model()
        first = await self.spawn(task="active", model="fixture")
        validate, held, release = store.validate_selection, threading.Event(), threading.Event()

        def hold_lock():
            with store.lock:
                held.set()
                release.wait(2)

        def validate_then_contend(engine, model):
            # Another thread takes the store lock between the pre-check and the queued pick.
            validate(engine, model)
            threading.Thread(target=hold_lock, daemon=True).start()
            held.wait(2)

        lags = []

        async def heartbeat():
            while True:
                before = time.monotonic()
                await asyncio.sleep(0.01)
                lags.append(time.monotonic() - before - 0.01)

        beat = asyncio.create_task(heartbeat())
        self.addCleanup(beat.cancel)
        with patch.object(store, "validate_selection", validate_then_contend):
            spawn = asyncio.create_task(self.spawn(task="waiting", model="fixture", launch_source="agent"))
            await asyncio.sleep(0.4)
            self.assertFalse(spawn.done())
            release.set()
            queued = await spawn
        beat.cancel()
        self.assertIsInstance(queued, QueuedLaunch)
        self.assertEqual(queued.profile_snapshot["account_routing"]["strategy"], "default")
        self.assertLess(max(lags), 0.2)
        await self.hub.close_session(first.session_id)

    async def test_failed_pick_after_admission_wakes_the_queue(self):
        import threading
        store = self.hub.engine_accounts
        self.use_fixture_model()
        blocker = await self.spawn(task="active", model="fixture")
        queued = await self.spawn(task="waiting", model="fixture", launch_source="agent")
        self.assertIsInstance(queued, QueuedLaunch)
        self.assertEqual(set(self.hub.queued_launches), {queued.session_id})
        original, gate, keys = store.select, threading.Event(), []
        self.addCleanup(gate.set)

        def select(engine, model, *, request_key="", inflight=None):
            keys.append(request_key)
            if len(keys) == 1:
                gate.wait(3)
                raise ValueError("该引擎的轮询账号池当前没有可用账号")
            return original(engine, model, request_key=request_key, inflight=inflight)

        self.enterContext(patch.object(store, "select", select))
        # A free second slot admits doomed without kicking the already registered ticket.
        self.hub.concurrency_config = ConcurrencyConfig(engines={"codex": 2})
        doomed = asyncio.create_task(self.spawn(task="doomed", model="fixture"))
        await self.until(lambda: len(keys) == 1)
        self.assertFalse(doomed.done())
        self.assertIn(queued.session_id, self.hub.queued_launches)
        gate.set()
        with self.assertRaisesRegex(ValueError, "没有可用账号"):
            await doomed
        await self.until(lambda: queued.session_id in self.hub.sessions)
        self.assertFalse(self.hub.queued_launches)
        self.assertEqual(set(self.hub._launch_reservations), set())
        await self.hub.close_session(queued.session_id)
        await self.hub.close_session(blocker.session_id)

    async def test_bad_startup_delay_spends_no_turn_and_no_slot(self):
        store = self.hub.engine_accounts
        self.use_fixture_model()
        store.change("pool", "codex", members=["default"])
        store.change("policy", "codex", model="fixture", policy="round_robin")
        first = await self.spawn(task="active", model="fixture")
        cursor = store._read()["cursors"]["codex"]
        self.hub.profiles["codex"]["startup_delay_sec"] = "not-a-number"
        for source in ("user", "agent"):
            with self.subTest(source):
                with self.assertRaisesRegex(ValueError, "startup_delay_sec"):
                    await self.spawn(task="bad delay", model="fixture", launch_source=source)
        self.assertEqual(store._read()["cursors"]["codex"], cursor)
        self.assertEqual(self.hub._launch_reservations, {})
        self.assertEqual(self.hub._starting_queued, {})
        self.assertFalse(self.hub.queued_launches)
        self.hub.profiles["codex"]["startup_delay_sec"] = 0
        await self.hub.close_session(first.session_id)
        retry = await self.spawn(task="retry", model="fixture")
        self.assertEqual(retry.profile_snapshot["account_routing"]["selected"], "default")
        self.assertNotEqual(store._read()["cursors"]["codex"], {})

    async def test_first_private_daemon_gets_cold_start_budget(self):
        from test_engine_accounts import ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        key, home = ready(store, "codex")
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.root / "defaults")}))
        self.daemon.root = home / "sessions"
        self.daemon.root.mkdir()
        self.daemon.socket = str(home / "test.sock")
        self.ready.return_value = DaemonEndpointInfo(self.daemon.socket, "1", "1")
        self.enterContext(patch.object(self.hub, "engine_model_options",
                                       return_value=[{"id": "fixture", "enabled": True}]))
        store.change("bind", "codex", account=key, model="fixture")
        first = await self.spawn(task="cold", model="fixture")
        self.assertEqual(self.ready.call_args.kwargs["codex_home"], home.resolve())
        self.assertEqual(self.ready.call_args.kwargs["timeout_sec"], 45.0)
        await self.hub.close_session(first.session_id)
        # Once the daemon package is staged, later starts keep the normal budget.
        (home / "packages" / "app-server-daemon").mkdir(parents=True)
        second = await self.spawn(task="warm", model="fixture")
        self.assertEqual(self.ready.call_args.kwargs["timeout_sec"], 15.0)
        await self.hub.close_session(second.session_id)
        # The system home never gets the longer budget, even with no package staged.
        store.change("bind", "codex", account="", model="fixture")
        self.daemon.socket = str(self.root / "test.sock")
        self.ready.return_value = DaemonEndpointInfo(self.daemon.socket, "1", "1")
        await self.spawn(task="default", model="fixture")
        self.assertNotEqual(self.ready.call_args.kwargs["codex_home"].parent, store.root.resolve())
        self.assertEqual(self.ready.call_args.kwargs["timeout_sec"], 15.0)

    @unittest.skipUnless(os.name == "nt", "Win32 verbatim rollout paths")
    async def test_account_resume_keeps_verbatim_rollout_path(self):
        from test_engine_accounts import ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        key, home = ready(store, "codex")
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.root / "defaults")}))
        self.daemon.root = home / "sessions"
        self.daemon.root.mkdir()
        self.daemon.socket = str(home / "test.sock")
        self.ready.return_value = DaemonEndpointInfo(self.daemon.socket, "1", "1")
        self.enterContext(patch.object(self.hub, "engine_model_options",
                                       return_value=[{"id": "fixture", "enabled": True}]))
        store.change("bind", "codex", account=key, model="fixture")
        first = await self.spawn(task="active", model="fixture")
        tid = first.codex_thread_id
        path = self.daemon.paths[tid]
        self.append(path, "session_meta", id=tid)
        verbatim = "\\\\?\\" + str(path)
        original = self.daemon.thread_resume

        async def resume_canonical(thread_id, **params):
            # The Rust daemon answers with fs::canonicalize output.
            return {**await original(thread_id, **params), "rollout_path": verbatim}

        self.daemon.thread_resume = resume_canonical
        self.assertFalse(self.hub._codex_rollout_ownership_problem(first, Path(verbatim), check_cwd=False))
        await self.hub.close_session(first.session_id)
        for text in ("first resume", "second resume"):
            with self.subTest(text):
                result = await self.hub.resume_subagent(first.session_id, text=text)
                self.assertTrue(result["resumed"])
                revived = self.hub.sessions[first.session_id]
                self.assertEqual(revived.profile_snapshot["account_id"], key)
                self.assertIn(self.daemon.params("thread/resume", tid)["path"], (str(path), verbatim))
                self.assertTrue(await self.hub._claim_transcript(revived, Path(verbatim)))
                self.assertTrue(await self.hub._claim_transcript(revived, path))
                self.assertEqual(self.hub._transcript_key(Path(verbatim)), self.hub._transcript_key(path))
                await self.hub.close_session(first.session_id)
        # A verbatim path from another home is still not this account's.
        other = "\\\\?\\" + str(self.root / "defaults" / "sessions" / "rollout-x.jsonl")
        self.assertEqual(self.hub._codex_rollout_ownership_problem(first, Path(other), check_cwd=False),
                         "account_home_mismatch")

    async def test_fresh_blank_queued_and_resume_over_one_socket(self):
        self.hub.concurrency_config = ConcurrencyConfig(engines={"codex": 1})
        with patch.object(self.hub, "engine_model_options", return_value=[{
            "id": "chosen-model", "enabled": True, "thinking_levels": ["high"],
        }]):
            first = await self.spawn(task="first submission", model="chosen-model", thinking_level="high",
                                     approval_mode="ask",
                                     compaction_threshold=10000,
                                     mcp_servers={"notes": {"command": "notes.exe"}})
        tid = first.codex_thread_id
        self.assert_remote(first)
        params = self.daemon.params("thread/start", tid)
        self.assertEqual((params["model"], params["approval_policy"], params["approvals_reviewer"],
                          params["sandbox"], params["title"]),
                         ("chosen-model", "on-request", "user", "workspace-write", first.title))
        self.assertEqual(params["runtime_workspace_roots"], [str(self.root)])
        self.assertEqual(params["config"]["model_reasoning_effort"], "high")
        self.assertEqual(params["config"]["model_auto_compact_token_limit"], 10000)
        self.assertEqual(params["config"]["mcp_servers"]["notes"]["command"], "notes.exe")
        self.assertEqual(first.effective_model, "daemon-model")
        self.assertNotIn("--no-daemon", first.args)
        self.assertTrue(first.args[-1].startswith("first submission"))
        token = self.daemon.token(tid)
        self.assertIs(self.hub.resolve_mcp_caller_token(token), first)

        queued = await self.spawn(task="queued submission", launch_source="agent", extra_args=["--no-daemon"])
        self.assertIsInstance(queued, QueuedLaunch)
        blank = await self.spawn(extra_args=["--", "--no-daemon"])
        self.assert_remote(blank)
        self.assertEqual(blank.args[-2:], ["--", "--no-daemon"])
        self.assertEqual(self.daemon.params("thread/start", blank.codex_thread_id)["approvals_reviewer"],
                         "auto_review")
        self.append(self.daemon.paths[tid], "session_meta", id=tid)
        await self.hub.close_session(first.session_id)
        await self.until(lambda: queued.session_id in self.hub.sessions)
        live = self.hub.sessions[queued.session_id]
        self.assert_remote(live)
        self.assertNotIn("--no-daemon", live.args)
        await self.hub.close_session(live.session_id)

        result = await self.hub.resume_subagent(first.session_id, text="after resume")
        self.assertTrue(result["resumed"])
        revived = self.hub.sessions[first.session_id]
        self.assert_remote(revived)
        self.assertEqual(revived.codex_thread_id, tid)
        self.assertEqual(self.daemon.params("thread/resume", tid)["path"], str(self.daemon.paths[tid]))
        new_token = self.daemon.token(tid, "thread/resume")
        self.assertNotEqual(token, new_token)
        self.assertIsNone(self.hub.resolve_mcp_caller_token(token))
        self.assertIs(self.hub.resolve_mcp_caller_token(new_token), revived)
        self.assertEqual([call[0] for call in self.daemon.calls].count("connect"), 1)
        self.assertEqual(self.daemon.calls[0][2], self.root.resolve())
        await self.hub.db.flush()
        view = self.hub.resolve_launch("codex", cwd=str(self.root))
        for secret in (token, new_token):
            for value in (first.args, first.profile_snapshot, revived.args, revived.profile_snapshot, view):
                self.assertNotIn(secret, repr(value))
            for database_file in self.root.glob("hub_state.db*"):
                self.assertNotIn(secret.encode(), database_file.read_bytes())

    async def test_requires_breakaway_and_fails_closed_on_unavailable_or_wrong_daemon(self):
        self.hub.core = object()
        with patch.object(sys.modules["hub_terminal_core"], "SUPPORTED_JOB_POLICIES", ("kill_tree",),
                          create=True):
            with self.assertRaisesRegex(ValueError, "hub_terminal_core.pyd.*桌面壳"):
                await self.spawn()
        self.ready.assert_not_called()
        self.hub.core = self.pty
        self.ready.side_effect = CodexDaemonError("daemon_not_running")
        with self.assertRaisesRegex(ValueError, "daemon_not_running"):
            await self.spawn()
        self.ready.side_effect = None
        self.ready.return_value = DaemonEndpointInfo(self.daemon.socket, "2", "1")
        with self.assertRaisesRegex(ValueError, "version_incompatible.*CLI 2 != daemon 1"):
            await self.spawn()
        self.ready.return_value = DaemonEndpointInfo(self.daemon.socket, "0.172.0", "0.172.0")
        with patch.object(self.daemon, "connect", side_effect=CodexDaemonError("codex_home_mismatch")):
            with self.assertRaisesRegex(ValueError, "codex_home_mismatch"):
                await self.spawn()
        self.assertEqual(self.hub.sessions, {})

    async def test_bind_failure_logs_and_reports_the_sanitized_detail(self):
        secret = "sk-live-0123456789abcdef"
        self.ready.side_effect = CodexDaemonError(
            "daemon_not_running",
            "the app-server control socket is unreachable (connection refused (os error 10061)); "
            f"Authorization: Bearer {secret}",
        )
        with self.assertLogs("mcp-agent-hub.session_manager", level="WARNING") as logs:
            with self.assertRaises(ValueError) as error:
                await self.spawn()
        logged = "\n".join(logs.output)
        for diagnostic in (str(error.exception), logged):
            self.assertIn("daemon_not_running", diagnostic)
            self.assertIn("os error 10061", diagnostic)
            self.assertNotIn(secret, diagnostic)
        self.assertEqual(self.hub.sessions, {})

    async def test_bind_failure_surfaces_daemon_dir_not_private_hint_without_truncating(self):
        detail = (
            "socket directory is not private to the current user: "
            "E:\\Moved\\Users\\alice\\.codex\\app-server-daemon; "
            'repair: icacls "E:\\Moved\\Users\\alice\\.codex\\app-server-daemon" '
            '/inheritance:r /grant:r "%USERNAME%:(OI)(CI)F" '
            "(apply to both app-server-daemon and app-server-control), "
            "or delete both runtime dirs so Codex recreates them"
        )
        self.assertGreater(len(detail), 160)
        self.assertLessEqual(len(detail), 400)
        self.ready.side_effect = CodexDaemonError("daemon_dir_not_private", detail)
        with self.assertLogs("mcp-agent-hub.session_manager", level="WARNING") as logs:
            with self.assertRaises(ValueError) as error:
                await self.spawn()
        logged = "\n".join(logs.output)
        for diagnostic in (str(error.exception), logged):
            self.assertIn("daemon_dir_not_private", diagnostic)
            self.assertIn("E:\\Moved\\Users\\alice\\.codex\\app-server-daemon", diagnostic)
            self.assertIn("socket directory is not private to the current user", diagnostic)
            self.assertIn("/inheritance:r", diagnostic)
            self.assertIn("%USERNAME%:(OI)(CI)F", diagnostic)
            self.assertIn("so Codex recreates them", diagnostic)
        self.assertEqual(self.hub.sessions, {})

    async def test_switches_tui_to_managed_binary_when_daemon_auto_updates(self):
        managed_173 = self.root / "packages" / "app-server-daemon" / "releases" / "0.173.0" / "bin" / "codex.exe"
        managed_173.parent.mkdir(parents=True, exist_ok=True)
        managed_173.write_bytes(b"MZ")
        mixed_173 = str(managed_173).replace("\\packages\\", "\\packages/")
        self.ready.return_value = DaemonEndpointInfo(
            self.daemon.socket,
            "0.172.0",
            "0.173.0",
            managed_codex_path=mixed_173,
            managed_codex_version="0.173.0",
        )
        with patch.object(self.pty, "spawn", wraps=self.pty.spawn) as pty_spawn:
            sess = await self.spawn(task="after daemon auto-update")
        self.assert_remote(sess)
        self.assertEqual(sess.command, str(managed_173))
        self.assertEqual(pty_spawn.call_args.args[1][0], str(managed_173))
        self.assertEqual(sess.profile_snapshot["command"], "codex")

        self.append(self.daemon.paths[sess.codex_thread_id], "session_meta", id=sess.codex_thread_id)
        await self.hub.close_session(sess.session_id)

        managed_174 = self.root / "packages" / "app-server-daemon" / "releases" / "0.174.0" / "bin" / "codex.exe"
        managed_174.parent.mkdir(parents=True, exist_ok=True)
        managed_174.write_bytes(b"MZ")
        self.ready.return_value = DaemonEndpointInfo(
            self.daemon.socket,
            "0.172.0",
            "0.174.0",
            managed_codex_path=str(managed_174),
            managed_codex_version="0.174.0",
        )
        with patch.object(self.pty, "spawn", wraps=self.pty.spawn) as pty_spawn:
            resumed = await self.hub.resume_subagent(sess.session_id, text="after second auto-update")
        self.assertTrue(resumed["resumed"])
        revived = self.hub.sessions[sess.session_id]
        self.assertEqual(revived.command, str(managed_174))
        self.assertEqual(pty_spawn.call_args.args[1][0], str(managed_174))

    async def test_failed_spawn_revokes_token_and_unsubscribes(self):
        with patch.object(self.pty, "spawn", side_effect=RuntimeError("PTY refused")):
            with self.assertRaisesRegex(RuntimeError, "PTY refused"):
                await self.spawn()
        self.assertFalse(self.hub._mcp_caller_tokens)
        self.assertEqual(self.daemon.calls[-1], ("thread/unsubscribe", "native-1"))
        self.assertFalse(self.daemon.listeners)
        self.assertFalse(self.pty.sessions)

    async def test_wrong_thread_from_resume_is_detached_and_cannot_replace_archive(self):
        sess = await self.spawn()
        await self.hub.close_session(sess.session_id)
        with patch.object(self.daemon, "thread_resume", return_value={"thread_id": "wrong-thread"}):
            with self.assertRaisesRegex(ValueError, "thread_id_mismatch"):
                await self.hub.resume_subagent(sess.session_id)
        self.assertIn(("thread/unsubscribe", "wrong-thread"), self.daemon.calls)
        self.assertNotIn(sess.session_id, self.hub.sessions)
        self.assertFalse(self.hub._mcp_caller_tokens)
        row = await self.hub.db.get_session_record(sess.session_id)
        self.assertEqual(row["conversation_ref"]["session_id"], sess.codex_thread_id)

    async def test_thread_rpc_error_cannot_echo_token(self):
        async def reject(**params):
            server = params["config"]["mcp_servers"]["agent-hub"]
            self.rejected_token = server["http_headers"][MCP_CALLER_TOKEN_HEADER]
            raise CodexDaemonError("rpc_error", self.rejected_token, payload=server)

        with (patch.object(self.daemon, "thread_start", side_effect=reject),
              self.assertLogs("mcp-agent-hub.session_manager", level="WARNING") as logs):
            with self.assertRaisesRegex(ValueError, "rpc_error") as error:
                await self.spawn()
        self.assertNotIn(self.rejected_token, str(error.exception))
        self.assertNotIn(self.rejected_token, "\n".join(logs.output))
        self.assertFalse(self.hub._mcp_caller_tokens)

    async def test_config_error_logs_only_a_bounded_rpc_summary(self):
        rpc_client = CodexDaemonClient()
        header_secret = 'abc"'
        env_secret = "s3cr3t\\env"
        payload_marker = "/private/stdio-program"

        async def reject(**params):
            server = params["config"]["mcp_servers"]["agent-hub"]
            self.rejected_token = server["http_headers"][MCP_CALLER_TOKEN_HEADER]
            payload = json.dumps(params)
            self.rpc_error = rpc_client._rpc_error("thread/start", {
                "code": -32600,
                "message": (
                    'failed to load configuration: invalid type: string "", expected f64\n'
                    'in `mcp_servers.agent-hub.tool_timeout_sec`\n' + payload + "x" * 5000
                ),
                "data": params,
            })
            raise self.rpc_error

        with (patch.object(self.daemon, "thread_start", side_effect=reject),
              self.assertLogs("mcp-agent-hub.session_manager", level="WARNING") as logs,
              self.assertRaises(ValueError) as error):
            await self.spawn(mcp_servers={
                "headers-test": {"url": "https://example.invalid/mcp", "headers": {"X-Other": header_secret}},
                "env-test": {"command": payload_marker, "env": {"CUSTOM_VALUE": env_secret}},
            })
        self.assertEqual(str(error.exception), "共享 Codex 线程启动失败（rpc_error）")
        self.assertIsNone(self.rpc_error.payload)
        for diagnostic in (self.rpc_error.detail, "\n".join(logs.output)):
            self.assertIn("thread/start", diagnostic)
            self.assertIn("mcp_servers.agent-hub.tool_timeout_sec", diagnostic)
            self.assertIn("-32600", diagnostic)
            self.assertLess(len(diagnostic), 300)
            for secret in (self.rejected_token, header_secret, env_secret):
                self.assertNotIn(secret, diagnostic)
                self.assertNotIn(json.dumps(secret)[1:-1], diagnostic)
            self.assertNotIn(payload_marker, diagnostic)
            self.assertNotIn("CUSTOM_VALUE", diagnostic)
        self.assertFalse(self.hub._mcp_caller_tokens)

    async def test_close_uses_exact_turn_even_if_pty_exits_first(self):
        for state in ("stopped", "unconfirmed", "disconnected"):
            with self.subTest(state=state):
                sess = await self.spawn(task="active")
                tid = sess.codex_thread_id
                self.daemon.emit(tid, "turn/started", active_turn_id="turn-exact",
                                 thread_status={"type": "active"})
                self.daemon.cancel[tid] = state
                if state == "disconnected":
                    self.pty.die(sess.session_id)
                    self.hub._on_core_tick()
                outcome = await self.hub.close_session(sess.session_id)
                self.assertEqual(outcome["codex_cancel"]["state"], state)
                self.assertIn(("turn/interrupt", tid, "turn-exact"), self.daemon.calls)
                self.assertIn(("thread/unsubscribe", tid), self.daemon.calls)
                row = await self.hub.db.get_session_record(sess.session_id)
                self.assertEqual("停止未确认" in row["current_activity"], state != "stopped")
                self.assertIsNone(self.hub.resolve_mcp_caller_token(self.daemon.token(tid)))
                events = self.hub.get_worker_events(session_id=sess.session_id)
                self.assertTrue(any(ev["type"] == "codex_daemon_cancel" for ev in events))

    async def test_disconnected_fallback_requires_new_evidence_for_the_owned_turn(self):
        sess = await self.spawn(task="active")
        tid = sess.codex_thread_id
        path = self.daemon.paths[tid]
        self.append(path, "session_meta", id=tid)
        self.append(path, "event_msg", type="turn_aborted", turn_id="expected")
        await self.until(lambda: sess.transcript_path == path)
        self.daemon.emit(tid, "turn/started", active_turn_id="expected")
        self.daemon.connected = False
        write = self.pty.write

        def write_esc(_sid, key):
            self.assertEqual(key, "\x1b")
            self.append(path, "event_msg", type="task_complete", turn_id="other")
            return write(_sid, key)

        with patch.object(self.hub, "_tui_startup_past_dialogs", return_value=True), \
             patch.object(self.hub, "_tui_agent_active", return_value=True):
            with patch.object(self.pty, "write", side_effect=write_esc):
                outcome = await self.hub._cancel_codex_turn(sess, timeout_sec=0.05)
            self.assertEqual(outcome["state"], "unconfirmed")

            def write_matching(_sid, key):
                self.append(path, "event_msg", type="turn_aborted", turn_id="expected")
                return write(_sid, key)

            with patch.object(self.pty, "write", side_effect=write_matching):
                outcome = await self.hub._cancel_codex_turn(sess, timeout_sec=0.05)
            self.assertEqual(outcome["state"], "stopped")
        self.assertFalse(any(call[0] == "turn/interrupt" for call in self.daemon.calls))

    async def test_graceful_stop_cancels_in_parallel_before_kill_and_only_continues_confirmed(self):
        first, second = [await self.spawn(task=f"run {i}") for i in range(2)]
        for session in (first, second):
            self.daemon.emit(session.codex_thread_id, "turn/started", active_turn_id=session.session_id)
        entered = set()
        finish = asyncio.Event()
        held = asyncio.Event()
        kill = self.pty.kill_all

        async def interrupt(tid, *, turn_id, timeout_sec):
            entered.add(tid)
            if len(entered) == 2:
                held.set()
            await finish.wait()
            return {"state": "stopped" if tid == first.codex_thread_id else "unconfirmed",
                    "thread_id": tid, "turn_id": turn_id}

        def kill_all(*args):
            self.assertTrue(finish.is_set())
            self.assertTrue(self.hub._core_calls_closed)
            self.assertFalse(first.write_input("delayed write"))
            return kill(*args)

        await self.hub.prepare_graceful_restart(continue_session_ids=[first.session_id, second.session_id])
        with patch.object(self.daemon, "interrupt_turn", side_effect=interrupt), \
             patch.object(self.pty, "kill_all", side_effect=kill_all) as killed:
            stop = asyncio.create_task(self.hub.archive_all_sessions_on_shutdown())
            await asyncio.wait_for(held.wait(), 2)
            self.assertFalse(first.write_input("blocked during restart"))
            with self.assertRaisesRegex((ValueError, PersistenceUnavailable), "关闭"):
                await self.hub.respond_to_interaction(first.session_id, decision="approve")
            finish.set()
            self.assertEqual(await stop, 2)
            killed.assert_called_once()
        manifest = self.hub._peek_kept_at_stop()["sessions"]
        self.assertIs(manifest[first.session_id]["cancel_unconfirmed"], False)
        self.assertIs(manifest[second.session_id]["cancel_unconfirmed"], True)
        db = sqlite3.connect(self.root / "hub_state.db")
        try:
            activity = db.execute("select current_activity from sessions where session_id=?",
                                  (second.session_id,)).fetchone()[0]
        finally:
            db.close()
        self.assertIn("停止未确认", activity)

        port = asyncio.Event()

        async def wait_for_port(_port):
            await port.wait()
            return True

        with patch("session_manager.wait_for_port", side_effect=wait_for_port):
            next_hub = await self.make_hub()
            port.set()
            await asyncio.wait_for(next_hub.restart_resume_gate._open.wait(), 4)
        results = json.loads((self.root / RESULT_NAME).read_text(encoding="utf-8"))["sessions"]
        self.assertTrue(results[first.session_id]["continued"])
        self.assertIn(CONTINUE_TEXT, next_hub.sessions[first.session_id].args[-1])
        self.assertFalse(results[second.session_id]["continued"])
        self.assertEqual(results[second.session_id]["continue_suppressed_reason"], "cancel_unconfirmed")
        self.assertFalse(any(CONTINUE_TEXT in arg for arg in next_hub.sessions[second.session_id].args))

    async def test_mcp_calls_share_peer_pid_and_keep_two_session_identities(self):
        first, second = await self.spawn(), await self.spawn()
        self.hub.profiles["shell"] = {"name": "Shell", "engine": "generic", "command": "shell", "kind": "tui"}
        with patch("session_manager.HubSessionManager", return_value=self.hub):
            server = importlib.import_module("server")
        request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1", port=50000),
                                  scope={"server": ("127.0.0.1", 4444)}, headers=Headers())

        def set_token(token):
            request.headers = Headers({MCP_CALLER_TOKEN_HEADER: token} if token is not None else {})

        unknown = {"pid": 50, "process": "codex.exe", "hub_session_id": None, "shared_daemon": True}
        with patch.object(server, "hub", self.hub), \
             patch.object(server, "ensure_profiles_loaded", new=AsyncMock()), \
             patch.object(server, "get_http_request", return_value=request), \
             patch.object(server, "peer_pid", return_value=50), \
             patch.object(server, "resolve_caller", return_value=unknown):
            spawned = {}
            for session in (first, second):
                set_token(self.daemon.token(session.codex_thread_id))
                entry = await server.spawn_subagent("shell", leaf_worker=False, task="task", cwd=str(self.root))
                spawned[session.session_id] = entry["session_id"]
            for session in (second, first):
                set_token(self.daemon.token(session.codex_thread_id))
                mine = await server.list_active_sessions(mine=True)
                self.assertEqual([row["session_id"] for row in mine["active_sessions"]],
                                 [spawned[session.session_id]])
            for header in (None, "invalid", ""):
                set_token(header)
                self.assertIsNone(await server._spawn_caller())
                with self.assertRaisesRegex(ValueError, "身份不可用"):
                    await server.list_active_sessions(mine=True)
            set_token(self.daemon.token(first.codex_thread_id))
            self.hub.revoke_mcp_caller_token(first.session_id)
            self.assertEqual((await server._mcp_caller())["auth_error"], "invalid_or_revoked_token")

    async def test_mcp_token_requires_enabled_hub_url_and_unused_header(self):
        disabled = await self.spawn(disabled_mcp_servers=["agent-hub"])
        config = self.daemon.params("thread/start", disabled.codex_thread_id)["config"]
        self.assertEqual(config["mcp_servers"]["agent-hub"], {"enabled": False})
        self.daemon.config["mcp_servers"]["agent-hub"]["url"] = "https://example.invalid/mcp"
        external = await self.spawn()
        self.assertNotIn("mcp_servers", self.daemon.params("thread/start", external.codex_thread_id)["config"])
        self.assertFalse(self.hub._mcp_caller_tokens)
        self.daemon.config["mcp_servers"]["agent-hub"] = {
            "url": "http://127.0.0.1:4444/mcp", "http_headers": {MCP_CALLER_TOKEN_HEADER.lower(): "existing"},
        }
        with self.assertRaisesRegex(ValueError, "拒绝覆盖"):
            await self.spawn()
        self.assertFalse(self.hub._mcp_caller_tokens)

    @staticmethod
    def append(path, kind, **payload):
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": kind, "payload": payload}) + "\n")

    async def test_rollout_claim_waits_for_matching_meta_and_tracks_correct_approval_call(self):
        first, second = await self.spawn(task="first"), await self.spawn(task="second")
        blank = await self.spawn()
        second_path = self.daemon.paths[second.codex_thread_id]
        first_path = self.daemon.paths[first.codex_thread_id]
        blank_path = self.daemon.paths[blank.codex_thread_id]
        guardian = self.root / "rollout-review.jsonl"
        self.append(guardian, "session_meta", id=blank.codex_thread_id, thread_source="guardian_review")
        self.append(second_path, "session_meta", id=second.codex_thread_id)
        first_path.touch()
        self.assertIsNone(await self.hub._claim_conversation(first, [second_path, guardian, first_path]))
        self.assertIsNone(await self.hub._claim_conversation(blank, [guardian, second_path]))
        await self.until(lambda: second.transcript_path == second_path)
        self.assertIsNone(first.transcript_path)
        self.assertIsNone(blank.transcript_path)
        for session, path in ((first, first_path), (blank, blank_path)):
            self.append(path, "session_meta", id=session.codex_thread_id)
            self.append(path, "response_item", type="function_call", name="exec_command",
                        call_id=f"call-{session.codex_thread_id}", arguments='{"cmd":"git status"}')
        await self.until(lambda: first.transcript_path == first_path and blank.transcript_path == blank_path)
        await self.until(lambda: getattr(first, "_review_tool_log", None) and
                         getattr(blank, "_review_tool_log", None))
        for session in (first, blank):
            call = self.hub._review_tool_call(session)
            self.assertEqual(call["call_id"], f"call-{session.codex_thread_id}")
            self.assertEqual(session.conversation_ref["session_id"], session.codex_thread_id)

    async def test_legacy_same_cwd_requires_complete_user_marker(self):
        self.hub._codex_daemon_factory = None
        first, second = await self.spawn(task="first"), await self.spawn(task="second")
        blank = await self.spawn()
        one, two = self.root / "rollout-1.jsonl", self.root / "rollout-2.jsonl"
        self.append(two, "session_meta", id="legacy-2", cwd=str(self.root))
        self.append(one, "session_meta", id="legacy-1", cwd=str(self.root))
        self.append(two, "response_item", type="message", role="assistant", content=[
            {"text": self.hub._task_with_session_marker(first.session_id, "untrusted marker")}])
        partial = json.dumps({"type": "event_msg", "payload": {"type": "user_message",
            "message": self.hub._task_with_session_marker(second.session_id, "second")}})
        with two.open("a", encoding="utf-8") as stream:
            stream.write(partial)
        for session in (first, second, blank):
            self.assertIsNone(await self.hub._claim_conversation(session, [two, one]))
        with two.open("a", encoding="utf-8") as stream:
            stream.write("\n")
        self.append(one, "event_msg", type="user_message",
                    message=self.hub._task_with_session_marker(first.session_id, "first"))
        self.assertEqual(await self.hub._claim_conversation(first, [two, one]), one)
        self.assertEqual(await self.hub._claim_conversation(second, [two, one]), two)
        self.assertIsNone(await self.hub._claim_conversation(blank, [two, one]))


if __name__ == "__main__":
    unittest.main()
