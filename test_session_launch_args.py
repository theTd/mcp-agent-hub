"""Session argv contract across preview, spawn, persistence and native resume; no model calls."""
import asyncio
import importlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastmcp import Client

import session_manager
from native_session_launch import normalize_extra_args
from session_manager import AgentSession, HubSessionManager, OMP_APPROVAL_EXTENSION_NAME, OMP_APPROVAL_LOG_ENV


class ExtraArgsValidationTests(unittest.TestCase):
    def test_tokens_are_literal_and_copied(self):
        tokens = ["--mcp-config", r"E:\configs with spaces\mcp.json", '{"mcpServers":{}}', "", "$(whoami)"]
        result = normalize_extra_args(tokens)
        self.assertEqual(result, tokens)
        self.assertIsNot(result, tokens)
        self.assertEqual(normalize_extra_args(None), [])

    def test_rejects_shell_strings_coercion_and_nul(self):
        for value in ('--flag value', {}, False, [None], [1], [True], ["a\x00b"]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_extra_args(value)


class SessionLaunchArgsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="hub-launch-args-")
        self.root = Path(self.temp.name)
        profiles = self.root / "profiles.json"
        profiles.write_text('{"profiles":{}}', encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        await self.hub.start()
        with patch("session_manager.HubSessionManager", return_value=self.hub):
            self.server = importlib.import_module("server")
        self.hub_patch = patch.object(self.server, "hub", self.hub)
        self.hub_patch.start()
        for engine in ("codex", "claude", "agy", "kimi", "omp", "doubao", "pwsh"):
            self.hub.profiles[engine] = {
                "name": engine, "engine": engine, "enabled": True, "kind": "tui",
                "command": "unused", "args": ["--profile-arg"],
                "task_mode": {"codex": "codex_positional", "claude": "claude_positional",
                              "agy": "agy_interactive_flag", "omp": "omp_positional"}.get(engine, "pty_input"),
            }

    async def asyncTearDown(self):
        self.hub_patch.stop()
        await self.hub.archive_all_sessions_on_shutdown()
        self.temp.cleanup()

    async def test_preview_order_policy_and_no_profile_mutation(self):
        extra = ["-c", "mcp_servers.hidden.enabled=false", "--dangerously-bypass-approvals-and-sandbox"]
        launch = self.hub.resolve_launch("codex", cwd=str(self.root), extra_args=extra)
        self.assertEqual(launch["args"], ["--approve-for-me",
                                           "--profile-arg", "-c", "mcp_servers.hidden.enabled=false"])
        ask = self.hub.resolve_launch("codex", cwd=str(self.root), extra_args=extra, approval_mode="ask")
        self.assertEqual(ask["args"][:4], ["-a", "on-request", "-s", "workspace-write"])
        self.assertEqual(launch["extra_args"], extra)
        self.assertTrue(launch["notes"])
        self.assertEqual(self.hub.profiles["codex"]["args"], ["--profile-arg"])
        self.assertNotIn("extra_args", self.hub.profiles["codex"])

    async def test_creation_persistence_and_resume_do_not_duplicate_tokens(self):
        extra = ["--custom-option", r"E:\配置 with spaces\mcp.json", '{"mcpServers":{}}']
        for engine in ("codex", "claude", "agy", "kimi", "omp", "doubao"):
            with self.subTest(engine=engine):
                # Suppress native processes/watchers, retaining the real creation and persistence path.
                with patch.object(AgentSession, "start_pty"), patch.object(self.hub, "_schedule", lambda coro: coro.close()):
                    sess = await self.hub.create_session(engine, task="fixture task", cwd=str(self.root), extra_args=extra)
                self.assertEqual(sess.args[sess.args.index("--custom-option"):][:3], extra)
                await self.hub.db.flush()
                record = await self.hub.db.get_session_record(sess.session_id)
                self.assertEqual(record["profile_snapshot"]["extra_args"], extra)
                self.assertNotIn("fixture task", str(record["profile_snapshot"]["args"]))
                record["conversation_ref"] = {"session_id": "fixture", "conversation_id": "fixture",
                                               "session_dir": str(self.root), "session_file": "fixture"}
                self.hub.profiles[engine]["args"] = ["--changed-after-spawn"]
                resumed = self.hub.build_resume_launch(record)
                self.assertEqual(resumed["args"].count("--custom-option"), 1)
                self.assertIn(extra[1], resumed["args"])
                self.assertIn(extra[2], resumed["args"])
                self.assertNotIn("--changed-after-spawn", resumed["args"])

    async def test_omp_starts_with_its_approval_event_log(self):
        """omp loads the hub's approval event extension once and is told where to write."""
        started = {}
        with patch.object(AgentSession, "start_pty", lambda s, loop, env_overrides=None: started.update(env_overrides or {})), \
                patch.object(self.hub, "_schedule", lambda coro: coro.close()):
            sess = await self.hub.create_session("omp", task="fixture task", cwd=str(self.root))
        extension = [a for a in sess.args if a.startswith("--extension=")]
        self.assertEqual(len(extension), 1)
        self.assertTrue(extension[0].endswith(OMP_APPROVAL_EXTENSION_NAME))
        self.assertEqual(started[OMP_APPROVAL_LOG_ENV], str(self.hub._omp_approval_log_path(sess)))
        await self.hub.db.flush()
        record = await self.hub.db.get_session_record(sess.session_id)
        record["conversation_ref"] = {"session_id": "fixture", "session_file": "fixture"}
        resumed = self.hub.build_resume_launch(record)
        self.assertEqual(sum(a.startswith("--extension=") for a in resumed["args"]), 1)

    async def test_invalid_input_rejected_before_spawn(self):
        with self.assertRaises(ValueError):
            await self.hub.create_session("codex", extra_args="--flag value")
        self.assertEqual(self.hub.sessions, {})
        self.hub.profiles["pwsh"]["kind"] = "web_gui"
        with self.assertRaises(ValueError):
            self.hub.resolve_launch("pwsh", extra_args=["--flag"])

    async def test_http_and_mcp_forward_same_argv(self):
        extra = ["-c", "mcp_servers.hidden.enabled=false"]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app), base_url="http://127.0.0.1:4444") as client:
            preview = await client.post("/api/launch-preview", json={"profile_id": "codex", "extra_args": extra})
            self.assertTrue(preview.json()["ok"])
            self.assertEqual(preview.json()["args"][-2:], extra)
            bad = await client.post("/api/sessions", json={"profile_id": "codex", "extra_args": [1]})
            self.assertEqual(bad.status_code, 400)
            bad_preview = await client.post("/api/launch-preview", json={"profile_id": "no-such-profile", "extra_args": extra})
            self.assertFalse(bad_preview.json()["ok"])
            def no_watchers(coro):
                coro.close()
            with patch.object(AgentSession, "start_pty"), patch.object(self.hub, "_schedule", no_watchers):
                response = await client.post("/api/sessions", json={"profile_id": "codex", "extra_args": extra})
                self.assertEqual(response.status_code, 200)
                async with Client(self.server.mcp) as mcp_client:
                    schema = next(t for t in await mcp_client.list_tools() if t.name == "spawn_subagent").input_schema
                    self.assertIn("extra_args", schema["properties"])
                    result = await mcp_client.call_tool("spawn_subagent", {"agent_type": "codex", "leaf_worker": False, "extra_args": extra, "wait_seconds": 0})
                    data = result.data if result.data is not None else json.loads(result.content[0].text)
                    self.assertIn(data["session_id"], self.hub.sessions)
        for sess in self.hub.sessions.values():
            self.assertEqual(sess.profile_snapshot["extra_args"], extra)
            self.assertEqual(sess.args[-2:], extra)


class HiddenModelLaunchTests(unittest.IsolatedAsyncioTestCase):
    """P2-2: `visibility: hide` models stay out of the picker but remain launchable."""

    async def asyncSetUp(self):
        await SessionLaunchArgsTests.asyncSetUp(self)
        self.hub.engines_catalog["codex"] = {
            "engine": "codex",
            "enabled": True,
            "command": "codex",
            "available_models": ["gpt-5-codex"],
            "available_thinking_levels": ["low", "medium", "high"],
            "model_details": [
                {"id": "gpt-5-codex", "display_name": "GPT-5 Codex", "visibility": "list",
                 "default_thinking_level": "medium",
                 "supported_thinking_levels": ["low", "medium", "high"], "enabled": True},
                {"id": "gpt-daybreak-blue-latest", "display_name": "Daybreak Blue",
                 "visibility": "hide", "default_thinking_level": "medium",
                 "supported_thinking_levels": ["medium"], "enabled": True},
            ],
            "models": [
                {"id": "gpt-5-codex", "label": "GPT-5 Codex",
                 "thinking_levels": ["low", "medium", "high"],
                 "default_thinking_level": "medium", "enabled": True, "note": "", "group": "gpt"},
            ],
        }

    async def asyncTearDown(self):
        await SessionLaunchArgsTests.asyncTearDown(self)

    async def test_hidden_model_is_not_offered_but_explicitly_launchable(self):
        with patch("session_manager._codex_supports_no_daemon", return_value=False):
            picker = [m["id"] for m in self.hub.engine_model_options("codex")]
            self.assertNotIn("gpt-daybreak-blue-latest", picker)
            self.assertNotIn("gpt-daybreak-blue-latest",
                             self.hub.engines_catalog["codex"]["available_models"])
            launch = self.hub.resolve_launch(
                "codex", cwd=str(self.root), model="gpt-daybreak-blue-latest")
        self.assertEqual((launch["model"], launch["model_source"]),
                         ("gpt-daybreak-blue-latest", "explicit"))
        self.assertEqual(launch["args"][launch["args"].index("-m") + 1],
                         "gpt-daybreak-blue-latest")

    async def test_profile_pinned_hidden_model_saves_and_launches(self):
        self.hub.profiles["codex"]["default_model"] = "gpt-daybreak-blue-latest"
        self.hub._validate_profile_input("codex", [], "tui", "gpt-daybreak-blue-latest", "medium")
        with patch("session_manager._codex_supports_no_daemon", return_value=False):
            launch = self.hub.resolve_launch("codex", cwd=str(self.root))
        self.assertEqual((launch["model"], launch["model_source"]),
                         ("gpt-daybreak-blue-latest", "profile"))
        with self.assertRaisesRegex(ValueError, "不在引擎"):
            self.hub._validate_profile_input("codex", [], "tui", "no-such-model", None)


class CodexNoDaemonProbeTests(unittest.TestCase):
    """The capability probe is cached per executable file and fails closed on anything odd."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hub-codex-probe-")
        self.exe = Path(self.temp.name) / "codex.exe"
        self.exe.write_bytes(b"stub")
        session_manager._CODEX_NO_DAEMON_CACHE.clear()

    def tearDown(self):
        session_manager._CODEX_NO_DAEMON_CACHE.clear()
        self.temp.cleanup()

    def probe(self, *, which=None, run=None):
        which = which if which is not None else (lambda name: str(self.exe))
        with patch.object(session_manager.shutil, "which", which), \
                patch.object(session_manager.subprocess, "run", run):
            return session_manager._codex_supports_no_daemon("codex")

    def test_advertised_flag_is_cached_until_the_executable_changes(self):
        run = lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "--no-daemon\n", "")
        self.assertTrue(self.probe(run=run))
        # A cached answer never runs the executable again.
        self.assertTrue(self.probe(run=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("re-probed"))))
        # A newer Codex file (different size/mtime) is probed again.
        self.exe.write_bytes(b"stub-upgraded")
        self.assertTrue(self.probe(run=run))

    def test_fail_closed_cases(self):
        failing = lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, "", "error: unexpected argument")
        timed_out = lambda *a, **kw: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(cmd=[str(self.exe)], timeout=5))
        os_error = lambda *a, **kw: (_ for _ in ()).throw(OSError("not executable"))
        for label, run in (("exit 1", failing), ("timeout", timed_out), ("os error", os_error)):
            with self.subTest(label=label):
                session_manager._CODEX_NO_DAEMON_CACHE.clear()
                self.assertFalse(self.probe(run=run))
        session_manager._CODEX_NO_DAEMON_CACHE.clear()
        self.assertFalse(self.probe(which=lambda name: None))
        self.assertFalse(self.probe(which=lambda name: str(Path(self.temp.name) / "missing.exe")))

    def test_transient_failures_are_not_cached(self):
        """P2-3: one cold-disk timeout must not disable `--no-daemon` for this Hub's lifetime."""
        timed_out = lambda *a, **kw: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(cmd=[str(self.exe)], timeout=5))
        os_error = lambda *a, **kw: (_ for _ in ()).throw(OSError("not executable"))
        for label, run in (("timeout", timed_out), ("os error", os_error)):
            with self.subTest(label=label):
                session_manager._CODEX_NO_DAEMON_CACHE.clear()
                self.assertFalse(self.probe(run=run))
                self.assertEqual(session_manager._CODEX_NO_DAEMON_CACHE, {})
        # The next call re-probes and caches the definitive answer.
        run = lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "--no-daemon\n", "")
        self.assertTrue(self.probe(run=run))
        self.assertTrue(self.probe(run=lambda *a, **kw: (_ for _ in ()).throw(
            AssertionError("re-probed"))))


class CodexNoDaemonLaunchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await SessionLaunchArgsTests.asyncSetUp(self)
        self.hub.profiles["codex"]["command"] = "codex"
        session_manager._CODEX_NO_DAEMON_CACHE.clear()

    async def asyncTearDown(self):
        session_manager._CODEX_NO_DAEMON_CACHE.clear()
        await SessionLaunchArgsTests.asyncTearDown(self)

    async def spawn_and_resume(self, **kwargs):
        with patch.object(AgentSession, "start_pty"), \
                patch.object(self.hub, "_schedule", lambda coro: coro.close()):
            sess = await self.hub.create_session("codex", task="fixture", cwd=str(self.root), **kwargs)
        await self.hub.db.flush()
        record = await self.hub.db.get_session_record(sess.session_id)
        record["conversation_ref"] = {"session_id": "fixture"}
        return self.hub.build_resume_launch(record)

    async def test_flag_is_injected_on_spawn_and_before_resume(self):
        with patch("session_manager._codex_supports_no_daemon", return_value=True):
            launch = self.hub.resolve_launch("codex", cwd=str(self.root))
            resumed = await self.spawn_and_resume()
        self.assertEqual(launch["args"][0], "--no-daemon")
        # A global option goes before the subcommand: `codex --no-daemon resume …`.
        self.assertEqual(resumed["args"][:2], ["--no-daemon", "resume"])
        self.assertEqual(resumed["args"].count("--no-daemon"), 1)

    async def test_older_cli_gets_no_flag(self):
        with patch("session_manager._codex_supports_no_daemon", return_value=False):
            launch = self.hub.resolve_launch("codex", cwd=str(self.root))
            resumed = await self.spawn_and_resume()
        self.assertNotIn("--no-daemon", launch["args"])
        self.assertNotIn("--no-daemon", resumed["args"])

    async def test_remote_and_existing_flag_are_respected(self):
        with patch("session_manager._codex_supports_no_daemon", return_value=True):
            for extra in (["--remote", "ws://127.0.0.1:1234"], ["--remote=ws://127.0.0.1:1234"]):
                with self.subTest(extra=extra[0]):
                    launch = self.hub.resolve_launch("codex", cwd=str(self.root), extra_args=extra)
                    self.assertNotIn("--no-daemon", launch["args"])
            self.hub.profiles["codex"]["args"] = ["--profile-arg", "--remote=ws://127.0.0.1:1234"]
            try:
                launch = self.hub.resolve_launch("codex", cwd=str(self.root))
                self.assertNotIn("--no-daemon", launch["args"])
            finally:
                self.hub.profiles["codex"]["args"] = ["--profile-arg"]
            launch = self.hub.resolve_launch("codex", cwd=str(self.root), extra_args=["--no-daemon"])
            self.assertEqual(launch["args"].count("--no-daemon"), 1)
            resumed = await self.spawn_and_resume(extra_args=["--no-daemon"])
        self.assertEqual(resumed["args"].count("--no-daemon"), 1)

    async def test_resume_drops_a_stale_no_daemon_flag_when_the_cli_lacks_it(self):
        """P2-6: `codex resume` rejects a mid-argv `--no-daemon` this CLI never accepted."""
        record = {
            "engine": "codex", "profile_id": "codex",
            "profile_snapshot": {
                "engine": "codex", "profile_id": "codex", "command": "codex",
                "args": ["--no-daemon", "--profile-arg"], "cwd": str(self.root), "env": {},
            },
            "conversation_ref": {"session_id": "fixture"},
        }
        with patch("session_manager._codex_supports_no_daemon", return_value=False):
            resumed = self.hub.build_resume_launch(record)
        self.assertNotIn("--no-daemon", resumed["args"])
        self.assertEqual(resumed["args"][:2], ["resume", "fixture"])
        self.assertIn("--profile-arg", resumed["args"])


class CodexMcpContextTests(unittest.IsolatedAsyncioTestCase):
    """The spawn and the resume both read Codex's own config layers for this launch."""

    async def asyncSetUp(self):
        await SessionLaunchArgsTests.asyncSetUp(self)
        self.hub.profiles["codex"]["command"] = "codex"
        self.codex_home = self.root / "codex-home"
        self.codex_home.mkdir()
        self.hub.profiles["codex"]["env"] = {"CODEX_HOME": str(self.codex_home)}

    async def asyncTearDown(self):
        await SessionLaunchArgsTests.asyncTearDown(self)

    def write_profile_layer(self, text):
        (self.codex_home / "work.config.toml").write_text(text, encoding="utf-8")

    async def test_profile_layer_reaches_the_transport_collision_check(self):
        self.write_profile_layer("[mcp_servers.docs]\ncommand = 'node'\n")
        self.hub.profiles["codex"]["args"] = ["--profile-arg", "-p", "work"]
        with self.assertRaisesRegex(ValueError, "传输方式不同"):
            self.hub.resolve_launch("codex", cwd=str(self.root),
                                    mcp_servers={"docs": {"url": "https://example.invalid/mcp"}})
        # The same transport merges, and a disabled name Codex does not define is never emitted:
        # 0.172.0 rejects `enabled=false` without a transport.
        launch = self.hub.resolve_launch(
            "codex", cwd=str(self.root),
            mcp_servers={"docs": {"command": "node", "args": ["server.mjs"]}},
            disabled_mcp_servers=["ghost"])
        table = launch["args"][launch["args"].index("-c") + 1]
        self.assertIn('"enabled"=true', table)
        self.assertNotIn("ghost", table)

    async def test_resume_rebuilds_the_mcp_table_instead_of_replaying_it(self):
        with patch.object(AgentSession, "start_pty"), \
                patch.object(self.hub, "_schedule", lambda coro: coro.close()):
            sess = await self.hub.create_session(
                "codex", task="fixture", cwd=str(self.root), disabled_mcp_servers=["ghost"])
        await self.hub.db.flush()
        record = await self.hub.db.get_session_record(sess.session_id)
        record["conversation_ref"] = {"session_id": "fixture"}
        # An older Hub emitted enabled=false for a name Codex does not define; replaying that
        # table makes 0.172.0 refuse the resume, so it must be dropped and rebuilt empty.
        record["profile_snapshot"]["args"] = list(record["profile_snapshot"]["args"]) + [
            "-c", 'mcp_servers={ghost={enabled=false}}']
        resumed = self.hub.build_resume_launch(record)
        self.assertNotIn("ghost", " ".join(resumed["args"]))
        self.assertEqual(resumed["args"].count("-c"), 0)


if __name__ == "__main__":
    unittest.main()
