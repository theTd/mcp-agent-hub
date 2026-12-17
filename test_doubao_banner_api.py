"""The console's Doubao shared-service degradation feed: one structured, read-only object.

`/api/sessions` (the console poll), `/health` and `/api/telemetry/snapshot` carry
`doubao_dispatch_degraded`: `None` while the shared service is healthy, otherwise the stage,
reason, worker, detection time, the live count of affected Doubao sessions and the targeted
recovery command a person may run. The hub itself never stops `doubao.exe --type=service`.
"""

import json
import os
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

from doubao_session_record import parse_doubao_dispatch_lifecycle_row
from session_manager import DOUBAO_DEGRADED_WARNING_SUFFIX, HubSessionManager

EXPECTED_COMMAND = (
    "Get-CimInstance Win32_Process -Filter \"Name='doubao.exe'\" | "
    "Where-Object CommandLine -like '*--type=service*' | "
    "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
)


def lifecycle_row(stamp: datetime, *, stage: str, enabled=None, reason: str = "", worker: str = "") -> bytes:
    """One native-log row in the exact shape Doubao writes (see test_doubao_integration)."""
    payload = {"eventName": "cli_dispatch_lifecycle", "stage": stage, "reason": reason, "worker": worker}
    if enabled is not None:
        payload["enabled"] = enabled
    timestamp = stamp.strftime("%m%d/%H%M%S.%f")[:-3]
    return (f"[86244:116924:{timestamp}:INFO:aha\\doubao_cli\\runtime_console_delegate.cc:83]"
            f" [JS worker={worker or '...'}] [info] [cli-chat] {json.dumps(payload)}\n").encode()


class FakeSession(SimpleNamespace):
    """Only what the degradation projection and the telemetry snapshot read of a live session."""

    def to_dict(self):
        return {"session_id": self.session_id, "engine": self.engine, "status": self.status}


def doubao(session_id: str, status: str, activity: str = "Running tool… (12s)", engine: str = "doubao") -> Any:
    return FakeSession(session_id=session_id, engine=engine, status=status, current_activity=activity)


class DoubaoBannerApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # The real transition code, without a database or discovery: the record the API reads is
        # produced by `_apply_doubao_dispatch_lifecycle_event` exactly as the live watcher does it.
        self.manager = object.__new__(HubSessionManager)
        self.manager.doubao_dispatch_degraded = {}
        self.manager.doubao_dispatch_ready_at = 0.0
        self.watched = doubao("db-watch", "running")
        self.sessions = {
            "db-run": doubao("db-run", "running"),
            "db-wait": doubao("db-wait", "waiting_parent"),
            "db-done": doubao("db-done", "completed"),
            "cx-run": doubao("cx-run", "running", engine="codex"),
        }
        self.hub = Mock(global_seq=7, worker_events=[], sessions=self.sessions, core=None)
        self.hub.live_session_views.return_value = []
        self.hub.db.list_persisted_sessions = AsyncMock(return_value=[])
        self.hub.db.count_archived = AsyncMock(return_value=0)
        self.hub.db.status.return_value = {"ok": True}
        self.hub.concurrency_payload.return_value = {}
        self.hub.hub_default_cwd.return_value = "E:\\work"

    def apply(self, row: bytes) -> None:
        event = parse_doubao_dispatch_lifecycle_row(row, year=datetime.now().year)
        self.assertIsNotNone(event)
        self.manager._apply_doubao_dispatch_lifecycle_event(self.watched, cast(dict, event))
        self.hub.doubao_dispatch_degraded = self.manager.doubao_dispatch_degraded

    async def payloads(self, polls: int = 1):
        """Import `server` once (no database, no discovery) and read every console feed.

        With `polls > 1` the session poll is repeated inside the same import, the way a running
        hub answers the console every 2.5 s; the extra answers come back as a list at the end.
        """
        with patch.dict(sys.modules), patch.dict(os.environ), \
                patch("session_manager.HubSessionManager", return_value=self.hub):
            import server
            with patch.object(server, "hub", self.hub):
                sessions = await server.api_list_sessions()
                health = await server.api_health()
                telemetry = await server.api_telemetry_snapshot()
                routes = [getattr(route, "path", "") for route in server.app.routes]
                again = [await server.api_list_sessions() for _ in range(polls - 1)]
        return sessions, health, telemetry, routes, again

    async def test_degraded_lifecycle_event_is_structured_on_every_console_read(self):
        stamp = datetime(datetime.now().year, 12, 16, 9, 30, 15, 250000)
        self.apply(lifecycle_row(stamp, stage="failed", enabled=False, reason="ws closed", worker="w9"))
        sessions, health, telemetry, *_ = await self.payloads()
        degraded = sessions["doubao_dispatch_degraded"]
        self.assertEqual(degraded, health["doubao_dispatch_degraded"])
        self.assertEqual(degraded, telemetry["doubao_dispatch_degraded"])
        self.assertIs(degraded["degraded"], True)
        self.assertEqual(degraded["source"], "dispatch_lifecycle")
        self.assertEqual(degraded["stage"], "failed")
        self.assertEqual(degraded["reason"], "ws closed")
        self.assertEqual(degraded["worker"], "w9")
        # Epoch seconds, like every other console timestamp, plus the native ISO text.
        self.assertAlmostEqual(degraded["detected_at"], stamp.timestamp(), places=3)
        self.assertTrue(degraded["detected_at_text"].startswith(stamp.strftime("%Y-%m-%dT%H:%M:%S")))
        # Live Doubao sessions only: completed rows and other engines do not ride the service.
        self.assertEqual(degraded["affected_sessions"], 2)
        self.assertEqual(sorted(degraded["affected_session_ids"]), ["db-run", "db-wait"])
        self.assertEqual(degraded["recovery_command"], EXPECTED_COMMAND)
        json.dumps(sessions, ensure_ascii=False)

    async def test_affected_count_follows_the_live_sessions(self):
        self.apply(lifecycle_row(datetime.now(), stage="stopped", reason="idle", worker="w1"))
        self.sessions["db-run"].status = "completed"
        self.sessions["db-new"] = doubao("db-new", "starting")
        self.sessions["db-rec"] = doubao("db-rec", "recovering")
        sessions, *_ = await self.payloads()
        degraded = sessions["doubao_dispatch_degraded"]
        self.assertEqual(degraded["stage"], "stopped")
        self.assertEqual(sorted(degraded["affected_session_ids"]), ["db-new", "db-rec", "db-wait"])
        self.assertEqual(degraded["affected_sessions"], 3)

    async def test_ready_event_clears_to_null(self):
        stamp = datetime.now()
        self.apply(lifecycle_row(stamp, stage="cleanup_failed", reason="dispose", worker="w2"))
        sessions, *_ = await self.payloads()
        self.assertEqual(sessions["doubao_dispatch_degraded"]["stage"], "cleanup_failed")
        self.apply(lifecycle_row(stamp, stage="ready"))
        sessions, health, telemetry, *_ = await self.payloads()
        self.assertIsNone(sessions["doubao_dispatch_degraded"])
        self.assertIsNone(health["doubao_dispatch_degraded"])
        self.assertIsNone(telemetry["doubao_dispatch_degraded"])

    async def test_healthy_hub_reports_null(self):
        self.hub.doubao_dispatch_degraded = {}
        sessions, health, telemetry, *_ = await self.payloads()
        self.assertIn("doubao_dispatch_degraded", sessions)
        self.assertIsNone(sessions["doubao_dispatch_degraded"])
        self.assertIsNone(health["doubao_dispatch_degraded"])
        self.assertIsNone(telemetry["doubao_dispatch_degraded"])

    async def test_objective_fallback_is_reported_only_while_the_watcher_shows_it(self):
        self.hub.doubao_dispatch_degraded = {}
        run = self.sessions["db-run"]
        run._doubao_ws_degraded_warning = {
            "at": 1_765_850_000.0, "dispatch_degraded": False, "objective_signal": True,
            "sustained_sec": 75.0, "worker": "", "reason": "",
        }
        run.current_activity = "Running tool… (75s)" + DOUBAO_DEGRADED_WARNING_SUFFIX
        sessions, *_ = await self.payloads()
        degraded = sessions["doubao_dispatch_degraded"]
        self.assertEqual(degraded["source"], "objective_fallback")
        self.assertEqual(degraded["stage"], "objective_fallback")
        self.assertEqual(degraded["detected_at"], 1_765_850_000.0)
        self.assertIn("75s", degraded["reason"])
        self.assertEqual(degraded["affected_sessions"], 2)
        self.assertEqual(degraded["recovery_command"], EXPECTED_COMMAND)

        # The watcher strips the hint once the signal clears: the stale record alone is history.
        run.current_activity = "Running tool… (80s)"
        sessions, *_ = await self.payloads()
        self.assertIsNone(sessions["doubao_dispatch_degraded"])
        # A session that stopped running is not degraded either, whatever its activity says.
        run.current_activity = "Running tool… (80s)" + DOUBAO_DEGRADED_WARNING_SUFFIX
        run.status = "completed"
        sessions, *_ = await self.payloads()
        self.assertIsNone(sessions["doubao_dispatch_degraded"])

    async def test_lifecycle_record_wins_over_objective_fallback(self):
        run = self.sessions["db-run"]
        run._doubao_ws_degraded_warning = {"at": 1.0, "objective_signal": True, "sustained_sec": 90.0}
        run.current_activity = "Running tool… (90s)" + DOUBAO_DEGRADED_WARNING_SUFFIX
        self.apply(lifecycle_row(datetime.now(), stage="failed", reason="ws closed", worker="w9"))
        sessions, *_ = await self.payloads()
        self.assertEqual(sessions["doubao_dispatch_degraded"]["source"], "dispatch_lifecycle")
        self.assertEqual(sessions["doubao_dispatch_degraded"]["stage"], "failed")

    async def test_record_without_native_stamp_keeps_one_detection_time(self):
        self.hub.doubao_dispatch_degraded = {
            "degraded": True, "timestamp": None, "timestamp_text": "", "stage": "", "reason": "",
            "worker": "w3", "enabled": False,
        }
        first, _, _, _, (second,) = await self.payloads(polls=2)
        degraded = first["doubao_dispatch_degraded"]
        self.assertEqual(degraded["stage"], "disabled")
        self.assertIsInstance(degraded["detected_at"], float)
        # The console keys its dismissal on `detected_at`: it must not move between polls.
        self.assertEqual(degraded["detected_at"], second["doubao_dispatch_degraded"]["detected_at"])

    async def test_no_endpoint_can_stop_the_shared_service(self):
        self.hub.doubao_dispatch_degraded = {}
        _, _, _, routes, _ = await self.payloads()
        self.assertFalse([path for path in routes if "doubao" in path.lower()])
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py"), encoding="utf-8") as fh:
            source = fh.read()
        # The command is only ever a string handed to the console, never executed by the hub.
        self.assertEqual(source.count("Stop-Process -Id $_.ProcessId -Force"), 1)
        self.assertNotIn("taskkill", source.lower())


if __name__ == "__main__":
    unittest.main()
