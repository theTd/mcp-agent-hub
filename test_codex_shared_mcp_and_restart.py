"""The shared-daemon seams: thread MCP config, caller identity, and cancel-aware resume.

Three modules guard one shared Codex app-server daemon and one restart file:

* `session_mcp_config` builds the per-thread `mcp_servers` a `thread/start` carries. The caller
  token never enters argv, and only the Hub's own loopback endpoint may receive it.
* `mcp_caller_identity` must not attribute a shared-daemon request to whichever session happens
  to be an ancestor of the daemon, and `same_caller` must never merge an unproven shared request
  into another session's identity (`mine=true` across sessions).
* `restart_resume_request` carries each Codex session's cancellation evidence. A turn the stop
  did not provably cancel is reconnected silently instead of being told to continue.

Every temporary directory here uses `ignore_cleanup_errors=True`: a sandbox filesystem hook can
fail the Windows rmdir, which says nothing about the code under test.
"""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import mcp_caller_identity as identity
import restart_resume_request as rrr
from restart_resume_request import (CONTINUE_TEXT, REQUEST_NAME, RestartResumeRequest,
                                    UNFINISHED_TURN_STATUSES)
import session_mcp_config as smc

HUB_URL = "http://127.0.0.1:4444/mcp"
CALLER_TOKEN = "tok-secret-xyz"
CALLER_HEADER = "X-Agent-Hub-Caller-Token"


def toml_server(name, body):
    return f"[mcp_servers.{json.dumps(name)}]\n{body}\n"


class ThreadMcpConfigTests(unittest.TestCase):
    """`read_codex_effective_mcp_server_configs` and `build_codex_thread_mcp_config`."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="codex-thread-mcp-",
                                                ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.home = self.root / "codex-home"
        self.home.mkdir()
        self.env = {"CODEX_HOME": str(self.home)}

    def tearDown(self):
        self.temp.cleanup()

    def write(self, body, name="config.toml"):
        (self.home / name).write_text(body, encoding="utf-8")

    @staticmethod
    def daemon_servers(table):
        """The `config` object a shared daemon's `config/read` answers with."""
        return {"mcp_servers": table}

    # -- reading ----------------------------------------------------------------

    def test_daemon_config_is_authoritative_and_keeps_full_records(self):
        self.write(toml_server("from-file", "command = 'node'"))
        config = self.daemon_servers({
            "agent-hub": {"url": HUB_URL, "http_headers": {"X-Tenant": "demo"},
                          "env_http_headers": {"Authorization": "AUTH"}, "enabled": True},
            "off": {"command": "node", "args": ["s.mjs"], "enabled": False},
            "legacy": {"command": "node"},
        })
        servers = smc.read_codex_effective_mcp_server_configs(daemon_config=config)
        self.assertEqual(set(servers), {"agent-hub", "off", "legacy"},
                         "the daemon's answer replaces re-reading config files")
        self.assertEqual(servers["agent-hub"]["transport"], "http")
        self.assertTrue(servers["agent-hub"]["enabled"])
        self.assertEqual(servers["agent-hub"]["url"], HUB_URL)
        self.assertEqual(servers["agent-hub"]["http_headers"], {"X-Tenant": "demo"})
        self.assertEqual(servers["agent-hub"]["env_http_headers"], {"Authorization": "AUTH"})
        self.assertEqual(servers["off"]["transport"], "stdio")
        self.assertFalse(servers["off"]["enabled"], "an explicit enabled=false survives")
        self.assertEqual(servers["off"]["raw"], {"command": "node", "args": ["s.mjs"],
                                                 "enabled": False})
        self.assertTrue(servers["legacy"]["enabled"], "enabled defaults to true")
        self.assertEqual(servers["legacy"]["http_headers"], {})

    def test_daemon_config_without_servers_reads_empty(self):
        self.write(toml_server("from-file", "command = 'node'"))
        self.assertEqual(smc.read_codex_effective_mcp_server_configs(daemon_config={}), {})
        self.assertEqual(smc.read_codex_effective_mcp_server_configs(
            daemon_config={"mcp_servers": []}), {})
        self.assertEqual(smc.read_codex_effective_mcp_server_configs(
            daemon_config={"mcp_servers": None}), {})
        # The whole `config/read` answer is accepted too, not only its unwrapped `config`.
        wrapped = {"config": {"mcp_servers": {"agent-hub": {"url": HUB_URL}}}}
        servers = smc.read_codex_effective_mcp_server_configs(daemon_config=wrapped)
        self.assertEqual(servers["agent-hub"]["url"], HUB_URL)
        self.assertEqual(servers["agent-hub"]["transport"], "http")

    def test_layered_read_returns_full_records_and_the_same_transports(self):
        self.write(
            toml_server("hub", f"url = '{HUB_URL}'\nhttp_headers = {{ \"X-Tenant\" = \"demo\" }}"
                              f"\nenv_http_headers = {{ Authorization = \"AUTH\" }}") +
            toml_server("tool", "command = 'node'\nargs = ['s.mjs']\nenv = { MODE = 'ro' }") +
            toml_server("off", "command = 'node'\nenabled = false"))
        servers = smc.read_codex_effective_mcp_server_configs(env=self.env)
        self.assertEqual({name: entry["transport"] for name, entry in servers.items()},
                         smc.read_codex_effective_mcp_servers(env=self.env))
        self.assertEqual(servers["tool"]["raw"],
                         {"command": "node", "args": ["s.mjs"], "env": {"MODE": "ro"}})
        self.assertEqual(servers["tool"]["command"], "node")
        self.assertEqual(servers["off"]["enabled"], False)
        self.assertEqual(servers["hub"]["env_http_headers"], {"Authorization": "AUTH"})
        self.assertIsNone(servers["hub"]["command"])
        self.assertIsNone(servers["tool"]["url"])

    def test_profile_layer_partial_override_keeps_the_base_table(self):
        self.write(toml_server("tool", "command = 'node'\nargs = ['s.mjs']"))
        self.write(toml_server("tool", "enabled = false"), name="work.config.toml")
        self.assertEqual(smc.read_codex_effective_mcp_server_configs(env=self.env)["tool"]["enabled"],
                         True, "the profile layer is not read without -p")
        servers = smc.read_codex_effective_mcp_server_configs(
            env=self.env, profile_args=["--profile=work"])
        self.assertEqual(servers["tool"]["transport"], "stdio")
        self.assertFalse(servers["tool"]["enabled"])
        self.assertEqual(servers["tool"]["raw"]["args"], ["s.mjs"])

    # -- URL guard --------------------------------------------------------------

    def test_loopback_url_guard_accepts_only_the_hub_endpoint(self):
        accepted = [
            HUB_URL,
            HUB_URL + "/",
            "http://localhost:4444/mcp",
            "http://[::1]:4444/mcp",
            "HTTP://LocalHost:4444/mcp",
        ]
        refused = [
            "http://127.0.0.1:4445/mcp",          # wrong port
            "http://127.0.0.1:4444/other",        # wrong path
            "http://127.0.0.1:4444/mcp/sub",      # nested path
            "http://127.0.0.1:4444",              # hub path defaults to /mcp
            "http://user@127.0.0.1:4444/mcp",     # userinfo
            "http://user:pass@127.0.0.1:4444/mcp",
            "@127.0.0.1:4444/mcp",
            "https://127.0.0.1:4444/mcp",         # TLS is not the Hub's endpoint
            "http://10.0.0.5:4444/mcp",           # an outside host
            "http://example.invalid:4444/mcp",
            "http://127.0.0.1/mcp",               # implicit port 80
            "http://127.0.0.1:4444",
            "ws://127.0.0.1:4444/mcp",
            "",
            None,
        ]
        for url in accepted:
            with self.subTest(url=url):
                self.assertTrue(smc.is_hub_mcp_loopback_url(url, HUB_URL))
        for url in refused:
            with self.subTest(url=url):
                self.assertFalse(smc.is_hub_mcp_loopback_url(url, HUB_URL))

    def test_loopback_url_guard_defaults_the_hub_path_and_refuses_a_bad_hub(self):
        self.assertTrue(smc.is_hub_mcp_loopback_url("http://127.0.0.1:4444/mcp",
                                                    "http://127.0.0.1:4444"))
        self.assertFalse(smc.is_hub_mcp_loopback_url("http://127.0.0.1:4444/",
                                                     "http://127.0.0.1:4444"))
        self.assertFalse(smc.is_hub_mcp_loopback_url("http://127.0.0.1:4444/mcp", None))
        self.assertFalse(smc.is_hub_mcp_loopback_url("http://127.0.0.1:4444/mcp",
                                                     "http://token@127.0.0.1:4444/mcp"))
        self.assertFalse(smc.is_hub_mcp_loopback_url("http://127.0.0.1:4444/mcp",
                                                     "https://127.0.0.1:4444/mcp"))
        self.assertFalse(smc.is_hub_mcp_loopback_url("http://127.0.0.1:4444/mcp",
                                                     "http://example.invalid:4444/mcp"))

    # -- injection --------------------------------------------------------------

    def build(self, config, effective, **kwargs):
        options = {"hub_mcp_url": HUB_URL, "caller_token": CALLER_TOKEN}
        options.update(kwargs)
        return smc.build_codex_thread_mcp_config(
            smc.normalize_mcp_config(**config), effective_servers=effective, **options)

    def test_daemon_config_reads_and_injects_into_the_hub_server(self):
        effective = smc.read_codex_effective_mcp_server_configs(daemon_config=self.daemon_servers({
            "agent-hub": {"url": HUB_URL, "http_headers": {"X-Tenant": "demo"},
                          "env_http_headers": {"Authorization": "AUTH"}, "enabled": True},
        }))
        result = self.build({"servers": {"docs": {"url": "https://example.invalid/mcp",
                                                  "headers": {"X-Docs": "1"}}}}, effective)
        self.assertTrue(result["caller_token_injected"])
        self.assertEqual(result["caller_token_reason"], "injected")
        hub = result["mcp_servers"]["agent-hub"]
        self.assertEqual(hub["url"], HUB_URL)
        self.assertEqual(hub["http_headers"], {"X-Tenant": "demo", CALLER_HEADER: CALLER_TOKEN})
        self.assertEqual(hub["env_http_headers"], {"Authorization": "AUTH"},
                         "every other field of the configured server is kept")
        self.assertIs(hub["enabled"], True)
        self.assertEqual(result["mcp_servers"]["docs"],
                         {"url": "https://example.invalid/mcp",
                          "http_headers": {"X-Docs": "1"}, "enabled": True})

    def test_session_override_wins_and_merges_the_header_once(self):
        effective = smc.read_codex_effective_mcp_server_configs(daemon_config=self.daemon_servers({
            "agent-hub": {"url": HUB_URL, "http_headers": {"X-Tenant": "demo"}},
        }))
        result = self.build({"servers": {"agent-hub": {"url": HUB_URL,
                                                       "headers": {"X-Other": "1"}}}}, effective)
        self.assertTrue(result["caller_token_injected"])
        hub = result["mcp_servers"]["agent-hub"]
        self.assertEqual(hub["http_headers"],
                         {"X-Other": "1", CALLER_HEADER: CALLER_TOKEN})
        self.assertEqual(list(hub["http_headers"]).count(CALLER_HEADER), 1,
                         "the caller header is merged exactly once")
        self.assertEqual(hub["url"], HUB_URL)
        self.assertEqual(len(result["mcp_servers"]), 1)

    def test_daemon_nulls_are_omitted_recursively_without_changing_other_values(self):
        daemon_hub = {
            "url": HUB_URL, "command": None, "enabled": True, "environment_id": "local",
            "tool_timeout_sec": None, "startup_timeout_sec": 0, "required": False,
            "http_headers": {"X-Unset": None, "X-Empty": "", "X-Tenant": "demo"},
            "env_http_headers": {"X-Unset": None},
            "options": [None, {"unset": None, "values": [False, None, 0, "", [], {}]}],
        }
        original = json.loads(json.dumps(daemon_hub))
        effective = smc.read_codex_effective_mcp_server_configs(
            daemon_config=self.daemon_servers({"agent-hub": daemon_hub}))
        self.assertEqual(effective["agent-hub"]["transport"], "http")

        for entry in (effective["agent-hub"], daemon_hub):
            with self.subTest(entry_type="effective" if "raw" in entry else "raw"):
                result = self.build({}, {"agent-hub": entry})
                self.assertTrue(result["caller_token_injected"])
                self.assertEqual(result["mcp_servers"]["agent-hub"], {
                    "url": HUB_URL, "enabled": True, "environment_id": "local",
                    "startup_timeout_sec": 0, "required": False,
                    "http_headers": {"X-Empty": "", "X-Tenant": "demo", CALLER_HEADER: CALLER_TOKEN},
                    "env_http_headers": {},
                    "options": [{"values": [False, 0, "", [], {}]}],
                })
                self.assertIs(result["mcp_servers"]["agent-hub"]["required"], False)
                self.assertIs(type(result["mcp_servers"]["agent-hub"]["startup_timeout_sec"]), int)
        self.assertEqual(daemon_hub, original)
        self.assertNotIn(CALLER_HEADER, effective["agent-hub"]["raw"]["http_headers"])

    def test_disabled_by_session_wins_and_no_token_leaks(self):
        effective = smc.read_codex_effective_mcp_server_configs(daemon_config=self.daemon_servers({
            "agent-hub": {"url": HUB_URL},
        }))
        result = self.build({"servers": {"extra": {"url": "https://example.invalid/mcp",
                                                   "headers": {"X-Extra": "1"}}},
                             "disabled": ["agent-hub"]}, effective)
        self.assertFalse(result["caller_token_injected"])
        self.assertEqual(result["caller_token_reason"], "disabled_by_session")
        self.assertEqual(result["mcp_servers"]["agent-hub"], {"enabled": False},
                         "a disabled name is never re-enabled")
        self.assertEqual(result["mcp_servers"]["extra"],
                         {"url": "https://example.invalid/mcp",
                          "http_headers": {"X-Extra": "1"}, "enabled": True})
        self.assertNotIn(CALLER_TOKEN, json.dumps(result, ensure_ascii=False))

    def test_disabled_name_absent_from_config_is_omitted(self):
        result = self.build({"disabled": ["agent-hub", "ghost"]}, {})
        self.assertEqual(result["caller_token_reason"], "disabled_by_session")
        self.assertEqual(result["mcp_servers"], {},
                         "a name Codex does not know cannot be disabled by an override")

    def test_config_disabled_hub_is_not_reenabled_and_not_injected(self):
        effective = smc.read_codex_effective_mcp_server_configs(daemon_config=self.daemon_servers({
            "agent-hub": {"url": HUB_URL, "enabled": False},
        }))
        result = self.build({}, effective)
        self.assertFalse(result["caller_token_injected"])
        self.assertEqual(result["caller_token_reason"], "disabled_in_config")
        self.assertNotIn("agent-hub", result["mcp_servers"])
        self.assertNotIn(CALLER_TOKEN, json.dumps(result, ensure_ascii=False))

        overridden = self.build({"servers": {"agent-hub": {"url": HUB_URL}}}, effective)
        self.assertEqual(overridden["caller_token_reason"], "disabled_in_config")
        self.assertEqual(overridden["mcp_servers"]["agent-hub"], {"enabled": False},
                         "a session override must not re-enable a disabled shared Hub")
        self.assertNotIn(CALLER_TOKEN, json.dumps(overridden, ensure_ascii=False))

    def test_not_configured_and_not_http_reasons(self):
        result = self.build({"servers": {"docs": {"url": "https://example.invalid/mcp"}}}, {})
        self.assertEqual(result["caller_token_reason"], "not_configured")
        self.assertFalse(result["caller_token_injected"])

        stdio = smc.read_codex_effective_mcp_server_configs(daemon_config=self.daemon_servers({
            "agent-hub": {"command": "node", "args": ["hub.mjs"]},
        }))
        result = self.build({}, stdio)
        self.assertEqual(result["caller_token_reason"], "not_http")
        self.assertNotIn(CALLER_TOKEN, json.dumps(result, ensure_ascii=False))

    def test_url_mismatch_never_leaks_the_token(self):
        for url, hub_url in (("https://evil.invalid/mcp", HUB_URL),
                             ("http://127.0.0.1:4445/mcp", HUB_URL),
                             ("http://127.0.0.1:4444/other", HUB_URL),
                             (HUB_URL, None),
                             (HUB_URL, "http://127.0.0.1:4445/mcp")):
            with self.subTest(url=url, hub_url=hub_url):
                result = self.build({"servers": {"agent-hub": {"url": url}}}, {},
                                    hub_mcp_url=hub_url)
                self.assertFalse(result["caller_token_injected"])
                self.assertEqual(result["caller_token_reason"], "url_mismatch")
                self.assertNotIn(CALLER_TOKEN, json.dumps(result, ensure_ascii=False))
                self.assertNotIn(CALLER_HEADER, json.dumps(result["mcp_servers"]))

    def test_no_token_means_no_injection(self):
        for token in (None, "", "   "):
            with self.subTest(token=token):
                result = self.build({"servers": {"agent-hub": {"url": HUB_URL}}}, {},
                                    caller_token=token)
                self.assertFalse(result["caller_token_injected"])
                self.assertEqual(result["caller_token_reason"], "no_caller_token")
                self.assertEqual(result["mcp_servers"]["agent-hub"],
                                 {"url": HUB_URL, "enabled": True})

    def test_case_insensitive_header_conflict_raises(self):
        effective = smc.read_codex_effective_mcp_server_configs(daemon_config=self.daemon_servers({
            "agent-hub": {"url": HUB_URL},
        }))
        with self.assertRaisesRegex(ValueError, "拒绝覆盖"):
            self.build({"servers": {"agent-hub": {"url": HUB_URL,
                                                  "headers": {"x-agent-hub-caller-token": "mine"}}}},
                       effective)
        # The same collision inside the configured server (no session override) is refused too.
        configured = smc.read_codex_effective_mcp_server_configs(daemon_config=self.daemon_servers({
            "agent-hub": {"url": HUB_URL,
                          "http_headers": {"X-AGENT-HUB-CALLER-TOKEN": "from-config"}},
        }))
        with self.assertRaisesRegex(ValueError, "拒绝覆盖"):
            self.build({}, configured)
        # A different header is not a collision.
        result = self.build({"servers": {"agent-hub": {"url": HUB_URL,
                                                       "headers": {"X-Other": "1"}}}}, {})
        self.assertTrue(result["caller_token_injected"])

    def test_same_name_different_transport_raises(self):
        stdio = smc.read_codex_effective_mcp_server_configs(daemon_config=self.daemon_servers({
            "docs": {"command": "node"},
        }))
        with self.assertRaisesRegex(ValueError, "传输方式不同"):
            self.build({"servers": {"docs": {"url": "https://example.invalid/mcp"}}}, stdio)
        http = smc.read_codex_effective_mcp_server_configs(daemon_config=self.daemon_servers({
            "docs": {"url": "https://example.invalid/mcp"},
        }))
        with self.assertRaisesRegex(ValueError, "传输方式不同"):
            self.build({"servers": {"docs": {"command": "node"}}}, http)
        same = self.build({"servers": {"docs": {"url": "https://example.invalid/other",
                                                "headers": {"X-Docs": "1"}}}}, http)
        self.assertEqual(same["mcp_servers"]["docs"],
                         {"url": "https://example.invalid/other",
                          "http_headers": {"X-Docs": "1"}, "enabled": True})

    def test_legacy_string_effective_map_still_collides_and_never_injects(self):
        """A caller that passes `{name: transport}` (the old shape) is still understood."""
        with self.assertRaisesRegex(ValueError, "传输方式不同"):
            self.build({"servers": {"docs": {"url": "https://example.invalid/mcp"}}},
                       {"docs": "stdio"})
        result = self.build({}, {"agent-hub": "stdio"})
        self.assertEqual(result["caller_token_reason"], "not_http")
        result = self.build({}, {"agent-hub": "http"})
        self.assertEqual(result["caller_token_reason"], "url_mismatch")


class CallerIdentityTests(unittest.TestCase):
    """`is_in_protected_subtree`, `resolve_caller(protected_daemon_pids=...)` and `same_caller`."""

    EXTERNAL = {"pid": 4242, "process": "claude.exe", "hub_session_id": None}
    ORCHESTRATOR = {"pid": 77, "process": "codex.exe", "hub_session_id": "codex-orch",
                    "hub_session_title": "Lead"}

    @staticmethod
    def chain(processes, root):
        """A straight ancestor chain ending at `root` (a pid <= 0 stops the walk)."""
        return processes[root]

    def test_protected_root_and_its_descendants_are_protected(self):
        processes = {
            900: (1, "codex.exe"),                  # the shared app-server daemon
            901: (900, "codex-code-mode-host.exe"),  # a helper it spawns
            902: (901, "node.exe"),                  # an MCP child of that helper
            800: (700, "codex.exe"),                 # a plain session process elsewhere
            700: (1, "explorer.exe"),
            1: (0, "system"),
            0: (0, "idle"),
        }
        self.assertTrue(identity.is_in_protected_subtree(900, processes, {900}))
        self.assertTrue(identity.is_in_protected_subtree(901, processes, {900}))
        self.assertTrue(identity.is_in_protected_subtree(902, processes, {900}),
                        "a helper's descendants are the daemon's subtree too")
        self.assertFalse(identity.is_in_protected_subtree(800, processes, {900}))
        self.assertFalse(identity.is_in_protected_subtree(700, processes, {900}))
        self.assertFalse(identity.is_in_protected_subtree(1, processes, {900}))
        self.assertFalse(identity.is_in_protected_subtree(902, processes, set()),
                         "no roots means nothing to protect")
        self.assertFalse(identity.is_in_protected_subtree(902, processes, None))
        self.assertFalse(identity.is_in_protected_subtree(12345, processes, {900}))

    def test_cycle_and_depth_bounds_do_not_loop_or_overreach(self):
        cyclic = {5: (6, "a"), 6: (5, "b")}
        self.assertTrue(identity.is_in_protected_subtree(5, cyclic, {6}))
        self.assertFalse(identity.is_in_protected_subtree(5, cyclic, {99}))
        deep = {}
        pid = 1000
        for depth in range(20):  # 1000 -> 1001 -> ... -> 1019, ending at pid 1
            deep[pid] = (pid + 1 if depth < 19 else 1, "chain.exe")
            pid += 1
        self.assertTrue(identity.is_in_protected_subtree(1000, deep, {1000}))
        self.assertTrue(identity.is_in_protected_subtree(
            1000, deep, {1000 + identity.MAX_ANCESTOR_DEPTH}),
            "an ancestor exactly MAX_ANCESTOR_DEPTH steps up is still in the subtree")
        self.assertFalse(identity.is_in_protected_subtree(
            1000, deep, {1000 + identity.MAX_ANCESTOR_DEPTH + 1}),
            "the walk is bounded, so a deeper chain reads as unprotected")

    def test_a_shared_daemon_caller_is_flagged_and_not_owned(self):
        processes = {900: (1, "codex.exe"), 901: (900, "codex-code-mode-host.exe"),
                     700: (1, "explorer.exe"), 1: (0, "system")}
        with patch.object(identity, "peer_pid", return_value=901), \
                patch.object(identity, "process_table", return_value=processes), \
                patch.object(identity.sys, "platform", "win32"):
            # The session's own process is an ancestor of the *unrelated* 700 chain only; a
            # cold-start daemon request must not be filed under it.
            caller = identity.resolve_caller("127.0.0.1", 50001, 4444,
                                             {700: "codex-someone-else"},
                                             protected_daemon_pids={900})
        self.assertEqual(caller, {"pid": 901, "process": "codex-code-mode-host.exe",
                                  "hub_session_id": None, "shared_daemon": True})

    def test_the_daemon_root_itself_is_flagged_too(self):
        processes = {900: (1, "codex.exe"), 1: (0, "system")}
        with patch.object(identity, "peer_pid", return_value=900), \
                patch.object(identity, "process_table", return_value=processes), \
                patch.object(identity.sys, "platform", "win32"):
            caller = identity.resolve_caller("127.0.0.1", 50001, 4444, {77: "codex-orch"},
                                             protected_daemon_pids={900})
        self.assertEqual(caller["hub_session_id"], None)
        self.assertIs(caller["shared_daemon"], True)

    def test_external_and_session_callers_still_resolve(self):
        processes = {4242: (100, "claude.exe"), 100: (1, "explorer.exe"),
                     30: (20, "node.exe"), 20: (10, "codex.exe"), 10: (1, "explorer.exe")}
        with patch.object(identity, "peer_pid", return_value=4242), \
                patch.object(identity, "process_table", return_value=processes), \
                patch.object(identity.sys, "platform", "win32"):
            external = identity.resolve_caller("127.0.0.1", 50001, 4444, {77: "codex-orch"},
                                               protected_daemon_pids={900})
        self.assertEqual(external, {"pid": 4242, "process": "claude.exe",
                                    "hub_session_id": None})
        self.assertNotIn("shared_daemon", external)
        with patch.object(identity, "peer_pid", return_value=30), \
                patch.object(identity, "process_table", return_value=processes), \
                patch.object(identity.sys, "platform", "win32"):
            owned = identity.resolve_caller("127.0.0.1", 50001, 4444, {20: "codex-1"},
                                            protected_daemon_pids={900})
        self.assertEqual(owned["hub_session_id"], "codex-1")
        self.assertNotIn("shared_daemon", owned)
        with patch.object(identity, "peer_pid", return_value=30), \
                patch.object(identity, "process_table", return_value=processes), \
                patch.object(identity.sys, "platform", "win32"):
            default = identity.resolve_caller("127.0.0.1", 50001, 4444, {20: "codex-1"})
        self.assertEqual(default, owned, "the keyword stays optional and backward compatible")

    def test_same_caller_never_merges_an_unproven_shared_request(self):
        shared = {"pid": 901, "process": "codex-code-mode-host.exe",
                  "hub_session_id": None, "shared_daemon": True}
        self.assertFalse(identity.same_caller(shared, dict(shared)),
                         "the same PID is not the same caller when the thread is unproven")
        self.assertFalse(identity.same_caller(shared, self.EXTERNAL))
        self.assertFalse(identity.same_caller(self.EXTERNAL, shared))
        self.assertFalse(identity.same_caller(shared, self.ORCHESTRATOR))
        self.assertFalse(identity.same_caller(shared, dict(shared, pid=902)))
        self.assertTrue(identity.same_caller(dict(shared, hub_session_id="codex-1"),
                                             dict(shared, hub_session_id="codex-1", pid=902)),
                        "a proven thread identity is compared as before")
        self.assertFalse(identity.same_caller(dict(shared, hub_session_id="codex-1"),
                                              dict(shared, hub_session_id="codex-2")))

    def test_existing_external_and_hub_session_behaviour_is_unchanged(self):
        self.assertTrue(identity.same_caller(self.ORCHESTRATOR,
                                             dict(self.ORCHESTRATOR, pid=78)))
        self.assertFalse(identity.same_caller(self.ORCHESTRATOR, self.EXTERNAL))
        self.assertTrue(identity.same_caller(self.EXTERNAL, dict(self.EXTERNAL)))
        self.assertFalse(identity.same_caller(self.EXTERNAL, dict(self.EXTERNAL, pid=4243)))
        self.assertFalse(identity.same_caller(self.EXTERNAL, None))
        self.assertFalse(identity.same_caller(None, None))
        self.assertIsNone(identity.peer_pid("10.0.0.5", 50001, 4444),
                          "a non-loopback peer is still unknown")


class RestartCancelTests(unittest.TestCase):
    """Cancel evidence: `_settings`/`to_dict`/`take` round trip and `text_for` suppression."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="resume-cancel-",
                                                ignore_cleanup_errors=True)
        self.dir = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def write(self, body):
        (self.dir / REQUEST_NAME).write_text(json.dumps(body), encoding="utf-8")

    def take(self, body):
        self.write(body)
        return RestartResumeRequest.take(self.dir)

    # -- round trip -------------------------------------------------------------

    def test_cancel_metadata_survives_take_to_dict_restore_and_take_again(self):
        sessions = {
            "codex-stopped": {"engine": "codex", "status": "running",
                              "cancel_state": "stopped", "cancel_unconfirmed": False},
            "codex-timeout": {"engine": "codex", "status": "running",
                              "cancel_state": "timeout", "cancel_unconfirmed": True},
            "claude-idle": {"engine": "claude", "status": "completed"},
        }
        taken = self.take({"restart_id": "r1", "sessions": sessions})
        self.assertEqual(taken.sessions, sessions)
        self.assertTrue(taken.to_dict()["sessions"] == sessions)
        self.assertTrue(taken.restore())
        again = RestartResumeRequest.take(self.dir)
        self.assertEqual(again.sessions, sessions)
        self.assertEqual(again.restart_id, "r1")
        self.assertTrue(again.to_dict()["sessions"] == sessions,
                        "a restore keeps the same evidence the take read")

    def test_cancel_metadata_is_normalized_and_junk_is_ignored(self):
        taken = self.take({"sessions": {
            "codex-a": {"engine": " CODEX ", "status": "Running",
                        "cancel_state": "  STOPPED ", "cancel_unconfirmed": True},
            "codex-b": {"cancel_state": 5, "cancel_unconfirmed": "yes"},
        }})
        self.assertEqual(taken.sessions["codex-a"],
                         {"engine": "codex", "status": "running",
                          "cancel_state": "stopped", "cancel_unconfirmed": True})
        self.assertEqual(taken.sessions["codex-b"], {"engine": "", "status": ""},
                         "non-string states and non-boolean flags are not invented")

    def test_old_session_entries_do_not_gain_keys(self):
        taken = self.take({"sessions": {"codex-a": {"engine": "codex", "status": "running"}}})
        self.assertEqual(taken.to_dict()["sessions"],
                         {"codex-a": {"engine": "codex", "status": "running"}})

    # -- suppression ------------------------------------------------------------

    def test_codex_unconfirmed_suppresses_even_a_named_session(self):
        taken = self.take({
            "continue_session_ids": ["codex-a"],
            "sessions": {"codex-a": {"engine": "codex", "status": "running",
                                     "cancel_state": "timeout", "cancel_unconfirmed": True}},
        })
        self.assertIn("running", UNFINISHED_TURN_STATUSES)
        self.assertEqual(taken.is_continue_suppressed("codex-a", "codex", "running"),
                         "cancel_unconfirmed")
        self.assertIsNone(taken.text_for("codex-a", "codex", "running"),
                          "an unconfirmed cancel is reconnected, never continued")

    def test_codex_unconfirmed_flag_alone_suppresses_a_stopped_state(self):
        taken = self.take({"sessions": {"codex-a": {"engine": "codex", "status": "running",
                                                    "cancel_state": "stopped",
                                                    "cancel_unconfirmed": True}}})
        self.assertEqual(taken.is_continue_suppressed("codex-a", "codex", "running"),
                         "cancel_unconfirmed")
        self.assertIsNone(taken.text_for("codex-a", "codex", "running"))

    def test_codex_missing_timeout_and_disconnected_states_suppress(self):
        for state, reason in (("timeout", "cancel_timeout"),
                              ("disconnected", "cancel_disconnected"),
                              ("process_exited", "cancel_process_exited"),
                              ("error", "cancel_error"),
                              ("unconfirmed", "cancel_unconfirmed"),
                              ("not_needed", "cancel_not_needed")):
            with self.subTest(state=state):
                taken = self.take({"continue_session_ids": ["codex-a"],
                                   "sessions": {"codex-a": {"engine": "codex",
                                                            "status": "running",
                                                            "cancel_state": state,
                                                            "cancel_unconfirmed": False}}})
                self.assertEqual(taken.is_continue_suppressed("codex-a", "codex", "running"),
                                 reason)
                self.assertIsNone(taken.text_for("codex-a", "codex", "running"))
        taken = self.take({"continue_session_ids": ["codex-a"],
                           "sessions": {"codex-a": {"engine": "codex", "status": "running"}}})
        self.assertEqual(taken.is_continue_suppressed("codex-a", "codex", "running"),
                         "missing_cancel_state")
        self.assertIsNone(taken.text_for("codex-a", "codex", "running"))

    def test_codex_session_absent_from_a_snapshot_has_no_cancel_evidence(self):
        taken = self.take({"continue_session_ids": ["codex-a"],
                           "sessions": {"codex-b": {"engine": "codex", "status": "running",
                                                    "cancel_state": "stopped"}}})
        self.assertEqual(taken.is_continue_suppressed("codex-a", "codex", "running"),
                         "missing_cancel_state")
        self.assertIsNone(taken.text_for("codex-a", "codex", "running"))

    def test_codex_confirmed_stop_continues(self):
        taken = self.take({"sessions": {"codex-a": {"engine": "codex", "status": "running",
                                                    "cancel_state": "stopped",
                                                    "cancel_unconfirmed": False}}})
        self.assertIsNone(taken.is_continue_suppressed("codex-a", "codex", "running"))
        self.assertEqual(taken.text_for("codex-a", "codex", "running"), CONTINUE_TEXT)
        self.assertEqual(taken.text_for("codex-a", "codex", "waiting_parent"), CONTINUE_TEXT)

        listed = self.take({"continue_session_ids": ["codex-a"],
                            "sessions": {"codex-a": {"engine": "codex", "status": "running",
                                                     "cancel_state": "stopped",
                                                     "cancel_unconfirmed": False}}})
        self.assertEqual(listed.text_for("codex-a", "codex", "running"), CONTINUE_TEXT)

    def test_codex_natural_completion_is_not_continued(self):
        taken = self.take({"sessions": {"codex-a": {"engine": "codex", "status": "completed",
                                                    "cancel_state": "stopped",
                                                    "cancel_unconfirmed": False}}})
        self.assertEqual(taken.is_continue_suppressed("codex-a", "codex", "completed"),
                         "naturally_completed")
        self.assertIsNone(taken.text_for("codex-a", "codex", "completed"))
        self.assertIsNone(taken.text_for("codex-a", "codex", "exited"))
        # An explicit request still needs the confirmed stop to add a message.
        listed = self.take({"continue_session_ids": ["codex-a"],
                            "sessions": {"codex-a": {"engine": "codex", "status": "completed",
                                                     "cancel_state": "stopped",
                                                     "cancel_unconfirmed": False}}})
        self.assertEqual(listed.text_for("codex-a", "codex", "completed"), CONTINUE_TEXT)
        unconfirmed = self.take({"continue_session_ids": ["codex-a"],
                                 "sessions": {"codex-a": {"engine": "codex",
                                                          "status": "completed",
                                                          "cancel_state": "timeout"}}})
        self.assertIsNone(unconfirmed.text_for("codex-a", "codex", "completed"))

    def test_non_codex_engines_keep_their_behaviour(self):
        taken = self.take({"sessions": {"d1": {"engine": "doubao", "status": "running",
                                               "cancel_state": "timeout",
                                               "cancel_unconfirmed": True},
                                        "c1": {"engine": "claude", "status": "completed"}}})
        self.assertIsNone(taken.is_continue_suppressed("d1", "doubao", "running"))
        self.assertEqual(taken.text_for("d1", "doubao", "running"), CONTINUE_TEXT)
        self.assertEqual(taken.text_for("d1", "doubao", "recovering"), CONTINUE_TEXT)
        self.assertIsNone(taken.text_for("c1", "claude", "completed"))
        listed = self.take({"continue_session_ids": ["c1"],
                            "sessions": {"c1": {"engine": "claude", "status": "completed"}}})
        self.assertEqual(listed.text_for("c1", "claude", "completed"), CONTINUE_TEXT)

    def test_legacy_json_without_a_snapshot_suppresses_codex_continuation(self):
        taken = self.take({})
        self.assertIsNone(taken.text_for("a", "codex", "running"))
        self.assertIsNone(taken.text_for("a", "codex", "completed"))
        self.assertEqual(taken.is_continue_suppressed("a", "codex", "running"),
                         "missing_cancel_state")
        listed = self.take({"continue_session_ids": ["a", "d"]})
        self.assertIsNone(listed.text_for("a", "codex", "interrupted"))
        self.assertIsNone(listed.text_for("b", "codex", "running"))

    def test_continue_unfinished_turns_false_still_wins(self):
        taken = self.take({"continue_unfinished_turns": False,
                           "continue_session_ids": ["a"],
                           "sessions": {"a": {"engine": "codex", "status": "running",
                                              "cancel_state": "stopped"}}})
        self.assertIsNone(taken.text_for("a", "codex", "running"))
        self.assertIsNone(taken.text_for("a", "claude", "running"))


if __name__ == "__main__":
    unittest.main()
