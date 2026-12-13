"""Console model labels are presentation metadata, never launch identifiers."""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from session_manager import AgentSession, HubSessionManager


class ModelLabelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = object.__new__(HubSessionManager)
        self.manager.engines_catalog = {
            "doubao": {
                "model_details": [
                    {"id": "5", "display_name": " Doubao 2.1 Pro "},
                    {"id": "9", "display_name": " "},
                ],
                "models": [{"id": "9", "label": " 豆包 2.1 Lite "}, {"id": "5", "label": "fallback"}],
            },
        }
        self.row = {"session_id": "demo", "engine": "doubao", "effective_model": "5"}

    def test_catalog(self):
        lookup = self.manager.model_display_name
        self.assertEqual(lookup(" Doubao ", "5"), "Doubao 2.1 Pro")
        self.assertEqual(lookup("doubao", "9"), "豆包 2.1 Lite")
        for engine, model in [(None, "5"), ("other", "5"), ("doubao", None), ("doubao", "05")]:
            self.assertIsNone(lookup(engine, model))

    def test_live_and_queued(self):
        session = AgentSession("demo", "p", "Profile", "tui", "Demo", ".", "doubao", [])
        session.engine = "doubao"
        session.effective_model = "5"
        ticket = SimpleNamespace(**self.row, to_dict=lambda *_: dict(self.row))
        for view in (self.manager.console_session_view(session), self.manager._console_ticket_view(ticket)):
            self.assertEqual(view["effective_model_label"], "Doubao 2.1 Pro")
            self.assertEqual(view["effective_model"], "5")
        session.effective_model = None
        session.model = "9"
        self.assertEqual(self.manager.console_session_view(session)["effective_model_label"], "豆包 2.1 Lite")

    def test_archive(self):
        summary = self.manager._archive_summary(dict(self.row, effective_thinking_level="high"))
        self.assertEqual(summary["model_line"], "Doubao 2.1 Pro · high")
        self.assertEqual(summary["effective_model_label"], "Doubao 2.1 Pro")
        self.assertEqual(summary["effective_model"], "5")

    async def test_persisted_console_routes(self):
        # Import the handlers without opening a database or launching model discovery.
        hub = Mock(global_seq=1, worker_events=[], model_display_name=self.manager.model_display_name)
        hub.live_session_views.return_value = []
        hub.get_session_view.return_value = None
        hub.db.list_persisted_sessions = AsyncMock(return_value=[self.row])
        hub.db.count_archived = AsyncMock(return_value=1)
        hub.get_archive_record = AsyncMock(return_value=self.row)
        hub.list_archive = AsyncMock(return_value={"sessions": [self.manager._archive_summary(self.row)]})
        hub.get_routing_review_projections_bulk = AsyncMock(return_value={})
        with patch.dict(sys.modules), patch.dict(os.environ), patch("session_manager.HubSessionManager", return_value=hub):
            import server
            with patch.object(server, "hub", hub):
                payload = await server.api_list_sessions()
                detail = await server.api_get_session("demo")
                archive = await server.list_archived_sessions()
                self.assertEqual(archive["sessions"][0]["model"], "5")
                decorated = dict(self.row)
                await server._decorate_sessions([decorated], turns={})
        for view in (payload["persisted_sessions"][0], detail, decorated):
            self.assertEqual(view["effective_model_label"], "Doubao 2.1 Pro")
            self.assertEqual(view["effective_model"], "5")
        self.assertNotIn("effective_model_label", self.row)

    async def test_decorate_sessions_leaves_non_model_summaries_alone(self):
        """collect_and_terminate merges skipped tickets into the same row list, so a summary that
        names no model must come back byte-for-byte unchanged instead of gaining a null label."""
        hub = Mock(global_seq=1, worker_events=[], model_display_name=self.manager.model_display_name)
        hub.get_routing_review_projections_bulk = AsyncMock(return_value={})
        skipped = {"session_id": "demo", "status": "queued", "reason": "queued"}
        decorated, plain = dict(self.row), dict(skipped)
        model_only = {"session_id": "demo", "engine": "doubao", "model": "9"}
        with patch.dict(sys.modules), patch.dict(os.environ), patch("session_manager.HubSessionManager", return_value=hub):
            import server
            with patch.object(server, "hub", hub):
                await server._decorate_sessions([decorated, plain], turns={})
                await server._decorate_sessions([model_only], turns={})
        self.assertNotIn("effective_model_label", plain)
        self.assertEqual(plain, skipped)
        self.assertEqual(decorated["effective_model_label"], "Doubao 2.1 Pro")
        self.assertEqual(model_only["effective_model_label"], "豆包 2.1 Lite")
