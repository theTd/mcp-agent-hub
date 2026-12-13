"""Desktop-shell hub API: hub info, desktop update status, and token-guarded shutdown.

Starts two throwaway hubs from this checkout on test ports (never 4444):
  - without HUB_SHUTDOWN_TOKEN: info answers, shutdown is 404;
  - with a token: a missing or wrong token is 403, the right one answers {"ok": true} and the
    hub stops gracefully (uvicorn's Ctrl+C path, lifespan shutdown included) with exit code 0.

Run: <venv python> test_hub_desktop_api.py
"""

import hashlib
import io
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import httpx

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8")

HUB_DIR = Path(__file__).parent.resolve()
# K3: the interpreter this suite runs on, not a guessed <repo>/.venv (a worktree has none).
PYTHON_EXE = sys.executable
def unused_port():
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


PORT_NO_TOKEN = int(os.environ.get("HUB_TEST_PORT_A") or unused_port())
PORT_TOKEN = int(os.environ.get("HUB_TEST_PORT_B") or unused_port())

results = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))


def start_hub(port: int, token: str, log_path: Path, *, bridge_id: str = "") -> subprocess.Popen:
    env = dict(os.environ)
    env["HUB_PORT"] = str(port)
    data_dir = log_path.parent / log_path.stem
    data_dir.mkdir(parents=True, exist_ok=True)
    profiles = data_dir / "profiles.json"
    profiles.write_text(json.dumps({"profiles": {}}), encoding="utf-8")
    env["HUB_DATA_DIR"] = str(data_dir)
    env["HUB_PROFILES_PATH"] = str(profiles)
    env.pop("HUB_SHUTDOWN_TOKEN", None)
    env.pop("HUB_UPDATE_DIR", None)
    env.pop("HUB_UPDATE_BRIDGE_ID", None)
    if token:
        env["HUB_SHUTDOWN_TOKEN"] = token
    if bridge_id:
        env["HUB_UPDATE_DIR"] = str(log_path.parent / "updates")
        env["HUB_UPDATE_BRIDGE_ID"] = bridge_id
    # Exercise the real entry point and signal path without CLI/model discovery.
    entry = (
        "import os, runpy, session_manager; "
        "session_manager.HubSessionManager._initial_discovery = "
        "lambda manager: manager._discovery_ready.set(); "
        "runpy.run_path('server.py', run_name='__main__'); "
        "assert not {'HUB_UPDATE_DIR', 'HUB_UPDATE_BRIDGE_ID', 'HUB_SHUTDOWN_TOKEN'} & os.environ.keys()"
    )
    with open(log_path, "wb") as log:
        return subprocess.Popen(
            [PYTHON_EXE, "-c", entry], cwd=str(HUB_DIR), env=env,
            stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def wait_ready(port: int, proc: subprocess.Popen, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"hub on {port} exited early with {proc.returncode}")
        try:
            r = httpx.get(f"http://127.0.0.1:{port}/api/hub/info", timeout=2.0)
            if r.status_code == 200:
                return r.json()
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"hub on {port} not ready after {timeout}s")


def stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        killed = subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        if killed.returncode and proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


def scenario_no_token(log_dir: Path) -> None:
    print(f"\n--- hub without HUB_SHUTDOWN_TOKEN on {PORT_NO_TOKEN} ---")
    proc = start_hub(PORT_NO_TOKEN, "", log_dir / "hub-no-token.log")
    try:
        info = wait_ready(PORT_NO_TOKEN, proc)
        check("info.service", info.get("service") == "mcp-agent-hub", repr(info.get("service")))
        expected_version = (HUB_DIR / "VERSION").read_text(encoding="utf-8").strip()
        check("info.version", info.get("version") == expected_version, repr(info.get("version")))
        check("info.port", info.get("port") == PORT_NO_TOKEN, repr(info.get("port")))
        check("info.pid is an int", isinstance(info.get("pid"), int), repr(info.get("pid")))
        check("info.repo", Path(str(info.get("repo"))).resolve() == HUB_DIR, repr(info.get("repo")))
        check("info.started_at", bool(info.get("started_at")), repr(info.get("started_at")))
        check("info.shutdown_enabled false", info.get("shutdown_enabled") is False)
        status = httpx.get(f"http://127.0.0.1:{PORT_NO_TOKEN}/api/hub/desktop-update", timeout=5.0)
        check("desktop update status in source mode", status.status_code == 200
              and status.json()["supported"] is False and status.json()["activity"] == "unsupported"
              and status.json()["current_version"] == info["version"]
              and status.headers.get("Cache-Control") == "no-store", status.text)
        r = httpx.post(
            f"http://127.0.0.1:{PORT_NO_TOKEN}/api/hub/shutdown",
            headers={"X-Hub-Shutdown-Token": "anything"},
            timeout=5.0,
        )
        check("shutdown without token env -> 404", r.status_code == 404, str(r.status_code))
        time.sleep(1.0)
        check("hub still running after 404", proc.poll() is None)
    finally:
        stop(proc)


def scenario_token(log_dir: Path) -> None:
    print(f"\n--- hub with HUB_SHUTDOWN_TOKEN on {PORT_TOKEN} ---")
    token = secrets.token_hex(16)
    bridge_id = secrets.token_hex(16)
    log_path = log_dir / "hub-token.log"
    proc = start_hub(PORT_TOKEN, token, log_path, bridge_id=bridge_id)
    try:
        info = wait_ready(PORT_TOKEN, proc)
        check("info.shutdown_enabled true", info.get("shutdown_enabled") is True)
        status = httpx.get(f"http://127.0.0.1:{PORT_TOKEN}/api/hub/desktop-update", timeout=5.0)
        check("desktop update status uses the startup handoff", status.status_code == 200
              and status.json()["supported"] is True and status.json()["activity"] == "idle"
              and status.json()["bridge_id"] == bridge_id, status.text)
        url = f"http://127.0.0.1:{PORT_TOKEN}/api/hub/shutdown"
        r = httpx.post(url, timeout=5.0)
        check("shutdown without header -> 403", r.status_code == 403, str(r.status_code))
        r = httpx.post(url, headers={"X-Hub-Shutdown-Token": token + "x"}, timeout=5.0)
        check("shutdown with wrong token -> 403", r.status_code == 403, str(r.status_code))
        check("hub still running after 403", proc.poll() is None)

        # Create a live pwsh session and hold an open long-poll connection so shutdown must
        # archive the session first and unblock/close open streams within the 10 s grace window.
        sr = httpx.post(
            f"http://127.0.0.1:{PORT_TOKEN}/api/sessions",
            json={"profile_id": "pwsh", "title": "shutdown-archive-check"},
            timeout=15.0,
        )
        session_id = (sr.json().get("session") or {}).get("session_id", "")
        check("created live pwsh session before shutdown", bool(session_id), session_id)

        poll_done = threading.Event()
        def _hold_long_poll() -> None:
            try:
                httpx.get(
                    f"http://127.0.0.1:{PORT_TOKEN}/api/wait/wh_missing?timeout=60",
                    timeout=65.0,
                )
            except Exception:
                pass
            finally:
                poll_done.set()

        threading.Thread(target=_hold_long_poll, daemon=True).start()
        time.sleep(0.3)

        r = httpx.post(url, headers={"X-Hub-Shutdown-Token": token}, timeout=5.0)
        check("shutdown with right token -> 200 ok", r.status_code == 200 and r.json() == {"ok": True}, r.text)
        check("open long-poll unblocked on shutdown", poll_done.wait(timeout=5.0))
        try:
            code = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            code = None
        check("hub exited by itself within 10 s", code is not None, f"exit={code}")
        check("exit code 0", code == 0, f"exit={code}")
        log_text = log_path.read_bytes().decode("utf-8", errors="replace")
        check("lifespan shutdown ran", "Application shutdown complete" in log_text)
        check("token never logged", token not in log_text)
        with closing(sqlite3.connect(log_path.parent / log_path.stem / "hub_state.db")) as conn:
            row = conn.execute(
                "SELECT status, end_reason, archived_at IS NOT NULL FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        check(
            "live session archived as interrupted on shutdown",
            row == ("interrupted", "interrupted", 1),
            repr(row),
        )
    finally:
        stop(proc)


class DesktopProjectionApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import importlib

        from session_manager import HubSessionManager

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="hub-desktop-api-")))
        with patch.object(HubSessionManager, "_initial_discovery", lambda hub: hub._discovery_ready.set()), \
                patch.dict(os.environ, {"HUB_DATA_DIR": str(self.root)}):
            self.server = importlib.import_module("server")
            self.hub = HubSessionManager(self.root / "profiles.json", data_dir=self.root)
        self.enterContext(patch.object(self.server, "hub", self.hub))
        self.addAsyncCleanup(self.hub.db.close)
        self.origin = "http://127.0.0.1:4444"
        self.headers = {"Origin": self.origin}
        self.client = await self.enterAsyncContext(self.http_client())

    def http_client(self, peer="127.0.0.1"):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.server.app, client=(peer, 12345)),
            base_url=self.origin,
        )

    async def test_sessions_can_be_listed_directly_and_http_caps_failed_session_ids(self):
        from session_manager import RestartResumeRequest

        await self.hub.db.start()
        max_id = "a" * 64
        long_id = max_id + "b"
        restart = RestartResumeRequest(None, True, None, "", self.root, restart_id="restart", mode="hub")
        self.hub._finish_restart_phase(restart, {max_id: {"ok": False}, long_id: {"ok": False}}, {}, 0)

        direct = await self.server.api_list_sessions()
        self.assertEqual(direct["sessions"], [])
        self.assertNotIn("restart_result", direct)

        response = await self.client.get("/api/sessions", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json()["restart_result"]["failed_sessions"], [
            {"session_id": max_id, "code": "resume_failed"},
            {"session_id": hashlib.sha256(long_id.encode()).hexdigest(), "code": "resume_failed"},
        ])

    async def test_desktop_app_actions_are_validated_and_queued(self):
        from desktop_update_bridge import DesktopUpdateBridge

        bridge = DesktopUpdateBridge("", "", "1.0.3", app_directory=str(self.root), app_bridge_id="fixture")
        self.enterContext(patch.object(self.server, "_DESKTOP_UPDATE_BRIDGE", bridge))
        route = "/api/hub/desktop-update/app-request"
        body = {"action": "open_logs"}
        for headers in ({}, {"Origin": "http://localhost:4444"},
                        {**self.headers, "X-Forwarded-For": "127.0.0.1"}):
            res = await self.client.post(route, json=body, headers=headers)
            self.assertEqual(res.status_code, 403, res.text)
        self.assertEqual((await self.client.post(route, json=body, headers=self.headers)).status_code, 409)
        prefs = {"auto_update": True, "auto_download": False, "auto_apply_on_restart": False}
        (self.root / "app-status.json").write_text(json.dumps({
            "schema_version": 1, "bridge_id": "fixture", "mode": "portable",
            "shell_version": "1.0.3", "can_open_logs": True,
            "update_preferences": {"effective": prefs, "saved": prefs},
        }), encoding="utf-8")
        for invalid in ({"action": "unknown"}, {**body, "preferences": prefs}, {"action": "save_update_preferences"}):
            self.assertEqual((await self.client.post(route, json=invalid, headers=self.headers)).status_code, 400)
        request_file = self.root / "app-request.json"
        for action in (body, {"action": "save_update_preferences", "preferences": prefs}):
            res = await self.client.post(route, json=action, headers=self.headers)
            self.assertEqual(res.status_code, 202, res.text)
            queued = json.loads(request_file.read_text(encoding="utf-8"))
            self.assertEqual(queued["request_id"], res.json()["request_id"])
            self.assertEqual(queued["bridge_id"], "fixture")
            self.assertEqual({key: queued[key] for key in action}, action)
            self.assertEqual((await self.client.post(route, json=body, headers=self.headers)).status_code, 409)
            request_file.unlink()
        bridge.app_directory = None
        self.assertEqual((await self.client.post(route, json=body, headers=self.headers)).status_code, 404)

    async def test_desktop_telemetry_projects_counts_and_new_console_waits(self):
        self.hub.sessions.update({str(i): SimpleNamespace(status=status) for i, status in enumerate((
            "waiting_parent", "running", "running", "starting", "queued", "completed", "exited",
        ))})
        self.hub._launching_queued.update({"new": object(), "3": object()})
        examples = (
            ("question_waiting_reply", {}),
            ("approval_waiting_reply", {"data": {"escalation": {"principle_required": True}}}),
            ("approval_waiting_reply", {"data": {"escalation": {"principle_required": False}}}),
            ("approval_waiting_reply", {"interaction": {"principle_required": True}}),
            ("question_waiting_reply", {"request_id": None}),
            ("question_waiting_reply", {"launch_source": "agent"}),
            ("message", {}),
        )
        for seq, (category, extra) in enumerate(examples, 1):
            self.hub.worker_events.append({
                "seq": seq, "timestamp": 10.25, "category": category, "launch_source": "user",
                "session_id": "console-session", "request_id": f"req-{seq}",
                "content": "private prompt", **extra,
            })
        self.hub.global_seq = len(examples)
        self.hub.parent_messages["console-session"] = ["private parent message"]
        route = "/api/telemetry/events"
        res = await self.client.get(route, params={"view": "desktop", "after_seq": 1}, headers=self.headers)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.headers["Cache-Control"], "no-store")
        expected = [
            {"seq": seq, "timestamp": 10.25, "session_id": "console-session", "request_id": request_id, "kind": kind}
            for seq, request_id, kind in (
                (2, "req-2", "principle_required"), (3, "req-3", "approval"),
                (4, "req-4", "principle_required"), (5, None, "question"),
            )
        ]
        self.assertEqual(res.json(), {
            "schema_version": 1, "global_seq": 7,
            "counts": {"live": 5, "waiting": 1, "running": 2, "starting": 2},
            "waits": expected, "events": expected,
        })
        empty = await self.client.get(route, params={"view": "desktop", "after_seq": 7})
        self.assertEqual(empty.json()["waits"], [])
        legacy = await self.client.get(route, params={"after_seq": 1, "session_id": "console-session"})
        self.assertEqual(legacy.json(), {
            "global_seq": 7, "events": self.hub.worker_events[1:], "parent_messages": ["private parent message"],
        })
        self.assertNotIn("Cache-Control", legacy.headers)

    async def test_desktop_view_rejects_proxy_headers_nonlocal_peers_and_cross_origin(self):
        route = "/api/telemetry/events?view=desktop"
        for headers in (
            {"Host": "example.invalid:4444"}, {"Origin": "http://localhost:4444"},
            {"Origin": "http://127.0.0.1:4445"}, {"Origin": self.origin + "/"},
            {"Forwarded": "for=127.0.0.1"}, {"X-Forwarded-Host": "127.0.0.1"},
            {"X-Forwarded-Prefix": "/"},
        ):
            with self.subTest(headers=headers):
                res = await self.client.get(route, headers=headers)
                self.assertEqual(res.status_code, 403, res.text)
                self.assertEqual(res.headers["Cache-Control"], "no-store")
        async with self.http_client("192.0.2.2") as client:
            self.assertEqual((await client.get(route)).status_code, 403)
            self.assertEqual((await client.get("/api/telemetry/events")).status_code, 200)

    async def test_desktop_telemetry_resolves_late_wait_provenance(self):
        await self.hub.db.start()
        self.hub.sessions["live-user"] = SimpleNamespace(status="running", launch_source="user")
        for source in ("agent", "user"):
            await self.hub.db.upsert_session({
                "session_id": f"archived-{source}", "profile_id": "fixture", "profile_name": "Fixture",
                "kind": "terminal", "title": "Fixture", "cwd": str(self.root), "status": "exited",
                "created_at": 1.0,
            }, archive={"archived_at": 2.0, "profile_snapshot": json.dumps({"launch_source": source})})
        await self.hub.db.flush()
        for seq, session_id in enumerate(("archived-agent", "archived-user", "live-user", "missing"), 1):
            self.hub.worker_events.append({
                "seq": seq, "timestamp": 10.25, "category": "question_waiting_reply",
                "session_id": session_id, "request_id": f"req-{seq}", "launch_source": None,
            })
        self.hub.global_seq = 4

        response = await self.client.get("/api/telemetry/events?view=desktop", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([wait["session_id"] for wait in response.json()["waits"]], ["archived-user", "live-user"])


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="hub-desktop-isolated-") as directory:
        log_dir = Path(os.environ.get("HUB_TEST_LOG_DIR") or directory)
        log_dir.mkdir(parents=True, exist_ok=True)
        scenario_no_token(log_dir)
        scenario_token(log_dir)
    passed = sum(1 for _, ok in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
