"""Engine and model-group concurrency: admission, the waiting queue, and their surfaces.

Every test drives the real `create_session`/`record_worker_event`/queue code; only `start_pty`
(no real CLI process) and the background watchers (closed instead of scheduled) are stubbed.
"""
import asyncio
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from concurrency_policy import CapacityError, ConcurrencyConfig
from session_manager import (AgentSession, HubSessionManager, QueuedLaunch,
                             extract_model_group)

DISCOVERY = {
    "engines": {
        "codex": {
            "engine": "codex", "name": "Codex", "installed": True, "binary": "codex",
            "available_models": ["zenmux/gpt-5", "zenmux/gpt-4", "direct/gpt-x", "plain-gpt"],
            "default_model": "zenmux/gpt-5",
            "available_thinking_levels": ["low", "high"],
        },
        "claude": {
            "engine": "claude", "name": "Claude Code", "installed": True, "binary": "claude",
            "available_models": ["sonnet"], "default_model": "sonnet",
            "available_thinking_levels": ["low", "high"],
        },
    }
}

PROFILES = {
    "profiles": {
        "codex-a": {"name": "Codex A", "engine": "codex", "enabled": True, "kind": "tui",
                    "command": "unused", "args": [], "default_model": "zenmux/gpt-5"},
        "codex-b": {"name": "Codex B", "engine": "codex", "enabled": True, "kind": "tui",
                    "command": "unused", "args": [], "default_model": "zenmux/gpt-4"},
        "codex-c": {"name": "Codex C", "engine": "codex", "enabled": True, "kind": "tui",
                    "command": "unused", "args": [], "default_model": "direct/gpt-x"},
        "codex-plain": {"name": "Codex Plain", "engine": "codex", "enabled": True, "kind": "tui",
                        "command": "unused", "args": [], "default_model": "plain-gpt"},
        "claude": {"name": "Claude", "engine": "claude", "enabled": True, "kind": "tui",
                   "command": "unused", "args": [], "default_model": "sonnet"},
    },
    "concurrency": {"default": None, "engines": {}, "model_groups": {}, "max_queue": 200,
                    "queue_timeout_sec": 0},
}


def _test_schedule(hub, coroutine):
    """Keeps the queue's own side-effects (DB rows, handle mirrors) and closes the watchers."""
    name = getattr(getattr(coroutine, "cr_code", None), "co_name", "")
    if name in ("_finish_cancelled", "_mirror"):
        task = asyncio.get_running_loop().create_task(coroutine)
        getattr(hub, "_test_extra_tasks", []).append(task)
        return task
    coroutine.close()
    return None


class _ConcurrencyCase(unittest.IsolatedAsyncioTestCase):
    """A hub on a temp data dir, with PTY spawning and background watchers stubbed out."""

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.root = Path(tempfile.mkdtemp(prefix="hub-concurrency-"))
        self.profiles = self.root / "agent_profiles.json"
        self.profiles.write_text(json.dumps(PROFILES, ensure_ascii=False), encoding="utf-8")
        self.extra_tasks = []
        self.start_pty = patch.object(AgentSession, "start_pty")
        self.start_pty.start()
        self.schedule_patch = patch.object(HubSessionManager, "_schedule", _test_schedule)
        self.schedule_patch.start()
        with patch.object(HubSessionManager, "_initial_discovery",
                          lambda hub: hub._discovery_ready.set()):
            self.hub = HubSessionManager(self.profiles, base_dir=Path(__file__).parent,
                                         data_dir=self.root)
        from fake_terminal_core import FakeTerminal
        self.hub.core = FakeTerminal()
        self.hub._test_extra_tasks = self.extra_tasks
        await self.hub.start()
        self.hub.load_profiles(discovery=DISCOVERY)

    async def asyncTearDown(self):
        self.schedule_patch.stop()
        self.start_pty.stop()
        for task in (list(self.hub._queue_tasks) + list(self.hub._launch_tasks)
                     + list(self.extra_tasks) + [self.hub._queue_tick_task]):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(t for t in list(self.extra_tasks) if not t.done()),
                             return_exceptions=True)
        try:
            await self.hub.archive_all_sessions_on_shutdown()
        except Exception:
            pass
        shutil.rmtree(self.root, ignore_errors=True)

    # ---- fixtures ---------------------------------------------------------------------

    def set_concurrency(self, *, engines=None, groups=None, default=None, max_queue=200,
                        queue_timeout_sec=0):
        """Writes the config file and reloads, exactly as a console save would."""
        data = json.loads(self.profiles.read_text(encoding="utf-8"))
        data["concurrency"] = {
            "default": default, "engines": dict(engines or {}),
            "model_groups": {eng: dict(caps) for eng, caps in (groups or {}).items()},
            "max_queue": max_queue, "queue_timeout_sec": queue_timeout_sec,
        }
        self.profiles.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.hub.load_profiles(discovery=DISCOVERY)

    async def spawn(self, profile_id="codex-a", *, task="do the thing", source="agent",
                    model=None):
        return await self.hub.create_session(
            profile_id, task=task, cwd=str(self.root), launch_source=source, model=model,
            title="t",
        )

    async def settle(self):
        """Waits for the drain and its launches, then for the queue's scheduled side-effects."""
        for _ in range(8):
            await self.hub._queue_idle()
            await asyncio.sleep(0)
            pending = [t for t in list(self.hub._queue_tasks) + list(self.hub._launch_tasks)
                       + list(self.extra_tasks) if t is not None and not t.done()]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
                continue
            return

    async def row(self, session_id):
        await self.hub.db.flush()
        return await self.hub.db.get_session_record(session_id)


class EngineAndGroupLimitTests(_ConcurrencyCase):
    """One slot per live turn: the engine ceiling, then the aggregator group on top."""

    async def test_engine_limit_queues_the_second_agent_spawn(self):
        self.set_concurrency(engines={"codex": 1})
        first = await self.spawn("codex-a")
        self.assertIsInstance(first, AgentSession)
        self.assertTrue(first.turn_open)
        self.assertEqual(extract_model_group(first.effective_model), "zenmux")

        second = await self.spawn("codex-a")
        self.assertIsInstance(second, QueuedLaunch)
        self.assertEqual(second.status, "queued")
        self.assertEqual(second.group, "zenmux")
        self.assertNotIn(second.session_id, self.hub.sessions)
        self.assertIn(second.session_id, self.hub.queued_launches)
        ticket = self.hub.get_session_view(second.session_id)
        self.assertEqual(ticket["status"], "queued")
        self.assertEqual(ticket["queue"]["position"], 1)
        self.assertEqual(ticket["queue"]["engine_limit"], 1)
        self.assertEqual(ticket["queue"]["engine_active"], 1)
        self.assertFalse(ticket["turn_open"])
        self.assertFalse(ticket["process_alive"])
        row = await self.row(second.session_id)
        self.assertEqual(row["status"], "queued")

    async def test_group_limit_is_a_second_ceiling_under_the_engine(self):
        self.set_concurrency(engines={"codex": 3}, groups={"codex": {"zenmux": 1}})
        await self.spawn("codex-a")
        # The engine still has room; the group does not.
        queued = await self.spawn("codex-b")
        self.assertIsInstance(queued, QueuedLaunch)
        self.assertEqual(queued.group, "zenmux")
        state = self.hub._concurrency_state("codex", "zenmux")
        self.assertEqual((state["engine_active"], state["engine_limit"]), (1, 3))
        self.assertEqual((state["group_active"], state["group_limit"]), (1, 1))
        self.assertTrue(state["at_capacity"])
        # Another bucket of the same engine still starts at once.
        other = await self.spawn("codex-c")
        self.assertIsInstance(other, AgentSession)
        self.assertEqual(extract_model_group(other.effective_model), "direct")

    async def test_a_model_without_a_group_is_limited_by_its_engine_only(self):
        self.set_concurrency(engines={"codex": 3}, groups={"codex": {"zenmux": 1}})
        await self.spawn("codex-a")
        plain = await self.spawn("codex-plain")
        self.assertIsInstance(plain, AgentSession)
        self.assertEqual(plain.effective_model, "plain-gpt")
        self.assertEqual(plain.to_dict()["group"], "")
        self.assertEqual(self.hub._concurrency_state("codex", "zenmux")["group_active"], 1)

    async def test_limits_are_per_engine(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        self.assertIsInstance(await self.spawn("codex-a"), QueuedLaunch)
        claude = await self.spawn("claude", task="other work")
        self.assertIsInstance(claude, AgentSession)
        self.assertEqual(claude.engine, "claude")

    async def test_an_empty_console_session_takes_no_slot(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        empty = await self.hub.create_session(
            "codex-a", task=None, cwd=str(self.root), launch_source="user", title="empty")
        self.assertIsInstance(empty, AgentSession)
        self.assertFalse(empty.turn_open)
        self.assertEqual(self.hub._concurrency_state("codex", "")["engine_active"], 1)

    async def test_a_console_spawn_is_refused_with_the_capacity_snapshot(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        with self.assertRaises(CapacityError) as caught:
            await self.spawn("codex-a", source="user")
        error = caught.exception
        self.assertEqual(error.capacity["reason"], "capacity_full")
        self.assertEqual(error.capacity["engine"], "codex")
        self.assertEqual(error.capacity["engine_limit"], 1)
        self.assertEqual(error.capacity["group_limit"], None)
        self.assertTrue(error.capacity["at_capacity"])
        self.assertEqual(error.to_dict()["error"], "capacity_full")
        self.assertEqual(self.hub.queued_launches, {})

    async def test_a_full_queue_refuses_instead_of_queueing(self):
        self.set_concurrency(engines={"codex": 1}, max_queue=1)
        await self.spawn("codex-a")
        await self.spawn("codex-a")
        with self.assertRaises(CapacityError) as caught:
            await self.spawn("codex-a")
        self.assertEqual(caught.exception.capacity["reason"], "queue_full")
        # A console spawn never queues, so it reports plain capacity_full.
        with self.assertRaises(CapacityError) as console:
            await self.spawn("codex-a", source="user")
        self.assertEqual(console.exception.capacity["reason"], "capacity_full")

    async def test_a_queue_that_is_disabled_refuses_agent_spawns(self):
        self.set_concurrency(engines={"codex": 1}, max_queue=0)
        await self.spawn("codex-a")
        with self.assertRaises(CapacityError) as caught:
            await self.spawn("codex-a")
        self.assertEqual(caught.exception.capacity["reason"], "capacity_full")
        self.assertEqual(self.hub.queued_launches, {})

    async def test_waiting_parent_still_holds_its_slot(self):
        self.set_concurrency(engines={"codex": 1})
        first = await self.spawn("codex-a")
        first.status = "waiting_parent"
        await self.hub.persist_session(first)
        self.assertEqual(self.hub._concurrency_state("codex", "")["engine_active"], 1)
        self.assertIsInstance(await self.spawn("codex-a"), QueuedLaunch)


class QueueDrainTests(_ConcurrencyCase):
    """A finished turn hands its slot to the queue, in the order the parents were told."""

    async def test_a_completed_turn_frees_the_slot_and_the_queue_drains(self):
        self.set_concurrency(engines={"codex": 1})
        first = await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        self.assertTrue(first.turn_open)

        await self.hub.record_worker_event(first.session_id, {"type": "turn_completed",
                                                             "content": "done"})
        await self.settle()

        self.assertFalse(first.turn_open)
        self.assertNotIn(queued.session_id, self.hub.queued_launches)
        started = self.hub.sessions[queued.session_id]
        self.assertTrue(started.turn_open)
        row = await self.row(queued.session_id)
        self.assertNotEqual(row["status"], "queued")

    async def test_a_queued_spawn_starts_with_the_ids_the_parent_was_given(self):
        self.set_concurrency(engines={"codex": 1})
        first = await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        queued_turn = queued.turn_id
        self.hub.set_queued_wait_handle(queued.session_id, "wait-queued-1")
        await self.settle()

        await self.hub.record_worker_event(first.session_id, {"type": "turn_completed"})
        await self.settle()
        started = self.hub.sessions[queued.session_id]
        self.assertEqual(started.turn_id, queued_turn)
        self.assertEqual(started.wait_handle, "wait-queued-1")
        self.assertEqual(started.last_task, "do the thing")

    async def test_the_queue_is_round_robin_across_groups(self):
        self.set_concurrency(engines={"codex": 1})
        first = await self.spawn("codex-a")          # zenmux, live
        zenmux_queued = await self.spawn("codex-b")
        direct_queued = await self.spawn("codex-c")
        self.assertEqual(zenmux_queued.group, "zenmux")
        self.assertEqual(direct_queued.group, "direct")
        state = self.hub._concurrency_state("codex", "zenmux")
        self.assertEqual(state["queue_depth"], 2)
        self.assertEqual(state["engine_queued"], 2)

        await self.hub.record_worker_event(first.session_id, {"type": "turn_completed"})
        await self.settle()
        # The bucket that waited longest goes first; the other group keeps its place in line.
        self.assertIn(zenmux_queued.session_id, self.hub.sessions)
        self.assertIn(direct_queued.session_id, self.hub.queued_launches)

        await self.hub.record_worker_event(zenmux_queued.session_id, {"type": "turn_completed"})
        await self.settle()
        self.assertIn(direct_queued.session_id, self.hub.sessions)
        self.assertEqual(self.hub.queued_launches, {})

    async def test_one_bucket_cannot_hog_the_slots(self):
        self.set_concurrency(engines={"codex": 2}, groups={"codex": {"zenmux": 2, "direct": 2}})
        first = await self.spawn("codex-a")
        second = await self.spawn("codex-b")           # fills zenmux and the engine
        zenmux_queue = [await self.spawn("codex-a") for _ in range(2)]
        direct = await self.spawn("codex-c")           # a different bucket, still no room
        self.assertEqual(len(self.hub.queued_launches), 3)

        await self.hub.record_worker_event(second.session_id, {"type": "turn_completed"})
        await self.settle()
        # One free slot; the group with the older queue takes this pass.
        self.assertIn(zenmux_queue[0].session_id, self.hub.sessions)
        self.assertIn(direct.session_id, self.hub.queued_launches)

        await self.hub.record_worker_event(first.session_id, {"type": "turn_completed"})
        await self.settle()
        self.assertIn(direct.session_id, self.hub.sessions)

    async def test_a_launch_failure_is_terminal_not_a_ghost(self):
        self.set_concurrency(engines={"codex": 1})
        first = await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        with patch.object(HubSessionManager, "create_session",
                          side_effect=RuntimeError("boom")):
            await self.hub.record_worker_event(first.session_id, {"type": "turn_completed"})
            await self.settle()
        self.assertNotIn(queued.session_id, self.hub.queued_launches)
        self.assertNotIn(queued.session_id, self.hub.sessions)
        row = await self.row(queued.session_id)
        self.assertEqual(row["status"], "crashed")
        self.assertEqual(row["end_reason"], "launch_failed")
        self.assertEqual(row["resumable"], 0)

    async def test_a_queue_timeout_cancels_and_writes_a_terminal_row(self):
        self.set_concurrency(engines={"codex": 1})
        first = await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        self.assertEqual(await self.hub._expire_queued(30, now=time.time()), 0,
                         "an entry younger than the timeout stays queued")
        self.assertEqual(await self.hub._expire_queued(30, now=time.time() + 60), 1)
        self.assertNotIn(queued.session_id, self.hub.queued_launches)
        row = await self.row(queued.session_id)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["end_reason"], "queue_timeout")
        self.assertEqual(row["resumable"], 0)
        self.assertIn(first.session_id, self.hub.sessions)


class QueueCancelTests(_ConcurrencyCase):
    """Config changes cancel the tickets they invalidate, and a restart cancels all of them."""

    async def test_disabling_an_engine_cancels_its_whole_queue(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        self.hub.set_engine_enabled("codex", False)
        await self.settle()
        self.assertEqual(self.hub.queued_launches, {})
        row = await self.row(queued.session_id)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["end_reason"], "engine_disabled")

    async def test_disabling_a_group_cancels_only_that_bucket(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        zenmux = await self.spawn("codex-b")
        direct = await self.spawn("codex-c")
        self.hub.toggle_engine_model_group("codex", "direct", False)
        await self.settle()
        self.assertIn(zenmux.session_id, self.hub.queued_launches)
        self.assertNotIn(direct.session_id, self.hub.queued_launches)
        row = await self.row(direct.session_id)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["end_reason"], "group_disabled")

    async def test_deleting_a_profile_cancels_its_queued_launch(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-b")
        self.hub.delete_profile("codex-b")
        await self.settle()
        self.assertEqual(self.hub.queued_launches, {})
        row = await self.row(queued.session_id)
        self.assertEqual(row["end_reason"], "profile_deleted")

    async def test_cancel_queued_launch_reports_the_ticket(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        view = await self.hub.cancel_queued_launch(queued.session_id, reason="cancelled")
        self.assertEqual(view["status"], "cancelled")
        self.assertEqual(view["session_id"], queued.session_id)
        self.assertIsNone(await self.hub.cancel_queued_launch(queued.session_id))

    async def test_a_queued_row_does_not_survive_a_restart(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        await self.hub.db.flush()
        self.assertEqual(await self.hub.db.list_queued_session_ids(), [queued.session_id])
        # The restart has no memory of the ticket; only the row is left.
        self.hub._take_queued(queued.session_id)
        self.assertEqual(await self.hub._cancel_queued_rows_on_start(), 1)
        row = await self.row(queued.session_id)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["end_reason"], "hub_restarted")
        self.assertEqual(row["resumable"], 0)
        self.assertEqual(await self.hub.db.list_queued_session_ids(), [])


class ConcurrencySurfaceTests(_ConcurrencyCase):
    """What the console and the parent agents read: usage, previews, tickets, guidance."""

    async def test_live_views_expose_the_queue_ticket_and_the_session_list_does_not(self):
        self.set_concurrency(engines={"codex": 1})
        live = await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        views = {view["session_id"]: view for view in self.hub.live_session_views()}
        self.assertEqual(views[live.session_id]["status"], live.status)
        self.assertTrue(views[live.session_id]["turn_open"])
        self.assertIn("queue", views[queued.session_id])
        self.assertEqual(views[queued.session_id]["queue"]["position"], 1)
        self.assertEqual(self.hub.get_session_view(queued.session_id)["status"], "queued")
        self.assertIsNone(self.hub.get_session_view("nope"))

        listed = await self.hub.db.list_persisted_sessions(include_archived=False)
        ids = {row["session_id"] for row in listed}
        self.assertIn(live.session_id, ids)
        self.assertNotIn(queued.session_id, ids)
        with_queue = await self.hub.db.list_persisted_sessions(include_archived=False,
                                                              include_queued=True)
        self.assertIn(queued.session_id, {row["session_id"] for row in with_queue})

    async def test_set_queued_wait_handle_mirrors_the_ticket(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        view = self.hub.set_queued_wait_handle(queued.session_id, "wait-abc")
        self.assertEqual(view["wait_handle"], "wait-abc")
        self.assertEqual(self.hub.queued_launches[queued.session_id].wait_handle, "wait-abc")
        await self.settle()
        row = await self.row(queued.session_id)
        self.assertEqual(row["wait_handle"], "wait-abc")
        self.assertEqual(row["turn_id"], queued.turn_id)
        self.assertIsNone(self.hub.set_queued_wait_handle("not-there", "wait-abc"))

    async def test_preview_concurrency_reports_the_console_contract(self):
        self.set_concurrency(engines={"codex": 1}, groups={"codex": {"zenmux": 2}})
        await self.spawn("codex-a")
        preview = self.hub.preview_concurrency("codex", "zenmux/gpt-4")
        self.assertEqual(preview, {
            "engine": "codex", "group": "zenmux",
            "engine_limit": 1, "engine_active": 1, "engine_queued": 0,
            "group_limit": 2, "group_active": 1, "group_queued": 0,
            "at_capacity": True,
        })
        plain = self.hub.preview_concurrency("codex", "plain-gpt")
        self.assertEqual(plain["group"], "")
        self.assertIsNone(plain["group_limit"])
        self.assertEqual(plain["group_active"], 0)
        free = self.hub.preview_concurrency("claude", "sonnet")
        self.assertFalse(free["at_capacity"])

    async def test_engine_catalog_carries_the_limits_and_each_models_group(self):
        self.set_concurrency(engines={"codex": 1}, groups={"codex": {"zenmux": 2}})
        await self.spawn("codex-a")
        catalog = self.hub.get_mcp_engines_catalog()
        codex = catalog["codex"]
        self.assertEqual(codex["max_concurrency"], 1)
        self.assertEqual(codex["model_group_limits"], {"zenmux": 2})
        self.assertEqual(codex["concurrency_usage"]["engine_limit"], 1)
        self.assertEqual(codex["concurrency_usage"]["engine_active"], 1)
        self.assertEqual({m["group"] for m in codex["models"]},
                         {"zenmux", "direct", ""})
        self.assertIsNone(catalog["claude"]["max_concurrency"])

    async def test_the_turn_meter_is_visible_on_the_session(self):
        self.set_concurrency(engines={"codex": 1})
        live = await self.spawn("codex-a")
        view = live.to_dict()
        self.assertTrue(view["turn_open"])
        self.assertEqual(view["group"], "zenmux")
        await self.hub.record_worker_event(live.session_id, {"type": "turn_completed"})
        await self.settle()
        self.assertFalse(live.to_dict()["turn_open"])

    async def test_the_routing_guide_states_the_limits(self):
        self.set_concurrency(engines={"codex": 1}, groups={"codex": {"zenmux": 2}})
        guide = self.hub.build_routing_guide_markdown()
        self.assertIn("Concurrency:", guide)
        self.assertIn("### codex — concurrency limit 1 live turn(s)", guide)
        self.assertIn("Group limits (an aggregator prefix's live turns): zenmux ≤ 2", guide)
        self.assertIn("group: zenmux", guide)
        self.assertIn("group: none", guide)

    async def test_concurrency_payload_summarises_config_usage_and_the_queue(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        payload = self.hub.concurrency_payload()
        self.assertEqual(payload["config"]["engines"], {"codex": 1})
        self.assertEqual(payload["queue_depth"], 1)
        self.assertEqual([entry["session_id"] for entry in payload["queued"]],
                         [queued.session_id])
        self.assertEqual(payload["usage"]["codex"]["active"], 1)
        self.assertEqual(payload["usage"]["codex"]["queued"], 1)
        self.assertEqual(payload["usage"]["codex"]["groups"]["zenmux"],
                         {"limit": None, "active": 1, "queued": 1})

    async def test_set_engine_concurrency_validates_and_persists(self):
        payload = self.hub.set_engine_concurrency("codex", 1, {"zenmux": 2})
        self.assertEqual(payload["config"]["engines"], {"codex": 1})
        self.assertEqual(payload["config"]["model_groups"], {"codex": {"zenmux": 2}})
        on_disk = json.loads(self.profiles.read_text(encoding="utf-8"))["concurrency"]
        self.assertEqual(on_disk["engines"], {"codex": 1})
        self.assertEqual(on_disk["model_groups"], {"codex": {"zenmux": 2}})
        self.assertEqual(self.hub.concurrency_config.engines, {"codex": 1})

        # Validation is strict, and surfaces as a ValueError for the HTTP layer.
        with self.assertRaises(ValueError):
            self.hub.set_engine_concurrency("codex", 1, {"unknown-group": 2})
        with self.assertRaises(ValueError):
            self.hub.set_engine_concurrency("nope", 1, {})
        with self.assertRaises(ValueError):
            self.hub.set_engine_concurrency("codex", -1, {})

        # null / 0 clear the limit, and an emptied set clears the group section.
        payload = self.hub.set_engine_concurrency("codex", 0, {"zenmux": None})
        self.assertEqual(payload["config"]["engines"], {})
        self.assertEqual(payload["config"]["model_groups"], {})
        on_disk = json.loads(self.profiles.read_text(encoding="utf-8"))["concurrency"]
        self.assertNotIn("engines", on_disk)
        self.assertNotIn("model_groups", on_disk)

    async def test_config_changes_reach_a_live_hub(self):
        self.assertEqual(self.hub.concurrency_config, ConcurrencyConfig())
        self.set_concurrency(default=2, engines={"codex": 3}, max_queue=10, queue_timeout_sec=5)
        self.assertEqual(self.hub.concurrency_config.engines, {"codex": 3})
        self.assertEqual(self.hub.concurrency_config.default, 2)
        self.assertEqual(self.hub.concurrency_config.max_queue, 10)
        self.assertEqual(self.hub.concurrency_config.queue_timeout_sec, 5)
        # An explicit engine entry wins; otherwise the default caps every engine, known or not.
        self.assertEqual(self.hub._concurrency_state("codex", "")["engine_limit"], 3)
        self.assertEqual(self.hub._concurrency_state("claude", "")["engine_limit"], 2)
        self.assertEqual(self.hub._concurrency_state("doubao", "")["engine_limit"], 2)

        # No default and no engine entry means unlimited.
        self.set_concurrency(engines={"codex": 3})
        unlimited = self.hub._concurrency_state("doubao", "")
        self.assertIsNone(unlimited["engine_limit"])
        self.assertFalse(unlimited["at_capacity"])


class CloseAQueuedTicketTests(_ConcurrencyCase):
    async def test_closing_a_queued_ticket_cancels_it(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        result = await self.hub.close_session(queued.session_id)
        self.assertTrue(result["ok"])
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["status"], "queued")
        self.assertFalse(result["was_alive"])
        self.assertEqual(self.hub.queued_launches, {})
        row = await self.row(queued.session_id)
        self.assertEqual(row["status"], "cancelled")


class QueueCancelThreadingTests(_ConcurrencyCase):
    """P0-2: config changes run off the loop; the queue itself never leaves it."""

    async def test_a_worker_thread_setter_defers_the_queue_to_the_loop(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        # Exactly how server.py runs it: the profile file is written in a worker thread.
        await asyncio.to_thread(self.hub.set_engine_enabled, "codex", False,
                                _defer_queue_ops=True)
        self.assertFalse(self.hub.engine_enabled("codex"))
        # Nothing touched the queue from that thread: the ticket still waits in memory.
        self.assertIn(queued.session_id, self.hub.queued_launches)
        # The loop half, on the loop, does the cancellation.
        self.assertEqual(await self.hub.cancel_queued_for_engine("codex"),
                         [queued.session_id])
        await self.settle()
        self.assertEqual(self.hub.queued_launches, {})
        row = await self.row(queued.session_id)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["end_reason"], "engine_disabled")

    async def test_a_group_and_a_profile_switch_use_the_same_loop_half(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")            # the only slot
        zenmux = await self.spawn("codex-b")   # zenmux ticket
        direct = await self.spawn("codex-c")   # direct ticket
        self.assertIsInstance(zenmux, QueuedLaunch)
        self.assertIsInstance(direct, QueuedLaunch)
        await asyncio.to_thread(self.hub.toggle_engine_model_group, "codex", "direct", False,
                                _defer_queue_ops=True)
        self.assertIn(direct.session_id, self.hub.queued_launches)
        self.assertEqual(await self.hub.cancel_queued_for_group("codex", "direct"),
                         [direct.session_id])
        self.assertEqual(await self.hub.cancel_queued_for_profile("codex-b"),
                         [zenmux.session_id])
        await self.settle()
        self.assertEqual(self.hub.queued_launches, {})
        self.assertEqual((await self.row(direct.session_id))["end_reason"], "group_disabled")
        self.assertEqual((await self.row(zenmux.session_id))["end_reason"], "profile_deleted")

    async def test_a_cancel_from_a_worker_thread_never_needs_a_loop_of_its_own(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        # A worker thread has no running loop; the hub's loop is handed the whole operation.
        ids = await asyncio.to_thread(
            lambda: self.hub._cancel_queued_now(reason="engine_disabled", engine="codex"))
        self.assertEqual(ids, [], "the loop owns the ticket list, so it reports nothing back")
        await self.settle()
        self.assertEqual(self.hub.queued_launches, {})
        row = await self.row(queued.session_id)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["end_reason"], "engine_disabled")

    async def test_without_any_loop_the_cancel_is_synchronous(self):
        self.set_concurrency(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        loop = self.hub._loop

        def offline():
            # A hub that never started has no loop at all: the setter still cancels the tickets
            # and must not raise "no running event loop".
            self.hub._loop = None
            try:
                return self.hub._cancel_queued_now(reason="engine_disabled", engine="codex")
            finally:
                self.hub._loop = loop

        ids = await asyncio.to_thread(offline)
        self.assertEqual(ids, [queued.session_id])
        self.assertEqual(self.hub.queued_launches, {})
        self.assertEqual(self.hub._queues, {})
        self.assertFalse(self.hub._queue_dirty)


class LaunchInFlightTests(_ConcurrencyCase):
    """P1-1: a ticket that left the queue is a launch in flight, never a gap."""

    async def start_launching(self):
        """Queues a second spawn and lets the drain really start it, up to the gated spawn."""
        self.set_concurrency(engines={"codex": 1})
        first = await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        self.assertIsInstance(queued, QueuedLaunch)
        gate = asyncio.Event()
        real = self.hub.create_session

        async def gated(*args, **kwargs):
            await gate.wait()
            return await real(*args, **kwargs)

        patcher = patch.object(self.hub, "create_session", gated)
        patcher.start()
        self.addCleanup(patcher.stop)
        await self.hub.record_worker_event(first.session_id, {"type": "turn_completed"})
        for _ in range(20):
            await asyncio.sleep(0)
            if queued.session_id in self.hub._launching_queued:
                return first, queued, gate
        self.fail("the drain never started the queued launch")

    async def test_the_launch_in_flight_is_listed_and_readable(self):
        first, queued, gate = await self.start_launching()
        self.assertNotIn(queued.session_id, self.hub.queued_launches)
        self.assertIn(queued.session_id, self.hub._launching_queued)
        view = self.hub.get_session_view(queued.session_id)
        self.assertIsNotNone(view)
        self.assertEqual(view["status"], "starting")
        self.assertIsNone(view["queue"])
        self.assertTrue(view["turn_open"])
        listed = {v["session_id"]: v for v in self.hub.live_session_views()}
        self.assertEqual(listed[queued.session_id]["status"], "starting")
        self.assertIsNone(listed[queued.session_id]["queue"])
        # The parent's wait neither settles nor loses the member while the process starts.
        state = await self.hub._wait_state_snapshot([queued.session_id])
        self.assertEqual(state["state"], "waiting")
        gate.set()
        await self.settle()
        self.assertIn(queued.session_id, self.hub.sessions)
        self.assertNotIn(queued.session_id, self.hub._launching_queued)

    async def test_a_handle_minted_while_the_launch_is_in_flight_reaches_the_session(self):
        first, queued, gate = await self.start_launching()
        view = self.hub.set_queued_wait_handle(queued.session_id, "wait-late")
        self.assertEqual(view["status"], "starting")
        self.assertEqual(view["wait_handle"], "wait-late")
        gate.set()
        await self.settle()
        self.assertEqual(self.hub.sessions[queued.session_id].wait_handle, "wait-late")

    async def test_closing_a_launch_in_flight_closes_the_process_it_registered(self):
        first, queued, gate = await self.start_launching()
        result = await self.hub.close_session(queued.session_id)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["status"], "starting")
        self.assertTrue(self.hub._launching_queued[queued.session_id].cancelled_while_launching)
        gate.set()
        await self.settle()
        self.assertNotIn(queued.session_id, self.hub._launching_queued)
        self.assertNotIn(queued.session_id, self.hub.sessions)
        self.assertEqual(self.hub._concurrency_state("codex", "")["engine_active"], 0)
        self.assertEqual(self.hub._launch_reservations, {})
        row = await self.row(queued.session_id)
        self.assertNotEqual(row["status"], "queued")

    async def test_a_resume_of_an_id_in_flight_is_refused(self):
        first, queued, gate = await self.start_launching()
        with self.assertRaises(ValueError) as caught:
            await self.hub.resume_subagent(queued.session_id, text="hello")
        self.assertIn("正在启动", str(caught.exception))
        gate.set()
        await self.settle()
        self.assertIn(queued.session_id, self.hub.sessions)


class ResumeWithoutTextTests(_ConcurrencyCase):
    """P1-2: an idle revival opens no turn, so it must hold no engine/group slot."""

    async def test_a_resume_without_text_leaves_the_slot_free(self):
        self.set_concurrency(engines={"codex": 1})
        sess = await self.spawn("codex-a")
        await self.hub.record_worker_event(sess.session_id,
                                           {"type": "turn_completed", "content": "done"})
        await self.settle()
        self.assertFalse(sess.turn_open)

        result = await self.hub._resume_process_session(
            sess.session_id, await self.hub._load_record_for_resume(sess.session_id), None)
        revived = result["session"]
        self.assertFalse(revived.turn_open)
        self.assertEqual(self.hub._concurrency_state("codex", "")["engine_active"], 0)
        self.assertEqual(self.hub._launch_reservations, {})
        # The slot is really free: the next spawn starts at once instead of queueing behind an
        # idle revival nothing would ever finish.
        self.assertIsInstance(await self.spawn("codex-a"), AgentSession)

    async def test_a_resume_with_text_still_opens_its_turn(self):
        self.set_concurrency(engines={"codex": 1})
        sess = await self.spawn("codex-a")
        await self.hub.record_worker_event(sess.session_id, {"type": "turn_completed"})
        await self.settle()
        result = await self.hub._resume_process_session(
            sess.session_id, await self.hub._load_record_for_resume(sess.session_id), "go on")
        self.assertTrue(result["session"].turn_open)
        self.assertEqual(self.hub._concurrency_state("codex", "")["engine_active"], 1)


class QueueCapacityScopeTests(_ConcurrencyCase):
    """P2: `max_queue` is one hub-wide line, not one line per (engine, group) bucket."""

    async def test_max_queue_counts_every_bucket_together(self):
        self.set_concurrency(engines={"codex": 1}, max_queue=1)
        await self.spawn("codex-a")                     # holds the only slot (zenmux)
        first_ticket = await self.spawn("codex-b")      # zenmux ticket: the one waiting place
        self.assertIsInstance(first_ticket, QueuedLaunch)
        with self.assertRaises(CapacityError) as caught:
            await self.spawn("codex-c")                 # a DIFFERENT bucket, same one place
        self.assertEqual(caught.exception.capacity["reason"], "queue_full")
        self.assertEqual(len(self.hub.queued_launches), 1)
        payload = self.hub.concurrency_payload()
        self.assertEqual(payload["queue_depth"], 1)
        self.assertEqual(payload["config"]["max_queue"], 1)


if __name__ == "__main__":
    unittest.main()
