"""Offline account management, shared settings and isolated native stores."""
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from engine_accounts import (AGY_FILE_MODE, AGY_HOME, AGY_TOKEN_SESSION, AGY_TOKENS, EngineAccounts,
                             _auth_path, _auth_paths, path_inside)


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

    def _finish_login(self, key, code, on_launch=lambda home: None):
        """Run one login whose native process exits with code after on_launch touched the home."""
        from unittest.mock import Mock

        def launch(engine, home):
            on_launch(home)
            process = Mock()
            process.wait.return_value = code
            return process

        self.store.launch_login = launch
        with patch("engine_accounts.threading.Thread") as thread:
            self.store.change("login", "agy", account=key)
        self.assertEqual(self.store.view()["accounts"][-1]["status"], "pending")
        call = thread.call_args.kwargs
        call["target"](*call["args"])
        return self.store.view()["accounts"][-1]["status"]

    def test_agy_unified_token_with_empty_session_is_ready(self):
        key = self.store.change("add", "agy", name="A")["accounts"][0]["id"]

        def write(home):
            folder = home / AGY_HOME
            (folder / "antigravity-oauth-token-unified").write_bytes(b"synthetic-unified")
            (folder / AGY_TOKEN_SESSION).write_bytes(b"")

        self.assertEqual(self._finish_login(key, 0, write), "ready")
        self.assertEqual(_auth_path("agy", self.store.root / key).name, "antigravity-oauth-token-unified")
        self.store.prepare("agy", key, [], {})

    def test_agy_empty_session_or_token_alone_is_not_a_login(self):
        empty_token = lambda home: (home / AGY_HOME / AGY_TOKENS[0]).write_bytes(b"")
        session_only = lambda home: (home / AGY_HOME / AGY_TOKEN_SESSION).write_bytes(b"")
        for name, write in (("session", session_only), ("empty-token", empty_token)):
            with self.subTest(name):
                key = self.store.change("add", "agy", name=name)["accounts"][-1]["id"]
                self.assertEqual(self._finish_login(key, 0, write), "failed")
                with self.assertRaises(ValueError):
                    self.store.prepare("agy", key, [], {})
        # A verified account whose token was emptied, leaving only the session file, is missing.
        key, home = ready(self.store, "agy", name="emptied")
        (home / AGY_HOME / AGY_TOKEN_SESSION).write_bytes(b"")
        _auth_path("agy", home).write_bytes(b"")
        self.assertEqual(self.store.view()["accounts"][-1]["status"], "missing")
        with self.assertRaises(ValueError):
            self.store.prepare("agy", key, [], {})

    def test_agy_legacy_token_still_recognized(self):
        self.assertEqual([p.name for p in _auth_paths("agy", self.root)], list(AGY_TOKENS))
        self.assertEqual(_auth_paths("codex", self.root), (self.root / "auth.json",))
        key = self.store.change("add", "agy", name="legacy")["accounts"][0]["id"]
        legacy = lambda home: (home / AGY_HOME / "antigravity-oauth-token").write_bytes(b"synthetic-legacy")
        self.assertEqual(self._finish_login(key, 0, legacy), "ready")
        self.assertFalse(_auth_path("agy", self.store.root / key).exists())
        self.store.prepare("agy", key, [], {})

    def test_agy_cancelled_vs_interrupted_unified_renewal(self):
        unified, legacy = AGY_TOKENS
        cases = {
            "cancelled": (lambda folder: None, "ready"),
            "cancelled-session-touched": (lambda folder: (folder / AGY_TOKEN_SESSION).write_bytes(b""), "ready"),
            "modified": (lambda folder: (folder / unified).write_bytes(b"interrupted-unified"), "failed"),
            "legacy-created": (lambda folder: (folder / legacy).write_bytes(b"interrupted-legacy"), "failed"),
            "deleted": (lambda folder: (folder / unified).unlink(), "failed"),
        }
        for name, (touch, expected) in cases.items():
            with self.subTest(name):
                key, home = ready(self.store, "agy", name=name)
                self.store.change("bind", "agy", account=key, model=name)
                if name == "deleted":
                    (home / AGY_HOME / legacy).write_bytes(b"older-legacy")
                status = self._finish_login(key, 1, lambda home: touch(home / AGY_HOME))
                self.assertEqual(status, expected)
                self.assertEqual(EngineAccounts(self.root, root=self.store.root).view()["accounts"][-1]["status"],
                                 expected)
                self.assertEqual(self.store.lookup("agy", name), key)
                if expected == "failed":
                    with self.assertRaises(ValueError):
                        self.store.prepare("agy", key, [], {})
                else:
                    self.store.prepare("agy", key, [], {})

    def test_agy_linked_login_files_rejected(self):
        from unittest.mock import Mock

        target = self.root / "elsewhere"
        target.mkdir()
        for name in (*AGY_TOKENS, AGY_TOKEN_SESSION):
            with self.subTest(name):
                key, home = ready(self.store, "agy", name=name)
                link = home / AGY_HOME / name
                link.unlink(missing_ok=True)
                if os.name == "nt":
                    import _winapi
                    _winapi.CreateJunction(str(target), str(link))
                else:
                    link.symlink_to(target, target_is_directory=True)
                self.store.launch_login = Mock()
                with self.assertRaises(ValueError):
                    self.store.prepare("agy", key, [], {})
                with self.assertRaises(ValueError):
                    self.store.change("login", "agy", account=key)
                self.store.launch_login.assert_not_called()
                self.assertNotIn(key, self.store.pending)
                os.unlink(link)

    def test_agy_onboarding_flags_follow_system_without_other_fields(self):
        from engine_accounts import AGY_ONBOARDING

        key, home = ready(self.store, "agy")
        src, dst = self.system / AGY_ONBOARDING, home / AGY_ONBOARDING
        src.parent.mkdir(parents=True)
        src.write_text(json.dumps({"consumerOnboardingComplete": True, "enterpriseOnboardingComplete": False,
                                   "onboardingComplete": True, "email": "someone@example.invalid",
                                   "onboardingAccount": "acct-1", "onboardingSteps": [1, 2],
                                   "paidTier": True}))
        dst.parent.mkdir(parents=True)
        # What `agy login` leaves behind, plus a field of the account's own.
        dst.write_text(json.dumps({"consumerOnboardingComplete": False, "enterpriseOnboardingComplete": False,
                                   "onboardingComplete": False, "localNote": "kept"}))
        self.store.prepare("agy", key, [], {})
        self.assertEqual(json.loads(dst.read_text()), {
            "consumerOnboardingComplete": True, "enterpriseOnboardingComplete": False,
            "onboardingComplete": True, "localNote": "kept"})
        self.assertNotIn("example.invalid", dst.read_text())
        # A fresh account gets only the flags.
        other, other_home = ready(self.store, "agy", name="fresh")
        self.store.prepare("agy", other, [], {})
        self.assertEqual(json.loads((other_home / AGY_ONBOARDING).read_text()),
                         {"consumerOnboardingComplete": True, "enterpriseOnboardingComplete": False,
                          "onboardingComplete": True})

    def test_agy_onboarding_left_alone_without_usable_system_flags(self):
        from engine_accounts import AGY_ONBOARDING

        key, home = ready(self.store, "agy")
        src, dst = self.system / AGY_ONBOARDING, home / AGY_ONBOARDING
        local = b'{"onboardingComplete": true}'
        self.store.prepare("agy", key, [], {})
        self.assertFalse(dst.exists())
        # A system that has not finished onboarding has nothing to hand over either.
        src.parent.mkdir(parents=True)
        src.write_text('{"onboardingComplete": false, "consumerOnboardingComplete": false}')
        self.store.prepare("agy", key, [], {})
        self.assertFalse(dst.exists())
        src.unlink()
        dst.parent.mkdir(parents=True)
        dst.write_bytes(local)
        for system in (None, b"not json", b"[true]", b'{"onboardingComplete": "yes", "email": "x"}', b""):
            with self.subTest(system=system):
                if system is None:
                    src.unlink(missing_ok=True)
                else:
                    src.write_bytes(system)
                self.store.prepare("agy", key, [], {})
                self.assertEqual(dst.read_bytes(), local)

    def test_agy_linked_onboarding_rejected(self):
        from engine_accounts import AGY_ONBOARDING

        target = self.root / "elsewhere"
        target.mkdir()
        src = self.system / AGY_ONBOARDING
        src.parent.mkdir(parents=True)
        src.write_text('{"onboardingComplete": true}')
        for linked in (AGY_ONBOARDING, AGY_ONBOARDING.parent):
            with self.subTest(str(linked)):
                key, home = ready(self.store, "agy", name=linked.name)
                link = home / linked
                link.parent.mkdir(parents=True, exist_ok=True)
                if os.name == "nt":
                    import _winapi
                    _winapi.CreateJunction(str(target), str(link))
                else:
                    link.symlink_to(target, target_is_directory=True)
                with self.assertRaises(ValueError):
                    self.store.prepare("agy", key, [], {})
                self.assertEqual(list(target.iterdir()), [])
                os.unlink(link)

    @unittest.skipUnless(os.name == "nt", "Windows sharing violations")
    def test_atomic_retries_transient_replace_and_cleans_up(self):
        from engine_accounts import _REPLACE_DELAYS, _atomic

        folder = self.root / "atomic"
        folder.mkdir()
        path = folder / "index.json"
        path.write_bytes(b"old")
        real = os.replace

        def busy(code):
            return PermissionError(13, "busy", None, code)

        errors = [busy(5), busy(32)]

        def flaky(*args):
            if errors:
                raise errors.pop(0)
            return real(*args)

        with patch("engine_accounts.os.replace", side_effect=flaky) as replace, \
                patch("engine_accounts.time.sleep") as sleep:
            _atomic(path, b"new")
        self.assertEqual(path.read_bytes(), b"new")
        self.assertEqual(replace.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(sorted(folder.iterdir()), [path])

        for error, calls in ((busy(5), len(_REPLACE_DELAYS) + 1), (busy(2), 1), (OSError(5, "other"), 1)):
            with self.subTest(error=error):
                with patch("engine_accounts.os.replace", side_effect=error) as replace, \
                        patch("engine_accounts.time.sleep") as sleep, self.assertRaises(OSError):
                    _atomic(path, b"lost")
                self.assertEqual(replace.call_count, calls)
                self.assertEqual(sleep.call_count, calls - 1)
                self.assertEqual(path.read_bytes(), b"new")
                self.assertEqual(sorted(folder.iterdir()), [path])
        self.assertLessEqual(sum(_REPLACE_DELAYS), 0.3)

    @unittest.skipUnless(os.name == "nt", "Windows sharing violations")
    def test_atomic_cleanup_never_hides_the_replace_error(self):
        from engine_accounts import _atomic

        folder = self.root / "atomic"
        folder.mkdir()
        path = folder / "index.json"
        path.write_bytes(b"old")
        real_unlink = Path.unlink
        full = OSError(28, "No space left on device")

        for busy_times, leaked in ((1, False), (99, True)):
            with self.subTest(busy_times=busy_times):
                attempts = []

                def unlink(self_path, missing_ok=False):
                    attempts.append(self_path)
                    if len(attempts) <= busy_times:
                        raise PermissionError(13, "av locked tmp", None, 32)
                    return real_unlink(self_path, missing_ok=missing_ok)

                with patch("engine_accounts.os.replace", side_effect=full), \
                        patch.object(Path, "unlink", autospec=True, side_effect=unlink), \
                        patch("engine_accounts.time.sleep") as sleep, self.assertRaises(OSError) as caught:
                    _atomic(path, b"lost")
                self.assertIs(caught.exception, full)
                self.assertEqual(path.read_bytes(), b"old")
                left = sorted(p for p in folder.iterdir() if p != path)
                self.assertEqual(bool(left), leaked)
                self.assertEqual(len(attempts), 2 if not leaked else 5)
                self.assertEqual(sleep.call_count, len(attempts) - 1)
                for extra in left:
                    real_unlink(extra)

        # The success path has nothing left to remove.
        with patch.object(Path, "unlink", autospec=True, side_effect=real_unlink) as unlink:
            _atomic(path, b"new")
        unlink.assert_not_called()
        self.assertEqual(path.read_bytes(), b"new")
        self.assertEqual(sorted(folder.iterdir()), [path])

    def test_unlink_quiet_retries_only_windows_busy_errors(self):
        from engine_accounts import _unlink_quiet

        target = self.root / "tmp-file"
        target.write_bytes(b"x")
        busy = PermissionError(13, "busy", None, 32)
        for name, error, calls in (("nt", busy, 5), ("posix", busy, 1), ("nt", OSError(5, "io"), 1)):
            with self.subTest(name=name, error=error):
                with patch("engine_accounts.os.name", name), \
                        patch.object(Path, "unlink", autospec=True, side_effect=error) as unlink, \
                        patch("engine_accounts.time.sleep") as sleep:
                    _unlink_quiet(target)
                self.assertEqual(unlink.call_count, calls)
                self.assertEqual(sleep.call_count, calls - 1)

    def test_agy_onboarding_never_downgrades_or_leaks_key_names(self):
        from engine_accounts import AGY_ONBOARDING

        src = self.system / AGY_ONBOARDING
        src.parent.mkdir(parents=True)
        cases = (
            # An enterprise account keeps its own finished flag next to a consumer system login.
            ({"consumerOnboardingComplete": True, "enterpriseOnboardingComplete": False},
             {"enterpriseOnboardingComplete": True},
             {"consumerOnboardingComplete": True, "enterpriseOnboardingComplete": True}),
            # A system `agy login` that resets onboarding does not undo the accounts'.
            ({"onboardingComplete": False}, {"onboardingComplete": True}, {"onboardingComplete": True}),
            ({"consumerOnboardingComplete": True, "onboardingComplete": False},
             {"onboardingComplete": True},
             {"consumerOnboardingComplete": True, "onboardingComplete": True}),
            # Only identifier-shaped key names cross over.
            ({"onboardingComplete:alice@corp.com": True, "onboarding alice": True, "onboardingComplete": True},
             {}, {"onboardingComplete": True}),
        )
        for index, (system, local, expected) in enumerate(cases):
            with self.subTest(system=system, local=local):
                key, home = ready(self.store, "agy", name=f"case{index}")
                src.write_text(json.dumps(system))
                dst = home / AGY_ONBOARDING
                if local:
                    dst.parent.mkdir(parents=True)
                    dst.write_text(json.dumps(local))
                self.store.prepare("agy", key, [], {})
                self.assertEqual(json.loads(dst.read_text()), expected)
                self.assertNotIn("alice", dst.read_text())

    def test_agy_onboarding_unreadable_system_file_keeps_launch_working(self):
        from engine_accounts import AGY_ONBOARDING

        key, home = ready(self.store, "agy")
        src, dst = self.system / AGY_ONBOARDING, home / AGY_ONBOARDING
        src.parent.mkdir(parents=True)
        src.write_text('{"onboardingComplete": true}')
        dst.parent.mkdir(parents=True)
        dst.write_bytes(b'{"onboardingComplete": false}')
        real = Path.read_bytes

        def read(path):
            if path == src:
                raise PermissionError(13, "being replaced", None, 32)
            return real(path)

        with patch.object(Path, "read_bytes", autospec=True, side_effect=read):
            self.store.prepare("agy", key, [], {})
        self.assertEqual(dst.read_bytes(), b'{"onboardingComplete": false}')

    def test_agy_stamp_counts_empty_token_files_and_ignores_session(self):
        unified, legacy = AGY_TOKENS
        # A non-empty session companion alone is still not a login.
        key = self.store.change("add", "agy", name="session")["accounts"][-1]["id"]
        session = lambda home: (home / AGY_HOME / AGY_TOKEN_SESSION).write_bytes(b"not-a-token")
        self.assertEqual(self._finish_login(key, 0, session), "failed")
        # A legacy login whose interrupted renewal left an empty primary file is changed, not cancelled.
        key, home = ready(self.store, "agy", name="legacy-only")
        _auth_path("agy", home).unlink()
        (home / AGY_HOME / legacy).write_bytes(b"older-legacy")
        self.assertEqual(self.store.view()["accounts"][-1]["status"], "ready")
        empty = lambda home: (home / AGY_HOME / unified).write_bytes(b"")
        self.assertEqual(self._finish_login(key, 1, empty), "failed")
        # Unchanged, the same legacy-only account survives a cancelled renewal.
        key, home = ready(self.store, "agy", name="legacy-cancel")
        _auth_path("agy", home).unlink()
        (home / AGY_HOME / legacy).write_bytes(b"older-legacy")
        self.assertEqual(self._finish_login(key, 1), "ready")

    def test_link_planted_during_login_stays_blocked_quietly(self):
        target = self.root / "elsewhere"
        target.mkdir()
        key = self.store.change("add", "agy", name="planted")["accounts"][-1]["id"]

        def plant(home):
            link = home / AGY_HOME / AGY_TOKEN_SESSION
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(target), str(link))
            else:
                link.symlink_to(target, target_is_directory=True)
            (home / AGY_HOME / AGY_TOKENS[0]).write_bytes(b"synthetic")

        with self.assertLogs("engine_accounts", "WARNING") as logs:
            self.assertEqual(self._finish_login(key, 0, plant), "failed")
        self.assertIn(key, logs.output[0])
        self.assertNotIn(key, self.store.pending)
        os.unlink(self.store.root / key / AGY_HOME / AGY_TOKEN_SESSION)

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

    @unittest.skipUnless(os.name == "nt", "Win32 verbatim paths")
    def test_verbatim_resume_paths_checked_after_links(self):
        import _winapi

        key, home = ready(self.store, "codex")
        other, other_home = ready(self.store, "codex", name="other")
        sessions = home / "sessions"
        (sessions / "2026").mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir()
        _winapi.CreateJunction(str(outside), str(sessions / "escape"))
        self.addCleanup(os.unlink, sessions / "escape")

        def verbatim(path):
            return "\\\\?\\" + str(path)

        allowed = (verbatim(sessions / "2026" / "rollout.jsonl"),
                   verbatim(sessions / "2026" / "missing" / "rollout.jsonl"),
                   str(sessions / "2026" / "rollout.jsonl"))
        rejected = (verbatim(sessions) + "\\..\\..\\other\\rollout.jsonl",
                    verbatim(sessions / "escape" / "rollout.jsonl"),
                    verbatim(other_home / "sessions" / "rollout.jsonl"),
                    "\\\\?\\Volume{12345678-1234-1234-1234-123456789abc}\\rollout.jsonl",
                    "\\\\.\\PhysicalDrive0",
                    "\\\\?\\GLOBALROOT\\Device\\HarddiskVolume1\\rollout.jsonl",
                    "\\??\\" + str(sessions / "rollout.jsonl"),
                    "\\\\?\\UNC\\server\\share\\rollout.jsonl",
                    "sessions\\rollout.jsonl",
                    # A NUL makes resolve() skip the junction it would otherwise follow.
                    verbatim(sessions / "escape" / "rollout.jsonl") + "\x00",
                    str(sessions / "escape" / "rollout.jsonl") + "\x00",
                    f'"{verbatim(sessions / "2026" / "rollout.jsonl")}"',
                    f"'{sessions / '2026' / 'rollout.jsonl'}'",
                    " " + str(sessions / "2026" / "rollout.jsonl"),
                    str(sessions / "2026" / "rollout.jsonl") + " ",
                    # The root itself is not a record inside it.
                    verbatim(sessions), str(sessions), verbatim(sessions) + "\\",
                    # Win32 does not collapse these inside a verbatim path.
                    verbatim(sessions) + "\\2026\\..\\2026\\rollout.jsonl",
                    verbatim(sessions) + "\\2026\\.\\rollout.jsonl",
                    # Only the exact backslash verbatim spellings are unwrapped.
                    "//?/" + str(sessions / "2026" / "rollout.jsonl").replace("\\", "/"),
                    "\\\\?/" + str(sessions / "2026" / "rollout.jsonl"),
                    "//?\\" + str(sessions / "2026" / "rollout.jsonl"),
                    "\\\\.\\" + str(sessions / "2026" / "rollout.jsonl"),
                    "\\\\?\\unc\\server\\share\\rollout.jsonl",
                    "\\\\?\\" + str(sessions / "2026" / "rollout.jsonl").replace("\\", "/"))
        for source in allowed:
            with self.subTest(source=source):
                self.store.prepare("codex", key, [], {}, {"rollout_path": source})
        for source in rejected:
            with self.subTest(source=source):
                with self.assertRaises(ValueError):
                    self.store.prepare("codex", key, [], {}, {"rollout_path": source})
        for value in (None, 7, b"C:\\x", ["x"]):
            self.assertFalse(path_inside(value, sessions))
        self.assertTrue(path_inside(Path(verbatim(sessions / "2026" / "rollout.jsonl")), sessions))
        # The other account's own path is still its own.
        self.store.prepare("codex", other, [], {}, {"rollout_path": verbatim(other_home / "sessions" / "x.jsonl")})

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
