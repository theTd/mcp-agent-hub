"""Concurrency on the HTTP API and on the MCP tools: caps, refusals, and the spawn queue.

The admission/queue code itself is covered by test_engine_concurrency; this file checks that every
surface the console and a parent agent use actually exposes it — `POST /api/engines/<e>/concurrency`,
the `/api/profiles` and `/api/sessions` polls, the per-session routes, `POST /api/sessions` 409,
`/api/launch-preview`, and the MCP tools that spawn, steer, read, list and stop a subagent.

Every test drives the real hub: `create_session`, the queue, `record_worker_event`,
`close_session` and `concurrency_payload`. Only `start_pty` (no real CLI), the background watchers
(closed instead of scheduled) and `ensure_profiles_loaded` (each case loads its own profiles and
catalog) are stubbed out.
"""
import asyncio
import importlib
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastmcp import Client

import session_manager
from concurrency_policy import CapacityError
from session_manager import AgentSession, HubSessionManager, QueuedLaunch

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

# `server` builds its own hub at import time and pytest keeps the module for the whole run. Point
# that one at a throwaway directory so importing it here never writes into the repository.
_MODULE_DATA_DIR = Path(tempfile.mkdtemp(prefix="hub-concurrency-api-module-"))


def _test_schedule(hub, coroutine):
    """Keeps the queue's own side-effects (DB rows, handle mirrors) and closes the watchers."""
    name = getattr(getattr(coroutine, "cr_code", None), "co_name", "")
    if name in ("_finish_cancelled", "_mirror"):
        task = asyncio.get_running_loop().create_task(coroutine)
        getattr(hub, "_test_extra_tasks", []).append(task)
        return task
    coroutine.close()
    return None


class _ApiCase(unittest.IsolatedAsyncioTestCase):
    """A hub on a temp data dir, wired into the real `server` module's HTTP app and MCP tools."""

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.root = Path(tempfile.mkdtemp(prefix="hub-concurrency-api-"))
        self.profiles = self.root / "agent_profiles.json"
        self.profiles.write_text(json.dumps(PROFILES, ensure_ascii=False), encoding="utf-8")
        self.extra_tasks = []
        self._old_data_dir = os.environ.get("HUB_DATA_DIR")
        os.environ["HUB_DATA_DIR"] = str(_MODULE_DATA_DIR)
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
            # First import in a run creates the module's own hub; ours replaces it below.
            self.server = importlib.import_module("server")
        self.hub_patch = patch.object(self.server, "hub", self.hub)
        self.hub_patch.start()
        # Each case has already loaded its own profiles + catalog; a reload would only race it.
        self.ensure_patch = patch.object(self.server, "ensure_profiles_loaded", new=AsyncMock())
        self.ensure_patch.start()

    async def asyncTearDown(self):
        self.ensure_patch.stop()
        self.hub_patch.stop()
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
        if self._old_data_dir is None:
            os.environ.pop("HUB_DATA_DIR", None)
        else:
            os.environ["HUB_DATA_DIR"] = self._old_data_dir

    # ---- fixtures ---------------------------------------------------------------------

    def set_limits(self, *, engines=None, groups=None, default=None, max_queue=200):
        """Writes the config file and reloads, exactly as a console save would."""
        data = json.loads(self.profiles.read_text(encoding="utf-8"))
        data["concurrency"] = {
            "default": default, "engines": dict(engines or {}),
            "model_groups": {eng: dict(caps) for eng, caps in (groups or {}).items()},
            "max_queue": max_queue, "queue_timeout_sec": 0,
        }
        self.profiles.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.hub.load_profiles(discovery=DISCOVERY)

    async def spawn(self, profile_id="codex-a", *, task="do the thing"):
        return await self.hub.create_session(
            profile_id, task=task, cwd=str(self.root), launch_source="agent", title="t",
        )

    def client(self):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.server.app), base_url="http://127.0.0.1:4444"
        )

    async def call(self, tool_name, arguments):
        async with Client(self.server.mcp) as client:
            result = await client.call_tool(tool_name, arguments)
        data = getattr(result, "data", None)
        if data is None and getattr(result, "content", None):
            data = json.loads(result.content[0].text)
        return data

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


# --------------------------------------------------------------------------- the config route

class EngineConcurrencyEndpointTests(_ApiCase):
    async def test_saves_the_caps_and_answers_a_fresh_document(self):
        async with self.client() as client:
            res = await client.post(
                "/api/engines/codex/concurrency",
                json={"max_concurrency": 2, "model_group_limits": {"zenmux": 1}},
            )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["concurrency"]["config"]["engines"], {"codex": 2})
        self.assertEqual(body["concurrency"]["config"]["model_groups"]["codex"], {"zenmux": 1})
        # The console re-renders its widgets from one payload, so the profile body must come too.
        self.assertIn("profiles", body)
        self.assertIn("engines_catalog", body)
        # Saved to the file (a restart reads the same caps) and live on the hub.
        raw = json.loads(self.profiles.read_text(encoding="utf-8"))
        self.assertEqual(raw["concurrency"]["engines"], {"codex": 2})
        self.assertEqual(raw["concurrency"]["model_groups"], {"codex": {"zenmux": 1}})
        self.assertEqual(self.hub.concurrency_config.engines, {"codex": 2})

    async def test_null_clears_a_cap_and_the_empty_body_clears_both(self):
        async with self.client() as client:
            await client.post("/api/engines/codex/concurrency",
                              json={"max_concurrency": 3,
                                    "model_group_limits": {"zenmux": 2, "direct": 1}})
            cleared = await client.post("/api/engines/codex/concurrency",
                                        json={"max_concurrency": None,
                                              "model_group_limits": {"zenmux": None}})
            blank = await client.post("/api/engines/codex/concurrency")
        self.assertEqual(cleared.status_code, 200)
        body = cleared.json()
        # An engine with no cap has no entry at all; a group section with nothing left goes away.
        self.assertNotIn("codex", body["concurrency"]["config"]["engines"])
        self.assertNotIn("codex", body["concurrency"]["config"]["model_groups"])
        self.assertEqual(blank.json()["concurrency"]["config"]["engines"], {})
        self.assertEqual(self.hub.concurrency_config.model_groups, {})

    async def test_invalid_input_is_a_400_that_writes_nothing(self):
        async with self.client() as client:
            too_big = await client.post("/api/engines/codex/concurrency", json={"max_concurrency": 65})
            not_int = await client.post("/api/engines/codex/concurrency", json={"max_concurrency": "3"})
            bad_groups = await client.post("/api/engines/codex/concurrency",
                                           json={"max_concurrency": 1, "model_group_limits": [1]})
            unknown_group = await client.post("/api/engines/codex/concurrency",
                                              json={"max_concurrency": 1,
                                                    "model_group_limits": {"nope": 1}})
            unknown_engine = await client.post("/api/engines/nope/concurrency", json={"max_concurrency": 1})
        for res, needle in ((too_big, "1 到 64"), (not_int, "max_concurrency"),
                            (bad_groups, "model_group_limits"), (unknown_group, "未知模型分组"),
                            (unknown_engine, "未知引擎")):
            self.assertEqual(res.status_code, 400, res.text)
            payload = res.json()
            self.assertEqual(payload["error"], "invalid_concurrency")
            self.assertIn(needle, payload["detail"])
            # The console reads `detail`; keep `message` in step for anything reading that one.
            self.assertEqual(payload["detail"], payload["message"])
        self.assertEqual(self.hub.concurrency_config.engines, {})
        self.assertEqual(self.hub.concurrency_config.model_groups, {})

    async def test_profiles_payload_carries_the_document(self):
        self.set_limits(engines={"codex": 1})
        async with self.client() as client:
            res = await client.get("/api/profiles")
        body = res.json()
        self.assertEqual(body["concurrency"]["config"]["engines"], {"codex": 1})
        self.assertEqual(body["concurrency"]["usage"]["codex"]["limit"], 1)
        self.assertEqual(body["concurrency"]["usage"]["codex"]["active"], 0)


# ------------------------------------------------------------------- console session surfaces

class SessionSurfacesTests(_ApiCase):
    async def test_the_poll_lists_the_queued_ticket_and_hides_its_row(self):
        self.set_limits(engines={"codex": 1})
        first = await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        self.assertIsInstance(queued, QueuedLaunch)
        async with self.client() as client:
            res = await client.get("/api/sessions")
        body = res.json()
        ids = [s["session_id"] for s in body["sessions"]]
        self.assertEqual(ids, [first.session_id, queued.session_id])
        ticket = body["sessions"][1]
        self.assertEqual(ticket["status"], "queued")
        self.assertFalse(ticket["turn_open"])
        self.assertEqual(ticket["queue"]["position"], 1)
        self.assertEqual(ticket["queue"]["engine_limit"], 1)
        # The ticket's own row exists for crash-safety; it must never be listed as an ended session.
        self.assertNotIn(queued.session_id, [r["session_id"] for r in body["persisted_sessions"]])
        self.assertNotIn("queued", [r.get("status") for r in body["persisted_sessions"]])
        self.assertEqual(body["concurrency"]["usage"]["codex"]["active"], 1)
        self.assertEqual(body["concurrency"]["usage"]["codex"]["queued"], 1)
        self.assertEqual(body["concurrency"]["queue_depth"], 1)
        self.assertEqual([q["session_id"] for q in body["concurrency"]["queued"]], [queued.session_id])

    async def test_a_queued_ticket_is_readable_by_id(self):
        self.set_limits(engines={"codex": 1}, groups={"codex": {"zenmux": 1}})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-b")
        async with self.client() as client:
            res = await client.get(f"/api/sessions/{queued.session_id}")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "queued")
        self.assertEqual(body["group"], "zenmux")
        self.assertEqual(body["queue"]["group_limit"], 1)
        self.assertEqual(body["queue"]["group_active"], 1)
        self.assertEqual(body["process_alive"], False)
        self.assertEqual(set(body["queue"]), {
            "position", "ahead", "engine", "group", "engine_limit", "engine_active", "engine_queued",
            "group_limit", "group_active", "group_queued", "queued_at",
        })
        self.assertFalse(body["launch_pending"])
        self.assertEqual((body["undelivered_count"], body["undelivered_since"], body["last_turn_error_at"]),
                         (0, None, None))

    async def test_list_projects_live_and_queued_attribution_and_the_undelivered_ledger(self):
        self.set_limits(engines={"codex": 1})
        parent = {"hub_session_id": "parent-1", "hub_session_title": "Parent title", "process": "parent.exe",
                  "exe": "C:/private/parent.exe", "token": "secret"}
        process = {"process": r"C:\private\runner.exe", "pid": 42, "env": {"SECRET": "secret"}}
        live = await self.hub.create_session("codex-a", cwd=str(self.root), task="live", launch_source="agent",
                                             spawned_by=parent)
        queued = await self.hub.create_session("codex-a", cwd=str(self.root), task="queued", launch_source="agent",
                                               spawned_by=process)
        live.profile_snapshot.update(spawn_group="  project-a  ", group_name="fallback")
        queued.profile_snapshot.update(spawn_group=" ", group_name="  project-b  ")
        live._tui_draft_pending = {"text": "submitted"}
        live.undelivered_messages = [{"at": at} for at in (7.25, 3, float("nan"), float("inf"), None)]
        self.hub.parent_messages[live.session_id] = [{"at": 1, "content": "mailbox noise"}]
        await self.hub.db.flush()
        with patch.object(self.hub, "_reconcile_codex_submit", side_effect=AssertionError("poll reconciled submit")):
            async with self.client() as client:
                result = (await client.get("/api/sessions")).json()
                detail = (await client.get(f"/api/sessions/{live.session_id}")).json()
                history = (await client.get("/api/history/sessions")).json()
        views = {view["session_id"]: view for view in result["sessions"]}
        self.assertEqual(set(result), {"global_seq", "sessions", "persisted_sessions", "archive_total", "recent_events",
                                       "default_cwd", "hub_port", "concurrency", "restart_result"})
        self.assertIsNone(result["restart_result"])
        self.assertEqual(detail["spawned_by"], {"session_id": "parent-1", "title": "Parent title"})
        for rows in (result["persisted_sessions"], history["sessions"]):
            persisted = next(row for row in rows if row["session_id"] == live.session_id)
            self.assertEqual(persisted["spawned_by_caller"], detail["spawned_by"])
        self.assertEqual(views[queued.session_id]["spawned_by"], {"process": "runner.exe", "pid": 42})
        self.assertEqual(result["concurrency"]["queued"][0]["spawned_by"], views[queued.session_id]["spawned_by"])
        self.assertEqual((detail["undelivered_count"], detail["undelivered_since"]), (5, 3.0))
        self.assertEqual(detail["approval_principle_group"], "project-a")
        self.assertEqual(views[queued.session_id]["approval_principle_group"], "project-b")
        self.assertEqual(live.profile_snapshot["spawned_by"], parent)
        self.assertEqual(queued.profile_snapshot["spawned_by"], process)
        self.assertIsNone(detail["queue"])
        self.assertFalse(detail["launch_pending"])

    def test_project_root_for_current_and_legacy_git_identities(self):
        from cwd_git_status import GitIdentityRecord

        for identity, expected in (
            (GitIdentityRecord("checkout", "feature", "repo", "main"), "main"),
            (("main", None, "repo"), "main"),
            (("checkout", "feature", "repo"), None),
        ):
            with patch.object(self.server.git_identity_cache, "lookup", return_value=identity):
                self.assertEqual(self.server._with_git_identity({})["git_project_root"], expected)

    async def test_create_message_and_resume_return_the_console_session_view(self):
        identity = (str(self.root), "checkout", "repository")
        with patch.object(self.server.git_identity_cache, "lookup", return_value=identity):
            async with self.client() as client:
                created = await client.post("/api/sessions", json={"profile_id": "codex-a", "cwd": str(self.root)})
                self.assertEqual(created.status_code, 200, created.text)
                session = self.hub.sessions[created.json()["session"]["session_id"]]
                delivery = {"delivered": True, "injection": "live_write"}
                with patch.object(session, "is_process_alive", return_value=True), \
                     patch.object(self.hub, "deliver_parent_message", new=AsyncMock(return_value=delivery)):
                    messaged = await client.post(f"/api/sessions/{session.session_id}/message", json={"text": "hello"})
                with patch.object(self.hub, "resume_subagent", new=AsyncMock(return_value={"session": session})):
                    resumed = await client.post(f"/api/sessions/{session.session_id}/resume", json={})
        for result in (created, messaged, resumed):
            self.assertEqual(result.status_code, 200, result.text)
            view = result.json()["session"]
            self.assertEqual(tuple(view[key] for key in ("git_root", "worktree_name", "git_repo_label")), identity)
            self.assertFalse(view["launch_pending"])
            self.assertEqual(view["undelivered_count"], 0)
            for key in ("queue", "spawned_by", "approval_principle_group", "undelivered_since", "last_turn_error_at"):
                self.assertIsNone(view[key], key)

    async def test_error_time_is_set_by_either_outcome_path_and_restored_on_rollback(self):
        session = await self.spawn()
        sid = session.session_id
        before_error = time.time()
        await self.hub.record_worker_event(sid, {"type": "turn_completed", "data": {
            "outcome": "error", "error": "request failed", "error_kind": "other",
        }})
        first = self.hub.get_session_view(sid)
        self.assertEqual(first["last_turn_error"]["message"], "request failed")
        self.assertEqual(first["last_turn_outcome"], "error")
        stamp = first["last_turn_error_at"]
        self.assertLessEqual(before_error, stamp)
        self.assertLessEqual(stamp, time.time())
        await self.hub.record_worker_event(sid, {"type": "turn_completed", "data": {"outcome": "error"}})
        self.assertEqual(session.last_turn_error_at, stamp)
        before_turn = {key: first[key] for key in ("status", "completion_reported", "last_turn_outcome",
                       "last_turn_error", "last_turn_error_at", "from_previous_turn", "turn_open")}
        before_turn["turn_completion_emitted"] = session._turn_completion_emitted
        self.hub.begin_new_turn(session, status="running")
        self.assertIsNone(session.last_turn_error_at)
        self.hub._restore_turn_after_failed_message(session, before_turn)
        self.assertEqual(session.last_turn_error_at, stamp)
        self.hub._begin_recovered_turn(session)
        self.assertIsNone(session.last_turn_error_at)
        session.status = "running"
        session._turn_completion_emitted = True  # Exercise the helper even when its event is a duplicate.
        self.assertTrue(await self.hub._end_engine_error_turn(session, "Codex", {"message": "engine failed"}))
        self.assertEqual(self.hub.get_session_view(sid)["last_turn_error"]["message"], "engine failed")
        self.assertGreaterEqual(session.last_turn_error_at, stamp)

    async def test_delete_cancels_a_queued_ticket_without_touching_a_process(self):
        self.set_limits(engines={"codex": 1})
        first = await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        async with self.client() as client:
            res = await client.delete(f"/api/sessions/{queued.session_id}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.json(),
            {"ok": True, "session_id": queued.session_id, "was_alive": False,
             "status": "queued", "cancelled": True},
        )
        self.assertNotIn(queued.session_id, self.hub.queued_launches)
        # The session that held the slot is untouched.
        self.assertIn(first.session_id, self.hub.sessions)

    async def test_archive_only_refuses_a_session_that_went_live_and_leaves_it_untouched(self):
        """F1: the archive's race -- ended at the last poll, resumed before the DELETE lands."""
        resumed = await self.spawn("codex-a")
        resumed.status = "completed"  # Exactly what the console's list showed.
        with patch.object(resumed, "is_process_alive", return_value=True):
            async with self.client() as client:
                res = await client.delete(f"/api/sessions/{resumed.session_id}?archive_only=true")
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(res.json(), {
            "detail": "Session has an active process and cannot be archived without terminating.",
            "error": "session_live",
        })
        # The process came back mid-archive and must still be there, with its status untouched.
        self.assertIs(self.hub.sessions.get(resumed.session_id), resumed)
        self.assertEqual(resumed.status, "completed")
        self.assertIsNone(resumed.end_reason)
        await self.hub.db.flush()
        self.assertIsNone((await self.hub.db.get_session_record(resumed.session_id)).get("archived_at"))

    async def test_archive_only_refuses_a_session_whose_turn_is_still_open(self):
        """A live status alone blocks the archive, even before the process answers."""
        starting = await self.spawn("codex-a")
        self.assertIn(starting.status, ("starting", "running"))
        async with self.client() as client:
            res = await client.delete(f"/api/sessions/{starting.session_id}?archive_only=true")
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(res.json()["error"], "session_live")
        self.assertIs(self.hub.sessions.get(starting.session_id), starting)
        self.assertEqual(starting.status, "starting")

    async def test_archive_only_refuses_a_queued_ticket(self):
        self.set_limits(engines={"codex": 1})
        holder = await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        async with self.client() as client:
            res = await client.delete(f"/api/sessions/{queued.session_id}?archive_only=true")
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(res.json()["error"], "session_live")
        # Admitted work: not cancelled, still holding its place behind the running session.
        self.assertIs(self.hub.queued_launches.get(queued.session_id), queued)
        self.assertIn(holder.session_id, self.hub.sessions)

    async def test_archive_only_archives_an_ended_session_cleanly(self):
        ended = await self.spawn("codex-a")
        ended.status, ended.end_reason = "completed", "exited"
        with patch.object(ended, "is_process_alive", return_value=False):
            async with self.client() as client:
                res = await client.delete(f"/api/sessions/{ended.session_id}?archive_only=true")
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["session_id"], ended.session_id)
        self.assertFalse(body["was_alive"])
        self.assertFalse(body["cancelled"])
        # V5: the archived row's end state is the truth, never the live `completed`.
        self.assertEqual(body["status"], "exited")
        self.assertNotIn(ended.session_id, self.hub.sessions)
        await self.hub.db.flush()
        row = await self.hub.db.get_session_record(ended.session_id)
        self.assertIsNotNone(row.get("archived_at"))
        self.assertEqual((row["status"], row["end_reason"]), ("exited", "exited"))

    async def test_archive_only_refuses_while_the_lifecycle_lock_is_held(self):
        """P1: a slow resume still owns the id, so an archive must refuse instead of cleaning up.

        The row is ended and its process is gone, so the liveness pre-check passes; the only thing
        standing between the archive and the row is the lifecycle (resume) lock. A lock that cannot
        be taken in time has to answer the same 409 `session_live` a live row does -- falling
        through would let archive cleanup overlap the resume that is bringing the row back.
        """
        ended = await self.spawn("codex-a")
        ended.status, ended.end_reason = "completed", "exited"
        lock = self.hub._resume_lock(ended.session_id)
        await lock.acquire()
        try:
            with patch.object(ended, "is_process_alive", return_value=False), \
                 patch.object(session_manager, "CLOSE_RESUME_LOCK_WAIT_SEC", 0.05):
                started = time.monotonic()
                async with self.client() as client:
                    res = await client.delete(f"/api/sessions/{ended.session_id}?archive_only=true")
                elapsed = time.monotonic() - started
        finally:
            lock.release()
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(res.json()["error"], "session_live")
        # It refused instead of waiting out the full 5 s backstop.
        self.assertLess(elapsed, 2.0)
        # Nothing was retired: the object is still the hub's, with its own end state.
        self.assertIs(self.hub.sessions.get(ended.session_id), ended)
        self.assertEqual(ended.status, "completed")
        self.assertEqual(ended.end_reason, "exited")
        await self.hub.db.flush()
        self.assertIsNone((await self.hub.db.get_session_record(ended.session_id)).get("archived_at"))
        # And once the lock is free the same archive goes through.
        with patch.object(ended, "is_process_alive", return_value=False):
            async with self.client() as client:
                again = await client.delete(f"/api/sessions/{ended.session_id}?archive_only=true")
        self.assertEqual(again.status_code, 200, again.text)
        self.assertNotIn(ended.session_id, self.hub.sessions)

    async def test_a_plain_delete_still_terminates_a_live_session(self):
        live = await self.spawn("codex-a")
        live.status = "completed"
        with patch.object(live, "is_process_alive", return_value=True):
            async with self.client() as client:
                res = await client.delete(f"/api/sessions/{live.session_id}")
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(res.json()["was_alive"])
        self.assertEqual(res.json()["status"], "terminated")
        self.assertNotIn(live.session_id, self.hub.sessions)

    async def test_a_console_spawn_is_refused_with_a_409_and_the_snapshot(self):
        self.set_limits(engines={"codex": 1, "claude": 2})
        first = await self.spawn("codex-a")
        async with self.client() as client:
            res = await client.post("/api/sessions", json={"profile_id": "codex-a", "task": "work"})
        self.assertEqual(res.status_code, 409)
        body = res.json()
        self.assertEqual(set(body), {"error", "message", "capacity"})
        self.assertEqual(body["error"], "capacity_full")
        self.assertIn("并发已满", body["message"])
        self.assertEqual(body["capacity"]["engine"], "codex")
        self.assertEqual(body["capacity"]["engine_limit"], 1)
        self.assertEqual(body["capacity"]["engine_active"], 1)
        self.assertEqual(body["capacity"]["group"], "zenmux")
        self.assertEqual(body["capacity"]["reason"], "capacity_full")
        # Refused means not created: no session, no queue ticket.
        self.assertEqual(set(self.hub.sessions), {first.session_id})
        self.assertEqual(self.hub.queued_launches, {})

    async def test_a_console_spawn_is_queue_refused_when_the_queue_is_off(self):
        self.set_limits(engines={"codex": 1}, max_queue=0)
        await self.spawn("codex-a")
        async with self.client() as client:
            res = await client.post("/api/sessions", json={"profile_id": "codex-a", "task": "work"})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["error"], "capacity_full")

    async def test_resume_refusal_is_a_409_with_the_capacity_block(self):
        capacity = {"engine": "codex", "engine_limit": 1, "engine_active": 1, "group": "zenmux",
                    "group_limit": 1, "group_active": 1, "at_capacity": True, "reason": "capacity_full"}
        error = CapacityError("codex 并发已满，无法恢复会话 s1", capacity=capacity)
        with patch.object(self.hub, "resume_subagent", new=AsyncMock(side_effect=error)):
            async with self.client() as client:
                res = await client.post("/api/sessions/s1/resume", json={"text": "go on"})
        self.assertEqual(res.status_code, 409)
        body = res.json()
        self.assertEqual(body["error"], "capacity_full")
        self.assertEqual(body["capacity"], capacity)
        self.assertIn("并发已满", body["message"])

    async def test_message_to_a_queued_ticket_is_a_409_and_writes_nothing(self):
        self.set_limits(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        async with self.client() as client:
            res = await client.post(f"/api/sessions/{queued.session_id}/message", json={"text": "hi"})
        self.assertEqual(res.status_code, 409)
        body = res.json()
        self.assertEqual(body["error"], "session_queued")
        self.assertEqual(body["queue"]["position"], 1)
        self.assertIn("排队", body["message"])
        self.assertNotIn(queued.session_id, self.hub.sessions)

    async def test_message_that_would_open_a_turn_is_refused_when_the_bucket_is_full(self):
        self.set_limits(engines={"codex": 1})
        idle = await self.spawn("codex-a", task="first turn")
        await self.hub.record_worker_event(idle.session_id,
                                          {"type": "turn_completed", "content": "done"})
        self.assertFalse(idle.turn_open)
        busy = await self.spawn("codex-a", task="second turn")  # takes the only slot
        # A TUI sitting between turns: its process is there, its turn is over.
        idle.status = "running"
        async with self.client() as client:
            res = await client.post(f"/api/sessions/{idle.session_id}/message", json={"text": "again"})
        self.assertEqual(res.status_code, 409)
        body = res.json()
        self.assertEqual(body["error"], "capacity_full")
        self.assertEqual(body["capacity"]["engine_active"], 1)
        self.assertEqual(body["capacity"]["engine_limit"], 1)
        self.assertTrue(busy.turn_open)
        # The follow-up did not open a turn: the slot went to the session that already held it.
        self.assertFalse(idle.turn_open)
        self.assertEqual(self.hub._concurrency_state("codex", "zenmux")["engine_active"], 1)

    async def test_launch_preview_says_whether_the_launch_would_queue(self):
        self.set_limits(engines={"codex": 1})
        await self.spawn("codex-a")
        async with self.client() as client:
            res = await client.post("/api/launch-preview", json={"profile_id": "codex-b"})
        body = res.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["concurrency"]["engine"], "codex")
        self.assertEqual(body["concurrency"]["group"], "zenmux")
        self.assertEqual(body["concurrency"]["engine_limit"], 1)
        self.assertEqual(body["concurrency"]["engine_active"], 1)
        self.assertTrue(body["concurrency"]["at_capacity"])

    async def test_launch_preview_is_at_capacity_only_on_the_group_that_is_full(self):
        self.set_limits(engines={"codex": 3}, groups={"codex": {"zenmux": 1}})
        await self.spawn("codex-a")  # occupies zenmux's only slot; the engine still has two
        async with self.client() as client:
            same_group = await client.post("/api/launch-preview", json={"profile_id": "codex-b"})
            other_group = await client.post("/api/launch-preview", json={"profile_id": "codex-c"})
        grouped = same_group.json()["concurrency"]
        self.assertEqual(grouped["group"], "zenmux")
        self.assertEqual(grouped["engine_limit"], 3)
        self.assertEqual(grouped["group_limit"], 1)
        self.assertEqual(grouped["group_active"], 1)
        self.assertTrue(grouped["at_capacity"])
        elsewhere = other_group.json()["concurrency"]
        self.assertEqual(elsewhere["group"], "direct")
        self.assertFalse(elsewhere["at_capacity"])


# --------------------------------------------------------------------------- the MCP tools

class SpawnQueueToolTests(_ApiCase):
    async def test_a_queued_spawn_returns_the_ticket_and_never_claims_a_delivery(self):
        self.set_limits(engines={"codex": 1})
        first = await self.call("spawn_subagent",
                                {"agent_type": "codex-a", "task": "first", "leaf_worker": True})
        self.assertIn(first["status"], ("starting", "running"))
        self.assertTrue(first["turn_open"])
        self.assertEqual(first["group"], "zenmux")
        self.assertIsNone(first["queue"])
        self.assertEqual(first["delivery"], {"accepted": True, "state": "queued"})

        second = await self.call("spawn_subagent",
                                 {"agent_type": "codex-a", "task": "second", "leaf_worker": True})
        self.assertEqual(second["status"], "queued")
        # No process, no text: the state must not read as an accepted delivery.
        self.assertEqual(second["delivery"], {"accepted": False, "state": "not_started"})
        self.assertFalse(second["turn_open"])
        self.assertEqual(second["group"], "zenmux")
        self.assertEqual(second["queue"]["position"], 1)
        self.assertEqual(second["queue"]["engine_limit"], 1)
        self.assertEqual(second["queue"]["engine_active"], 1)
        self.assertEqual(second["queue"]["group_queued"], 1)
        self.assertTrue(second["wait_handle"])
        # The ids the parent was given are real, and its handle is the one the launch will see.
        self.assertNotIn(second["session_id"], self.hub.sessions)
        self.assertIn(second["session_id"], self.hub.queued_launches)
        self.assertEqual(self.hub.queued_launches[second["session_id"]].wait_handle,
                         second["wait_handle"])
        self.assertIn(second["session_id"],
                      self.hub.wait_inbox.session_ids_for(second["wait_handle"]))

    async def test_a_full_queue_refuses_the_spawn_with_the_snapshot(self):
        self.set_limits(engines={"codex": 1}, max_queue=0)
        await self.spawn("codex-a")
        with self.assertRaises(Exception) as caught:
            await self.call("spawn_subagent",
                            {"agent_type": "codex-a", "task": "second", "leaf_worker": True})
        text = str(caught.exception)
        self.assertIn("并发上限拒绝", text)
        self.assertIn("capacity_full", text)
        self.assertEqual(self.hub.queued_launches, {})

    async def test_a_batch_mixes_started_and_queued_specs_on_one_handle(self):
        self.set_limits(engines={"codex": 1})
        data = await self.call("spawn_subagents", {"specs": [
            {"agent_type": "codex-a", "task": "one", "leaf_worker": True},
            {"agent_type": "codex-c", "task": "two", "leaf_worker": True},
            {"agent_type": "codex-b", "task": "three", "leaf_worker": True},
        ]})
        self.assertEqual(data["queued_count"], 2)
        statuses = [entry["status"] for entry in data["sessions"]]
        self.assertNotEqual(statuses[0], "queued")
        self.assertEqual(statuses[1:], ["queued", "queued"])
        groups = [entry["group"] for entry in data["sessions"]]
        self.assertEqual(groups, ["zenmux", "direct", "zenmux"])
        self.assertEqual([entry["queue"] is not None for entry in data["sessions"]],
                         [False, True, True])
        # One handle for the batch: the live member carries it, the tickets remember it.
        live_id = data["sessions"][0]["session_id"]
        self.assertEqual(self.hub.sessions[live_id].wait_handle, data["wait_handle"])
        for entry in data["sessions"][1:]:
            self.assertEqual(self.hub.queued_launches[entry["session_id"]].wait_handle,
                             data["wait_handle"])

    async def test_a_batch_reports_the_spec_the_queue_refused(self):
        self.set_limits(engines={"codex": 1, "claude": 1}, max_queue=1)
        await self.spawn("codex-a")  # holds the codex slot
        data = await self.call("spawn_subagents", {"specs": [
            {"agent_type": "codex-a", "task": "one", "leaf_worker": True},   # queued
            {"agent_type": "codex-c", "task": "two", "leaf_worker": True},   # queue already full
        ]})
        self.assertTrue(data["partial"])
        self.assertEqual(data["rejected"][0]["index"], 1)
        self.assertEqual(data["rejected"][0]["agent_type"], "codex-c")
        refusal = data["rejected"][0]["error"]
        self.assertEqual(refusal["error"], "queue_full")
        self.assertEqual(refusal["capacity"]["reason"], "queue_full")
        self.assertIn("并发已满", refusal["message"])
        self.assertEqual(data["queued_count"], 1)
        self.assertEqual(data["queue_depth"], 1)
        # The accepted spec still holds the batch handle; nothing was orphaned for the refused one.
        self.assertEqual(len(data["sessions"]), 1)
        self.assertLess(len(self.hub.queued_launches), 2)

    async def test_a_batch_that_is_entirely_refused_raises_and_mints_no_handle(self):
        self.set_limits(engines={"codex": 1}, max_queue=0)
        await self.spawn("codex-a")
        with self.assertRaises(Exception) as caught:
            await self.call("spawn_subagents", {"specs": [
                {"agent_type": "codex-a", "task": "one", "leaf_worker": True},
                {"agent_type": "codex-c", "task": "two", "leaf_worker": True},
            ]})
        self.assertIn("no_spec_accepted", str(caught.exception))
        self.assertEqual(self.hub.queued_launches, {})
        # No orphan session object survives a refused spec: only the pre-existing one is listed.
        self.assertEqual(len(self.hub.sessions), 1)

    async def test_send_to_a_queued_ticket_is_refused_without_typing(self):
        self.set_limits(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        data = await self.call("send_to_subagent",
                               {"session_id": queued.session_id, "text": "go on"})
        self.assertFalse(data["accepted"])
        self.assertEqual(data["error"], "session_queued")
        self.assertEqual(data["status"], "queued")
        self.assertEqual(data["delivery"], {"delivered": False, "reason": "session_queued"})
        self.assertEqual(data["queue"]["position"], 1)
        self.assertIn("排队", data["message"])
        # Nothing was written and nothing was resumed: the id never became a session.
        self.assertNotIn(queued.session_id, self.hub.sessions)

    async def test_send_that_would_open_a_turn_reports_the_full_bucket(self):
        self.set_limits(engines={"codex": 1})
        idle = await self.spawn("codex-a", task="first turn")
        await self.hub.record_worker_event(idle.session_id,
                                          {"type": "turn_completed", "content": "done"})
        busy = await self.spawn("codex-a", task="second turn")
        idle.status = "running"  # a TUI between turns: a process, no open turn
        data = await self.call("send_to_subagent", {"session_id": idle.session_id, "text": "again"})
        self.assertFalse(data["accepted"])
        self.assertEqual(data["error"], "capacity_full")
        self.assertEqual(data["delivery"]["delivered"], False)
        self.assertEqual(data["delivery"]["reason"], "capacity_full")
        self.assertEqual(data["capacity"]["engine_limit"], 1)
        self.assertFalse(idle.turn_open)
        self.assertTrue(busy.turn_open)

    async def test_resume_refusal_is_a_tool_error_with_the_snapshot(self):
        error = CapacityError("codex 并发已满，无法恢复会话 s1",
                              capacity={"engine": "codex", "engine_limit": 1, "at_capacity": True})
        with patch.object(self.hub, "resume_subagent", new=AsyncMock(side_effect=error)):
            with self.assertRaises(Exception) as caught:
                await self.call("resume_subagent", {"session_id": "s1", "text": "go on"})
        text = str(caught.exception)
        self.assertIn("并发上限拒绝", text)
        self.assertIn('"at_capacity": true', text)


class SessionReportingToolTests(_ApiCase):
    async def test_list_active_sessions_counts_the_queued_tickets(self):
        self.set_limits(engines={"codex": 1})
        live = await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        data = await self.call("list_active_sessions", {"view": "compact"})
        self.assertEqual(data["active_count"], 2)
        self.assertEqual(data["queued_count"], 1)
        entries = data["active_sessions"]
        self.assertEqual([e["session_id"] for e in entries], [live.session_id, queued.session_id])
        self.assertEqual([e["status"] for e in entries], ["starting", "queued"])
        self.assertEqual([e["group"] for e in entries], ["zenmux", "zenmux"])
        self.assertEqual([e["turn_open"] for e in entries], [True, False])
        self.assertEqual(entries[1]["queue"]["position"], 1)
        self.assertIsNone(entries[0]["queue"])
        # A status filter keeps the queue members that match, and recounts them.
        only_queued = await self.call("list_active_sessions", {"status_filter": ["queued"]})
        self.assertEqual([e["session_id"] for e in only_queued["active_sessions"]],
                         [queued.session_id])
        self.assertEqual(only_queued["queued_count"], 1)

    async def test_list_active_sessions_full_view_carries_the_same_fields(self):
        self.set_limits(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        data = await self.call("list_active_sessions", {"view": "full"})
        self.assertEqual(data["queued_count"], 1)
        ticket = data["active_sessions"][1]
        self.assertEqual(ticket["status"], "queued")
        self.assertEqual(ticket["group"], "zenmux")
        self.assertEqual(ticket["queue"]["position"], 1)
        self.assertFalse(ticket["turn_open"])

    async def test_mine_keeps_the_queued_tickets_this_parent_spawned(self):
        self.set_limits(engines={"codex": 1})
        mine = {"pid": 111, "process": "parent.exe"}
        theirs = {"pid": 222, "process": "other.exe"}
        for _ in range(2):
            await self.hub.create_session("codex-a", task="work", cwd=str(self.root),
                                          launch_source="agent", spawned_by=mine, title="t")
        with patch.object(self.server, "_mcp_caller", new=AsyncMock(return_value=mine)):
            own = await self.call("list_active_sessions", {"mine": True})
        self.assertEqual(own["active_count"], 2)
        self.assertEqual(own["queued_count"], 1)
        with patch.object(self.server, "_mcp_caller", new=AsyncMock(return_value=theirs)):
            other = await self.call("list_active_sessions", {"mine": True})
        self.assertEqual(other["active_count"], 0)

    async def test_status_and_trace_of_a_queued_ticket_is_a_snapshot(self):
        self.set_limits(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        with patch.object(self.hub, "summarize_transcript", new=AsyncMock(
                side_effect=AssertionError("a queued ticket must not read a transcript"))):
            data = await self.call("get_subagent_status_and_trace",
                                   {"session_id": queued.session_id})
        self.assertEqual(data["status"], "queued")
        self.assertEqual(data["turn_id"], queued.turn_id)
        self.assertIn("排队中", data["current_activity"])
        self.assertEqual(data["queue"]["position"], 1)
        self.assertEqual(data["group"], "zenmux")
        self.assertFalse(data["turn_open"])
        self.assertIsNone(data["pending_interaction"])
        self.assertIsNone(data["final_response"])

    async def test_final_response_of_a_queued_ticket_is_not_an_answer(self):
        self.set_limits(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        with patch.object(self.hub, "get_subagent_final_response", new=AsyncMock(
                side_effect=AssertionError("a queued ticket has no stored answer"))):
            data = await self.call("get_subagent_final_response",
                                   {"session_id": queued.session_id})
        self.assertEqual(data["status"], "queued")
        self.assertIsNone(data["final_response"])
        self.assertEqual(data["queue"]["position"], 1)
        self.assertIn("排队", data["note"])

    async def test_terminate_cancels_a_queued_ticket(self):
        self.set_limits(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        data = await self.call("terminate_subagent", {"session_id": queued.session_id})
        self.assertTrue(data["terminated"])
        self.assertTrue(data["cancelled"])
        self.assertFalse(data["was_alive"])
        self.assertEqual(data["status"], "queued")
        self.assertNotIn(queued.session_id, self.hub.queued_launches)

    async def test_collect_skips_or_cancels_a_queued_ticket(self):
        self.set_limits(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        with patch.object(self.hub.wait_inbox, "session_ids_for_async", new=AsyncMock(return_value=[queued.session_id])):
            done_only = await self.call("collect_and_terminate", {"wait_handle": "wh_q"})
        self.assertEqual(done_only["collected"], [])
        self.assertEqual(done_only["skipped"],
                         [{"session_id": queued.session_id, "status": "queued",
                           "reason": "queued"}])
        self.assertIn(queued.session_id, self.hub.queued_launches)

        with patch.object(self.hub.wait_inbox, "session_ids_for_async", new=AsyncMock(return_value=[queued.session_id])):
            all_of_them = await self.call("collect_and_terminate",
                                          {"wait_handle": "wh_q", "only_completed": False})
        entry = all_of_them["collected"][0]
        self.assertEqual(entry["status"], "queued")
        self.assertTrue(entry["interrupted"])
        self.assertTrue(entry["cancelled"])
        self.assertEqual(entry["final_response"], "")
        self.assertNotIn(queued.session_id, self.hub.queued_launches)

    async def test_profiles_and_discovery_carry_the_concurrency_summary(self):
        self.set_limits(engines={"codex": 1})
        await self.spawn("codex-a")
        await self.spawn("codex-a")  # queued: the one slot is taken
        compact = await self.call("list_agent_profiles", {"view": "compact"})
        self.assertEqual(compact["concurrency"]["config"]["engines"], {"codex": 1})
        self.assertEqual(compact["concurrency"]["usage"]["codex"]["active"], 1)
        self.assertEqual(compact["concurrency"]["usage"]["codex"]["queued"], 1)
        self.assertEqual(compact["concurrency"]["queue_depth"], 1)
        # The per-ticket views stay on list_active_sessions; this body is the summary.
        self.assertNotIn("queued", compact["concurrency"])
        full = await self.call("list_agent_profiles", {"view": "full"})
        self.assertEqual(full["concurrency"]["usage"]["codex"]["queued"], 1)
        discovery = await self.call("discover_agent_models_and_thinking_levels", {})
        self.assertEqual(discovery["concurrency"]["usage"]["codex"]["active"], 1)


class ConfigChangeApiTests(_ApiCase):
    async def test_global_patch_validates_before_writing(self):
        before = self.profiles.read_bytes()
        async with self.client() as client:
            for content in ("[]", "null", "{", "{}", '{"unknown":1}', '{"default":2,"unknown":1}',
                            '{"default":true}', '{"default":-1}', '{"default":65}', '{"default":2.0}',
                            '{"max_queue":false}', '{"max_queue":-1}', '{"max_queue":1001}',
                            '{"max_queue":null}', '{"max_queue":"2"}', '{"default":3,"max_queue":false}'):
                with self.subTest(content=content):
                    res = await client.patch("/api/concurrency", content=content)
                    self.assertEqual(res.status_code, 400, res.text)
                    body = res.json()
                    self.assertIs(body["ok"], False)
                    self.assertEqual(body["error"], "invalid_concurrency")
                    self.assertEqual(body["detail"], body["message"])
                    self.assertEqual(self.profiles.read_bytes(), before)

    async def test_disjoint_global_patches_preserve_limits_and_timeout(self):
        self.set_limits(default=1, engines={"codex": 3}, groups={"codex": {"test": 2}}, max_queue=5)
        doc = json.loads(self.profiles.read_text(encoding="utf-8"))
        doc["concurrency"]["queue_timeout_sec"] = 120
        self.hub._write_profiles_file(doc)
        async with self.client() as client:
            replies = await asyncio.gather(
                client.patch("/api/concurrency", json={"default": 64}),
                client.patch("/api/concurrency", json={"max_queue": 1000}),
            )
            for reply in replies:
                self.assertEqual(reply.status_code, 200, reply.text)
                self.assertIs(reply.json()["ok"], True)
                self.assertIn("profiles", reply.json())
            saved = json.loads(self.profiles.read_text(encoding="utf-8"))["concurrency"]
            self.assertEqual(saved, {**doc["concurrency"], "default": 64, "max_queue": 1000})
            for clear in (None, 0):
                if clear == 0:
                    await client.patch("/api/concurrency", json={"default": 2})
                reply = await client.patch("/api/concurrency", json={"default": clear})
                config = reply.json()["concurrency"]["config"]
                self.assertIsNone(config["default"])
                self.assertEqual(config["max_queue"], 1000)
                self.assertEqual(config["queue_timeout_sec"], 120)

    async def test_console_queue_opt_in_and_lowering_global_limits(self):
        self.set_limits(default=2, max_queue=1)
        launch = {"profile_id": "codex-a", "task": "test", "cwd": str(self.root)}
        async with self.client() as client:
            for opt_in in (None, 1, "true"):
                res = await client.post("/api/sessions", json={**launch, "queue_if_full": opt_in})
                self.assertEqual(res.status_code, 400, res.text)
            first = await client.post("/api/sessions", json=launch)
            second = await client.post("/api/sessions", json={**launch, "queue_if_full": True})
            self.assertEqual((first.status_code, second.status_code), (200, 200))
            for body in (launch, {**launch, "queue_if_full": False}):
                blocked = await client.post("/api/sessions", json=body)
                self.assertEqual(blocked.status_code, 409, blocked.text)
                self.assertEqual(blocked.json()["error"], "capacity_full")
            queued = await client.post("/api/sessions", json={**launch, "queue_if_full": True})
            self.assertEqual(queued.status_code, 202, queued.text)
            ticket = queued.json()["session"]
            self.assertEqual((ticket["status"], ticket["launch_source"]), ("queued", "user"))
            self.assertIsInstance(ticket["queue"], dict)
            full = await client.post("/api/sessions", json={**launch, "queue_if_full": True})
            self.assertEqual(full.status_code, 409)
            self.assertEqual(full.json()["error"], "queue_full")
            self.assertEqual(full.json()["capacity"]["queue_depth"], 1)
            empty = await client.post("/api/sessions", json={**launch, "task": "", "queue_if_full": True})
            self.assertEqual(empty.status_code, 200, empty.text)
            reduced = await client.patch("/api/concurrency", json={"default": 1, "max_queue": 0})
            self.assertEqual(reduced.status_code, 200, reduced.text)
            self.assertEqual(reduced.json()["concurrency"]["queue_depth"], 1)
            disabled = await client.post("/api/sessions", json={**launch, "queue_if_full": True})
            self.assertEqual(disabled.status_code, 409)
            self.assertEqual(disabled.json()["error"], "capacity_full")
            self.assertEqual(disabled.json()["capacity"]["engine_active"], 2)
            self.assertEqual(disabled.json()["capacity"]["max_queue"], 0)
            self.assertIn(ticket["session_id"], self.hub.queued_launches)
            raised = await client.patch("/api/concurrency", json={"default": 3})
            self.assertEqual(raised.status_code, 200, raised.text)
        await self.settle()
        self.assertIn(ticket["session_id"], self.hub.sessions)
        self.assertEqual(self.hub.sessions[ticket["session_id"]].launch_source, "user")

    async def test_profile_create_only_is_serialized_and_regular_saves_can_update(self):
        profile = {"id": "codex-copy", "name": "New Profile", "engine": "codex", "command": "codex",
                   "create_only": True}
        async with self.client() as client:
            replies = await asyncio.gather(*(client.post("/api/profiles", json=profile) for _ in range(2)))
            self.assertEqual(sorted(reply.status_code for reply in replies), [200, 409])
            conflict = next(reply.json() for reply in replies if reply.status_code == 409)
            self.assertIs(conflict["ok"], False)
            self.assertEqual(conflict["code"], "profile_exists")
            self.assertIn(profile["id"], conflict["detail"])
            builtin = await client.post("/api/profiles", json={"id": "pwsh", "create_only": True})
            self.assertEqual(builtin.status_code, 409, builtin.text)
            updated = await client.post("/api/profiles", json={**profile, "name": "Updated", "create_only": False})
            self.assertEqual(updated.status_code, 200, updated.text)
            self.assertEqual(updated.json()["profile"]["name"], "Updated")
            saved = json.loads(self.profiles.read_text(encoding="utf-8"))["profiles"][profile["id"]]
            self.assertNotIn("create_only", saved)

    async def test_settings_routes_reject_malformed_nonobject_and_invalid_field_values(self):
        endpoints = {
            "/api/profiles": ('{"id":"copy","create_only":1}', '{"id":"copy","create_only":null}'),
            "/api/routing-guide": ('{"global_routing_instructions":[]}',),
            "/api/engines/codex/models/toggle": (
                '{"model":"a","enabled":"false"}', '{"model":"a","enabled":null}',
                '{"model":[],"enabled":true}', '{"model":"a","note":false}',
            ),
        }
        before = self.profiles.read_bytes()
        async with self.client() as client:
            for path, invalid in endpoints.items():
                for content in ("{", "[]", "null", '"text"', *invalid):
                    with self.subTest(path=path, body=content):
                        res = await client.post(path, content=content)
                        self.assertEqual(res.status_code, 400, res.text)
                        self.assertEqual(set(res.json()), {"detail"})
                        self.assertEqual(self.profiles.read_bytes(), before)

    """P0-2: a config change writes the file off the loop and cancels the queue on the loop."""

    async def test_disabling_an_engine_over_http_cancels_its_queue(self):
        self.set_limits(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        async with self.client() as client:
            res = await client.post("/api/engines/codex/toggle", json={"enabled": False})
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["engine_info"]["enabled"])
        await self.settle()
        self.assertEqual(self.hub.queued_launches, {})
        await self.hub.db.flush()
        row = await self.hub.db.get_session_record(queued.session_id)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["end_reason"], "engine_disabled")

    async def test_deleting_a_profile_over_http_cancels_its_queue(self):
        self.set_limits(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-b")
        async with self.client() as client:
            res = await client.delete("/api/profiles/codex-b")
        self.assertEqual(res.status_code, 200)
        await self.settle()
        self.assertEqual(self.hub.queued_launches, {})
        await self.hub.db.flush()
        row = await self.hub.db.get_session_record(queued.session_id)
        self.assertEqual(row["end_reason"], "profile_deleted")

    async def test_raising_a_cap_over_http_drains_the_queue(self):
        self.set_limits(engines={"codex": 1})
        await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
        self.assertIn(queued.session_id, self.hub.queued_launches)
        async with self.client() as client:
            res = await client.post("/api/engines/codex/concurrency",
                                    json={"max_concurrency": 2})
        self.assertEqual(res.status_code, 200)
        await self.settle()
        self.assertIn(queued.session_id, self.hub.sessions)
        self.assertEqual(self.hub.queued_launches, {})


class LaunchInFlightApiTests(_ApiCase):
    """P1-1: a launch that left the queue is visible as `starting` on every surface."""

    async def start_launching(self):
        self.set_limits(engines={"codex": 1})
        first = await self.spawn("codex-a")
        queued = await self.spawn("codex-a")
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
                return queued, gate
        self.fail("the drain never started the queued launch")

    async def test_the_console_sees_it_starting_and_never_404s(self):
        queued, gate = await self.start_launching()
        queued.profile_snapshot["spawned_by"] = {"process": "/opt/local/runner", "pid": 42, "token": "secret"}
        async with self.client() as client:
            sessions = await client.get("/api/sessions")
            one = await client.get(f"/api/sessions/{queued.session_id}")
            msg = await client.post(f"/api/sessions/{queued.session_id}/message",
                                    json={"text": "hi"})
        ticket = next(s for s in sessions.json()["sessions"]
                      if s["session_id"] == queued.session_id)
        self.assertEqual(ticket["status"], "starting")
        self.assertIsNone(ticket["queue"])
        self.assertTrue(ticket["launch_pending"])
        self.assertEqual(ticket["spawned_by"], {"process": "runner", "pid": 42})
        self.assertEqual((ticket["undelivered_count"], ticket["undelivered_since"], ticket["last_turn_error_at"]),
                         (0, None, None))
        self.assertEqual(one.status_code, 200)
        self.assertEqual(one.json()["status"], "starting")
        self.assertEqual(msg.status_code, 409)
        self.assertEqual(msg.json()["error"], "session_starting")
        gate.set()
        await self.settle()
        self.assertIn(queued.session_id, self.hub.sessions)

    async def test_the_mcp_tools_read_it_as_a_ticket(self):
        queued, gate = await self.start_launching()
        sent = await self.call("send_to_subagent",
                               {"session_id": queued.session_id, "text": "go on"})
        self.assertFalse(sent["accepted"])
        self.assertEqual(sent["error"], "session_starting")
        self.assertEqual(sent["status"], "starting")
        self.assertIsNone(sent["queue"])
        self.assertEqual(sent["delivery"], {"delivered": False, "reason": "session_starting"})
        status = await self.call("get_subagent_status_and_trace",
                                 {"session_id": queued.session_id})
        self.assertEqual(status["status"], "starting")
        self.assertTrue(status["turn_open"])
        final = await self.call("get_subagent_final_response", {"session_id": queued.session_id})
        self.assertEqual(final["status"], "starting")
        self.assertIsNone(final["final_response"])
        listed = await self.call("list_active_sessions", {"view": "compact"})
        ids = [entry["session_id"] for entry in listed["active_sessions"]]
        self.assertIn(queued.session_id, ids)
        gate.set()
        await self.settle()

    async def test_archive_only_refuses_a_launch_in_flight(self):
        """F1: the ticket owns a slot even though its spawn has not registered a session yet."""
        queued, gate = await self.start_launching()
        async with self.client() as client:
            res = await client.delete(f"/api/sessions/{queued.session_id}?archive_only=true")
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(res.json()["error"], "session_live")
        self.assertIn(queued.session_id, self.hub._launching_queued)
        self.assertFalse(queued.cancelled_while_launching)
        gate.set()
        await self.settle()
        self.assertIn(queued.session_id, self.hub.sessions)

    async def test_terminate_cancels_a_launch_in_flight(self):
        queued, gate = await self.start_launching()
        data = await self.call("terminate_subagent", {"session_id": queued.session_id})
        self.assertTrue(data["terminated"])
        self.assertTrue(data["cancelled"])
        self.assertEqual(data["status"], "starting")
        self.assertFalse(data["was_alive"])
        gate.set()
        await self.settle()
        self.assertNotIn(queued.session_id, self.hub.sessions)
        self.assertNotIn(queued.session_id, self.hub._launching_queued)


if __name__ == "__main__":
    unittest.main()
