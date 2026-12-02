"""Structured MCP launch, approval settings and resume contracts; no model calls."""
import json
import os
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

import httpx
from fastmcp import Client

from session_manager import AgentSession
from session_mcp_config import (normalize_mcp_config, build_mcp_args, check_mcp_arg_conflicts,
                                codex_home_dir, is_codex_project_trusted,
                                read_codex_effective_mcp_servers)
import test_session_launch_args as launch_fixture


SERVERS = {
    "docs": {"url": "https://example.invalid/mcp", "headers": {"X-Tenant": "demo"}},
    "local_tools": {"command": "node", "args": ["E:/中文 with spaces/server.mjs", "", 'a"\\\n😀'],
                    "env": {"MODE": "readonly", "odd.key": "$(whoami)"}},
}


def settings(args):
    values = [json.loads(arg.split("=", 1)[1]) for arg in args if arg.startswith("--settings=")]
    if len(values) != 1:
        raise AssertionError(f"expected exactly one merged settings argument, got {len(values)}")
    return values[0]


def codex_mcp_servers_from_args(args):
    parsed = {}
    for i in range(0, len(args), 2):
        if args[i] != "-c":
            raise AssertionError(f"unexpected Codex argument: {args[i]!r} in {args!r}")
        parsed.update(tomllib.loads(args[i + 1])["mcp_servers"])
    return parsed


class McpConfigTests(unittest.TestCase):
    def test_validation_and_detached_copy(self):
        config = normalize_mcp_config(SERVERS, ["old", "old"])
        self.assertEqual(config["disabled_mcp_servers"], ["old"])
        config["mcp_servers"]["local_tools"]["args"].append("changed")
        self.assertNotIn("changed", SERVERS["local_tools"]["args"])
        self.assertEqual(normalize_mcp_config(), {"mcp_servers": {}, "disabled_mcp_servers": [], "strict_mcp_config": False})

    def test_invalid_input(self):
        invalid = [
            {"servers": []}, {"disabled": "old"}, {"disabled": [1]}, {"disabled": [" old"]},
            {"disabled": [""]}, {"strict": None}, {"strict": 1},
            {"servers": {"bad.name": {"command": "node"}}},
            {"servers": {"x": []}}, {"servers": {"x": {}}},
            {"servers": {"x": {"url": "https://a", "command": "node"}}},
            {"servers": {"x": {"command": ""}}}, {"servers": {"x": {"url": "file:///a"}}},
            {"servers": {"x": {"url": "https://a", "env": {}}}},
            {"servers": {"x": {"command": "node", "args": "x"}}},
            {"servers": {"x": {"command": "node", "args": [1]}}},
            {"servers": {"x": {"command": "node", "env": {"a": 1}}}},
            {"servers": {"x": {"url": "https://a", "headers": []}}},
            {"servers": {"x": {"command": "node\x00"}}},
            {"servers": {"x": {"command": "node", "args": ["\x00"]}}},
            {"servers": {"x": {"command": "node"}}, "disabled": ["x"]},
        ]
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                normalize_mcp_config(**kwargs)

    def test_codex_toml_roundtrip_and_literal_names(self):
        config = normalize_mcp_config(SERVERS, ['old.with.dots', 'a"b\\c'])
        declarations = ['old.with.dots', 'a"b\\c']
        with tempfile.TemporaryDirectory(prefix="codex-home-") as temp:
            home = Path(temp)
            (home / "config.toml").write_text(
                "".join(f"[mcp_servers.{json.dumps(name)}]\ncommand = 'node'\n" for name in declarations),
                encoding="utf-8")
            args = build_mcp_args("codex", config, env={"CODEX_HOME": str(home)})
        parsed = codex_mcp_servers_from_args(args)
        self.assertEqual(parsed["docs"], {"url": SERVERS["docs"]["url"], "http_headers": {"X-Tenant": "demo"}, "enabled": True})
        self.assertEqual(parsed["local_tools"], dict(SERVERS["local_tools"], enabled=True))
        self.assertEqual(parsed['a"b\\c'], {"enabled": False})
        self.assertEqual(parsed['old.with.dots'], {"enabled": False})

    def test_claude_json_and_empty_strict(self):
        args = build_mcp_args("claude", normalize_mcp_config(SERVERS, strict=True))
        config = json.loads(args[0].split("=", 1)[1])["mcpServers"]
        self.assertEqual(config["docs"], dict(SERVERS["docs"], type="http"))
        self.assertEqual(config["local_tools"], dict(SERVERS["local_tools"], type="stdio"))
        self.assertEqual(args[-1], "--strict-mcp-config")
        self.assertEqual(build_mcp_args("claude", normalize_mcp_config(strict=True)),
                         ['--mcp-config={"mcpServers":{}}', '--strict-mcp-config'])

    def test_codex_cli_override_omits_nulls_from_native_tables(self):
        config = {
            "mcp_servers": {"local_tools": {
                "command": "node", "args": [None, "server.mjs", ""],
                "env": {"OMIT": None, "KEEP": "value"},
                "tool_timeout_sec": None, "startup_timeout_sec": 0, "required": False,
            }},
            "disabled_mcp_servers": [],
        }
        args = build_mcp_args("codex", config, existing_codex_mcp_servers={})
        self.assertEqual(codex_mcp_servers_from_args(args), {"local_tools": {
            "command": "node", "args": ["server.mjs", ""], "env": {"KEEP": "value"},
            "startup_timeout_sec": 0, "required": False, "enabled": True,
        }})

    def test_native_conflict_variants(self):
        cases = {
            "codex": [["-c", "mcp_servers.x.enabled=false"], ["--config=mcp_servers={}"],
                      ['-cmcp_servers."x".url="https://a"'], ['-c=mcp_servers.x.enabled=true'],
                      ["--config", '"mcp_servers".x.enabled=false'], ["-c", 'plugins."p".enabled=false']],
            "claude": [["--mcp-config=x.json"], ["--mcp-config", "{}"], ["--strict-mcp-config"],
                       ["--plugin-dir", "x"], ["--settings", '{"deniedMcpServers":[]}'],
                       ['--settings={"disableClaudeAiConnectors":true}']],
        }
        for engine, variants in cases.items():
            for args in variants:
                with self.subTest(engine=engine, args=args), self.assertRaises(ValueError):
                    check_mcp_arg_conflicts(engine, args, ".")
        check_mcp_arg_conflicts("codex", ["-c", 'model_reasoning_effort="high"'], ".")
        check_mcp_arg_conflicts("claude", ['--settings={"env":{"M":"x"}}'], ".")


class CodexConfigCompatTests(unittest.TestCase):
    """Codex 0.172.0 deep-merges -c mcp_servers into its own layered config."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="codex-mcp-config-")
        self.root = Path(self.temp.name)
        self.home = self.root / "codex-home"
        self.home.mkdir()
        self.env = {"CODEX_HOME": str(self.home)}
        self.cwd = self.root / "project"
        self.cwd.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def write_home(self, body, name="config.toml"):
        path = self.home / name
        path.write_text(body, encoding="utf-8")
        return path

    def write_project_config(self, body):
        self.write_config(self.cwd, body)

    @staticmethod
    def write_config(directory, body):
        codex = Path(directory) / ".codex"
        codex.mkdir(parents=True, exist_ok=True)
        (codex / "config.toml").write_text(body, encoding="utf-8")

    def make_repo(self, name, git_marker):
        """A Git project whose `.git` is a directory (clone) or a file (worktree/submodule)."""
        repo = self.root / name
        (repo / "sub").mkdir(parents=True)
        if git_marker == "dir":
            (repo / ".git").mkdir()
        else:
            (repo / ".git").write_text(f"gitdir: {self.root / 'gitdirs' / name}\n", encoding="utf-8")
        return repo

    @staticmethod
    def server_table(name, body):
        return f"[mcp_servers.{json.dumps(name)}]\n{body}\n"

    @staticmethod
    def project_table(path, level="trusted"):
        return f"[projects.{json.dumps(str(path))}]\ntrust_level = {json.dumps(level)}\n"

    def codex_args(self, servers=None, disabled=None, **kwargs):
        return build_mcp_args("codex", normalize_mcp_config(servers, disabled), env=self.env, **kwargs)

    def test_codex_home_dir_precedence(self):
        self.assertEqual(codex_home_dir({"CODEX_HOME": str(self.home)}), self.home)
        with patch.dict(os.environ, {"CODEX_HOME": str(self.root / "from-env")}):
            self.assertEqual(codex_home_dir(None), self.root / "from-env")
            self.assertEqual(codex_home_dir({}), self.root / "from-env")
            self.assertEqual(codex_home_dir({"CODEX_HOME": str(self.home)}), self.home)
        with patch.dict(os.environ, {}, clear=True), \
                patch("session_mcp_config.Path.home", return_value=self.root / "fake-home"):
            self.assertEqual(codex_home_dir(None), self.root / "fake-home" / ".codex")

    def test_disabled_server_absent_from_codex_config_is_omitted(self):
        # The codex-ff0666bc crash: no [mcp_servers.agent-hub] anywhere Codex reads.
        self.assertEqual(self.codex_args(disabled=["agent-hub"]), [])
        self.assertEqual(read_codex_effective_mcp_servers(env=self.env), {})

    def test_disabled_server_present_emits_enabled_false(self):
        self.write_home(self.server_table("agent-hub", "command = 'npx'"))
        self.assertEqual(codex_mcp_servers_from_args(self.codex_args(disabled=["agent-hub"])),
                         {"agent-hub": {"enabled": False}})

    def test_mixed_disabled_servers_emit_only_configured_ones(self):
        self.write_home(
            self.server_table("agent-hub", "command = 'npx'") +
            self.server_table("my.mcp.srv", "url = 'https://example.invalid/mcp'"))
        servers = codex_mcp_servers_from_args(
            self.codex_args(disabled=["agent-hub", "ghost-tool", "my.mcp.srv"]))
        self.assertEqual(servers, {"agent-hub": {"enabled": False},
                                   "my.mcp.srv": {"enabled": False}})

    def test_profile_layer_requires_the_profile_flag(self):
        self.write_home(self.server_table("prof-tool", "command = 'node'"), name="work.config.toml")
        self.assertEqual(self.codex_args(disabled=["prof-tool"]), [])
        for profile_args in (["-p", "work"], ["--profile", "work"], ["--profile=work"],
                             ["-p=work"], ["--model", "x", "-p", "work"]):
            with self.subTest(profile_args=profile_args):
                self.assertEqual(
                    codex_mcp_servers_from_args(
                        self.codex_args(disabled=["prof-tool"], profile_args=profile_args)),
                    {"prof-tool": {"enabled": False}})
        self.assertEqual(self.codex_args(disabled=["prof-tool"], profile_args=["-p", "missing"]), [])

    def test_project_layer_requires_exact_trusted_path(self):
        self.write_project_config(self.server_table("project-tool", "command = 'node'"))
        self.assertEqual(self.codex_args(disabled=["project-tool"], cwd=str(self.cwd)), [])
        self.write_home(self.project_table(self.root))  # A trusted parent is not trust inheritance.
        self.assertEqual(self.codex_args(disabled=["project-tool"], cwd=str(self.cwd)), [])
        self.write_home(self.project_table(self.cwd))
        self.assertEqual(
            codex_mcp_servers_from_args(self.codex_args(disabled=["project-tool"], cwd=str(self.cwd))),
            {"project-tool": {"enabled": False}})

    def test_project_trust_windows_path_normalization(self):
        path = str(self.cwd)
        variants = [path, path + os.sep, path.upper(), path.replace("\\", "/"),
                    "\\\\?\\" + path, "\\\\?\\" + path.upper()]
        for variant in variants:
            with self.subTest(trust_key=variant):
                self.write_home(self.project_table(variant))
                if os.name == "nt":
                    self.assertTrue(is_codex_project_trusted(path, env=self.env))
                else:
                    self.assertEqual(is_codex_project_trusted(path, env=self.env),
                                     variant in (path, path + os.sep))
        self.write_home(self.project_table(path))
        for lookup in variants:
            with self.subTest(cwd=lookup):
                if os.name == "nt":
                    self.assertTrue(is_codex_project_trusted(lookup, env=self.env))
                else:
                    self.assertEqual(is_codex_project_trusted(lookup, env=self.env),
                                     lookup in (path, path + os.sep))

    def test_trust_reader_is_fail_closed(self):
        self.assertFalse(is_codex_project_trusted(None, env=self.env))
        self.assertFalse(is_codex_project_trusted("", env=self.env))
        self.assertFalse(is_codex_project_trusted(str(self.cwd), env=self.env))
        self.write_home(self.project_table(self.cwd, "untrusted"))
        self.assertFalse(is_codex_project_trusted(str(self.cwd), env=self.env))
        self.write_home("not = [valid toml")
        self.assertFalse(is_codex_project_trusted(str(self.cwd), env=self.env))
        self.assertEqual(read_codex_effective_mcp_servers(env=self.env), {})

    def test_git_repo_subdir_inherits_repo_root_trust_and_config(self):
        for marker in ("dir", "file"):
            with self.subTest(git_marker=marker):
                repo = self.make_repo(f"repo-{marker}", marker)
                sub = repo / "sub"
                self.write_home(self.project_table(repo))
                self.assertTrue(is_codex_project_trusted(str(sub), env=self.env))
                self.assertFalse(is_codex_project_trusted(str(self.root), env=self.env))
                self.write_config(repo, self.server_table("repo_mcp", "command = 'node'"))
                # A subdirectory layer deep-merges into the repo layer: enabled=false keeps stdio.
                self.write_config(sub, self.server_table("repo_mcp", "enabled = false") +
                                  self.server_table("sub_mcp", "command = 'node'"))
                self.assertEqual(read_codex_effective_mcp_servers(cwd=str(sub), env=self.env),
                                 {"repo_mcp": "stdio", "sub_mcp": "stdio"})
                self.assertEqual(
                    codex_mcp_servers_from_args(self.codex_args(disabled=["repo_mcp"], cwd=str(sub))),
                    {"repo_mcp": {"enabled": False}})
                with self.assertRaisesRegex(ValueError, "传输方式不同"):
                    self.codex_args({"repo_mcp": {"url": "https://example.invalid/mcp"}},
                                    cwd=str(sub))

    def test_plain_parent_directory_trust_is_not_inherited(self):
        parent = self.root / "plain"
        child = parent / "child"
        child.mkdir(parents=True)
        self.write_home(self.project_table(parent))
        self.assertTrue(is_codex_project_trusted(str(parent), env=self.env))
        self.assertFalse(is_codex_project_trusted(str(child), env=self.env))
        self.write_config(parent, self.server_table("parent_tool", "command = 'node'"))
        self.assertEqual(read_codex_effective_mcp_servers(cwd=str(child), env=self.env), {})
        self.assertEqual(self.codex_args(disabled=["parent_tool"], cwd=str(child)), [])

    def test_explicit_cwd_untrusted_beats_trusted_repo_root(self):
        repo = self.make_repo("repo-untrusted", "dir")
        sub = repo / "sub"
        self.write_home(self.project_table(repo) + self.project_table(sub, "untrusted"))
        self.assertFalse(is_codex_project_trusted(str(sub), env=self.env))
        self.write_config(repo, self.server_table("repo_mcp", "command = 'node'"))
        self.assertEqual(read_codex_effective_mcp_servers(cwd=str(sub), env=self.env), {})

    def test_partial_layer_override_keeps_base_transport(self):
        self.write_home(self.server_table("docs", "command = 'node'") +
                        self.server_table("mixed", "command = 'node'"))
        self.write_home(self.server_table("docs", "enabled = false") +
                        self.server_table("mixed", "url = 'https://example.invalid/mcp'"),
                        name="work.config.toml")
        effective = read_codex_effective_mcp_servers(env=self.env, profile_args=["-p", "work"])
        self.assertEqual(effective["docs"], "stdio")  # Not "unknown": the base command survives.
        # Both keys on one merged table is stdio, which is exactly what Codex rejects.
        self.assertEqual(effective["mixed"], "stdio")
        self.assertEqual(
            codex_mcp_servers_from_args(self.codex_args(disabled=["docs"], profile_args=["-p", "work"])),
            {"docs": {"enabled": False}})
        with self.assertRaisesRegex(ValueError, "传输方式不同"):
            self.codex_args({"docs": {"url": "https://example.invalid/mcp"}},
                            profile_args=["-p", "work"])
        with self.assertRaisesRegex(ValueError, "传输方式不同"):
            self.codex_args({"mixed": {"url": "https://example.invalid/other"}},
                            profile_args=["-p", "work"])

    def test_effective_server_precedence_and_trust_gate(self):
        self.write_home(
            self.server_table("base", "command = 'node'") +
            self.project_table(self.cwd))
        self.write_home(
            self.server_table("profile-http", "url = 'https://example.invalid/mcp'") +
            self.server_table("profile-only", "command = 'node'"), name="work.config.toml")
        self.write_project_config(
            self.server_table("project-http", "url = 'https://example.invalid/mcp'") +
            self.server_table("project-only", "command = 'node'"))
        self.assertEqual(read_codex_effective_mcp_servers(env=self.env), {"base": "stdio"})
        self.assertEqual(read_codex_effective_mcp_servers(cwd=str(self.cwd), env=self.env),
                         {"base": "stdio", "project-http": "http", "project-only": "stdio"})
        self.assertEqual(
            read_codex_effective_mcp_servers(cwd=str(self.cwd), env=self.env,
                                             profile_args=["-p", "work"]),
            {"base": "stdio", "profile-http": "http", "profile-only": "stdio",
             "project-http": "http", "project-only": "stdio"})
        self.write_home(self.server_table("weird", "enabled = false"))
        self.assertEqual(read_codex_effective_mcp_servers(env=self.env)["weird"], "unknown")

    def test_transport_collisions_raise_and_same_transport_merges(self):
        self.write_home(self.server_table("httpy", "url = 'https://example.invalid/mcp'") +
                        self.server_table("stdioy", "command = 'node'"))
        with self.assertRaisesRegex(ValueError, "传输方式不同"):
            self.codex_args({"httpy": {"command": "node"}})
        with self.assertRaisesRegex(ValueError, "传输方式不同"):
            self.codex_args({"stdioy": {"url": "https://example.invalid/mcp"}})
        servers = codex_mcp_servers_from_args(self.codex_args({
            "httpy": {"url": "https://example.invalid/other", "headers": {"X-Key": "1"}},
            "stdioy": {"command": "node", "args": ["server.mjs"]}}))
        self.assertEqual(servers["httpy"], {"url": "https://example.invalid/other",
                                            "http_headers": {"X-Key": "1"}, "enabled": True})
        self.assertEqual(servers["stdioy"], {"command": "node", "args": ["server.mjs"],
                                             "enabled": True})

    def test_existing_map_argument_replaces_config_reads(self):
        missing = {"CODEX_HOME": str(self.root / "missing-home")}
        self.assertEqual(build_mcp_args("codex", normalize_mcp_config(disabled=["ghost"]), env=missing), [])
        servers = codex_mcp_servers_from_args(build_mcp_args(
            "codex", normalize_mcp_config(disabled=["ghost", "agent-hub"]),
            env=missing, existing_codex_mcp_servers={"agent-hub": "stdio"}))
        self.assertEqual(servers, {"agent-hub": {"enabled": False}})
        with self.assertRaisesRegex(ValueError, "传输方式不同"):
            build_mcp_args(
                "codex", normalize_mcp_config({"agent-hub": {"url": "https://example.invalid/mcp"}}),
                env=missing, existing_codex_mcp_servers={"agent-hub": "stdio"})


class SessionMcpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await launch_fixture.SessionLaunchArgsTests.asyncSetUp(self)
        # session_manager passes the session's own cwd/env/profile argv to build_mcp_args, but a
        # session env without CODEX_HOME still falls back to this process env, so isolate it from
        # the host's real ~/.codex/config.toml.
        self.codex_home = self.root / "codex-home"
        self.codex_home.mkdir()
        self._codex_env = patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)})
        self._codex_env.start()

    async def asyncTearDown(self):
        self._codex_env.stop()
        await launch_fixture.SessionLaunchArgsTests.asyncTearDown(self)

    async def test_preview_creation_and_durable_resume(self):
        for engine in ("codex", "claude"):
            with self.subTest(engine=engine):
                config = dict(mcp_servers=SERVERS, disabled_mcp_servers=["old"], strict_mcp_config=engine == "claude")
                preview = self.hub.resolve_launch(engine, cwd=str(self.root), **config)
                with patch.object(AgentSession, "start_pty"), patch.object(self.hub, "_schedule", lambda coro: coro.close()):
                    sess = await self.hub.create_session(engine, cwd=str(self.root), task="check MCP", **config)
                self.assertEqual(sess.profile_snapshot["args"], preview["args"])
                for key, value in config.items():
                    self.assertEqual(sess.profile_snapshot[key], value)
                await self.hub.db.flush()
                record = await self.hub.db.get_session_record(sess.session_id)
                record["conversation_ref"] = {"session_id": "fixture"}
                self.hub.profiles[engine]["args"] = ["--changed"]
                resumed = self.hub.build_resume_launch(record)
                self.assertNotIn("--changed", resumed["args"])
                if engine == "claude":
                    self.assertEqual(resumed["args"].count("--strict-mcp-config"), 1)
                    self.assertEqual(len([a for a in resumed["args"] if a.startswith("--mcp-config=")]), 1)
                    self.assertEqual(settings(resumed["args"]), settings(preview["args"]))
                else:
                    self.assertEqual(resumed["args"].count('-c'), 1)
                self.assertEqual(self.hub.profiles[engine]["args"], ["--changed"])

    async def test_claude_settings_merge_and_approval_changes_on_resume(self):
        user = {"hooks": {"PreToolUse": [{"matcher": "Read", "hooks": [{"type": "command", "command": "custom-hook"}]}]},
                "permissions": {"ask": ["Read(private)"], "deny": ["Read(secret)"]}, "env": {"A": "1"}}
        path = self.root / "settings with spaces.json"
        path.write_text(json.dumps(user), encoding="utf-8")
        self.hub.profiles["claude"]["args"] = ["--settings", path.name]
        with patch.object(AgentSession, "start_pty"), patch.object(self.hub, "_schedule", lambda coro: coro.close()):
            sess = await self.hub.create_session("claude", cwd=str(self.root), disabled_mcp_servers=["old"],
                                                 extra_args=['--settings={"env":{"B":"2"}}'])
        merged = settings(sess.args)
        self.assertEqual(merged["env"], {"A": "1", "B": "2"})
        self.assertIn("Read(secret)", merged["permissions"]["deny"])
        # D13: auto mode (the default) adds only the PermissionRequest relay; ask rules stay the user's.
        self.assertEqual(sess.args[sess.args.index("--permission-mode") + 1], "auto")
        self.assertEqual(merged["hooks"]["PreToolUse"], user["hooks"]["PreToolUse"])
        self.assertEqual(len(merged["hooks"]["PermissionRequest"]), 1)
        self.assertEqual(merged["permissions"]["ask"], user["permissions"]["ask"])
        self.assertEqual(merged["deniedMcpServers"], [{"serverName": "old"}])
        with patch.object(AgentSession, "start_pty"), patch.object(self.hub, "_schedule", lambda coro: coro.close()):
            ask_sess = await self.hub.create_session("claude", cwd=str(self.root), disabled_mcp_servers=["old"],
                                                     approval_mode="ask")
        asked = settings(ask_sess.args)
        self.assertEqual(ask_sess.args[ask_sess.args.index("--permission-mode") + 1], "acceptEdits")
        self.assertGreater(len(asked["hooks"]["PreToolUse"]), 1)
        self.assertGreater(len(asked["permissions"]["ask"]), 1)
        record = {"engine": "claude", "profile_id": "claude", "profile_snapshot": sess.profile_snapshot,
                  "conversation_ref": {"session_id": "fixture"}}
        path.unlink()  # Settings content is snapshotted; no live external file needed on resume.
        self.hub.profiles["claude"]["bypass_approvals"] = True
        bypassed = settings(self.hub.build_resume_launch(record)["args"])
        self.assertEqual(bypassed["hooks"], user["hooks"])
        self.assertEqual(bypassed["permissions"], user["permissions"])
        self.assertEqual(bypassed["deniedMcpServers"], merged["deniedMcpServers"])
        self.hub.profiles["claude"]["bypass_approvals"] = False
        self.assertEqual(settings(self.hub.build_resume_launch(record)["args"]), merged)

    async def test_reject_before_spawn_and_preserve_legacy_behavior(self):
        for engine in ("pwsh", "agy", "kimi", "omp"):
            with self.subTest(engine=engine), self.assertRaises(ValueError):
                await self.hub.create_session(engine, mcp_servers=SERVERS)
        with self.assertRaises(ValueError):
            self.hub.resolve_launch("codex", strict_mcp_config=True)
        self.hub.profiles["claude"]["kind"] = "web_gui"
        with self.assertRaises(ValueError):
            self.hub.resolve_launch("claude", disabled_mcp_servers=["old"])
        self.hub.profiles["codex"]["args"] = ["-c", "mcp_servers.old.enabled=false"]
        self.hub.resolve_launch("codex")  # No structured config: original argv channel still works.
        with self.assertRaises(ValueError):
            self.hub.resolve_launch("codex", mcp_servers=SERVERS)
        self.assertFalse(self.hub.sessions)

    async def test_doubao_tui_bridges_servers_instead_of_native_flags(self):
        """Doubao never sees an MCP flag: the Hub's pool and its note carry the servers."""
        config = dict(mcp_servers=SERVERS, strict_mcp_config=True)
        preview = self.hub.resolve_launch("doubao", cwd=str(self.root), **config)
        self.assertEqual(preview["mcp_servers"], SERVERS)
        self.assertTrue(preview["strict_mcp_config"])
        self.assertFalse([a for a in preview["args"] if a.startswith("--mcp")
                          or a == "--strict-mcp-config" or "mcp_servers" in a])
        self.assertTrue(any("Hub 会话级连接池" in note for note in preview["notes"]))
        # A bridge-only engine has nothing to disable and must not take a bare shell as a server.
        with self.assertRaises(ValueError):
            self.hub.resolve_launch("doubao", disabled_mcp_servers=["old"])
        with self.assertRaises(ValueError):
            self.hub.resolve_launch("doubao", mcp_servers={"bad": {"command": "pwsh"}})
        self.hub.profiles["doubao"]["kind"] = "web_gui"
        with self.assertRaises(ValueError):
            self.hub.resolve_launch("doubao", mcp_servers=SERVERS)

    async def test_unreadable_or_conflicting_settings_fail_closed(self):
        for value in ("missing.json", "[]", '{"deniedMcpServers":[]}'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.hub.resolve_launch("claude", cwd=str(self.root), mcp_servers=SERVERS,
                                        extra_args=["--settings", value])
        bad = self.root / "bad.json"
        bad.write_text('{"disabledMcpjsonServers":["old"]}', encoding="utf-8")
        with self.assertRaises(ValueError):
            self.hub.resolve_launch("claude", cwd=str(self.root), mcp_servers=SERVERS,
                                    extra_args=["--settings=" + str(bad)])

    async def test_http_and_mcp_share_fields_and_errors(self):
        config = dict(mcp_servers=SERVERS, disabled_mcp_servers=["old"], strict_mcp_config=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app), base_url="http://127.0.0.1:4444") as client:
            preview = await client.post("/api/launch-preview", json=dict(profile_id="claude", **config))
            self.assertTrue(preview.json()["ok"])
            self.assertEqual(preview.json()["mcp_servers"], SERVERS)
            for invalid in (dict(mcp_servers=[]), dict(strict_mcp_config=None), dict(disabled_mcp_servers="x")):
                self.assertFalse((await client.post("/api/launch-preview", json=dict(profile_id="claude", **invalid))).json()["ok"])
                self.assertEqual((await client.post("/api/sessions", json=dict(profile_id="claude", **invalid))).status_code, 400)
            with patch.object(AgentSession, "start_pty"), patch.object(self.hub, "_schedule", lambda coro: coro.close()):
                response = await client.post("/api/sessions", json=dict(profile_id="claude", **config))
                self.assertEqual(response.status_code, 200)
                async with Client(self.server.mcp) as mcp_client:
                    schema = next(t for t in await mcp_client.list_tools() if t.name == "spawn_subagent").input_schema
                    for key in config:
                        self.assertIn(key, schema["properties"])
                    result = await mcp_client.call_tool("spawn_subagent", dict(agent_type="claude", leaf_worker=False, wait_seconds=0, **config))
                    data = result.data if result.data is not None else json.loads(result.content[0].text)
                    self.assertIn(data["session_id"], self.hub.sessions)
        for sess in self.hub.sessions.values():
            self.assertEqual(sess.profile_snapshot["args"], preview.json()["args"])

    def test_portable_manifest_contains_helper(self):
        root = Path(__file__).parent
        listed = (root / "desktop/portable/payload.txt").read_text(encoding="utf-8").splitlines()
        for name in ("session_mcp_config.py", "session_mcp_bridge.py", "mcp_session_pool.py",
                     "tools/hub_mcp_cli.py"):
            self.assertIn(name, listed)
            self.assertTrue((root / name).is_file(), name)


if __name__ == "__main__":
    unittest.main()
