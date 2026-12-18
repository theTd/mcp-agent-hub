"""Offline account management, shared settings and isolated native stores."""
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from engine_accounts import AGY_FILE_MODE, EngineAccounts, _auth_path


def ready(store, engine, name="Example"):
    key = store.change("add", engine, name=name)["accounts"][-1]["id"]
    home = store.root / key
    path = _auth_path(engine, home)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"local-test-marker")
    doc = store._read()
    doc["accounts"][key]["verified"] = True
    store._save(doc)
    return key, home


class AccountTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.system = self.root / "defaults"
        self.system.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.system), "USERPROFILE": str(self.system),
                                                   "CODEX_HOME": str(self.system / ".codex")}))
        self.store = EngineAccounts(self.root, root=self.root / "accounts")

    def test_credentials_never_mirrored_and_skills_follow_changes(self):
        for engine in ("codex", "agy"):
            with self.subTest(engine=engine):
                key, home = ready(self.store, engine)
                system = self.system / ".codex" if engine == "codex" else self.system
                system.mkdir(exist_ok=True)
                src = _auth_path(engine, system)
                src.parent.mkdir(exist_ok=True, parents=True)
                src.write_bytes(b"unrelated-default")
                skills = Path("skills" if engine == "codex" else ".agents/skills")
                (system / skills).mkdir(parents=True)
                conf = Path("config.toml" if engine == "codex" else ".gemini/config/mcp_config.json")
                (system / conf).parent.mkdir(parents=True, exist_ok=True)
                (system / conf).write_bytes(b'[mcp_servers.notes]\ncommand="notes"' if engine == "codex" else b'{}')
                args, env = [], {"OTHER": "preserved"}
                self.store.prepare(engine, key, args, env)
                self.assertEqual(env["OTHER"], "preserved")
                if engine == "codex":
                    self.assertEqual(env["CODEX_HOME"], str(home))
                else:
                    self.assertEqual(env["USERPROFILE"], str(home))
                    self.assertEqual(env[AGY_FILE_MODE], "true")
                    self.assertEqual(args, ["--no-server"])
                self.assertEqual((home / conf).read_bytes(), (system / conf).read_bytes())
                (system / skills / "SKILL.md").write_text("shared")
                self.assertEqual((home / skills / "SKILL.md").read_text(), "shared")
                (system / conf).write_bytes(b'# changed' if engine == "codex" else b'{"mcpServers":{}}')
                self.store.prepare(engine, key, args, env)
                self.assertEqual((home / conf).read_bytes(), (system / conf).read_bytes())
                self.assertEqual(_auth_path(engine, home).read_bytes(), b"local-test-marker")
                self.assertEqual(src.read_bytes(), b"unrelated-default")
                self.assertNotIn("local-test-marker", json.dumps(self.store.view()))
                self.assertNotIn(str(home), json.dumps(self.store.view()))
                self.assertEqual(args.count("--no-server"), int(engine == "agy"))

    def test_account_child_and_daemon_do_not_inherit_auth_overrides(self):
        from codex_daemon_client import _merged_env
        from engine_accounts import AUTH_ENV
        from routing_critic_env import child_env

        for engine in ("agy", "codex"):
            key, home = ready(self.store, engine)
            name = "AGY_ADC_AUTH" if engine == "agy" else "OPENAI_API_KEY"
            with patch.dict(os.environ, {name: "synthetic"}):
                env = {name.lower(): "explicit"}
                self.store.prepare(engine, key, [], env)
                effective = child_env(env, additional=AUTH_ENV[engine])
                self.assertNotIn(name, effective)
                self.assertNotIn(name.lower(), env)
                if engine == "codex":
                    self.assertNotIn(name, _merged_env({"CODEX_HOME": str(home), name: None}))
                    self.assertIn(name, _merged_env({}))
                self.assertEqual(os.environ[name], "synthetic")

    @unittest.skipUnless(os.name == "nt", "Windows console")
    def test_interactive_login_only_spawns_fixed_install_with_private_home(self):
        from engine_accounts import _start_login
        binary = self.root / "installed" / "agy.exe"
        with patch("engine_accounts.shutil.which", return_value=str(binary)), \
                patch("engine_accounts._check_agy"), \
                patch("engine_accounts.subprocess.Popen") as launch:
            _start_login("agy", self.system)
        self.assertEqual(launch.call_args.args[0], [str(binary), "login"])
        options = launch.call_args.kwargs
        self.assertEqual(options["cwd"], self.system)
        self.assertEqual(options["env"]["USERPROFILE"], str(self.system))
        self.assertEqual(options["env"][AGY_FILE_MODE], "true")
        self.assertTrue(options["creationflags"] & 0x10)

    def test_login_pending_and_success_use_only_native_process(self):
        go = threading.Event()

        class Process:
            def wait(self):
                go.wait(3)
                return 0

        def simulate(engine, home):
            _auth_path(engine, home).write_bytes(b"synthetic-only")
            return Process()

        self.store.launch_login = simulate
        key = self.store.change("add", "agy", name="A")["accounts"][0]["id"]
        created = []
        thread = threading.Thread

        def start(**kwargs):
            created.append(thread(**kwargs))
            return created[-1]

        with patch("engine_accounts.threading.Thread", side_effect=start):
            result = self.store.change("login", "agy", account=key)
            self.assertEqual(result["accounts"][0]["status"], "pending")
            with self.assertRaises(ValueError):
                self.store.change("login", "agy", account=key)
            go.set()
            created[0].join(timeout=3)
            go.clear()
            self.assertEqual(self.store.change("login", "agy", account=key)["accounts"][0]["status"], "pending")
            with self.assertRaises(ValueError):
                self.store.prepare("agy", key, [], {})
            with self.assertRaises(ValueError):
                self.store.change("bind", "agy", account=key, model="helium")
            go.set()
            created[1].join(timeout=3)
        self.assertEqual(self.store.view()["accounts"][0]["status"], "ready")
        self.assertNotIn("synthetic-only", self.store.index.read_text())

    def test_cancelled_renewal_keeps_only_an_unchanged_login(self):
        from unittest.mock import Mock

        key, home = ready(self.store, "codex")
        self.store.change("bind", "codex", account=key, model="model")
        other = EngineAccounts(self.root, root=self.store.root)

        def status(store):
            return store.view()["accounts"][0]["status"]

        self.store.launch_login = Mock(side_effect=OSError("unavailable"))
        with self.assertRaises(OSError):
            self.store.change("login", "codex", account=key)
        self.assertEqual(status(other), "ready")

        self.store.launch_login = Mock()
        self.store.launch_login.return_value.wait.return_value = 1
        for changed in (False, True):
            with patch("engine_accounts.threading.Thread") as thread:
                self.store.change("login", "codex", account=key)
            self.assertEqual(status(self.store), "pending")
            self.assertEqual(status(other), "failed")
            if changed:
                _auth_path("codex", home).write_bytes(b"interrupted")
            call = thread.call_args.kwargs
            call["target"](*call["args"])
            for store in (self.store, other):
                self.assertEqual(status(store), "failed" if changed else "ready")
                self.assertEqual(store.lookup("codex", "model"), key)
        with self.assertRaises(ValueError):
            self.store.prepare("codex", key, [], {})

    def test_login_daemon_must_be_private_and_proven_stopped(self):
        from codex_daemon_client import CodexDaemonError, retire_private_login_daemon
        from types import SimpleNamespace

        home = self.system / ".hub-accounts" / ("a" * 20)
        control = home / "app-server-control"
        control.mkdir(parents=True)
        env = {"CODEX_HOME": str(home)}
        endpoint = SimpleNamespace(socket_path=str(control / "app-server-control.sock"))
        idle = CodexDaemonError("daemon_not_running")

        def retire():
            retire_private_login_daemon("codex.exe", home=home, env=env)

        with patch("codex_daemon_client.inspect_daemon_status") as check, \
                patch("codex_daemon_client._run_daemon_cli") as run:
            with patch.dict(os.environ, env), self.assertRaises(ValueError):
                retire()
            check.assert_not_called()
            check.return_value = SimpleNamespace(socket_path=str(self.system / "other.sock"))
            with self.assertRaises(ValueError):
                retire()
            check.side_effect = idle
            retire()
            run.assert_not_called()
            check.side_effect = [endpoint, endpoint, endpoint, idle]
            run.return_value.returncode = 0
            with self.assertRaises(ValueError):
                retire()
            retire()
            run.assert_called_with("codex.exe", ("app-server", "daemon", "stop"), env=env, timeout_sec=15)

    def test_bind_rename_disable_and_fail_closed(self):
        key, home = ready(self.store, "codex")
        self.store.change("bind", "codex", model="m", account=key)
        self.store.change("rename", "codex", account=key, name="备用")
        self.assertEqual(EngineAccounts(self.root).lookup("codex", "m"), key)
        self.assertEqual(self.store.lookup("agy", "m"), "")
        with self.assertRaises(ValueError):
            self.store.change("disable", "codex", account=key)
        with self.assertRaises(ValueError):
            self.store.change("bind", "agy", account=key, model="m")
        self.store.change("bind", "codex", model="m", account="")
        self.assertEqual(self.store.lookup("codex", "m"), "")
        self.store.change("disable", "codex", account=key)
        with self.assertRaises(ValueError):
            self.store.prepare("codex", key, [], {})
        self.store.change("enable", "codex", account=key)
        _auth_path("codex", home).unlink()
        with self.assertRaises(ValueError):
            self.store.prepare("codex", key, [], {})
        self.assertEqual(self.store.view()["accounts"][0]["status"], "missing")
        self.store.index.write_text("{}")
        with self.assertRaises(ValueError):
            self.store.lookup("codex", "m")

    def test_agy_preserves_tool_paths_and_resolves_relative_mcp_command(self):
        key, home = ready(self.store, "agy")
        (self.system / ".cargo").mkdir()
        (self.system / ".npmrc").write_text("# fixture")
        conf = Path(".gemini/config/mcp_config.json")
        (self.system / conf).parent.mkdir(parents=True)
        (self.system / conf).write_text(json.dumps({"mcpServers": {"sample": {"command": "~/bin/demo"}}}))
        env = {}
        with patch.dict(os.environ, {"USERPROFILE": str(self.system), "HOME": str(self.system)}, clear=True):
            self.store.prepare("agy", key, [], env)
        self.assertEqual(env["USERPROFILE"], str(home))
        self.assertEqual(env["CARGO_HOME"], str(self.system / ".cargo"))
        self.assertEqual(env["NPM_CONFIG_USERCONFIG"], str(self.system / ".npmrc"))
        self.assertFalse((home / ".npmrc").exists())
        command = json.loads((home / conf).read_text())["mcpServers"]["sample"]["command"]
        self.assertEqual(command, str(self.system / "bin/demo"))

    def test_unverified_agy_version_rejected_before_login(self):
        from engine_accounts import _check_agy
        with patch("engine_accounts.subprocess.run") as probe:
            probe.return_value.returncode = 0
            probe.return_value.stdout = b"0.0.0"
            with self.assertRaises(ValueError):
                _check_agy("agy", self.system)
            probe.return_value.stdout = b"1.6.1\n"
            _check_agy("agy", self.system)

    def test_nonlocal_argv_and_cross_account_resume_rejected(self):
        for engine, arg, field in [("agy", "--server", "brain_dir"), ("codex", "--remote=x", "rollout_path")]:
            key, home = ready(self.store, engine)
            with self.assertRaises(ValueError):
                self.store.prepare(engine, key, [arg], {})
            with self.assertRaises(ValueError):
                self.store.prepare(engine, key, [], {}, {field: str(self.system / "other")})
            env, args = {}, []
            self.store.prepare(engine, "", args, env)
            self.assertFalse(env or args)

    def test_invalid_codex_store_is_not_used(self):
        key, _ = ready(self.store, "codex")
        config = self.system / ".codex/config.toml"
        config.parent.mkdir()
        config.write_text('cli_auth_credentials_store="keyring"')
        with self.assertRaises(ValueError):
            self.store.prepare("codex", key, [], {})

    def test_no_unknown_directories_or_unregistered_accounts(self):
        for key in ("../default", "f" * 32):
            with self.assertRaises(ValueError):
                self.store.change("login", "agy", account=key)
        self.assertFalse(self.store.root.exists())
