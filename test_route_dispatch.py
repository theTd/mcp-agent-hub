"""Dispatch through the real queue, persistence worker and engine error handler."""
import json
import threading
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import routing_presets
from engine_errors import classify_engine_error
from test_engine_concurrency import _ConcurrencyCase


class RouteDispatch(_ConcurrencyCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        data = json.loads(self.profiles.read_text(encoding="utf-8"))
        data["routing_presets"] = dict(
            version=2, revision=2, active="main", previous=None,
            items=[dict(id=k, name=k, description="", version=1, instructions=k + "-rules")
                   for k in ("main", "project", "parent", "spare")],
            policy=dict(projects={str(self.root): "project"}, sessions={"p": "parent"},
                        fallbacks={"project": "spare"}, fallback_minutes=10))
        self.profiles.write_text(json.dumps(data), encoding="utf-8")
        self.set_concurrency(engines={"codex": 1})

    async def test_queue_and_archive(self):
        hub = self.hub
        first = await self.spawn(task="quota")
        self.assertEqual(first.profile_snapshot["routing_preset"]["source"], "project")
        critic = hub.routing_critic
        audited = []

        async def audit(request, context, *, spec_hash):
            audited.append(context)
            return dict(critic.failed_row(request, context, "internal_error"),
                        status="complete", verdict="MATCH", reason_code=None)

        # The queued launch is audited at enqueue time, with the guidance of the project it runs in.
        with patch.object(critic, "_config", replace(critic.config, enabled=True)), patch.object(
                critic, "review", AsyncMock(side_effect=audit)):
            queued = await hub.create_session("codex-a", cwd=str(self.root), task="next",
                                              launch_source="agent", spawned_by={"hub_session_id": "p"})
        self.assertEqual(len(audited), 1)
        self.assertEqual(json.loads(audited[0].canonical_json)["global_routing_instructions"], "project-rules")
        sid = queued.session_id
        stamp = dict(id="project", name="project", source="project", revision=2)
        self.assertEqual(hub.get_session_view(sid)["routing_preset"], stamp)
        self.assertEqual((await self.row(sid))["profile_snapshot"]["routing_preset"], stamp)
        hub.routing_presets["policy"]["projects"].clear()
        cached = hub._routing_context
        with patch.object(critic, "_config", replace(critic.config, enabled=True)), patch.object(
                critic, "review", AsyncMock()) as review:
            await hub.record_worker_event(first.session_id, {"type": "turn_completed",
                                          "data": {"outcome": "error", "error_kind": "quota"}})
            await self.settle()
            # A queued launch is audited when it is queued, never again when it is dequeued.
            review.assert_not_awaited()
        self.assertIs(cached, hub._routing_context)
        self.assertNotIn("failovers", hub.routing_presets)
        self.assertEqual(hub.get_session_view(sid)["routing_preset"], stamp)
        await hub.close_session(sid)
        await hub.db.flush()
        self.assertEqual((await hub.get_archive_record(sid))["routing_preset"], stamp)
        self.assertEqual((await hub.list_archive())["sessions"][0]["routing_preset"], stamp)
        history = await hub.db.list_persisted_sessions()
        row = next(r for r in history if r["session_id"] == sid)
        self.assertEqual(row["routing_preset"], stamp)
        self.assertNotIn("profile_snapshot", row)

    async def test_only_classified_quota(self):
        hub = self.hub
        loop_thread = threading.get_ident()
        threads = []

        def fallback(data, route):
            threads.append(threading.get_ident())
            return original(data, route)

        original = routing_presets.quota_fallback
        with patch.object(routing_presets, "quota_fallback", fallback):
            first = await self.spawn(task="insufficient_quota")
            await hub._end_engine_error_turn(first, "codex", classify_engine_error("429 Too Many Requests"))
            self.assertEqual(first.last_turn_error["kind"], "rate_limit")
            self.assertEqual(threads, [])
            second = await self.spawn()
            await hub._end_engine_error_turn(second, "codex", classify_engine_error("insufficient_quota"))
            self.assertEqual(len(threads), 1)
            self.assertNotEqual(threads[0], loop_thread)
        self.assertEqual(len(hub.sessions), 2)
        self.assertEqual(second.profile_snapshot["routing_preset"]["id"], "project")
        disk = json.loads(self.profiles.read_text(encoding="utf-8"))
        self.assertEqual(disk["routing_presets"]["failovers"]["project"]["id"], "spare")
        spare = await self.spawn()
        self.assertEqual(spare.profile_snapshot["routing_preset"]["source"], "fallback")
        with patch.object(hub, "_write_profiles_file") as write:
            await hub._end_engine_error_turn(spare, "codex", classify_engine_error("insufficient_quota"))
            write.assert_not_called()

    async def test_markdown_override(self):
        for build in (self.hub.build_routing_guide_markdown, self.hub.build_routing_only_markdown):
            self.assertIn("main-rules", build())
            self.assertIn("alternate", build(instructions_override="alternate"))
            self.assertNotIn("main-rules", build(instructions_override=""))
            self.assertIn("main-rules", build())
