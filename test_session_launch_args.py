"""Session argv contract across preview, spawn, persistence and native resume; no model calls."""
import asyncio
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastmcp import Client

import session_manager
from fake_terminal_core import FakeTerminal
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
        self.hub.core = FakeTerminal()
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

    async def test_agy_account_applies_to_effort_variants_and_only_the_bound_model(self):
        from test_engine_accounts import ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        key, home = ready(store, "agy")
        system = str(self.root / "profile")
        store.change("bind", "agy", account=key, model="helium")
        options = [{"id": name, "enabled": True, "thinking_levels": ["high", "low"]}
                   for name in ("helium", "other")]
        self.hub.profiles["agy"]["command"] = str(Path(__file__).resolve())
        with patch.dict(os.environ, {"USERPROFILE": system, "HOME": system}), \
                patch("engine_accounts._check_agy"), \
                patch("engine_accounts.shutil.which", return_value=str(Path(__file__).resolve())), \
                patch.object(self.hub, "engine_model_options", return_value=options):
            for effort in ("high", "low"):
                sess = await self.hub.create_session("agy", cwd=str(self.root), model="helium",
                                                     thinking_level=effort, env={"USERPROFILE": "wrong"})
                self.assertEqual(sess.profile_snapshot["account_id"], key)
                self.assertEqual(sess.profile_snapshot["env"]["USERPROFILE"], str(home))
                self.assertIn("--no-server", sess.args)
            other = await self.hub.create_session("agy", cwd=str(self.root), model="other")
            self.assertNotIn("--no-server", other.args)
            self.assertNotIn("USERPROFILE", other.profile_snapshot["env"])
            self.assertEqual(os.environ["USERPROFILE"], system)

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

    def _extra_roots_dir(self):
        # Not the default %TEMP%: on Windows it sits in AppData, which extra_roots refuses.
        tmp = tempfile.TemporaryDirectory(prefix="launch-roots-", dir=str(Path(__file__).resolve().parent))
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name).resolve()

    async def test_extra_roots_matching_cwd_are_dropped_and_others_kept_in_order(self):
        base = self._extra_roots_dir()
        work, side, other = base / "work", base / "side", base / "other"
        for folder in (work, side, other):
            folder.mkdir()
        launch = self.hub.resolve_launch(
            "claude", cwd=str(work),
            extra_roots=[str(work), str(side), str(other), str(side)])
        self.assertEqual(launch["extra_roots"], [str(side), str(other)])
        self.assertEqual([arg for arg in launch["args"] if arg.startswith("--add-dir=")],
                         [f"--add-dir={side}", f"--add-dir={other}"])

    @unittest.skipUnless(sys.platform == "win32", "junctions are Windows folders")
    async def test_extra_roots_junction_to_cwd_is_dropped(self):
        base = self._extra_roots_dir()
        work = base / "work"
        work.mkdir()
        link = base / "link"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(work)], capture_output=True)
        if made.returncode != 0:
            self.skipTest("mklink /J is not available here")
        self.addCleanup(os.rmdir, link)  # removes the junction only, never its target
        for cwd, roots in ((str(work), [str(link)]), (str(link), [str(work)])):
            with self.subTest(cwd=cwd):
                launch = self.hub.resolve_launch("claude", cwd=cwd, extra_roots=roots)
                self.assertEqual(launch["extra_roots"], [])
                self.assertEqual([arg for arg in launch["args"] if arg.startswith("--add-dir=")], [])

    async def test_desktop_app_handoff_is_removed_from_child_environment(self):
        with patch.dict(os.environ, {"HUB_DESKTOP_APP_DIR": "private-path",
                                     "HUB_DESKTOP_APP_BRIDGE_ID": "private-id"}), \
                patch.object(self.hub.core, "spawn", wraps=self.hub.core.spawn) as spawn:
            await self.hub.create_session("pwsh", cwd=str(self.root), env={
                "hub_desktop_app_bridge_id": "override", "FIXTURE_LAUNCH_ENV": "kept",
            })
        child_env = spawn.call_args.kwargs["env"]
        self.assertFalse({"HUB_DESKTOP_APP_DIR", "HUB_DESKTOP_APP_BRIDGE_ID"}
                         & {name.upper() for name in child_env})
        self.assertEqual(child_env["FIXTURE_LAUNCH_ENV"], "kept")

    async def test_start_pty_defaults_python_dont_write_bytecode_and_caller_env_overrides(self):
        with patch.dict(os.environ, {"PYTHONDONTWRITEBYTECODE": "0"}), \
                patch.object(self.hub.core, "spawn", wraps=self.hub.core.spawn) as spawn, \
                patch.object(self.hub, "_schedule", lambda coro: coro.close()):
            await self.hub.create_session("pwsh", cwd=str(self.root))
            first = spawn.call_args.kwargs["env"]
            self.assertEqual(first.get("PYTHONDONTWRITEBYTECODE"), "1")
            await self.hub.create_session("pwsh", cwd=str(self.root), env={
                "PYTHONDONTWRITEBYTECODE": "0",
            })
            second = spawn.call_args.kwargs["env"]
            self.assertEqual(second.get("PYTHONDONTWRITEBYTECODE"), "0")
            await self.hub.create_session("pwsh", cwd=str(self.root), env={
                "pythondontwritebytecode": "0",
            })
            third = spawn.call_args.kwargs["env"]
            self.assertEqual(third.get("PYTHONDONTWRITEBYTECODE"), "0")

    async def test_every_engine_uses_conpty_console_job_policy(self):
        for engine in ("codex", "claude", "agy", "kimi", "omp", "doubao", "pwsh"):
            with self.subTest(engine=engine):
                sess = AgentSession(f"flags-{engine}", engine, engine, "tui", "t",
                                    str(self.root), "cmd.exe", [], core=self.hub.core)
                self.assertEqual(sess._spawn_flags()["job_policy"], "conpty_console")
                with patch.object(self.hub, "_schedule", lambda coro: coro.close()):
                    created = await self.hub.create_session(engine, cwd=str(self.root))
                flags = self.hub.core.session(created.session_id).flags
                self.assertEqual(flags["job_policy"], "conpty_console")

    async def test_old_core_without_conpty_console_fails_closed_before_spawn(self):
        sess = AgentSession("old-core", "pwsh", "pwsh", "tui", "t", str(self.root),
                            "cmd.exe", [], core=object())
        core_module = sys.modules.get("hub_terminal_core")
        if core_module is not None:
            with patch.object(core_module, "SUPPORTED_JOB_POLICIES",
                              ("kill_tree", "client_only", "kill_tree_allow_breakaway"),
                              create=True):
                with self.assertRaisesRegex(ValueError, "conpty_console"):
                    sess.start_pty(asyncio.get_running_loop())
        else:
            with patch.dict(sys.modules, {"hub_terminal_core": type("M", (), {
                    "SUPPORTED_JOB_POLICIES": ("kill_tree",)})()}):
                with self.assertRaisesRegex(ValueError, "conpty_console"):
                    sess.start_pty(asyncio.get_running_loop())

    async def test_start_pty_preserves_pre_set_activity_and_labels_interactive_sessions(self):
        with patch.object(self.hub, "_schedule", lambda coro: coro.close()):
            interactive = await self.hub.create_session("pwsh", cwd=str(self.root))
            self.assertEqual(interactive.current_activity, "Interactive session running")
            tasked = await self.hub.create_session("pwsh", task="do the thing", cwd=str(self.root))
            self.assertEqual(tasked.current_activity, "Running initial task: do the thing")
        resumed = AgentSession("resume-label", "doubao", "Doubao", "tui", "t", str(self.root),
                               "cmd.exe", [], core=self.hub.core)
        resumed.current_activity = "已恢复（空闲，未开启轮次）"
        resumed.start_pty(asyncio.get_running_loop())
        self.assertEqual(resumed.current_activity, "已恢复（空闲，未开启轮次）")
        recovered = AgentSession("recovery-label", "doubao", "Doubao", "tui", "t", str(self.root),
                                 "cmd.exe", [], core=self.hub.core)
        recovered.current_activity = "豆包共享服务断开，正在自动恢复（第 1/3 次）..."
        recovered.start_pty(asyncio.get_running_loop())
        self.assertEqual(recovered.current_activity, "豆包共享服务断开，正在自动恢复（第 1/3 次）...")

    async def test_doubao_is_excluded_from_generic_tool_line_scan(self):
        sess = AgentSession("scan-doubao", "doubao", "Doubao", "tui", "t", str(self.root),
                            "cmd.exe", [], core=self.hub.core)
        sess.engine = "doubao"
        self.assertFalse(sess._wants_tool_line_scan())
        sess.engine = "pwsh"
        self.assertTrue(sess._wants_tool_line_scan())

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
        launch = self.hub.resolve_launch("codex", cwd=str(self.root))
        self.assertEqual((launch["model"], launch["model_source"]),
                         ("gpt-daybreak-blue-latest", "profile"))
        with self.assertRaisesRegex(ValueError, "不在引擎"):
            self.hub._validate_profile_input("codex", [], "tui", "no-such-model", None)


class CodexSharedLaunchArgsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await SessionLaunchArgsTests.asyncSetUp(self)

    async def asyncTearDown(self):
        await SessionLaunchArgsTests.asyncTearDown(self)

    async def test_preview_spawn_and_resume_strip_only_option_area_without_probing(self):
        profile = self.hub.profiles["codex"]
        profile["args"] = ["--no-daemon", "--profile-arg"]
        extra = ["--no-daemon", "--", "--no-daemon", "-a", "literal"]
        with patch("session_manager.subprocess.run", side_effect=AssertionError("unexpected CLI probe")):
            launch = self.hub.resolve_launch("codex", cwd=str(self.root), extra_args=extra)
            sess = await self.hub.create_session("codex", cwd=str(self.root), extra_args=extra)
            stored = dict(sess.to_dict(), profile_snapshot=dict(sess.profile_snapshot),
                          conversation_ref={"session_id": "fixture"})
            stored["profile_snapshot"]["args"].insert(0, "--no-daemon")
            resumed = self.hub.build_resume_launch(stored)
        for args in (launch["args"], sess.args, resumed["args"]):
            options, literal = session_manager._split_codex_args(args)
            self.assertNotIn("--no-daemon", options)
            self.assertEqual(literal, extra[1:])
        self.assertEqual(resumed["args"][:2], ["resume", "fixture"])
        self.assertTrue(all(not hasattr(session_manager, name) for name in (
            "_codex_supports_no_daemon", "_warm_codex_no_daemon_probe", "_inject_codex_no_daemon")))

    async def test_websocket_remote_only_matches_before_separator(self):
        for args in (["--remote", "ws://127.0.0.1:1234"], ["--remote=wss://example.invalid"]):
            self.assertTrue(session_manager._codex_remote_url(args))
            self.assertFalse(session_manager._codex_remote_url(["--", *args]))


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
