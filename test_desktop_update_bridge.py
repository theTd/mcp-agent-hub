"""Desktop handoff contract tests that run without the native terminal core."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from desktop_update_bridge import DESKTOP_APP_REQUEST_PATH, DESKTOP_UPDATE_PATH, DesktopUpdateBridge
from loopback_request_guard import LoopbackRequestGuard

ORIGIN = "http://127.0.0.1:4444"
BRIDGE_ID = "b" * 32
STAGE_ID = "a" * 32
VERSION = "1.2.3-rc.1+test"
TOKEN = "desktop-shutdown-token"
TOKEN_HEADERS = {"X-Hub-Shutdown-Token": TOKEN}
REQUEST_ID = "test-request_01"
STATUS_FIELDS = {
    "schema_version": 1, "bridge_id": BRIDGE_ID, "supported": True,
    "current_version": "1.0.0", "activity": "idle", "available_version": None,
    "staged_version": None, "stage_id": None, "received_bytes": 0, "total_bytes": 0,
    "auto_apply_eligible": False, "busy": False, "enabled_actions": [], "checked_at": None,
    "last_check_result": None, "skipped_versions": [], "error_code": None, "last_result": None,
    "resume_failed_count": None, "console_results": [], "desktop_app": None,
}
CHECK_ACTIONS = ["check", "clear_skipped_versions"]
STAGE_ACTIONS = ["check", "apply", "skip_version", "clear_skipped_versions"]
AVAILABLE_ACTIONS = ["check", "download", "skip_version", "clear_skipped_versions"]


class DesktopUpdateBridgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="desktop-update-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.token = TOKEN
        self.live_count = 4
        self.restarting = False
        self.bridge = DesktopUpdateBridge(str(self.root), BRIDGE_ID, "1.0.0", allow_testclient=True)
        self.client = self.make_client(self.bridge)

    def make_client(self, bridge, *, peer=("testclient", 50000), base_url=ORIGIN):
        app = FastAPI()
        app.add_middleware(LoopbackRequestGuard, allowed_hosts=[], allowed_origins=[])
        app.include_router(bridge.routes(
            self.token_error, lambda: self.live_count, lambda: self.restarting))
        client = TestClient(app, base_url=base_url, client=peer)
        self.addCleanup(client.close)
        return client

    def make_bare_client(self, bridge, *, peer=("127.0.0.1", 50000), base_url=ORIGIN):
        """The bridge router with no middleware: only the bridge's own checks stand in the way."""
        app = FastAPI()
        app.include_router(bridge.routes(
            self.token_error, lambda: self.live_count, lambda: self.restarting))
        client = TestClient(app, base_url=base_url, client=peer)
        self.addCleanup(client.close)
        return client

    def app_bridge_client(self, *, peer=("127.0.0.1", 50000), base_url=ORIGIN):
        bridge = DesktopUpdateBridge("", "", "1.0.0", app_directory=str(self.root),
                                     app_bridge_id=BRIDGE_ID)
        app = FastAPI()
        app.include_router(bridge.routes(self.token_error, lambda: 0, lambda: False))

        @app.post(DESKTOP_APP_REQUEST_PATH)
        async def submit(request: Request):
            return await bridge.submit_app_request(request)

        client = TestClient(app, base_url=base_url, client=peer)
        self.addCleanup(client.close)
        return client

    def app_status(self, **fields):
        prefs = {"auto_update": True, "auto_download": False, "auto_apply_on_restart": True}
        self.write("app-status.json", {
            "schema_version": 1, "bridge_id": BRIDGE_ID, "mode": "installed",
            "can_open_logs": True, "shell_version": "1.0.0",
            "update_preferences": {"effective": prefs, "saved": {**prefs, "auto_update": False}},
            "receipts": [], **fields,
        })

    def test_desktop_app_status_projects_receipts_for_installed_mode(self):
        at = datetime.now(timezone.utc).isoformat()
        receipt = {"request_id": REQUEST_ID, "action": "open_logs", "phase": "completed",
                   "error_code": None, "at": at}
        self.app_status(receipts=[{**receipt, "path": "/private"}, {"request_id": "invalid"}])
        reply = self.app_bridge_client().get(f"{DESKTOP_UPDATE_PATH}/status").json()
        self.assertFalse(reply["supported"])
        self.assertEqual(reply["desktop_app"]["mode"], "installed")
        self.assertTrue(reply["desktop_app"]["update_preferences"]["requires_restart"])
        self.assertEqual(reply["desktop_app"]["receipts"], [receipt])

    def test_desktop_app_envelope_conflict_and_expiry(self):
        self.app_status()
        client = self.app_bridge_client()

        def post(payload):
            return client.post(DESKTOP_APP_REQUEST_PATH, headers={"Origin": ORIGIN}, json=payload)

        result = post({"action": "open_logs", "bridge_id": BRIDGE_ID})
        self.assertEqual(result.status_code, 202)
        envelope = self.read("app-request.json")
        self.assert_envelope(envelope, result.json()["request_id"])
        self.assertEqual(envelope["action"], "open_logs")
        self.assertEqual(post({"action": "open_logs"}).status_code, 409)
        old = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.write("app-request.json", {**envelope, "expires_at": old.isoformat()})
        preferences = {"auto_update": True, "auto_download": False, "auto_apply_on_restart": True}
        result = post({"action": "save_update_preferences", "preferences": preferences})
        self.assertEqual(result.status_code, 202)
        self.assertEqual(self.read("app-request.json")["preferences"], preferences)

    def test_desktop_app_rejects_stale_origin_peer_body_and_fields(self):
        self.app_status()
        client = self.app_bridge_client()
        origin = {"Origin": ORIGIN, "Content-Type": "application/json"}
        for headers in ({}, {**origin, "Origin": "http://localhost:4444"},
                        {**origin, "X-Forwarded-For": "127.0.0.1"}):
            self.assertEqual(client.post(DESKTOP_APP_REQUEST_PATH, headers=headers,
                                         json={"action": "open_logs"}).status_code, 403)
        for peer_client, host in (
            (self.app_bridge_client(peer=("192.0.2.1", 30000)), ORIGIN),
            (self.app_bridge_client(base_url="http://rebind.invalid:4444"), "http://rebind.invalid:4444"),
        ):
            self.assertEqual(peer_client.post(DESKTOP_APP_REQUEST_PATH, headers={"Origin": host},
                                              json={"action": "open_logs"}).status_code, 403)
        for body in (b'{"action":"open_logs","action":"open_logs"}',
                     b'{"action":"open_logs","path":"arbitrary"}',
                     b'{"action":"open_logs","preferences":null}',
                     b'{"action":"save_update_preferences","preferences":{"auto_update":1}}',
                     b'{"action":"open_logs"}'.ljust(2049),
                     iter([b'{"action":"open_logs"}', b' ' * 2048])):
            self.assertEqual(client.post(DESKTOP_APP_REQUEST_PATH, headers=origin,
                                         content=body).status_code, 400)
        self.assertEqual(client.post(DESKTOP_APP_REQUEST_PATH, headers=origin,
                                     json={"action": "open_logs", "bridge_id": "stale"}).status_code, 409)
        self.app_status(bridge_id="stale")
        self.assertEqual(client.post(DESKTOP_APP_REQUEST_PATH, headers=origin,
                                     json={"action": "open_logs"}).status_code, 409)
        self.assertFalse((self.root / "app-request.json").exists())

    def token_error(self, request):
        if not self.token:
            return JSONResponse({"detail": "Shutdown disabled"}, status_code=404)
        if request.headers.get("X-Hub-Shutdown-Token") != self.token:
            return JSONResponse({"detail": "Invalid token"}, status_code=403)
        return None

    def console(self, body):
        return self.client.post(f"{DESKTOP_UPDATE_PATH}/request", headers={"Origin": ORIGIN}, json=body)

    def cli(self, request_id=REQUEST_ID, **command):
        return self.client.post(f"{DESKTOP_UPDATE_PATH}/cli", headers=TOKEN_HEADERS,
                                json={"request_id": request_id, "command": command})

    def write(self, path, body):
        dest = self.root / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(body), encoding="utf-8")

    def read(self, path):
        return json.loads((self.root / path).read_text(encoding="utf-8"))

    def set_stage(self, **fields):
        self.write("status.json", {
            **STATUS_FIELDS, "activity": "staged", "stage_id": STAGE_ID, "staged_version": VERSION,
            "enabled_actions": STAGE_ACTIONS, **fields,
        })

    def set_idle(self):
        self.write("status.json", {**STATUS_FIELDS, "enabled_actions": CHECK_ACTIONS})

    def set_available(self, **fields):
        self.write("status.json", {
            **STATUS_FIELDS, "activity": "available", "available_version": VERSION,
            "enabled_actions": AVAILABLE_ACTIONS, **fields,
        })

    def assert_envelope(self, envelope, request_id):
        self.assertEqual(envelope["schema_version"], 1)
        self.assertEqual(envelope["bridge_id"], BRIDGE_ID)
        self.assertEqual(envelope["request_id"], request_id)
        for key in ("created_at", "expires_at"):
            self.assertTrue(envelope[key].endswith("Z"))
        created, expires = (datetime.fromisoformat(envelope[key].replace("Z", "+00:00"))
                            for key in ("created_at", "expires_at"))
        self.assertEqual(expires - created, timedelta(seconds=30))

    def test_status_and_mutations_in_source_mode(self):
        self.set_stage()
        for directory, bridge_id in (("", ""), ("", BRIDGE_ID), (str(self.root), "")):
            with self.subTest(directory=directory, bridge_id=bridge_id):
                source = self.make_client(DesktopUpdateBridge(directory, bridge_id, "1.0.0",
                                                              allow_testclient=True))
                status = source.get(DESKTOP_UPDATE_PATH)
                self.assertEqual(status.status_code, 200)
                self.assertEqual(status.json(), {
                    **STATUS_FIELDS, "bridge_id": None, "supported": False, "activity": "unsupported",
                })
                self.assertEqual(status.headers["Cache-Control"], "no-store")
                self.assertEqual(source.get(f"{DESKTOP_UPDATE_PATH}/status").json(), status.json())
                console = source.post(f"{DESKTOP_UPDATE_PATH}/request", headers={"Origin": ORIGIN},
                                      json={"action": "check"})
                cli = source.post(f"{DESKTOP_UPDATE_PATH}/cli", headers=TOKEN_HEADERS,
                                  json={"request_id": REQUEST_ID, "command": {"operation": "restart"}})
                self.assertEqual(console.status_code, 404)
                self.assertEqual(cli.status_code, 404)
        self.assertFalse(list(self.root.glob("*-request.json")))

    def test_missing_corrupt_and_stale_status_return_current_idle_status(self):
        status_path = self.root / "status.json"
        stale = {**STATUS_FIELDS, "bridge_id": "previous-launch", "activity": "staged",
                 "stage_id": STAGE_ID, "staged_version": VERSION}
        for raw in (None, b"\xff", b"{broken", b"[]", b'{"activity":"staged"}',
                    json.dumps(stale).encode("utf-8")):
            with self.subTest(raw=raw):
                if raw is not None:
                    status_path.write_bytes(raw)
                result = self.client.get(DESKTOP_UPDATE_PATH)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json(), STATUS_FIELDS)
                self.assertEqual(result.headers["Cache-Control"], "no-store")

    def test_status_projects_only_public_fields(self):
        signed_url = "https://cdn.example.invalid/file?token=private"
        self.set_stage(available_version=VERSION, received_bytes=17, total_bytes=99,
                       auto_apply_eligible=True, checked_at="2026-01-02T03:04:05Z",
                       error_code="download_failed", shutdown_token=TOKEN,
                       update_dir=str(self.root), download_url=signed_url)
        # Neither command details nor a receipt are included in public status.
        self.assertEqual(self.cli(operation="replace-exe", local_exe="C:/private/candidate.exe")
                         .status_code, 202)
        self.write(f"cli/{REQUEST_ID}.result.json", {"local_exe": "C:/private/candidate.exe"})
        response = self.client.get(DESKTOP_UPDATE_PATH)
        self.assertEqual(response.json(), {
            **STATUS_FIELDS, "activity": "staged", "stage_id": STAGE_ID, "staged_version": VERSION,
            "available_version": VERSION, "received_bytes": 17, "total_bytes": 99,
            "auto_apply_eligible": True, "checked_at": "2026-01-02T03:04:05Z",
            "error_code": "download_failed", "enabled_actions": STAGE_ACTIONS,
        })
        for secret in (TOKEN, str(self.root), signed_url, "candidate.exe"):
            self.assertNotIn(secret, response.text)
        self.set_stage(available_version=signed_url, stage_id="C:/private/candidate.exe",
                       received_bytes=-1, total_bytes=True, error_code=signed_url)
        filtered = self.client.get(DESKTOP_UPDATE_PATH).json()
        self.assertEqual(filtered, {**STATUS_FIELDS, "activity": "staged", "staged_version": VERSION,
                                    "enabled_actions": CHECK_ACTIONS})

    def test_only_local_address_peers_can_use_the_bridge(self):
        for address in ("192.0.2.10", "localhost", "example.invalid"):
            with self.subTest(address=address):
                remote = self.make_client(self.bridge, peer=(address, 12345))
                for method, path, headers in (
                    ("GET", "", {}),
                    ("POST", "/request", {"Origin": ORIGIN}),
                    ("GET", "/restart-preview", TOKEN_HEADERS),
                    ("POST", "/cli", TOKEN_HEADERS),
                ):
                    self.assertEqual(remote.request(method, DESKTOP_UPDATE_PATH + path,
                                                    headers=headers).status_code, 403)
        for address in ("127.0.0.1", "::1"):
            with self.subTest(address=address):
                loopback = self.make_client(self.bridge, peer=(address, 12345))
                self.assertEqual(loopback.get(DESKTOP_UPDATE_PATH).status_code, 200)
        forwarded = self.client.get(DESKTOP_UPDATE_PATH, headers={"X-Forwarded-For": "127.0.0.1"})
        self.assertEqual(forwarded.status_code, 403)

    def test_the_testclient_pseudo_host_is_opt_in_only(self):
        """`TestClient` reports the peer as `testclient`; production must not trust that spelling."""
        production = self.make_client(DesktopUpdateBridge(str(self.root), BRIDGE_ID, "1.0.0"))
        self.assertEqual(production.get(DESKTOP_UPDATE_PATH).status_code, 403)
        self.assertEqual(production.post(f"{DESKTOP_UPDATE_PATH}/request",
                                         headers={"Origin": ORIGIN},
                                         json={"action": "check"}).status_code, 403)
        self.assertEqual(production.post(f"{DESKTOP_UPDATE_PATH}/cli", headers=TOKEN_HEADERS,
                                         json={"request_id": REQUEST_ID,
                                               "command": {"operation": "restart"}}).status_code, 403)
        self.assertFalse(list(self.root.glob("*-request.json")))
        # A real loopback peer needs no flag at all.
        loopback = self.make_client(self.bridge, peer=("127.0.0.1", 50000))
        self.assertEqual(loopback.get(DESKTOP_UPDATE_PATH).status_code, 200)

    def test_a_stage_id_must_be_lowercase_hex_like_update_store_is_id(self):
        self.set_stage(stage_id="A" * 32)
        # The shell writes lowercase hex only, so an uppercase report is not a stage at all.
        self.assertIsNone(self.client.get(DESKTOP_UPDATE_PATH).json()["stage_id"])
        for stage_id in ("A" * 32, "a" * 31, "a" * 33, "a" * 16 + "-" + "a" * 15):
            with self.subTest(stage_id=stage_id):
                answer = self.console({"action": "prompt", "stage_id": stage_id, "version": VERSION})
                self.assertEqual(answer.status_code, 400, answer.text)
        self.assertFalse((self.root / "console-request.json").exists())

    def test_a_semver_component_must_fit_in_an_unsigned_64_bit_integer(self):
        overflow = str(2 ** 64)
        for version in (f"{overflow}.0.0", f"1.{overflow}.0", f"1.0.{overflow}", "9" * 25 + ".0.0"):
            with self.subTest(version=version):
                self.set_stage(staged_version=version)
                self.assertIsNone(self.client.get(DESKTOP_UPDATE_PATH).json()["staged_version"])
                answer = self.console({"action": "prompt", "stage_id": STAGE_ID, "version": version})
                self.assertEqual(answer.status_code, 400, answer.text)
        # Exactly `u64::MAX` is still a version the shell can hold.
        limit = f"{2 ** 64 - 1}.0.0"
        self.set_stage(staged_version=limit)
        with patch("desktop_update_bridge.monotonic", return_value=0):
            accepted = self.console({"action": "prompt", "stage_id": STAGE_ID, "version": limit})
        self.assertEqual(accepted.status_code, 202, accepted.text)
        self.assertEqual(self.read("console-request.json")["version"], limit)

    def test_console_requires_a_single_origin_matching_scheme_host_and_port(self):
        self.set_idle()
        for origin in (None, "", "null", "http://localhost:4444", "https://127.0.0.1:4444",
                       "http://127.0.0.1:4445", ORIGIN + "/"):
            with self.subTest(origin=origin):
                headers = {} if origin is None else {"Origin": origin}
                answer = self.client.post(f"{DESKTOP_UPDATE_PATH}/request",
                                          headers=headers, json={"action": "check"})
                self.assertEqual(answer.status_code, 403)
        answer = self.client.post(f"{DESKTOP_UPDATE_PATH}/request",
                                  headers=[("Origin", ORIGIN), ("Origin", ORIGIN)],
                                  json={"action": "check"})
        self.assertEqual(answer.status_code, 403)
        self.assertFalse((self.root / "console-request.json").exists())
        local = self.make_client(self.bridge, peer=("::1", 12345), base_url="http://[::1]")
        malformed = local.post(f"{DESKTOP_UPDATE_PATH}/request",
                               headers={"Origin": "http://[::1]suffix"}, json={"action": "check"})
        self.assertEqual(malformed.status_code, 403)
        answer = local.post(f"{DESKTOP_UPDATE_PATH}/request",
                            headers={"Origin": "http://[::1]:80"}, json={"action": "check"})
        self.assertEqual(answer.status_code, 202, answer.text)

    def test_a_dns_rebinding_host_and_origin_pair_is_refused(self):
        """Both headers are attacker-controlled once a rebinding domain resolves to 127.0.0.1."""
        self.set_idle()
        # Mounted without the hub-wide LoopbackRequestGuard: the bridge has to refuse this itself.
        bare = self.make_bare_client(self.bridge)
        for host, origin in (("evil.example", "http://evil.example"),
                             ("evil.example:4444", "http://evil.example:4444"),
                             ("127.0.0.1.evil.example:4444", "http://127.0.0.1.evil.example:4444")):
            with self.subTest(host=host):
                answer = bare.post(f"{DESKTOP_UPDATE_PATH}/request",
                                   headers={"Origin": origin, "Host": host},
                                   json={"action": "check"})
                self.assertEqual(answer.status_code, 403)
        self.assertFalse((self.root / "console-request.json").exists())
        # An explicit loopback host:port pair still queues, and `Host` names are case-insensitive.
        with patch("desktop_update_bridge.monotonic", side_effect=[0, 40]):
            first = bare.post(f"{DESKTOP_UPDATE_PATH}/request",
                              headers={"Origin": "http://localhost:4444",
                                       "Host": "localhost:4444"},
                              json={"action": "check"})
            self.assertEqual(first.status_code, 202, first.text)
            (self.root / "console-request.json").unlink()
            second = bare.post(f"{DESKTOP_UPDATE_PATH}/request",
                               headers={"Origin": "http://LOCALHOST:4444",
                                        "Host": "LOCALHOST:4444"},
                               json={"action": "check"})
            self.assertEqual(second.status_code, 202, second.text)

    def test_console_validates_action_shape_content_type_and_stream_size(self):
        path = f"{DESKTOP_UPDATE_PATH}/request"
        headers = {"Origin": ORIGIN, "Content-Type": "application/json"}
        for body in ([], {}, {"action": "restart"}, {"action": ["check"]},
                     {"action": "check", "dry_run": True}, {"action": "check", "stage_id": STAGE_ID},
                     {"action": "prompt", "stage_id": "..", "version": VERSION},
                     {"action": "prompt", "stage_id": STAGE_ID, "version": "1.02.3"}):
            with self.subTest(body=body):
                self.assertEqual(self.console(body).status_code, 400)
        for content in (b'{', b'{"action":"check","action":"prompt"}', b'{"action":NaN}'):
            self.assertEqual(self.client.post(path, headers=headers, content=content).status_code, 400)
        plain = self.client.post(path, headers={"Origin": ORIGIN}, content=b'{"action":"check"}')
        self.assertEqual(plain.status_code, 400)
        padded = b'{"action":"check"}' + b" " * 2048
        for body in (padded, iter((padded[:100], padded[100:]))):
            self.assertEqual(self.client.post(path, headers=headers, content=body).status_code, 413)
        self.assertFalse((self.root / "console-request.json").exists())

    def test_check_envelope_and_thirty_second_debounce(self):
        path = self.root / "console-request.json"
        self.set_idle()
        with patch("desktop_update_bridge.monotonic", side_effect=[100, 100, 129.25, 130]):
            first = self.console({"action": "check", "stage_id": None, "version": None})
            self.assertEqual(first.status_code, 202, first.text)
            request_id = first.json()["request_id"]
            self.assertRegex(request_id, r"^[0-9a-f]{32}$")
            envelope = self.read(path.name)
            self.assert_envelope(envelope, request_id)
            self.assertEqual(set(envelope), {"schema_version", "request_id", "bridge_id", "created_at",
                                             "expires_at", "action", "stage_id", "version"})
            self.assertEqual((envelope["action"], envelope["stage_id"], envelope["version"]),
                             ("check", None, None))
            self.assertNotIn(TOKEN, path.read_text(encoding="utf-8"))
            path.unlink()
            for retry_after in ("30", "1"):
                retry = self.console({"action": "check"})
                self.assertEqual(retry.status_code, 429)
                self.assertEqual(retry.headers["Retry-After"], retry_after)
            self.assertEqual(self.console({"action": "check"}).status_code, 202)

    def test_prompt_requires_current_stage_and_debounces_for_five_seconds(self):
        payload = {"action": "prompt", "stage_id": STAGE_ID, "version": VERSION}
        self.assertEqual(self.console(payload).status_code, 409)
        for stale in ({"bridge_id": "old"}, {"stage_id": "c" * 32}, {"staged_version": "2.0.0"},
                      {"activity": "downloading"}):
            with self.subTest(stale=stale):
                self.set_stage(**stale)
                self.assertEqual(self.console(payload).status_code, 409)
        self.set_stage()
        with patch("desktop_update_bridge.monotonic", side_effect=[0, 0, 5]):
            first = self.console(payload)
            self.assertEqual(first.status_code, 202, first.text)
            envelope = self.read("console-request.json")
            self.assert_envelope(envelope, first.json()["request_id"])
            for name, value in payload.items():
                self.assertEqual(envelope[name], value)
            (self.root / "console-request.json").unlink()
            retry = self.console({**payload, "action": "apply"})
            self.assertEqual(retry.status_code, 429)
            self.assertEqual(retry.headers["Retry-After"], "5")
            self.assertEqual(self.console({**payload, "action": "apply"}).status_code, 202)

    def test_console_preserves_unexpired_occupied_slot_and_reuses_expired_slot(self):
        self.set_stage()
        self.assertEqual(self.console({"action": "check"}).status_code, 202)
        envelope = self.read("console-request.json")
        prompt = {"action": "prompt", "stage_id": STAGE_ID, "version": VERSION}
        self.assertEqual(self.console(prompt).status_code, 409)
        self.assertEqual(self.read("console-request.json"), envelope)
        envelope["expires_at"] = "2020-01-01T00:00:00Z"
        self.write("console-request.json", envelope)
        self.set_stage(activity="failed", auto_apply_eligible=False)
        self.assertEqual(self.console(prompt).status_code, 202)
        self.assertEqual(self.read("console-request.json")["action"], "prompt")

    def test_failed_atomic_replace_does_not_consume_the_slot_or_rate_limit(self):
        self.set_idle()
        with patch("desktop_update_bridge.os.replace", side_effect=OSError(str(self.root))):
            refused = self.console({"action": "check"})
        self.assertEqual(refused.status_code, 503)
        self.assertNotIn(str(self.root), refused.text)
        self.assertEqual(list(self.root.iterdir()), [self.root / "status.json"])
        self.assertEqual(self.console({"action": "check"}).status_code, 202)

    def test_preview_and_cli_require_shutdown_token_and_cli_rejects_an_origin(self):
        preview_path = f"{DESKTOP_UPDATE_PATH}/restart-preview"
        cli_path = f"{DESKTOP_UPDATE_PATH}/cli"
        for method, path in (("GET", preview_path), ("POST", cli_path)):
            self.token = ""
            self.assertEqual(self.client.request(method, path, headers=TOKEN_HEADERS).status_code, 404)
            self.token = TOKEN
            for headers in ({}, {"X-Hub-Shutdown-Token": "wrong"}):
                self.assertEqual(self.client.request(method, path, headers=headers).status_code, 403)
        preview = self.client.get(preview_path, headers=TOKEN_HEADERS)
        self.assertEqual(preview.json(), {"live_session_count": self.live_count})
        self.assertEqual(preview.headers["Cache-Control"], "no-store")
        for origin in (ORIGIN, "", "null"):
            response = self.client.post(cli_path, headers={**TOKEN_HEADERS, "Origin": origin},
                                        json={"request_id": REQUEST_ID, "command": {"operation": "restart"}})
            self.assertEqual(response.status_code, 403)
        self.assertFalse((self.root / "cli-request.json").exists())

    def test_cli_validation_and_body_limit(self):
        for request_id in ("", "short", "../escape", "dot.name", "x" * 65):
            self.assertEqual(self.cli(request_id, operation="restart").status_code, 400)
        for fields in ({}, {"operation": "update"}, {"operation": "restart", "dry_run": 1},
                       {"operation": "restart", "token": TOKEN},
                       {"operation": "replace-exe", "candidate": {"stage_id": STAGE_ID}},
                       {"operation": "replace-exe", "local_exe": ["file"]},
                       {"operation": "replace-exe", "sha256": "a" * 63},
                       {"operation": "restart", "session_ids": ["good", 1]}):
            with self.subTest(fields=fields):
                self.assertEqual(self.cli(**fields).status_code, 400)
        result = self.cli(operation="replace-exe", local_exe="x" * 16384)
        self.assertEqual(result.status_code, 413)
        self.assertFalse((self.root / "cli-request.json").exists())

    def test_cli_idempotent_replay_receipt_and_occupied_slot(self):
        command = {
            "operation": "replace-exe", "no_auto_upgrade": True,
            "candidate": {"stage_id": STAGE_ID, "version": VERSION},
            "local_exe": "C:/downloads/hub.exe", "target_exe": "C:/apps/hub.exe",
            "sha256": "a" * 64, "dry_run": True, "continue_unfinished_turns": False,
            "resume_crashed": True, "session_ids": ["codex-abc"],
        }
        first = self.cli(**command)
        self.assertEqual(first.status_code, 202, first.text)
        self.assertEqual(first.json(), {"request_id": REQUEST_ID, "replayed": False})
        envelope = self.read("cli-request.json")
        self.assert_envelope(envelope, REQUEST_ID)
        self.assertEqual(set(envelope), {"schema_version", "request_id", "bridge_id",
                                         "created_at", "expires_at", "command"})
        self.assertEqual(envelope["command"], command)
        self.assertNotIn(TOKEN, (self.root / "cli-request.json").read_text(encoding="utf-8"))

        pending = self.cli(operation="restart")
        self.assertEqual(pending.status_code, 202)
        self.assertEqual(pending.json(), {"request_id": REQUEST_ID, "replayed": True})
        self.assertEqual(self.cli("another-request", operation="restart").status_code, 409)
        self.assertEqual(self.read("cli-request.json"), envelope)

        envelope["expires_at"] = "2020-01-01T00:00:00Z"
        self.write("cli-request.json", envelope)
        self.assertEqual(self.cli("another-request", operation="restart").status_code, 202)
        newer = self.read("cli-request.json")
        self.assertEqual(newer["command"]["continue_unfinished_turns"], True)
        self.assertFalse(newer["command"]["dry_run"])
        receipt = {"request_id": REQUEST_ID, "outcome": "done"}
        self.write(f"cli/{REQUEST_ID}.result.json", receipt)
        replay = self.cli(**command)
        self.assertEqual(replay.status_code, 202)
        self.assertEqual(replay.json(), {"request_id": REQUEST_ID, "replayed": True, "result": receipt})
        self.assertEqual(self.read("cli-request.json"), newer)
        self.assertEqual(self.read(f"cli/{REQUEST_ID}.result.json"), receipt)

    def test_active_restart_keeps_status_readable_and_refuses_console_and_cli_writes(self):
        self.restarting = True
        for path in (DESKTOP_UPDATE_PATH, f"{DESKTOP_UPDATE_PATH}/status"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(self.console({"action": "check"}).status_code, 409)
        self.assertEqual(self.cli(operation="restart").status_code, 409)
        self.assertFalse(list(self.root.glob("*-request.json")))

    def test_status_caps_reads_and_fails_closed_for_a_check(self):
        self.assertEqual(self.console({"action": "check"}).status_code, 409)
        self.set_idle()
        path = self.root / "status.json"
        with path.open("ab") as file:
            file.write(b" " * (64 * 1024))
        response = self.client.get(f"{DESKTOP_UPDATE_PATH}/status")
        self.assertEqual(response.json(), STATUS_FIELDS)
        self.assertEqual(self.console({"action": "check"}).status_code, 409)
        self.set_idle()
        self.assertEqual(self.console({"action": "check"}).status_code, 202)

    def test_projects_and_sanitizes_new_status_fields_and_result_ring(self):
        now = datetime.now(timezone.utc)
        at = now.isoformat()
        record = {"request_id": STAGE_ID, "action": "apply", "phase": "completed",
                  "error_code": None, "at": at}
        outcome = {"outcome": "committed", "from_version": "1.0.0", "to_version": VERSION, "at": at}
        self.set_stage(
            checked_at=at, last_check_result="available", last_result={**outcome, "journal": TOKEN},
            skipped_versions=[" v2.3.4-RC.1+build.8 ", "3.0.0", "2.3.4-RC.1",
                              "18446744073709551616.0.0", "C:/private/file", None, "vv2.0.0"],
            resume_failed_count=3, failed_versions={"9.0.0": TOKEN}, console_results=[
                {**record, "phase": "started"}, {**record, "path": TOKEN},
                {**record, "request_id": "c" * 32, "at": (now - timedelta(seconds=120)).isoformat()},
                {**record, "request_id": "d" * 32, "phase": "invalid"},
            ],
        )
        response = self.client.get(f"{DESKTOP_UPDATE_PATH}/status")
        self.assertEqual(response.json(), {
            **STATUS_FIELDS, "activity": "staged", "stage_id": STAGE_ID, "staged_version": VERSION,
            "enabled_actions": STAGE_ACTIONS, "last_check_result": "available", "checked_at": at,
            "last_result": outcome, "resume_failed_count": 3, "console_results": [record],
            "skipped_versions": ["3.0.0", "2.3.4-RC.1"],
        })
        self.assertNotIn(TOKEN, response.text)
        self.set_stage(
            skipped_versions=[f"{n}.0.0" for n in range(70)],
            console_results=[{**record, "request_id": f"{n:032x}"} for n in range(36)],
        )
        status = self.client.get(DESKTOP_UPDATE_PATH).json()
        self.assertEqual(status["skipped_versions"], [f"{n}.0.0" for n in range(6, 70)])
        self.assertEqual([r["request_id"] for r in status["console_results"]],
                         [f"{n:032x}" for n in range(4, 36)])

    def test_projects_rejections_for_unknown_actions_and_invalid_envelopes(self):
        at = datetime.now(timezone.utc).isoformat()
        unknown = {"request_id": "request-AB_123", "action": "unknown", "phase": "rejected",
                   "error_code": "unknown_update_action", "at": at}
        invalid = {**unknown, "request_id": None, "action": "check",
                   "error_code": "invalid_update_request_id"}
        self.set_stage(console_results=[
            unknown, invalid,
            {**unknown, "request_id": "invalid id"},
            {**unknown, "request_id": "request-456", "phase": "started"},
            {**unknown, "request_id": "request-789", "action": "raw-input"},
        ])
        result = self.client.get(f"{DESKTOP_UPDATE_PATH}/status").json()
        self.assertEqual(result["console_results"], [unknown, invalid])

    def test_download_and_available_skip_are_bound_and_independently_debounced(self):
        self.set_available()
        slot = self.root / "console-request.json"
        download = {"action": "download", "version": VERSION, "stage_id": None}
        skip = {"action": "skip_version", "version": " v1.2.3-rc.1+other "}
        with patch("desktop_update_bridge.monotonic", side_effect=[10, 10, 10, 14.5, 15]):
            self.assertEqual(self.console(download).status_code, 202)
            self.assertEqual(self.read(slot.name)["version"], VERSION)
            slot.unlink()
            self.assertEqual(self.console({**download, "version": "1.2.3-rc.1"}).status_code, 409)
            self.assertEqual(self.console(skip).status_code, 202)
            self.assertEqual(self.read(slot.name)["version"], "1.2.3-rc.1")
            self.assertEqual(self.console(download).status_code, 409)
            slot.unlink()
            for payload, delay in ((download, "5"), (skip, "1")):
                reply = self.console(payload)
                self.assertEqual(reply.status_code, 429)
                self.assertEqual(reply.headers["Retry-After"], delay)
            self.assertEqual(self.console(skip).status_code, 202)

    def test_skip_ready_uses_canonical_version_and_exact_stage_id(self):
        self.set_stage()
        payload = {"action": "skip_version", "version": VERSION, "stage_id": STAGE_ID}
        for fields in ({"stage_id": "c" * 32}, {"stage_id": None}, {"version": "1.2.3-RC.1"}):
            self.assertEqual(self.console({**payload, **fields}).status_code, 409)
        reply = self.console(payload)
        self.assertEqual(reply.status_code, 202)
        self.assertEqual(self.read("console-request.json")["version"], "1.2.3-rc.1")

    def test_clear_skip_can_queue_for_an_empty_list_but_not_when_busy_or_recovering(self):
        payload = {"action": "clear_skipped_versions", "stage_id": None, "version": None}
        for fields in ({"busy": True}, {"activity": "recovery_required"}, {"bridge_id": "old"}):
            self.set_available(**fields)
            self.assertEqual(self.console(payload).status_code, 409)
        self.set_idle()
        with patch("desktop_update_bridge.monotonic", side_effect=[0, 0, 5]):
            self.assertEqual(self.console(payload).status_code, 202)
            path = self.root / "console-request.json"
            self.assertEqual(self.read(path.name)["action"], "clear_skipped_versions")
            path.unlink()
            response = self.console(payload)
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.headers["Retry-After"], "5")
            self.assertEqual(self.console(payload).status_code, 202)

    def test_rejects_invalid_combinations_and_semver_keys(self):
        for payload in (
            {"action": []}, {"action": "download", "version": "v2.0.0"},
            {"action": "download", "version": VERSION, "stage_id": STAGE_ID},
            {"action": "apply", "version": VERSION},
            {"action": "skip_version", "version": "2.0.0-" + "a" * 251},
            {"action": "skip_version", "version": "\u00a02.0.0"},
            {"action": "skip_version", "version": "v 2.0.0"},
            {"action": "skip_version", "version": VERSION, "stage_id": "A" * 32},
            {"action": "clear_skipped_versions", "version": VERSION},
            {"action": "clear_skipped_versions", "unexpected": None},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.console(payload).status_code, 400)

    def test_skipped_candidate_and_stage_are_excluded_from_public_actions(self):
        self.set_stage(skipped_versions=["1.2.3-rc.1"], available_version=VERSION,
                       enabled_actions=AVAILABLE_ACTIONS + ["apply"], auto_apply_eligible=True)
        status = self.client.get(DESKTOP_UPDATE_PATH).json()
        self.assertIsNone(status["stage_id"])
        self.assertIsNone(status["staged_version"])
        self.assertIsNone(status["available_version"])
        self.assertFalse(status["auto_apply_eligible"])
        self.assertEqual(status["enabled_actions"], CHECK_ACTIONS)
        self.assertEqual(self.console({"action": "apply", "stage_id": STAGE_ID, "version": VERSION})
                         .status_code, 409)


if __name__ == "__main__":
    unittest.main()
