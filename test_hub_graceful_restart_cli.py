"""tools/hub_graceful_restart.py against a stub hub: status, restart and replace-exe.

The stub is a real local HTTP server, so the CLI's own urllib path (proxy bypass included) is
exercised; most Windows-only bits (ShellExecuteW, --print-build-info) are injected stubs, while
`query_process_image` gets a real process of its own.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent / "tools"))
import hub_graceful_restart as cli  # noqa: E402

TOKEN = "stub-shutdown-token"


def sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class FakeHub:
    """The hub's answers, plus everything the CLI sent it."""

    def __init__(self, port: int):
        self.port = port
        self.info = {"service": "mcp-agent-hub", "version": "1.0.0", "pid": 4242, "port": port,
                     "started_at": "2026-11-24T10:00:00+08:00", "shutdown_enabled": True}
        self.status = {"ok": True, "phase": "ready", "restart_id": None, "mode": None,
                       "requested_at": None, "started_at": self.info["started_at"],
                       "port": port, "pid": 4242, "target_count": 0, "resumed_count": 0,
                       "skipped_count": 0, "failed_count": 0, "result": {"sessions": {}}}
        self.sessions = [{"session_id": "codex-run", "engine": "codex", "status": "running",
                          "title": "restart me"},
                         {"session_id": "claude-idle", "engine": "claude", "status": "completed",
                          "title": "idle"}]
        self.requests = []
        self.plan_at_post = None
        self.posts = []
        self.on_post = None  # (path, body, headers) -> (status, answer)
        self.dead = False    # the hub accepted a stop and is gone: no route answers any more
        # The desktop update bridge: `None` means the route does not exist (an older hub).
        self.desktop_update = None
        self.cli_posts = []
        self.on_cli = None   # (body, headers) -> (status, answer)

    def default_post(self, path, body, headers):
        if path == "/api/hub/desktop-update/cli":
            self.cli_posts.append(body)
            if self.on_cli is not None:
                return self.on_cli(body, headers)
            return 202, {"request_id": body.get("request_id"), "replayed": False}
        self.posts.append(body)
        self.info["started_at"] = "2026-11-24T10:01:00+08:00"
        self.status.update({"phase": "ready", "restart_id": body.get("restart_id"),
                            "mode": body.get("mode"), "target_count": 2, "resumed_count": 2,
                            "failed_count": 0, "skipped_count": 0,
                            "result": {"sessions": {"codex-run": {"ok": True},
                                                    "claude-idle": {"ok": True}}}})
        return 202, {"ok": True, "restart_id": body.get("restart_id"),
                     "mode": body.get("mode"), "session_count": 2}

    def get(self, path: str):
        if self.dead:
            return 503, {"detail": "hub is stopping"}
        if path == "/api/hub/info":
            return 200, self.info
        if path == "/health":
            return 200, {"ok": True, "status": "healthy"}
        if path == "/api/hub/restart-status":
            return 200, self.status
        if path == "/api/sessions":
            return 200, {"sessions": self.sessions}
        if path == "/api/hub/desktop-update":
            if self.desktop_update is None:
                return 404, {"detail": "no such route"}
            return 200, self.desktop_update
        return 404, {"detail": "no such route"}


def desktop_status(**overrides):
    """One `GET /api/hub/desktop-update` payload, as desktop_update_bridge.py returns it."""
    body = {"schema_version": 1, "bridge_id": "b" * 32, "supported": True,
            "current_version": "1.0.0", "activity": "idle", "available_version": None,
            "staged_version": None, "stage_id": None, "received_bytes": 0, "total_bytes": 0,
            "auto_apply_eligible": False, "checked_at": None, "error_code": None}
    body.update(overrides)
    return body


class HubServer:
    def __init__(self, fake: FakeHub):
        fake_holder = fake

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?", 1)[0]
                fake_holder.requests.append(("GET", path, None))
                code, body = fake_holder.get(path)
                self._reply(code, body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw or b"{}")
                path = self.path.split("?", 1)[0]
                headers = {k.lower(): v for k, v in dict(self.headers).items()}
                fake_holder.requests.append(("POST", path, body))
                if fake_holder.on_post is not None:
                    code, answer = fake_holder.on_post(path, body, headers)
                else:
                    code, answer = fake_holder.default_post(path, body, headers)
                self._reply(code, answer)

            def _reply(self, code, body):
                payload = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class _PostFailsOpener:
    """The real opener, except that a POST never gets an answer (a read timeout, a cut socket)."""

    def __init__(self, inner, error: BaseException):
        self.inner = inner
        self.error = error

    def open(self, request, timeout=None):
        if getattr(request, "method", "GET") == "POST":
            raise self.error
        return self.inner.open(request, timeout=timeout)


class _PathFailsOpener:
    """The real opener, except that one URL never gets an answer."""

    def __init__(self, inner, path: str, error: BaseException):
        self.inner = inner
        self.path = path
        self.error = error

    def open(self, request, timeout=None):
        if self.path in request.full_url:
            raise self.error
        return self.inner.open(request, timeout=timeout)


class _RootCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="restart-cli-")
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.fake = FakeHub(0)
        self.server = HubServer(self.fake)
        self.fake.info["port"] = self.server.port
        self.fake.status["port"] = self.server.port
        self.write_launch()

    def tearDown(self):
        self.server.close()
        self.temp.cleanup()

    def write_launch(self, **overrides):
        record = {
            "version": 1, "python": "C:\\hub\\python.exe", "repo_dir": "C:\\hub\\resources",
            "data_dir": str(self.data), "port": self.server.port, "pid": 73584,
            "creation_time": 134399000000000001, "app_pid": 11648,
            "app_creation_time": 134399000000000000, "state": "running",
            "shutdown_token": TOKEN,
        }
        record.update(overrides)
        (self.root / "launch.json").write_text(json.dumps(record), encoding="utf-8")

    def args(self, *argv):
        return cli.build_parser().parse_args([argv[0], "--portable-root", str(self.root), *argv[1:]])

    def plan(self):
        return json.loads((self.root / "restart_plan.json").read_text(encoding="utf-8"))

    def write_replace_files(self):
        """The old EXE in place and a different new build next to it."""
        self.target = self.root / "app" / "mcp-agent-hub-windows-x64-portable.exe"
        self.target.parent.mkdir()
        self.target.write_bytes(b"old exe payload")
        self.new_exe = self.root / "build" / "mcp-agent-hub-windows-x64-portable.exe"
        self.new_exe.parent.mkdir()
        self.new_exe.write_bytes(b"new exe payload, a different build")
        self.new_sha = sha(self.new_exe)

    # --- desktop update bridge evidence ------------------------------------------------------
    def write_receipt(self, request_id: str, **fields) -> dict:
        """`<portable_root>/updates/cli/<request_id>.result.json`, exactly as the shell writes it."""
        body = {
            "schema_version": 1, "request_id": request_id, "ok": True, "mode": "hub",
            "operation": "restart", "dry_run": False, "auto_upgraded": False,
            "from_version": "1.0.0", "to_version": "1.0.0", "restart_id": None,
            "stage_id": None, "phase": "accepted", "rolled_back": False, "error_code": None,
            "error": None, "plan_path": None, "target_exe": None, "new_exe_sha256": None,
            "session_count": 0, "updated_at": "2026-12-08T00:00:00Z",
        }
        body.update(fields)
        path = self.root / "updates" / "cli" / f"{request_id}.result.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(body), encoding="utf-8")
        return body

    def write_journal(self, restart_id: str, phase: str = "committed", *,
                      error=None, plan: dict | None = None) -> dict:
        """`<portable_root>/updates/attempts/<restart_id>/journal.json`."""
        plan_body = {"version": 2, "restart_id": restart_id, "mode": "replace-exe",
                     "requested_at": 0.0, "expires_at": 9e9, "port": self.server.port,
                     "target_exe": None, "old_exe_sha256": None, "new_exe": None,
                     "new_exe_sha256": None, "staged_exe": None, "backup_exe": None,
                     "source": "staged", "from_version": "1.0.0", "to_version": "2.0.0",
                     "stage_id": None, "new_exe_bytes": 0, "expected_payload_id": "test"}
        plan_body.update(plan or {})
        body = {"schema_version": 1, "restart_id": restart_id, "phase": phase,
                "plan": plan_body, "helper": None, "replacement": None,
                "updated_at": "2026-12-08T00:00:00Z", "error": error}
        path = self.root / "updates" / "attempts" / restart_id / "journal.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(body), encoding="utf-8")
        return body

    def mark_hub_restarted(self, restart_id: str, phase: str = "ready", **extra):
        """The new hub answers with a later `started_at` and this restart's id."""
        self.fake.info["started_at"] = "2026-11-24T10:03:00+08:00"
        self.fake.status.update({"phase": phase, "restart_id": restart_id, "mode": "replace-exe",
                                 "target_count": 2, "resumed_count": 2, "failed_count": 0,
                                 "result": {"sessions": {"codex-run": {"ok": True}}}, **extra})

    def main_json(self, *argv):
        """`cli.main` once, its exit code, and the one JSON object it printed."""
        import io
        from contextlib import redirect_stdout
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = cli.main([argv[0], "--portable-root", str(self.root), *argv[1:]])
        return code, json.loads(buffer.getvalue()), buffer.getvalue()

    def patch_get(self, overrides):
        """A `FakeHub.get` that answers the listed paths first, then the stub's own table."""
        original = self.fake.get

        def get(path):
            if path in overrides:
                answer = overrides[path]
                return answer() if callable(answer) else answer
            return original(path)

        self.fake.get = get
        return original


class StatusTests(_RootCase):
    def test_status_reports_the_hub_and_never_the_token(self):
        result_file = self.data / "resume_on_start.result.json"
        result_file.write_text(json.dumps({"sessions": {"codex-run": {"ok": True}}}), encoding="utf-8")
        (self.root / "restart_plan.result.json").write_text(
            json.dumps({"ok": True, "restart_id": "r-old"}), encoding="utf-8")
        code, out = cli.cmd_status(self.args("status"))
        self.assertEqual(code, 0)
        text = json.dumps(out, ensure_ascii=False)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn("shutdown_token\"", text)
        self.assertTrue(out["launch"]["shutdown_token_set"])
        self.assertNotIn("shutdown_token", out["launch"])
        self.assertEqual(out["port"], self.server.port)
        self.assertEqual(out["hub"]["pid"], 4242)
        self.assertEqual(out["health"]["status"], "healthy")
        self.assertEqual(out["restart_status"]["phase"], "ready")
        self.assertEqual(out["session_summary"]["count"], 2)
        self.assertEqual(out["session_summary"]["live_count"], 2)
        self.assertIsNone(out["restart_plan"])
        self.assertEqual(out["resume_on_start"]["result"]["sessions"]["codex-run"]["ok"], True)
        self.assertEqual(out["restart_plan_result"]["restart_id"], "r-old")

    def test_status_survives_a_dead_hub_and_a_missing_launch(self):
        self.server.close()
        code, out = cli.cmd_status(self.args("status"))
        self.assertEqual(code, 0)
        self.assertEqual(out["hub"]["error"], "Hub 没有应答")
        shutil.rmtree(self.root)
        code, out = cli.cmd_status(self.args("status", "--port", "4444"))
        self.assertEqual(code, 1)
        self.assertFalse(out["ok"])
        self.assertIn("launch.json", out["launch_error"])

    def test_status_shows_a_pending_plan(self):
        (self.root / "restart_plan.json").write_text(json.dumps(
            {"restart_id": "r-pending", "mode": "hub", "expires_at": 9e9}), encoding="utf-8")
        code, out = cli.cmd_status(self.args("status"))
        self.assertEqual(out["restart_plan"]["restart_id"], "r-pending")


class RestartTests(_RootCase):
    def test_restart_writes_the_plan_posts_and_waits_for_ready(self):
        original_post = self.fake.default_post

        def post(path, body, headers):
            self.fake.plan_at_post = self.plan()
            return original_post(path, body, headers)

        self.fake.on_post = post
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.01",
                                             "--timeout-seconds", "20"))
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"])
        self.assertEqual(out["phase"], "ready")
        self.assertEqual(out["accepted"]["http_status"], 202)
        self.assertEqual(out["sessions"]["sessions"]["codex-run"]["ok"], True)

        plan = self.fake.plan_at_post
        self.assertEqual(plan["version"], 1)
        self.assertEqual(plan["mode"], "hub")
        self.assertEqual(plan["restart_id"], out["restart_id"])
        self.assertEqual(plan["port"], self.server.port)
        self.assertEqual(plan["app_pid"], 11648)
        self.assertEqual(plan["app_creation_time"], 134399000000000000)
        self.assertEqual(plan["hub_pid"], 73584)
        self.assertEqual(plan["hub_creation_time"], 134399000000000001)
        self.assertEqual(Path(plan["data_dir"]), self.data)
        self.assertGreater(plan["expires_at"] - plan["requested_at"], 590)
        self.assertFalse((self.root / "restart_plan.json").exists(),
                         "the plan is removed once the new hub is ready")

        posts = [row for row in self.fake.requests if row[0] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][1], "/api/hub/graceful-restart")
        self.assertEqual(self.fake.posts[-1]["mode"], "hub")
        self.assertEqual(self.fake.posts[-1]["continue_unfinished_turns"], True)

    def test_the_token_and_the_flags_travel_with_the_request(self):
        seen = {}

        def post(path, body, headers):
            seen["headers"] = headers
            seen["body"] = body
            return self.fake.default_post(path, body, headers)

        self.fake.on_post = post
        code, out = cli.cmd_restart(self.args("restart", "--no-continue", "--resume-crashed",
                                              "--session-id", "codex-run",
                                              "--poll-seconds", "0.01", "--timeout-seconds", "20"))
        self.assertEqual(code, 0, out)
        self.assertEqual(seen["headers"]["x-hub-shutdown-token"], TOKEN)
        self.assertEqual(seen["body"]["continue_unfinished_turns"], False)
        self.assertEqual(seen["body"]["resume_crashed"], True)
        self.assertEqual(seen["body"]["session_ids"], ["codex-run"])

    def test_a_refused_request_removes_the_plan_and_touches_nothing(self):
        def refuse(path, body, headers):
            return 409, {"detail": "Hub 已在关闭或重启中"}

        self.fake.on_post = refuse
        with self.assertRaises(cli.CliError) as caught:
            cli.cmd_restart(self.args("restart"))
        self.assertIn("409", str(caught.exception))
        self.assertIn("Hub 已在关闭或重启中", str(caught.exception))
        self.assertFalse((self.root / "restart_plan.json").exists())

    def test_an_unexpired_plan_blocks_the_restart(self):
        (self.root / "restart_plan.json").write_text(json.dumps(
            {"restart_id": "r-pending", "mode": "hub", "expires_at": 9e9}), encoding="utf-8")
        with self.assertRaises(cli.CliError) as caught:
            cli.cmd_restart(self.args("restart"))
        self.assertIn("restart_plan.json", str(caught.exception))
        self.assertEqual([r for r in self.fake.requests if r[0] == "POST"], [])

    def test_no_wait_answers_at_once(self):
        code, out = cli.cmd_restart(self.args("restart", "--no-wait"))
        self.assertEqual(code, 0)
        self.assertEqual(out["phase"], "stopping")
        self.assertIn("--no-wait", out["note"])
        self.assertTrue((self.root / "restart_plan.json").exists(),
                        "--no-wait leaves the plan for the shell")

    def test_a_timed_out_post_keeps_the_plan_when_the_hub_is_stopping(self):
        """A read timeout means the hub may already be stopping for this restart: keep the plan."""
        self.fake.status.update({"phase": "stopping", "restart_id": "r-timeout"})
        opener = _PostFailsOpener(cli.make_opener(), TimeoutError("timed out reading the answer"))
        code, out = cli.cmd_restart(self.args("restart", "--no-wait"), opener=opener)
        self.assertEqual(code, 0, out)
        self.assertTrue(out["accepted"]["unconfirmed"])
        self.assertIn("restart_plan.json", out["note"])
        plan = self.plan()
        self.assertEqual(plan["mode"], "hub")
        self.assertTrue((self.root / "restart_plan.json").exists(),
                        "the hub may have accepted: the plan must not be deleted")

    def test_a_refused_connection_drops_the_plan(self):
        """The request never reached the hub, so nothing is stopping: the plan is a leftover."""
        opener = _PostFailsOpener(cli.make_opener(), ConnectionRefusedError(10061, "refused"))
        with self.assertRaises(cli.CliError) as caught:
            cli.cmd_restart(self.args("restart"), opener=opener)
        self.assertIn("发不出去", str(caught.exception))
        self.assertFalse((self.root / "restart_plan.json").exists())

    def test_a_session_that_failed_to_resume_exits_2(self):
        def partial(path, body, headers):
            self.fake.posts.append(body)
            self.fake.info["started_at"] = "2026-11-24T10:02:00+08:00"
            self.fake.status.update({"phase": "failed", "failed_count": 1, "resumed_count": 1,
                                    "target_count": 2,
                                    "result": {"sessions": {"codex-run": {
                                        "ok": False, "error": "cannot"}}}})
            return 202, {"ok": True, "restart_id": body.get("restart_id"), "mode": "hub"}

        self.fake.on_post = partial
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.01",
                                             "--timeout-seconds", "20"))
        self.assertEqual(code, 2)
        self.assertFalse(out["ok"])
        self.assertEqual(out["phase"], "failed")
        self.assertEqual(out["status"]["failed_count"], 1)

    def test_a_hub_that_never_comes_back_times_out(self):
        def swallow(path, body, headers):
            return 202, {"ok": True, "restart_id": body.get("restart_id"), "mode": "hub"}

        def get(path):
            if path == "/api/hub/info":
                return 200, self.fake.info
            if path == "/api/hub/desktop-update":
                return 404, {"detail": "no such route"}
            return 503, {}

        self.fake.on_post = swallow
        with patch.object(self.fake, "get", get):
            with self.assertRaises(cli.CliError) as caught:
                cli.cmd_restart(self.args("restart", "--poll-seconds", "0.01",
                                          "--timeout-seconds", "1"))
        self.assertIn("超时", str(caught.exception))


class ReplaceExeTests(_RootCase):
    def setUp(self):
        super().setUp()
        self.write_replace_files()

    def replace_args(self, *extra):
        return self.args("replace-exe", str(self.new_exe), "--target-exe", str(self.target),
                         "--skip-build-probe", *extra)

    def test_a_sha_mismatch_refuses_without_touching_anything(self):
        with self.assertRaises(cli.CliError) as caught:
            cli.cmd_replace_exe(self.replace_args("--sha256", "0" * 64))
        self.assertIn("SHA-256", str(caught.exception))
        self.assertEqual(self.target.read_bytes(), b"old exe payload")
        self.assertEqual([r for r in self.fake.requests if r[0] == "POST"], [])
        self.assertFalse((self.root / "restart_plan.json").exists())
        self.assertEqual(list(self.target.parent.glob(".hub-update-*")), [])

    def test_the_sidecar_sha_is_checked_too(self):
        (Path(str(self.new_exe) + ".sha256")).write_text(self.new_sha + "  file\n", encoding="utf-8")
        code, out = cli.cmd_replace_exe(self.replace_args("--dry-run"))
        self.assertEqual(code, 0)
        (Path(str(self.new_exe) + ".sha256")).write_text("0" * 64, encoding="utf-8")
        with self.assertRaises(cli.CliError):
            cli.cmd_replace_exe(self.replace_args("--dry-run"))

    def test_the_build_probe_must_agree_with_the_file(self):
        def probe(path):
            return {"version": "0.1.0", "payload_id": "abc", "exe_sha256": "0" * 64,
                    "portable": True}

        with self.assertRaises(cli.CliError) as caught:
            cli.cmd_replace_exe(self.args("replace-exe", str(self.new_exe),
                                          "--target-exe", str(self.target)), probe=probe)
        self.assertIn("exe_sha256", str(caught.exception))

        def portable_probe(path):
            return {"version": "0.1.0", "payload_id": "abc", "exe_sha256": self.new_sha,
                    "portable": True}

        code, out = cli.cmd_replace_exe(self.args("replace-exe", str(self.new_exe),
                                                  "--target-exe", str(self.target),
                                                  "--dry-run"), probe=portable_probe)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["build"]["payload_id"], "abc")

    def test_the_same_file_and_a_dist_build_are_refused(self):
        with self.assertRaises(cli.CliError) as caught:
            cli.cmd_replace_exe(self.args("replace-exe", str(self.new_exe),
                                          "--target-exe", str(self.new_exe),
                                          "--skip-build-probe", "--dry-run"))
        self.assertIn("同一个文件", str(caught.exception))
        dist = self.root / "desktop" / "dist" / "mcp-agent-hub-windows-x64-portable.exe"
        dist.parent.mkdir(parents=True)
        dist.write_bytes(b"dist build")
        with self.assertRaises(cli.CliError) as caught:
            cli.cmd_replace_exe(self.args("replace-exe", str(self.new_exe),
                                          "--target-exe", str(dist),
                                          "--skip-build-probe", "--dry-run"))
        self.assertIn("desktop", str(caught.exception))

    def test_dry_run_touches_nothing(self):
        code, out = cli.cmd_replace_exe(self.replace_args("--dry-run"))
        self.assertEqual(code, 0)
        self.assertEqual(out["phase"], "dry-run")
        plan = out["plan"]
        self.assertEqual(plan["mode"], "replace-exe")
        self.assertEqual(plan["target_exe"], str(self.target.resolve()))
        self.assertEqual(plan["new_exe_sha256"], self.new_sha)
        self.assertEqual(plan["old_exe_sha256"], sha(self.target))
        self.assertFalse((self.root / "restart_plan.json").exists())
        self.assertEqual(list(self.target.parent.glob(".hub-update-*")), [])
        self.assertEqual([r for r in self.fake.requests if r[0] == "POST"], [])

    def test_the_full_path_stages_swaps_and_verifies(self):
        captured = {}

        def spawn(helper: Path, plan: Path):
            captured["helper"] = helper
            captured["plan"] = json.loads(plan.read_text(encoding="utf-8"))
            # What the Rust helper does: swap the staged file in, record the result, then the
            # shell starts the new hub.
            shutil.copy2(captured["plan"]["staged_exe"], captured["plan"]["target_exe"])
            (self.root / "restart_plan.result.json").write_text(
                json.dumps({"ok": True, "restart_id": captured["plan"]["restart_id"],
                            "action": "replaced"}), encoding="utf-8")
            self.fake.info["started_at"] = "2026-11-24T10:05:00+08:00"
            self.fake.status.update({"phase": "ready", "restart_id": captured["plan"]["restart_id"],
                                     "mode": "replace-exe", "target_count": 2,
                                     "resumed_count": 2, "failed_count": 0})

        code, out = cli.cmd_replace_exe(
            self.args("replace-exe", str(self.new_exe), "--target-exe", str(self.target),
                      "--skip-build-probe", "--sha256", self.new_sha,
                      "--poll-seconds", "0.01", "--timeout-seconds", "20"),
            spawn_helper=spawn)
        self.assertEqual(code, 0, out)
        self.assertTrue(out["exe_replaced"])
        self.assertEqual(out["exe_sha256"], self.new_sha)
        self.assertEqual(self.target.read_bytes(), self.new_exe.read_bytes())
        self.assertEqual(out["plan_result"]["action"], "replaced")
        self.assertEqual(captured["plan"]["mode"], "replace-exe")
        self.assertEqual(captured["plan"]["staged_exe"],
                         str(self.target.parent / f".hub-update-{out['restart_id'][:12]}.exe"))
        self.assertEqual(Path(captured["helper"]).parent,
                         Path(tempfile.gettempdir()))
        self.assertTrue(str(captured["helper"]).endswith(".exe"))
        self.assertIn("POST", [r[0] for r in self.fake.requests])
        self.assertFalse((self.root / "restart_plan.json").exists())
        captured["helper"].unlink(missing_ok=True)

    def test_an_endpoint_failure_rolls_back_the_staging(self):
        def refuse(path, body, headers):
            return 403, {"detail": "停止令牌无效"}

        def never_used(helper, plan):
            raise AssertionError("the helper must not start after a refused request")

        self.fake.on_post = refuse
        with self.assertRaises(cli.CliError) as caught:
            cli.cmd_replace_exe(self.args("replace-exe", str(self.new_exe),
                                          "--target-exe", str(self.target),
                                          "--skip-build-probe"), spawn_helper=never_used)
        self.assertIn("403", str(caught.exception))
        self.assertEqual(self.target.read_bytes(), b"old exe payload")
        self.assertFalse((self.root / "restart_plan.json").exists())
        self.assertEqual(list(self.target.parent.glob(".hub-update-*")), [])

    def test_a_plan_result_that_failed_ends_the_wait_at_once(self):
        """A helper that already reported a failure must not cost the caller its whole timeout."""
        def report_failure(helper, plan):
            body = json.loads(plan.read_text(encoding="utf-8"))
            (self.root / "restart_plan.result.json").write_text(json.dumps({
                "ok": False, "phase": "validate_failed", "restart_id": body["restart_id"],
                "detail": "新 EXE 不是便携构建"}), encoding="utf-8")

        started = time.monotonic()
        code, out = cli.cmd_replace_exe(
            self.args("replace-exe", str(self.new_exe), "--target-exe", str(self.target),
                      "--skip-build-probe", "--poll-seconds", "0.05",
                      "--timeout-seconds", "600"),
            spawn_helper=report_failure)
        elapsed = time.monotonic() - started
        self.assertEqual(code, 1, out)
        self.assertFalse(out["ok"])
        self.assertEqual(out["phase"], "plan_failed")
        self.assertEqual(out["plan_failed_phase"], "validate_failed")
        self.assertIn("validate_failed", out["error"])
        self.assertIn("新 EXE 不是便携构建", out["error"])
        self.assertLess(elapsed, 2.0, "the wait must stop on the plan's own failure, not wait 600 s")
        self.assertNotIn("超时", str(out.get("error") or ""))

    def test_a_rolled_back_plan_says_it_was_rolled_back(self):
        def report_rollback(helper, plan):
            body = json.loads(plan.read_text(encoding="utf-8"))
            (self.root / "restart_plan.result.json").write_text(json.dumps({
                "ok": False, "phase": "swap_failed", "restart_id": body["restart_id"],
                "rolled_back": True, "detail": "ReplaceFileW 失败，已回滚"}), encoding="utf-8")

        code, out = cli.cmd_replace_exe(
            self.args("replace-exe", str(self.new_exe), "--target-exe", str(self.target),
                      "--skip-build-probe", "--poll-seconds", "0.02",
                      "--timeout-seconds", "30"),
            spawn_helper=report_rollback)
        self.assertEqual(code, 1, out)
        self.assertEqual(out["rollback"], "升级失败，已自动回滚至旧版本")
        self.assertEqual(self.target.read_bytes(), b"old exe payload")

    def test_a_helper_that_does_not_start_brings_the_old_exe_back(self):
        """A 202 is already a stop: a helper that never started must not leave the user hubless."""
        def boom(helper, plan):
            raise OSError("no shell")

        def accept_then_die(path, body, headers):
            answer = self.fake.default_post(path, body, headers)
            self.fake.dead = True  # accepted, and the hub is now going down for the restart
            return 202, answer

        self.fake.on_post = accept_then_die
        launched = []
        code, out = cli.cmd_replace_exe(
            self.args("replace-exe", str(self.new_exe), "--target-exe", str(self.target),
                      "--skip-build-probe", "--poll-seconds", "0.02",
                      "--timeout-seconds", "3"),
            spawn_helper=boom,
            launch_exe=lambda path: launched.append(Path(path)) or True)
        self.assertEqual(code, 1, out)
        self.assertFalse(out["ok"])
        self.assertEqual(out["phase"], "helper_launch_failed")
        self.assertTrue(out["helper_launch_failed"])
        self.assertIn("no shell", out["helper_error"])
        self.assertTrue(out["recovered"])
        self.assertEqual(len(launched), 1)
        self.assertTrue(cli.same_path(launched[0], self.target),
                        "the fallback starts the original EXE, not the new one")
        self.assertEqual(self.target.read_bytes(), b"old exe payload", "nothing was swapped in")
        self.assertEqual(list(self.target.parent.glob(".hub-update-*")), [],
                         "the staged copy is cleaned up")
        self.assertTrue((self.root / "restart_plan.json").exists(),
                        "the plan stays: the shell must see this stop was planned")

    def test_a_helper_failure_does_not_start_a_second_hub_the_shell_already_started(self):
        def boom(helper, plan):
            raise OSError("no shell")

        def accept_then_revive(path, body, headers):
            answer = self.fake.default_post(path, body, headers)
            self.fake.info["pid"] = 9999          # the shell brought a new hub back
            self.fake.info["started_at"] = "2026-11-24T10:06:00+08:00"
            return 202, answer

        self.fake.on_post = accept_then_revive
        launched = []
        code, out = cli.cmd_replace_exe(
            self.args("replace-exe", str(self.new_exe), "--target-exe", str(self.target),
                      "--skip-build-probe", "--poll-seconds", "0.02",
                      "--timeout-seconds", "3"),
            spawn_helper=boom, launch_exe=lambda path: launched.append(Path(path)) or True)
        self.assertEqual(code, 1, out)
        self.assertTrue(out["helper_launch_failed"])
        self.assertTrue(out["recovered"])
        self.assertEqual(launched, [], "a hub is already answering: no fallback needed")


STAGE_ID = "0123456789abcdef0123456789abcdef"
RESTART_ID = "f" * 32


class BridgeRestartTests(_RootCase):
    """`restart` against a v2 shell: queue on /api/hub/desktop-update/cli, follow the receipt."""

    def setUp(self):
        super().setUp()
        self.fake.desktop_update = desktop_status(
            current_version="1.0.0", activity="staged", available_version="2.0.0",
            staged_version="2.0.0", stage_id=STAGE_ID, auto_apply_eligible=True,
            received_bytes=10, total_bytes=10, checked_at="2026-12-08T00:00:00Z")

    def accept(self, **receipt_fields):
        """A shell that writes this receipt the moment it queues the request."""
        def on_cli(body, headers):
            self.write_receipt(body["request_id"], **receipt_fields)
            return 202, {"request_id": body["request_id"], "replayed": False}
        self.fake.on_cli = on_cli
        return on_cli

    def test_restart_applies_the_staged_update_and_returns_true(self):
        seen = {}

        def on_cli(body, headers):
            seen["body"], seen["headers"] = body, headers
            self.write_receipt(body["request_id"], mode="replace-exe", operation="restart",
                               auto_upgraded=True, from_version="1.0.0", to_version="2.0.0",
                               restart_id=RESTART_ID, stage_id=STAGE_ID, phase="accepted")
            self.write_journal(RESTART_ID, "committed")
            self.mark_hub_restarted(RESTART_ID)
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.on_cli = on_cli
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.01",
                                             "--timeout-seconds", "20"))
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"])
        self.assertEqual(out["auto_upgraded"], True)
        self.assertEqual(out["from_version"], "1.0.0")
        self.assertEqual(out["to_version"], "2.0.0")
        self.assertEqual(out["restart_id"], RESTART_ID)
        self.assertEqual(out["route"], "desktop-update-cli")
        command = seen["body"]["command"]
        self.assertEqual(command["operation"], "restart")
        self.assertEqual(command["candidate"], {"stage_id": STAGE_ID, "version": "2.0.0"})
        self.assertFalse(command["no_auto_upgrade"])
        self.assertEqual(seen["headers"]["x-hub-shutdown-token"], TOKEN)
        self.assertNotIn("origin", seen["headers"], "the bridge refuses a browser Origin")
        self.assertFalse((self.root / "restart_plan.json").exists(),
                         "the v2 shell owns restart_plan.json")

    def test_no_auto_upgrade_forces_a_plain_hub_restart(self):
        seen = {}

        def on_cli(body, headers):
            seen.update(body["command"])
            self.write_receipt(body["request_id"], mode="hub", auto_upgraded=False,
                               from_version="1.0.0", to_version="1.0.0",
                               restart_id=RESTART_ID, phase="completed")
            self.mark_hub_restarted(RESTART_ID)
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.on_cli = on_cli
        code, out = cli.cmd_restart(self.args("restart", "--no-auto-upgrade",
                                              "--poll-seconds", "0.01", "--timeout-seconds", "20"))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["auto_upgraded"], False)
        self.assertEqual(out["route"], "desktop-update-cli")
        self.assertIsNone(seen["candidate"])
        self.assertTrue(seen["no_auto_upgrade"])
        self.assertFalse(out["auto_upgrade_requested"])

    def test_a_hub_without_the_cli_route_falls_back_to_the_legacy_restart(self):
        def on_cli(body, headers):
            return 404, {"detail": "Not Found"}

        self.fake.on_cli = on_cli
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.01",
                                             "--timeout-seconds", "20"))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["route"], "legacy")
        self.assertEqual(out["auto_upgraded"], False)
        self.assertEqual(out["from_version"], "1.0.0")
        self.assertEqual(out["to_version"], "1.0.0")
        self.assertFalse(out["rolled_back"])
        self.assertIn("404", out["note"])
        posts = [row for row in self.fake.requests if row[0] == "POST"]
        self.assertEqual([row[1] for row in posts],
                         ["/api/hub/desktop-update/cli", "/api/hub/graceful-restart"])
        self.assertEqual(self.fake.posts[-1]["mode"], "hub")
        self.assertFalse((self.root / "restart_plan.json").exists(),
                         "the legacy run removes its own plan once the hub is ready")

    def test_a_stale_stage_refused_by_the_bridge_exits_1(self):
        self.fake.on_cli = lambda body, headers: (409, {"detail": "Desktop update stage has changed"})
        code, out, text = self.main_json("restart")
        self.assertEqual(code, 1)
        self.assertFalse(out["ok"])
        self.assertIn("stage has changed", out["error"])
        self.assertFalse((self.root / "restart_plan.json").exists())

    def test_a_receipt_rejected_for_a_stale_stage_exits_1(self):
        self.accept(mode="replace-exe", ok=False, phase="rejected", auto_upgraded=False,
                    error_code="stale_stage", error="staged update is gone",
                    from_version="1.0.0", to_version="2.0.0", restart_id=None)
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.01"))
        self.assertEqual(code, 1, out)
        self.assertEqual(out["phase"], "rejected")
        self.assertEqual(out["auto_upgraded"], False)
        self.assertEqual(out["error_code"], "stale_stage")
        self.assertIn("staged update is gone", out["error"])

    def test_no_wait_answers_with_an_unknown_upgrade_state(self):
        self.accept(mode="replace-exe", phase="accepted", auto_upgraded=None,
                    restart_id=RESTART_ID, from_version="1.0.0", to_version="2.0.0")
        code, out = cli.cmd_restart(self.args("restart", "--no-wait", "--poll-seconds", "0.01"))
        self.assertEqual(code, 0, out)
        self.assertIsNone(out["auto_upgraded"])
        self.assertEqual(out["phase"], "accepted")
        self.assertEqual(out["restart_id"], RESTART_ID)
        self.assertEqual(out["to_version"], "2.0.0")

    def test_a_restart_that_never_reports_times_out_with_an_unknown_state(self):
        def on_cli(body, headers):
            self.write_receipt(body["request_id"], mode="replace-exe", phase="accepted",
                               auto_upgraded=None, restart_id=RESTART_ID,
                               from_version="1.0.0", to_version="2.0.0")
            self.fake.dead = True
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.on_cli = on_cli
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.02",
                                             "--timeout-seconds", "1"))
        self.assertEqual(code, 1, out)
        self.assertIsNone(out["auto_upgraded"])
        self.assertFalse(out["ok"])
        self.assertIn("超时", out["error"])

    def test_a_rolled_back_attempt_exits_1_and_says_so(self):
        def on_cli(body, headers):
            self.write_receipt(body["request_id"], mode="replace-exe", phase="accepted",
                               auto_upgraded=None, restart_id=RESTART_ID,
                               from_version="1.0.0", to_version="2.0.0")
            self.write_journal(RESTART_ID, "rolled_back", error="update_io_5")
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.on_cli = on_cli
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.02",
                                             "--timeout-seconds", "20"))
        self.assertEqual(code, 1, out)
        self.assertEqual(out["phase"], "rolled_back")
        self.assertTrue(out["rolled_back"])
        self.assertEqual(out["auto_upgraded"], False)
        self.assertEqual(out["error_code"], "update_rolled_back")
        self.assertEqual(out["journal_error"], "update_io_5")
        self.assertIn("update_io_5", out["error"])

    def test_a_committed_update_with_a_failed_resume_exits_2(self):
        def on_cli(body, headers):
            self.write_receipt(body["request_id"], mode="replace-exe", phase="accepted",
                               auto_upgraded=None, restart_id=RESTART_ID,
                               from_version="1.0.0", to_version="2.0.0")
            self.write_journal(RESTART_ID, "committed")
            self.mark_hub_restarted(RESTART_ID, phase="failed", failed_count=1, resumed_count=1)
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.on_cli = on_cli
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.02",
                                             "--timeout-seconds", "20"))
        self.assertEqual(code, 2, out)
        self.assertEqual(out["auto_upgraded"], True)
        self.assertEqual(out["phase"], "failed")
        self.assertFalse(out["ok"])

    def test_a_timed_out_post_resubmits_the_same_request_id(self):
        """A read timeout may still have queued the command: the retry must be the same id."""
        class FirstPostTimeout:
            def __init__(self, inner):
                self.inner = inner
                self.failed = False

            def open(self, request, timeout=None):
                if getattr(request, "method", "GET") == "POST" and not self.failed:
                    # The hub really received it — only the answer never came back.
                    self.failed = True
                    self.inner.open(request, timeout=timeout).close()
                    raise TimeoutError("the read timed out")
                return self.inner.open(request, timeout=timeout)

        def on_cli(body, headers):
            if len(self.fake.cli_posts) == 1:
                return 202, {"request_id": body["request_id"], "replayed": False}
            self.write_receipt(body["request_id"], mode="hub", phase="completed",
                               restart_id=RESTART_ID, auto_upgraded=False)
            self.mark_hub_restarted(RESTART_ID)
            return 202, {"request_id": body["request_id"], "replayed": True}

        self.fake.on_cli = on_cli
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.02",
                                             "--timeout-seconds", "20"),
                                    opener=FirstPostTimeout(cli.make_opener()))
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.fake.cli_posts), 2, "one queued, one replay")
        first, second = self.fake.cli_posts
        self.assertEqual(first["request_id"], second["request_id"])
        self.assertEqual(out["request_id"], first["request_id"])
        self.assertEqual(out["route"], "desktop-update-cli")

    def test_a_hub_that_is_not_newer_does_not_answer_a_stale_ready(self):
        """A `ready` the old hub already showed must not end this restart."""
        self.fake.status.update({"phase": "ready", "restart_id": RESTART_ID})

        def on_cli(body, headers):
            self.write_receipt(body["request_id"], mode="hub", phase="completed",
                               restart_id=RESTART_ID)
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.on_cli = on_cli
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.02",
                                             "--timeout-seconds", "1"))
        self.assertEqual(code, 1, out)
        self.assertIn("超时", out["error"])


class BridgeReplaceTests(_RootCase):
    """`replace-exe` against a v2 shell: the shell owns the plan, the journal and the swap."""

    def setUp(self):
        super().setUp()
        self.write_replace_files()
        self.fake.desktop_update = desktop_status(
            current_version="1.0.0", activity="staged", available_version="2.0.0",
            staged_version="2.0.0", stage_id=STAGE_ID, auto_apply_eligible=True)

    def replace_args(self, *extra):
        return self.args("replace-exe", str(self.new_exe), "--target-exe", str(self.target),
                         "--skip-build-probe", *extra)

    def test_dry_run_through_the_bridge_exits_0(self):
        seen = {}

        def on_cli(body, headers):
            seen.update(body["command"])
            self.write_receipt(body["request_id"], mode="replace-exe", operation="replace-exe",
                               dry_run=True, phase="dry_run_ok", auto_upgraded=False,
                               from_version="1.0.0", to_version="2.0.0", restart_id=None)
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.on_cli = on_cli
        code, out = cli.cmd_replace_exe(self.replace_args("--dry-run"))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["phase"], "dry_run_ok")
        self.assertEqual(out["route"], "desktop-update-cli")
        self.assertTrue(out["dry_run"])
        self.assertTrue(seen["dry_run"])
        self.assertEqual(seen["local_exe"], str(self.new_exe.resolve()))
        self.assertEqual(seen["sha256"], self.new_sha)
        self.assertFalse((self.root / "restart_plan.json").exists())
        self.assertEqual(list(self.target.parent.glob(".hub-update-*")), [])
        self.assertEqual(self.target.read_bytes(), b"old exe payload")

    def test_staged_upgrade_needs_no_local_exe(self):
        seen = {}

        def on_cli(body, headers):
            seen.update(body["command"])
            self.write_receipt(body["request_id"], mode="replace-exe", operation="replace-exe",
                               phase="accepted", auto_upgraded=None, restart_id=RESTART_ID,
                               from_version="1.0.0", to_version="2.0.0",
                               target_exe=str(self.target))
            self.write_journal(RESTART_ID, "committed")
            self.mark_hub_restarted(RESTART_ID)
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.on_cli = on_cli
        code, out = cli.cmd_replace_exe(self.args(
            "replace-exe", "--staged", "--target-exe", str(self.target),
            "--poll-seconds", "0.01", "--timeout-seconds", "20"))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["auto_upgraded"], True)
        self.assertEqual(out["staged_version"], "2.0.0")
        self.assertEqual(out["stage_id"], STAGE_ID)
        self.assertEqual(seen["candidate"], {"stage_id": STAGE_ID, "version": "2.0.0"})
        self.assertIsNone(seen["local_exe"])

    def test_staged_without_a_bridge_is_a_clear_error(self):
        self.fake.desktop_update = None
        code, out, text = self.main_json("replace-exe", "--staged")
        self.assertEqual(code, 1)
        self.assertFalse(out["ok"])
        self.assertIn("--staged", out["error"])

    def test_new_exe_option_is_equivalent_to_the_positional_argument(self):
        self.fake.desktop_update = None  # the legacy dry run, which needs no shell receipt
        code, out = cli.cmd_replace_exe(self.args(
            "replace-exe", "--new-exe", str(self.new_exe), "--target-exe", str(self.target),
            "--skip-build-probe", "--dry-run"))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["phase"], "dry-run")
        self.assertEqual(out["new_exe_sha256"], self.new_sha)

    def test_staged_and_a_local_exe_are_mutually_exclusive(self):
        code, out, text = self.main_json("replace-exe", "--staged", str(self.new_exe))
        self.assertEqual(code, 1)
        self.assertIn("二选一", out["error"])

    def test_a_receipt_that_reports_a_rollback_exits_1(self):
        def on_cli(body, headers):
            self.write_receipt(body["request_id"], mode="replace-exe", ok=False,
                               phase="rolled_back", auto_upgraded=False, rolled_back=True,
                               restart_id=RESTART_ID, error_code="swap_failed",
                               error="ReplaceFileW failed", from_version="1.0.0",
                               to_version="2.0.0", target_exe=str(self.target))
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.on_cli = on_cli
        code, out = cli.cmd_replace_exe(self.replace_args("--poll-seconds", "0.01",
                                                         "--timeout-seconds", "20"))
        self.assertEqual(code, 1, out)
        self.assertTrue(out["rolled_back"])
        self.assertEqual(out["auto_upgraded"], False)
        self.assertEqual(out["error_code"], "swap_failed")
        self.assertEqual(self.target.read_bytes(), b"old exe payload")


class BridgeOrderingTests(_RootCase):
    """The journal decides `committed`; the hub only reports how the resume went."""

    def setUp(self):
        super().setUp()
        self.fake.desktop_update = desktop_status(
            current_version="1.0.0", activity="staged", available_version="2.0.0",
            staged_version="2.0.0", stage_id=STAGE_ID, auto_apply_eligible=True)

    def accept_replace(self):
        def on_cli(body, headers):
            self.write_receipt(body["request_id"], mode="replace-exe", operation="restart",
                               phase="accepted", auto_upgraded=None, restart_id=RESTART_ID,
                               from_version="1.0.0", to_version="2.0.0")
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.on_cli = on_cli

    def test_a_trial_ready_while_booting_is_never_committed(self):
        self.accept_replace()
        self.write_journal(RESTART_ID, "booting")
        self.mark_hub_restarted(RESTART_ID)  # the trial hub already answers `ready`
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.01",
                                              "--timeout-seconds", "1"))
        self.assertEqual(code, 1, out)
        self.assertFalse(out["ok"])
        self.assertIsNone(out["auto_upgraded"], "the helper can still roll the trial build back")
        self.assertEqual(out["phase"], "booting")
        self.assertNotEqual(out["phase"], "ready")

    def test_booting_then_rolled_back_is_never_committed(self):
        self.accept_replace()
        self.write_journal(RESTART_ID, "booting")
        self.mark_hub_restarted(RESTART_ID)
        reads = {"n": 0}
        original = self.fake.get

        def get(path):
            answer = original(path)
            if path == "/api/hub/restart-status":
                reads["n"] += 1
                if reads["n"] >= 2:
                    # The trial build never became ready; the helper rolled the old EXE back.
                    self.write_journal(RESTART_ID, "rolled_back", error="trial_failed")
            return answer

        self.fake.get = get
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.01",
                                              "--timeout-seconds", "5"))
        self.assertEqual(code, 1, out)
        self.assertEqual(out["phase"], "rolled_back")
        self.assertTrue(out["rolled_back"])
        self.assertEqual(out["auto_upgraded"], False)
        self.assertEqual(out["error_code"], "update_rolled_back")
        self.assertEqual(out["journal_error"], "trial_failed")

    def test_a_v1_root_result_never_ends_a_v2_journal_wait(self):
        self.accept_replace()
        self.write_journal(RESTART_ID, "booting")
        # A v1 leftover in the portable root: same id, a failure this attempt knows nothing of.
        (self.root / "restart_plan.result.json").write_text(json.dumps(
            {"restart_id": RESTART_ID, "ok": False, "phase": "rolled_back",
             "detail": "v1 leftover"}), encoding="utf-8")
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.01",
                                              "--timeout-seconds", "1"))
        self.assertEqual(code, 1, out)
        self.assertEqual(out["phase"], "booting")
        self.assertIsNone(out["auto_upgraded"])

    def test_a_committed_journal_without_a_matching_status_id_is_not_ready(self):
        self.accept_replace()
        self.write_journal(RESTART_ID, "committed")
        self.mark_hub_restarted(RESTART_ID)
        self.fake.status["restart_id"] = None  # terminal, but it names no restart
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.01",
                                              "--timeout-seconds", "1"))
        self.assertEqual(code, 1, out)
        self.assertEqual(out["phase"], "committed")
        self.assertIsNone(out.get("status"), "a status without this restart's id is no answer")


class BridgeProbeTests(_RootCase):
    """An absent bridge and a probe that never answered are different facts."""

    def test_a_500_probe_error_never_falls_back_and_never_stops(self):
        self.patch_get({"/api/hub/desktop-update": (503, {"detail": "proxy hiccup"})})
        code, out, text = self.main_json("restart")
        self.assertEqual(code, 1)
        self.assertFalse(out["ok"])
        self.assertEqual(out["phase"], "failed")
        self.assertIn("桌面更新", out["error"])
        self.assertEqual([r for r in self.fake.requests if r[0] == "POST"], [])
        self.assertFalse((self.root / "restart_plan.json").exists())

    def test_an_unreachable_probe_is_not_a_legacy_fallback(self):
        opener = _PathFailsOpener(cli.make_opener(), "/api/hub/desktop-update",
                                  urllib.error.URLError("connection reset by peer"))
        with self.assertRaises(cli.CliError) as caught:
            cli.cmd_restart(self.args("restart"), opener=opener)
        self.assertIn("桌面更新", str(caught.exception))
        self.assertEqual([r for r in self.fake.requests if r[0] == "POST"], [])

    def test_a_non_json_probe_body_is_a_probe_error(self):
        self.fake.desktop_update = ["not", "the", "bridge"]
        code, out, text = self.main_json("restart")
        self.assertEqual(code, 1)
        self.assertIn("JSON", out["error"])
        self.assertEqual([r for r in self.fake.requests if r[0] == "POST"], [])

    def test_a_supported_false_bridge_is_absent(self):
        self.fake.desktop_update = desktop_status(supported=False)
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.01",
                                              "--timeout-seconds", "20"))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["route"], "legacy")

    def test_a_replace_exe_probe_error_does_not_stage_or_stop(self):
        self.write_replace_files()
        self.patch_get({"/api/hub/desktop-update": (500, {"detail": "boom"})})
        code, out, text = self.main_json(
            "replace-exe", str(self.new_exe), "--target-exe", str(self.target),
            "--skip-build-probe")
        self.assertEqual(code, 1)
        self.assertIn("桌面更新", out["error"])
        self.assertEqual(self.target.read_bytes(), b"old exe payload")
        self.assertEqual(list(self.target.parent.glob(".hub-update-*")), [])
        self.assertEqual([r for r in self.fake.requests if r[0] == "POST"], [])
        self.assertFalse((self.root / "restart_plan.json").exists())


class LegacyHelperGuardTests(_RootCase):
    """A v2-only EXE must never be started as the helper of a v1 hub."""

    def setUp(self):
        super().setUp()
        self.write_replace_files()

    def test_a_v2_only_candidate_is_refused_before_the_hub_is_stopped(self):
        def probe(path):
            return {"version": "2.0.0", "payload_id": "abc", "portable": True,
                    "exe_sha256": self.new_sha, "update_plan_versions": [2]}

        with self.assertRaises(cli.CliError) as caught:
            cli.cmd_replace_exe(self.args("replace-exe", str(self.new_exe),
                                          "--target-exe", str(self.target)), probe=probe)
        message = str(caught.exception)
        self.assertIn("v2", message)
        self.assertIn("update_plan_versions", message)
        self.assertEqual(self.target.read_bytes(), b"old exe payload")
        self.assertEqual([r for r in self.fake.requests if r[0] == "POST"], [])
        self.assertFalse((self.root / "restart_plan.json").exists())
        self.assertEqual(list(self.target.parent.glob(".hub-update-*")), [])

    def test_a_v1_candidate_still_takes_the_legacy_path(self):
        def probe(path):
            return {"version": "1.5.0", "payload_id": "abc", "portable": True,
                    "exe_sha256": self.new_sha, "update_plan_versions": [1]}

        code, out = cli.cmd_replace_exe(
            self.args("replace-exe", str(self.new_exe), "--target-exe", str(self.target),
                      "--dry-run"), probe=probe)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["phase"], "dry-run")

    def test_a_candidate_without_the_field_is_assumed_v1(self):
        code, out = cli.cmd_replace_exe(
            self.args("replace-exe", str(self.new_exe), "--target-exe", str(self.target),
                      "--dry-run"),
            probe=lambda path: {"version": "1.5.0", "payload_id": "abc", "portable": True,
                                "exe_sha256": self.new_sha})
        self.assertEqual(code, 0, out)


class TokenRotationTests(_RootCase):
    def test_every_used_token_and_a_token_key_are_scrubbed(self):
        rotated = "rotated-token-after-the-restart"

        def on_cli(body, headers):
            # The shell rewrites launch.json for the hub it starts: a different token.
            self.write_launch(shutdown_token=rotated)
            self.write_receipt(body["request_id"], mode="hub", phase="failed",
                               error_code="invalid_token", restart_id=RESTART_ID,
                               error={TOKEN: f"old {TOKEN}", rotated: rotated})
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.desktop_update = desktop_status()
        self.fake.on_cli = on_cli
        code, out, text = self.main_json("restart", "--timeout-seconds", "1")
        self.assertEqual(code, 1)
        self.assertNotIn(TOKEN, text, "the token this run sent must never be printed")
        self.assertNotIn(rotated, text, "a rotated token must never be printed either")
        self.assertIn("***", text)
        self.assertEqual(out["error_code"], "invalid_token")

    def test_status_matches_needs_the_exact_restart_id(self):
        self.assertTrue(cli.status_matches({"restart_id": "abc"}, "abc"))
        self.assertFalse(cli.status_matches({"restart_id": "other"}, "abc"))
        self.assertFalse(cli.status_matches({"restart_id": None}, "abc"))
        self.assertFalse(cli.status_matches({"restart_id": "abc"}, ""))


class NoWaitTests(_RootCase):
    def setUp(self):
        super().setUp()
        self.fake.desktop_update = desktop_status()

    def test_a_timed_out_post_is_unconfirmed_not_queued(self):
        opener = _PostFailsOpener(cli.make_opener(), TimeoutError("read timed out"))
        code, out = cli.cmd_restart(self.args("restart", "--no-wait", "--timeout-seconds", "1",
                                              "--poll-seconds", "0.05"), opener=opener)
        self.assertEqual(code, 1, out)
        self.assertFalse(out["ok"])
        self.assertEqual(out["phase"], "unconfirmed")
        self.assertIsNone(out["auto_upgraded"])
        self.assertIn("无法确认", out["error"])
        self.assertEqual([r for r in self.fake.requests if r[0] == "POST"], [],
                         "the stub never received the command")

    def test_a_202_without_a_receipt_is_queued_but_the_upgrade_is_unknown(self):
        self.fake.on_cli = lambda body, headers: (202, {"request_id": body["request_id"],
                                                        "replayed": False})
        code, out = cli.cmd_restart(self.args("restart", "--no-wait", "--timeout-seconds", "1",
                                              "--poll-seconds", "0.05"))
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"])
        self.assertEqual(out["phase"], "queued")
        self.assertIsNone(out["auto_upgraded"])

    def test_one_deadline_bounds_the_receipt_and_the_resume_wait(self):
        def on_cli(body, headers):
            self.write_receipt(body["request_id"], mode="hub", phase="accepted",
                               restart_id=RESTART_ID)
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.on_cli = on_cli
        started = time.monotonic()
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.05",
                                              "--timeout-seconds", "1"))
        elapsed = time.monotonic() - started
        self.assertEqual(code, 1, out)
        self.assertLess(elapsed, 1.7, "--timeout-seconds 必须约束整条命令的墙钟时间")


class ExitCodeConsistencyTests(_RootCase):
    def setUp(self):
        super().setUp()
        self.fake.desktop_update = desktop_status()

    def test_a_failed_hub_receipt_and_a_failed_status_exit_2(self):
        def on_cli(body, headers):
            self.write_receipt(body["request_id"], mode="hub", phase="failed",
                               error_code="hub_restart_incomplete", restart_id=RESTART_ID)
            self.mark_hub_restarted(RESTART_ID, phase="failed", failed_count=1, resumed_count=1)
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.on_cli = on_cli
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.01",
                                              "--timeout-seconds", "20"))
        self.assertEqual(code, 2, out)
        self.assertEqual(out["phase"], "failed")
        self.assertEqual(out["auto_upgraded"], False)
        self.assertEqual(out["error_code"], "resume_failed")

    def test_an_accepted_receipt_and_a_failed_status_exit_2(self):
        def on_cli(body, headers):
            self.write_receipt(body["request_id"], mode="hub", phase="completed",
                               restart_id=RESTART_ID)
            self.mark_hub_restarted(RESTART_ID, phase="failed", failed_count=1, resumed_count=1)
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.on_cli = on_cli
        code, out = cli.cmd_restart(self.args("restart", "--poll-seconds", "0.01",
                                              "--timeout-seconds", "20"))
        self.assertEqual(code, 2, out)
        self.assertEqual(out["phase"], "failed")

    def test_every_terminal_answer_names_a_phase(self):
        self.patch_get({"/api/hub/desktop-update": (503, {"detail": "hiccup"})})
        for argv in (("restart",), ("replace-exe", "missing.exe", "--skip-build-probe")):
            code, out, text = self.main_json(*argv)
            self.assertEqual(code, 1)
            self.assertIn("phase", out, f"{argv[0]} 的失败输出必须带 phase")


class RedirectGuardTests(unittest.TestCase):
    def test_a_redirect_is_an_answer_and_never_a_second_request(self):
        hits = []

        class TargetHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        target = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
        thread = threading.Thread(target=target.serve_forever, daemon=True)
        thread.start()

        class RedirectHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        redirect = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        redirect_thread = threading.Thread(target=redirect.serve_forever, daemon=True)
        redirect_thread.start()
        try:
            code, body = cli.request_json(
                cli.make_opener(),
                f"http://127.0.0.1:{redirect.server_port}/api/hub/info")
        finally:
            redirect.shutdown()
            redirect.server_close()
            target.shutdown()
            target.server_close()
        self.assertEqual(code, 302, body)
        self.assertEqual(hits, [], "a 3xx must never re-send the authenticated request")


class BridgeRedactionTests(_RootCase):
    def test_status_summarises_the_bridge_without_the_token(self):
        self.fake.desktop_update = desktop_status(
            activity="staged", staged_version="2.0.0", stage_id=STAGE_ID,
            auto_apply_eligible=True, checked_at="2026-12-08T00:00:00Z")
        code, out = cli.cmd_status(self.args("status"))
        self.assertEqual(code, 0)
        self.assertTrue(out["desktop_update"]["available"])
        self.assertTrue(out["desktop_update"]["supported"])
        self.assertEqual(out["desktop_update"]["staged_version"], "2.0.0")
        self.assertEqual(out["desktop_update"]["stage_id"], STAGE_ID)
        self.assertTrue(out["desktop_update"]["auto_apply_eligible"])
        self.assertNotIn(TOKEN, json.dumps(out, ensure_ascii=False))

    def test_status_without_a_bridge_says_so(self):
        code, out = cli.cmd_status(self.args("status"))
        self.assertEqual(code, 0)
        self.assertEqual(out["desktop_update"], {"available": False})

    def test_a_refusal_that_echoes_the_token_is_scrubbed(self):
        self.fake.desktop_update = desktop_status()
        self.fake.on_cli = lambda body, headers: (403, {"detail": f"停止令牌无效：{TOKEN}"})
        code, out, text = self.main_json("restart")
        self.assertEqual(code, 1)
        self.assertNotIn(TOKEN, text)
        self.assertIn("403", out["error"])

    def test_a_receipt_error_that_echoes_the_token_is_scrubbed(self):
        def on_cli(body, headers):
            self.write_receipt(body["request_id"], mode="hub", ok=False, phase="failed",
                               auto_upgraded=False, error=f"bad token {TOKEN}",
                               error_code="invalid_token")
            return 202, {"request_id": body["request_id"], "replayed": False}

        self.fake.desktop_update = desktop_status()
        self.fake.on_cli = on_cli
        code, out, text = self.main_json("restart")
        self.assertEqual(code, 1)
        self.assertNotIn(TOKEN, text)
        self.assertEqual(out["error_code"], "invalid_token")


class MainTests(_RootCase):
    def test_main_prints_one_json_object_and_sets_the_exit_code(self):
        import io
        from contextlib import redirect_stdout
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = cli.main(["status", "--portable-root", str(self.root)])
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["command"], "status")
        self.assertNotIn(TOKEN, buffer.getvalue())

    def test_a_refusal_is_still_json(self):
        import io
        from contextlib import redirect_stdout
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = cli.main(["restart", "--portable-root", str(Path(self.root) / "nope")])
        self.assertEqual(code, 1)
        payload = json.loads(buffer.getvalue())
        self.assertFalse(payload["ok"])
        self.assertIn("launch.json", payload["error"])


class ProbeBuildInfoWindowTests(unittest.TestCase):
    def test_build_probe_uses_hidden_window_flags_on_windows(self):
        completed = subprocess.CompletedProcess([], 0, stdout=json.dumps({"portable": True}) + "\n", stderr="")
        with patch.object(cli.os, "name", "nt"), patch.object(cli.subprocess, "run", return_value=completed) as run:
            self.assertEqual(cli.probe_build_info(Path("new.exe")), {"portable": True})
        self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)

    def test_build_probe_omits_creationflags_off_windows(self):
        completed = subprocess.CompletedProcess([], 0, stdout=json.dumps({"portable": True}) + "\n", stderr="")
        with patch.object(cli.os, "name", "posix"), patch.object(cli.subprocess, "run", return_value=completed) as run:
            self.assertEqual(cli.probe_build_info(Path("new.exe")), {"portable": True})
        self.assertNotIn("creationflags", run.call_args.kwargs)


@unittest.skipUnless(os.name == "nt", "query_process_image 是 Win32 进程句柄查询")
class ProcessImageTests(unittest.TestCase):
    def test_a_running_process_reports_its_image(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        try:
            image = cli.query_process_image(proc.pid)
            self.assertIsNotNone(image)
            self.assertEqual(os.path.normcase(Path(image).resolve()),
                             os.path.normcase(Path(sys.executable).resolve()))
        finally:
            proc.kill()
            proc.wait()

    def test_an_exited_process_with_an_open_handle_is_not_running(self):
        # Popen keeps the process handle open after the child exits, so Windows still has the
        # process object: OpenProcess succeeds, but the image must not look like a live app.
        proc = subprocess.Popen([sys.executable, "-c", "pass"],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        proc.wait()
        self.assertIsNone(cli.query_process_image(proc.pid))
        del proc  # closing the last handle is what makes the PID disappear


if __name__ == "__main__":
    unittest.main()

