"""Test the desktop-only theme mirror without starting the Hub."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from desktop_theme_bridge import DESKTOP_THEME_PATH, DesktopThemeBridge

ORIGIN = "http://127.0.0.1:4444"


class DesktopThemeBridgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="desktop-theme-")
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "desktop-app" / "ui-theme.json"
        self.client = self.make_client(str(self.path))

    def make_client(self, filename, peer="127.0.0.1", base_url=ORIGIN):
        app = FastAPI()
        app.include_router(DesktopThemeBridge(filename).routes())
        client = TestClient(app, base_url=base_url, client=(peer, 50000))
        self.addCleanup(client.close)
        return client

    def post(self, preference, client=None):
        return (client or self.client).post(DESKTOP_THEME_PATH, headers={"Origin": ORIGIN},
                                           json={"preference": preference})

    def test_unconfigured_get_and_post_return_404(self):
        source = self.make_client("")
        self.assertEqual(source.get(DESKTOP_THEME_PATH).status_code, 404)
        self.assertEqual(self.post("dark", source).status_code, 404)
        self.assertFalse(self.path.exists())

    def test_missing_corrupt_and_oversized_mirror_default_to_system(self):
        self.path.parent.mkdir()
        for raw in (None, bytes([0xFF]), b"{", b"[]", b'{"preference":"sepia"}', b'{"preference":true}',
                    b'{"preference":"light","extra":null}', b'{"preference":"dark"}' + b" " * 128,
                    b'{"preference":"dark","preference":"light"}'):
            with self.subTest(raw=raw):
                if raw is not None:
                    self.path.write_bytes(raw)
                response = self.client.get(DESKTOP_THEME_PATH)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.json(), {"preference": "system"})

    def test_post_creates_and_atomically_replaces_mirror_for_each_preference(self):
        for preference in ("dark", "light", "system"):
            with self.subTest(preference=preference):
                expected = {"preference": preference}
                reply = self.post(preference)
                self.assertEqual(reply.status_code, 200)
                self.assertEqual(reply.json(), expected)
                self.assertEqual(json.loads(self.path.read_bytes()), expected)
                fetched = self.make_client(str(self.path)).get(DESKTOP_THEME_PATH)
                self.assertEqual(fetched.json(), expected)
                self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_rejects_non_loopback_forwarded_and_wrong_or_missing_origins(self):
        for client, headers in (
            (self.make_client(str(self.path), peer="192.0.2.10"), {"Origin": ORIGIN}),
            (self.client, {}),
            (self.client, {"Origin": "http://localhost:4444"}),
            (self.client, {"Origin": "http://127.0.0.1:4445"}),
            (self.client, {"Origin": "https://127.0.0.1:4444"}),
            (self.client, {"Origin": ORIGIN, "X-Forwarded-For": "127.0.0.1"}),
            (self.client, [("Origin", ORIGIN), ("Origin", ORIGIN)]),
            (self.make_client(str(self.path), base_url="http://rebind.invalid:4444"),
             {"Origin": "http://rebind.invalid:4444"}),
        ):
            reply = client.post(DESKTOP_THEME_PATH, headers=headers, json={"preference": "dark"})
            self.assertEqual(reply.status_code, 403)
        self.assertFalse(self.path.exists())

    def test_rejects_extra_duplicate_invalid_or_missing_fields(self):
        for raw in (b"", b"[]", b"null", b"{}", b'{"preference":null}', b'{"preference":"Dark"}',
                    b'{"preference":NaN}', b'{"preference":[]}', b'{"theme":"dark"}',
                    b'{"preference":"dark","extra":0}', b'{"preference":"dark","preference":"light"}'):
            with self.subTest(raw=raw):
                reply = self.client.post(DESKTOP_THEME_PATH, headers={"Origin": ORIGIN}, content=raw)
                self.assertEqual(reply.status_code, 400)
        self.assertFalse(self.path.exists())

    def test_enforces_limit_for_fixed_and_streamed_bodies(self):
        content = b'{"preference":"dark"}'
        at_limit = content.ljust(128)
        reply = self.client.post(DESKTOP_THEME_PATH, headers={"Origin": ORIGIN}, content=at_limit)
        self.assertEqual(reply.status_code, 200)
        too_long = content.ljust(129)
        for body in (too_long, iter([too_long[:64], too_long[64:]])):
            reply = self.client.post(DESKTOP_THEME_PATH, headers={"Origin": ORIGIN}, content=body)
            self.assertEqual(reply.status_code, 413)

    def test_theme_updates_are_visible_to_a_fresh_splash_reader(self):
        writer = self.make_client(str(self.path))
        self.assertEqual(self.post("dark", writer).status_code, 200)
        self.assertEqual(self.client.get(DESKTOP_THEME_PATH).json(), {"preference": "dark"})
        self.assertEqual(self.post("light", writer).status_code, 200)
        self.assertEqual(self.client.get(DESKTOP_THEME_PATH).json(), {"preference": "light"})

    def test_replace_failure_keeps_previous_content_and_removes_temp_file(self):
        self.assertEqual(self.post("dark").status_code, 200)
        with patch("desktop_update_bridge.os.replace", side_effect=OSError(str(self.path))):
            reply = self.post("light")
        self.assertEqual(reply.status_code, 503)
        self.assertNotIn(str(self.path), reply.text)
        self.assertEqual(json.loads(self.path.read_bytes()), {"preference": "dark"})
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
