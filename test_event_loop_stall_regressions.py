"""Regression tests for the event-loop stall fixes (P1a DPAPI cache + P1b WaitInbox).

* Reviewer/RoutingCritic secret stores cache the DPAPI-decrypted payload keyed on the exact raw
  file bytes, so polling `/api/sessions` no longer runs `CryptUnprotectData` per live session.
* WaitInbox sets WAL once in `_init_db`, serves its hot lookups from the covering
  `idx_wait_handles_lookup` index, and runs every SQLite call off the asyncio event loop while
  keeping the live `request_check` callback on the loop thread.
"""
import asyncio
import base64
import importlib
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import approval_reviewer_secrets
import routing_critic_secrets
from approval_reviewer_secrets import ReviewerSecretStore
from routing_critic_secrets import RoutingCriticSecretStore
import wait_inbox
from wait_inbox import WaitInbox


# --------------------------------------------------------------------------- P1a: DPAPI cache

def _fake_dpapi(data: bytes, protect: bool = False) -> bytes:
    """Reversible stand-in for Windows DPAPI: same round-trip shape, no LSASS RPC."""
    if protect:
        return b"sealed:" + base64.b64encode(data)
    if not data.startswith(b"sealed:"):
        raise ValueError("ciphertext is not sealed by the fixture")
    return base64.b64decode(data[len(b"sealed:"):])


class _SecretCacheContract:
    """Shared byte-keyed cache contract for ReviewerSecretStore and RoutingCriticSecretStore."""

    module = None
    store_cls = None

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = self.store_cls(temporary.name)
        self.base_url = "https://reviewer.example.invalid/v1"
        self.config = SimpleNamespace(base_url=self.base_url, api_key_env="EVENT_LOOP_STALLS_TEST_KEY")
        env = patch.dict(os.environ, {"EVENT_LOOP_STALLS_TEST_KEY": ""})
        env.start()
        self.addCleanup(env.stop)
        storage = patch.object(self.module, "storage_supported", return_value=True)
        storage.start()
        self.addCleanup(storage.stop)
        self.dpapi = patch.object(self.module, "_dpapi", side_effect=_fake_dpapi)
        self.dpapi_mock = self.dpapi.start()
        self.addCleanup(self.dpapi.stop)
        self.key = "fake-secret-key-a1b2c3"

    def test_repeated_reads_decrypt_exactly_once_while_file_bytes_are_unchanged(self):
        self.store.save_key(self.base_url, self.key)
        self.assertEqual(self.dpapi_mock.call_count, 1)  # the protect call from save_key only
        key, state = self.store.resolve_key(self.config)
        self.assertEqual(key, self.key)
        self.assertEqual(state["active_key_source"], "saved")
        self.assertEqual(self.dpapi_mock.call_count, 2)  # one unprotect call
        for _ in range(10):
            self.assertEqual(self.store.resolve_key(self.config)[0], self.key)
            self.assertEqual(self.store.saved_key_value(), self.key)
            self.assertEqual(self.store.status(self.config)["saved_key_hint"], "...b2c3")
        self.assertEqual(self.dpapi_mock.call_count, 2)

    def test_same_length_external_rewrite_is_not_served_from_cache(self):
        self.store.save_key(self.base_url, self.key)
        self.assertEqual(self.store.resolve_key(self.config)[0], self.key)
        calls = self.dpapi_mock.call_count
        raw = self.store.path.read_bytes()
        tampered = raw.replace(b"reviewer.example.invalid", b"attacker.example.invalid")
        self.assertNotEqual(tampered, raw)
        self.assertEqual(len(tampered), len(raw))  # same size, written without any sleep
        self.store.path.write_bytes(tampered)

        key, state = self.store.resolve_key(self.config)

        self.assertEqual(self.dpapi_mock.call_count, calls + 1)
        self.assertEqual(key, "")
        self.assertTrue(state["saved_key_endpoint_mismatch"])

    def test_save_key_replaces_the_cached_secret(self):
        self.store.save_key(self.base_url, self.key)
        self.assertEqual(self.store.resolve_key(self.config)[0], self.key)
        self.store.save_key(self.base_url, "rotated-secret-key-9999")
        key, _ = self.store.resolve_key(self.config)
        self.assertEqual(key, "rotated-secret-key-9999")

    def test_clear_key_drops_the_cached_secret(self):
        self.store.save_key(self.base_url, self.key)
        self.assertEqual(self.store.resolve_key(self.config)[0], self.key)
        self.store.clear_key()
        key, state = self.store.resolve_key(self.config)
        self.assertEqual(key, "")
        self.assertFalse(state["has_saved_key"])
        self.assertEqual(state["active_key_source"], "none")
        self.assertEqual(self.store.saved_key_value(), "")

    def test_restore_invalidates_the_cache_for_bytes_and_for_none(self):
        self.store.save_key(self.base_url, self.key)
        snapshot = self.store.snapshot()
        self.store.save_key(self.base_url, "second-secret-key-8888")
        self.assertEqual(self.store.resolve_key(self.config)[0], "second-secret-key-8888")
        self.store.restore(snapshot)
        self.assertEqual(self.store.resolve_key(self.config)[0], self.key)
        self.store.restore(None)
        self.assertEqual(self.store.resolve_key(self.config)[0], "")

    def test_delete_and_transient_read_errors_never_serve_a_stale_key(self):
        self.store.save_key(self.base_url, self.key)
        self.assertEqual(self.store.resolve_key(self.config)[0], self.key)
        calls = self.dpapi_mock.call_count
        with patch.object(Path, "read_bytes", side_effect=OSError("fixture")):
            key, state = self.store.resolve_key(self.config)
            self.assertEqual(self.store.saved_key_value(), "")
        self.assertEqual(key, "")
        self.assertTrue(state["saved_key_unreadable"])
        self.assertEqual(self.dpapi_mock.call_count, calls)
        # An error is never cached: the intact file decrypts again on the next call.
        self.assertEqual(self.store.resolve_key(self.config)[0], self.key)
        self.assertEqual(self.dpapi_mock.call_count, calls + 1)
        # Deletion drops the cache too.
        self.store.path.unlink()
        key, state = self.store.resolve_key(self.config)
        self.assertEqual(key, "")
        self.assertFalse(state["has_saved_key"])
        self.assertEqual(self.store.saved_key_value(), "")

    def test_corrupt_bytes_are_not_cached_and_recovery_decrypts_again(self):
        self.store.save_key(self.base_url, self.key)
        good = self.store.path.read_bytes()
        self.assertEqual(self.store.resolve_key(self.config)[0], self.key)
        calls = self.dpapi_mock.call_count
        self.store.path.write_bytes(b"not json at all")
        key, state = self.store.resolve_key(self.config)
        self.assertEqual(key, "")
        self.assertTrue(state["saved_key_unreadable"])
        self.assertEqual(self.dpapi_mock.call_count, calls)  # parse failed before DPAPI
        self.store.path.write_bytes(good)
        self.assertEqual(self.store.resolve_key(self.config)[0], self.key)
        self.assertEqual(self.dpapi_mock.call_count, calls + 1)


class ReviewerSecretCacheTests(_SecretCacheContract, unittest.TestCase):
    module = approval_reviewer_secrets
    store_cls = ReviewerSecretStore


class RoutingCriticSecretCacheTests(_SecretCacheContract, unittest.TestCase):
    module = routing_critic_secrets
    store_cls = RoutingCriticSecretStore


# ------------------------------------------------------------------------- P1b: WaitInbox

class WaitInboxEventLoopStallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db_path = Path(temporary.name) / "wait_inbox.db"
        self.inbox = WaitInbox(self.db_path)
        self.addAsyncCleanup(self.inbox.close)

    @staticmethod
    def _traced_connect():
        statements = []
        real_connect = sqlite3.connect

        def connect(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            connection.set_trace_callback(statements.append)
            return connection

        return statements, connect

    async def test_wal_is_set_once_in_init_db_and_not_on_later_connections(self):
        connection = sqlite3.connect(str(self.db_path))
        try:
            self.assertEqual(str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
        finally:
            connection.close()

        statements, connect = self._traced_connect()
        with patch.object(wait_inbox.sqlite3, "connect", side_effect=connect):
            connection = self.inbox._connect()
            try:
                connection.execute("SELECT 1").fetchone()
            finally:
                connection.close()
        self.assertTrue(statements)
        self.assertFalse([s for s in statements if "journal_mode" in s.lower()], statements)
        self.assertTrue([s for s in statements if "synchronous" in s.lower()], statements)

    async def test_lookup_queries_are_covered_by_idx_wait_handles_lookup(self):
        connection = sqlite3.connect(str(self.db_path))
        try:
            def plan(sql):
                return " ".join(str(row[3]) for row in connection.execute("EXPLAIN QUERY PLAN " + sql))

            publish_plan = plan(
                "SELECT handle,session_ids_json,state,mode FROM wait_handles"
                " WHERE state IN ('waiting','ask')"
            )
            for_sessions_plan = plan(
                "SELECT handle, session_ids_json FROM wait_handles"
                " WHERE state != 'closed' ORDER BY created_at DESC"
            )
            rearm_plan = plan(
                "SELECT handle,session_ids_json FROM wait_handles WHERE state != 'closed'"
            )
        finally:
            connection.close()
        for name, text in (
            ("publish_event", publish_plan),
            ("for_sessions", for_sessions_plan),
            ("rearm_session_turn", rearm_plan),
        ):
            self.assertIn("COVERING INDEX idx_wait_handles_lookup", text, name)

    async def test_for_sessions_reads_only_small_columns_among_large_done_rows(self):
        target = await self.inbox.create(["s-target"], {"s-target": "t1"})
        await self.inbox.create(["s-bulk"], {"s-bulk": "t1"})
        await self.inbox.publish_event({
            "type": "turn_completed", "session_id": "s-bulk", "turn_id": "t1", "content": "x" * 200_000,
        })

        statements, connect = self._traced_connect()
        with patch.object(wait_inbox.sqlite3, "connect", side_effect=connect):
            found = await self.inbox.for_sessions(["s-target"])

        self.assertIsNotNone(found)
        self.assertEqual(found["handle"], target["wait_handle"])
        self.assertEqual(found["state"], "waiting")
        self.assertIsNone(found["result"])
        selects = [s for s in statements if "wait_handles" in s and "select" in s.lower()]
        small = [
            s for s in selects
            if "handle, session_ids_json" in s and "result_json" not in s
        ]
        self.assertTrue(small, selects)
        self.assertIsNone(await self.inbox.for_sessions(["s-missing"]))

    async def test_sqlite_runs_off_the_event_loop_while_request_check_stays_on_it(self):
        loop_thread = threading.get_ident()
        connect_threads = []
        check_threads = []
        original_connect = self.inbox._connect

        def recording_connect():
            connect_threads.append(threading.get_ident())
            return original_connect()

        self.inbox.set_request_check(
            lambda session_id, request_id: (check_threads.append(threading.get_ident()) or True)
        )
        with patch.object(self.inbox, "_connect", side_effect=recording_connect):
            created = await self.inbox.create(["s1"], {"s1": "t1"})
            handle = created["wait_handle"]
            await self.inbox.publish_event({
                "type": "approval_request", "session_id": "s1", "request_id": "req-1",
            })
            result = await self.inbox.wait(handle, timeout=0.5)

        self.assertEqual(result["state"], "ask")
        self.assertEqual(result["requests"][0]["request_id"], "req-1")
        self.assertTrue(connect_threads)
        self.assertNotIn(loop_thread, connect_threads)
        self.assertTrue(check_threads)
        self.assertEqual(set(check_threads), {loop_thread})

    async def test_slow_sqlite_connections_do_not_freeze_the_event_loop(self):
        created = await self.inbox.create(["s1"], {"s1": "t1"})
        handle = created["wait_handle"]
        original_connect = self.inbox._connect

        def slow_connect():
            time.sleep(0.15)
            return original_connect()

        ticks = 0
        running = True

        async def heartbeat():
            nonlocal ticks
            while running:
                ticks += 1
                await asyncio.sleep(0.01)

        beat = asyncio.create_task(heartbeat())
        try:
            with patch.object(self.inbox, "_connect", side_effect=slow_connect):
                await self.inbox.publish_event({
                    "type": "turn_completed", "session_id": "s1", "turn_id": "t1", "content": "done",
                })
                result = await self.inbox.wait(handle, timeout=0.5)
        finally:
            running = False
            await beat
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["final_response"], "done")
        # Every SQLite connection here stalls 150 ms; if any of them ran on the event loop the
        # 10 ms heartbeat would starve and tick at most a couple of times.
        self.assertGreaterEqual(ticks, 15)

    async def test_b1_nested_turn_complete_before_begin_new_turn_never_poisons_turn_2(self):
        import json as _json
        from fake_terminal_core import FakeTerminal
        from session_manager import AgentSession, HubSessionManager

        with tempfile.TemporaryDirectory(prefix="b1-fifo-") as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            work = root / "work"
            work.mkdir()
            profiles = data / "agent_profiles.json"
            profiles.write_text(_json.dumps({"concurrency": {"engines": {"claude": 1}}}), encoding="utf-8")
            with patch.object(HubSessionManager, "_initial_discovery", lambda hub: hub._discovery_ready.set()):
                hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=data)
            hub.core = FakeTerminal()
            await hub.start()
            try:
                sess = AgentSession("s-b1", "claude", "claude", "tui", "B1", str(work), "unused", [], core=hub.core)
                sess.engine = "claude"
                sess.status = "running"
                sess.turn_open = True
                sess._loop = asyncio.get_running_loop()
                hub.core.spawn(sess.session_id, ["fixture"])
                hub.sessions[sess.session_id] = sess

                created = await hub.wait_inbox.create([sess.session_id], {sess.session_id: sess.turn_id})
                handle = created["wait_handle"]
                old_turn_id = sess.turn_id

                # Adjacent-row order from Claude/OMP watchers: nested logical write emits TurnComplete
                # ("OLD"), immediately followed by synchronous begin_new_turn -> rearm_session_turn.
                await hub.record_telemetry(
                    sess.session_id,
                    {"hook_event": "TurnComplete", "final_assistant_text": "OLD"},
                )
                hub.begin_new_turn(sess, status="running")
                await asyncio.sleep(0.05)

                poll_waiting = await hub.wait_inbox.wait(handle, timeout=0.1)
                self.assertEqual(poll_waiting["state"], "waiting")

                # Defense-in-depth: a late/stale turn_completed for T1 is dropped once handle is on T2.
                await hub.wait_inbox.publish_event({
                    "type": "turn_completed",
                    "session_id": sess.session_id,
                    "turn_id": old_turn_id,
                    "content": "OLD_LATE",
                })
                self.assertEqual((await hub.wait_inbox.wait(handle, timeout=0.1))["state"], "waiting")

                # Turn 2 completes cleanly with "NEW".
                await hub.record_telemetry(
                    sess.session_id,
                    {"hook_event": "TurnComplete", "final_assistant_text": "NEW"},
                )
                poll_done = await hub.wait_inbox.wait(handle, timeout=0.5)
                self.assertEqual(poll_done["state"], "done")
                self.assertEqual(poll_done["final_response"], "NEW")
            finally:
                await hub.archive_all_sessions_on_shutdown()

    async def test_b2_single_session_snapshot_rearm_never_overwrites_handle_with_old_done(self):
        # Window 1: re-arm arrives while _snapshot yields between _next_event and atomic store.
        created = await self.inbox.create(["a"], {"a": "T1"})
        handle = created["wait_handle"]
        await self.inbox.publish_event({
            "type": "turn_completed", "session_id": "a", "turn_id": "T1", "content": "OLD",
        })
        orig_next_event = self.inbox._next_event
        paused = asyncio.Event()
        resume = asyncio.Event()

        async def pausing_next_event(h, *args, **kwargs):
            event = await orig_next_event(h, *args, **kwargs)
            if event and (event.get("_deferred_turn_completed") or event.get("type") == "turn_completed"):
                paused.set()
                await resume.wait()
            return event

        with patch.object(self.inbox, "_next_event", side_effect=pausing_next_event):
            snap = asyncio.create_task(self.inbox._snapshot(handle))
            await asyncio.wait_for(paused.wait(), 2.0)
            self.inbox.rearm_session_turn("a", "T2")
            resume.set()
            snap_result = await asyncio.wait_for(snap, 2.0)

        self.assertEqual(snap_result["state"], "waiting")
        row = self.inbox._row(handle)
        self.assertEqual(row["state"], "waiting")
        self.assertEqual(row["turn_ids"], {"a": "T2"})
        self.assertIsNone(row["result"])
        await self.inbox.publish_event({
            "type": "turn_completed", "session_id": "a", "turn_id": "T2", "content": "NEW",
        })
        done = await self.inbox.wait(handle, timeout=0.2)
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["final_response"], "NEW")

        # Window 2: block inside atomic _consume_and_store_turn_completed on a threading.Event,
        # re-arm to T3 while paused, release -> FIFO orders re-arm AFTER the write and leaves
        # handle waiting on T3.
        await self.inbox.update_turn(handle, "a", "T2B")
        await self.inbox.publish_event({
            "type": "turn_completed", "session_id": "a", "turn_id": "T2B", "content": "OLD_2",
        })
        orig_atomic = self.inbox._consume_and_store_turn_completed
        entered = threading.Event()
        release = threading.Event()

        def blocking_atomic(*args, **kwargs):
            entered.set()
            release.wait(timeout=5.0)
            return orig_atomic(*args, **kwargs)

        with patch.object(self.inbox, "_consume_and_store_turn_completed", side_effect=blocking_atomic):
            snap2 = asyncio.create_task(self.inbox._snapshot(handle))
            await asyncio.to_thread(entered.wait, 2.0)
            t0 = time.monotonic()
            self.inbox.rearm_session_turn("a", "T3")
            rearm_elapsed = time.monotonic() - t0
            release.set()
            await asyncio.wait_for(snap2, 2.0)

        self.assertLess(rearm_elapsed, 0.1, "rearm_session_turn must not block the event loop")
        row2 = self.inbox._row(handle)
        self.assertEqual(row2["state"], "waiting")
        self.assertEqual(row2["turn_ids"], {"a": "T3"})
        self.assertIsNone(row2["result"])
        self.assertEqual((await self.inbox.wait(handle, timeout=0.1))["state"], "waiting")
        await self.inbox.publish_event({
            "type": "turn_completed", "session_id": "a", "turn_id": "T3", "content": "NEW_3",
        })
        done3 = await self.inbox.wait(handle, timeout=0.2)
        self.assertEqual(done3["state"], "done")
        self.assertEqual(done3["final_response"], "NEW_3")

    async def test_b3_concurrent_group_update_turn_preserves_all_members(self):
        members = ["m1", "m2", "m3", "m4"]
        handle = (await self.inbox.create(members, {m: "old" for m in members}))["wait_handle"]
        for round_idx in range(5):
            tag = f"new-{round_idx}"
            await asyncio.gather(*(self.inbox.update_turn(handle, m, tag) for m in members))
            self.assertEqual(self.inbox.turn_ids_for(handle), {m: tag for m in members})

    async def test_b3_fifo_order_update_turn_then_rearm_never_moves_backward(self):
        handle = (await self.inbox.create(["a"], {"a": "T1"}))["wait_handle"]
        original_connect = self.inbox._connect
        entered = threading.Event()
        release = threading.Event()
        gate_used = False

        def gated_connect():
            nonlocal gate_used
            if not gate_used:
                gate_used = True
                entered.set()
                release.wait(timeout=5.0)
            return original_connect()

        with patch.object(self.inbox, "_connect", side_effect=gated_connect):
            earlier = asyncio.create_task(self.inbox.update_turn(handle, "a", "T2"))
            await asyncio.to_thread(entered.wait, 2.0)
            t0 = time.monotonic()
            self.inbox.rearm_session_turn("a", "T3")
            elapsed = time.monotonic() - t0
            release.set()
            await asyncio.wait_for(earlier, 2.0)

        self.assertLess(elapsed, 0.1, "rearm_session_turn must enqueue without blocking")
        self.assertEqual(self.inbox.turn_ids_for(handle), {"a": "T3"})
        self.assertEqual(await self.inbox.turn_ids_for_async(handle), {"a": "T3"})

    async def test_b3_concurrent_publish_stress_has_zero_lock_errors(self):
        handles = [
            (await self.inbox.create([f"s-{idx % 4}"], {f"s-{idx % 4}": "t1"}))["wait_handle"]
            for idx in range(4)
        ]
        events = [
            {
                "type": "delivery_failed",
                "session_id": f"s-{idx % 4}",
                "seq": f"seq-{idx}",
                "result_id": f"undelivered:s-{idx % 4}:seq-{idx}",
                "data": {"message_id": f"msg-{idx}", "reason": "write_failed"},
            }
            for idx in range(48)
        ]
        await asyncio.gather(*(self.inbox.publish_event(ev) for ev in events))
        total = 0
        for h in handles:
            taken = await self.inbox._take_events(h, "delivery_failed")
            total += len(taken)
        self.assertEqual(total, 48)

    async def test_r2_1_any_settled_sibling_rearm_preserves_finished_worker_result(self):
        # 1. Normal ordering: b completes, sibling a is re-armed -> poll still returns b's done.
        created = await self.inbox.create(["a", "b"], {"a": "ta1", "b": "tb1"}, mode="any_settled")
        handle = created["wait_handle"]
        await self.inbox.publish_event({
            "type": "turn_completed", "session_id": "b", "turn_id": "tb1", "content": "B_RESULT",
        })
        await self.inbox.update_turn(handle, "a", "ta2")
        done = await self.inbox.wait(handle, timeout=0.2)
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["final_response"], "B_RESULT")
        self.assertEqual(done["results"][0]["session_id"], "b")

        # 2. Forced interleaving: poll inspects b's turn_completed, sibling a is re-armed right
        # before the atomic consume+store transaction runs -> poll STILL returns b's done.
        created2 = await self.inbox.create(["a", "b"], {"a": "ta1", "b": "tb1"}, mode="any_settled")
        handle2 = created2["wait_handle"]
        await self.inbox.publish_event({
            "type": "turn_completed", "session_id": "b", "turn_id": "tb1", "content": "B_INTERLEAVED",
        })
        orig_next_event = self.inbox._next_event
        paused = asyncio.Event()
        resume = asyncio.Event()

        async def pausing_next_event(h, *args, **kwargs):
            event = await orig_next_event(h, *args, **kwargs)
            if event and event.get("_deferred_turn_completed"):
                paused.set()
                await resume.wait()
            return event

        with patch.object(self.inbox, "_next_event", side_effect=pausing_next_event):
            poll = asyncio.create_task(self.inbox.wait(handle2, timeout=0.5))
            await asyncio.wait_for(paused.wait(), 2.0)
            await self.inbox.update_turn(handle2, "a", "ta2")
            resume.set()
            done2 = await asyncio.wait_for(poll, 2.0)

        self.assertEqual(done2["state"], "done")
        self.assertEqual(done2["final_response"], "B_INTERLEAVED")
        self.assertEqual(done2["results"][0]["session_id"], "b")
        # Stored durably on the handle for subsequent replay too.
        replay = await self.inbox.wait(handle2, timeout=0.2)
        self.assertEqual(replay["state"], "done")
        self.assertEqual(replay["final_response"], "B_INTERLEAVED")

    async def test_r2_1_any_settled_cancelled_poll_mid_flight_preserves_result(self):
        # Subcase 1: poll is cancelled between peeking b's event and running the atomic store.
        created1 = await self.inbox.create(["a", "b"], {"a": "ta1", "b": "tb1"}, mode="any_settled")
        handle1 = created1["wait_handle"]
        await self.inbox.publish_event({
            "type": "turn_completed", "session_id": "b", "turn_id": "tb1", "content": "B_CANCEL_BEFORE",
        })
        orig_next_event = self.inbox._next_event
        paused = asyncio.Event()

        async def pausing_next_event(h, *args, **kwargs):
            event = await orig_next_event(h, *args, **kwargs)
            if event and event.get("_deferred_turn_completed"):
                paused.set()
                await asyncio.Event().wait()
            return event

        with patch.object(self.inbox, "_next_event", side_effect=pausing_next_event):
            poll1 = asyncio.create_task(self.inbox.wait(handle1, timeout=1.0))
            await asyncio.wait_for(paused.wait(), 2.0)
            poll1.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await poll1

        recovered1 = await self.inbox.wait(handle1, timeout=0.2)
        self.assertEqual(recovered1["state"], "done")
        self.assertEqual(recovered1["final_response"], "B_CANCEL_BEFORE")

        # Subcase 2: poll is cancelled while the atomic consume+store is running on the DB worker.
        created2 = await self.inbox.create(["a", "b"], {"a": "ta1", "b": "tb1"}, mode="any_settled")
        handle2 = created2["wait_handle"]
        await self.inbox.publish_event({
            "type": "turn_completed", "session_id": "b", "turn_id": "tb1", "content": "B_CANCEL_DURING",
        })
        orig_atomic = self.inbox._consume_and_store_turn_completed
        entered = threading.Event()
        release = threading.Event()

        def blocking_atomic(*args, **kwargs):
            entered.set()
            release.wait(timeout=5.0)
            return orig_atomic(*args, **kwargs)

        with patch.object(self.inbox, "_consume_and_store_turn_completed", side_effect=blocking_atomic):
            poll2 = asyncio.create_task(self.inbox.wait(handle2, timeout=1.0))
            await asyncio.to_thread(entered.wait, 2.0)
            poll2.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await poll2
            release.set()

        recovered2 = await self.inbox.wait(handle2, timeout=0.2)
        self.assertEqual(recovered2["state"], "done")
        self.assertEqual(recovered2["final_response"], "B_CANCEL_DURING")

    async def test_r2_1_cancelled_publish_event_while_db_blocked_still_lands_and_wakes(self):
        created = await self.inbox.create(["a", "b"], {"a": "ta1", "b": "tb1"}, mode="any_settled")
        handle = created["wait_handle"]
        waiter = asyncio.create_task(self.inbox.wait(handle, timeout=2.0))
        await asyncio.sleep(0.05)

        entered = threading.Event()
        release = threading.Event()

        def hold_worker():
            entered.set()
            release.wait(timeout=5.0)

        self.inbox._submit(hold_worker)
        await asyncio.to_thread(entered.wait, 2.0)

        pub = asyncio.create_task(self.inbox.publish_event({
            "type": "turn_completed", "session_id": "b", "turn_id": "tb1", "content": "B_SHIELDED",
        }))
        await asyncio.sleep(0.02)
        pub.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pub

        release.set()
        done = await asyncio.wait_for(waiter, 2.0)
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["final_response"], "B_SHIELDED")
        replay = await self.inbox.wait(handle, timeout=0.2)
        self.assertEqual(replay["state"], "done")
        self.assertEqual(replay["final_response"], "B_SHIELDED")

    async def test_nb1_planned_close_during_initial_wait_db_read_still_returns_restarting(self):
        created = await self.inbox.create(["a"], {"a": "ta1"})
        handle = created["wait_handle"]
        orig_row_sync = self.inbox._row_sync
        entered = threading.Event()
        release = threading.Event()
        blocked_once = False

        def blocking_row_sync(h):
            nonlocal blocked_once
            if not blocked_once:
                blocked_once = True
                entered.set()
                release.wait(timeout=5.0)
            return orig_row_sync(h)

        with patch.object(self.inbox, "_row_sync", side_effect=blocking_row_sync):
            waiter = asyncio.create_task(self.inbox.wait(handle, timeout=2.0))
            await asyncio.to_thread(entered.wait, 2.0)
            closing = asyncio.create_task(self.inbox.close(planned=True))
            await asyncio.sleep(0.02)
            release.set()
            await asyncio.wait_for(closing, 2.0)
            result = await asyncio.wait_for(waiter, 2.0)

        self.assertEqual(result["state"], "waiting")
        self.assertTrue(result.get("hub_restarting"))
        self.assertEqual((await self.inbox.wait(handle, timeout=0.1))["state"], "waiting")

    async def test_r2_2_mcp_tools_do_not_freeze_event_loop_when_wait_inbox_db_is_held(self):
        already_loaded = "server" in sys.modules
        with patch.dict(os.environ, {"HUB_DATA_DIR": str(self.db_path.parent)}), \
             patch("session_manager.HubSessionManager"):
            server = importlib.import_module("server")
        if not already_loaded:
            self.addCleanup(lambda: sys.modules.pop("server", None))

        created = await self.inbox.create(["s1"], {"s1": "t1"})
        handle = created["wait_handle"]
        sess = SimpleNamespace(
            session_id="s1",
            turn_id="t1",
            effective_model="m",
            profile_snapshot={},
            to_dict=lambda: {
                "session_id": "s1",
                "title": "Worker 1",
                "profile_id": "omp",
                "engine": "omp",
                "status": "completed",
                "current_activity": "",
                "step_count": 1,
                "final_response": "done-1",
                "cwd": str(self.db_path.parent),
                "created_at": 1.0,
                "last_output_at": 2.0,
            },
        )
        fake_hub = SimpleNamespace(
            wait_inbox=self.inbox,
            sessions={"s1": sess},
            queued_launches={},
            _launching_queued={},
            global_seq=1,
            data_dir=self.db_path.parent,
            may_have_routing_reviews=False,
            model_display_name=lambda engine, model: model or "",
            parent_pending_interaction=lambda s: None,
            get_routing_review_projections_bulk=AsyncMock(return_value={}),
            get_subagent_final_response=AsyncMock(return_value={"final_response": "done-1"}),
            close_session=AsyncMock(),
            db=SimpleNamespace(
                list_persisted_sessions=AsyncMock(return_value=[]),
                get_session_record=AsyncMock(return_value=None),
            ),
        )

        async def run_under_held_worker(coro):
            entered = threading.Event()
            release = threading.Event()

            def hold():
                entered.set()
                release.wait(timeout=5.0)

            self.inbox._submit(hold)
            await asyncio.to_thread(entered.wait, 2.0)
            ticks = 0
            running = True

            async def timer():
                nonlocal ticks
                while running:
                    ticks += 1
                    await asyncio.sleep(0.01)

            tick_task = asyncio.create_task(timer())
            try:
                call_task = asyncio.create_task(coro)
                await asyncio.sleep(0.15)
                ticks_while_held = ticks
                self.assertFalse(call_task.done(), "tool should still be waiting on the held DB worker")
                release.set()
                result = await asyncio.wait_for(call_task, 2.0)
            finally:
                running = False
                await tick_task
            self.assertGreaterEqual(ticks_while_held, 5)
            return result

        with patch.object(server, "hub", fake_hub), patch("cwd_git_status.collect_git_status", new=AsyncMock(return_value={})):
            listed = await run_under_held_worker(server.list_active_sessions(wait_handle=handle))
            self.assertEqual([s["session_id"] for s in listed["active_sessions"]], ["s1"])
            collected = await run_under_held_worker(server.collect_and_terminate(wait_handle=handle))
            self.assertEqual([c["session_id"] for c in collected["collected"]], ["s1"])
            self.assertEqual(collected["collected"][0]["final_response"], "done-1")


if __name__ == "__main__":
    unittest.main()