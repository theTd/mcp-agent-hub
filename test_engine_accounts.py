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


class StoreCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.system = self.root / "defaults"
        self.system.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.system), "USERPROFILE": str(self.system),
                                                   "CODEX_HOME": str(self.system / ".codex")}))
        self.store = EngineAccounts(self.root, root=self.root / "accounts")


class AccountTests(StoreCase):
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


class PoolTests(StoreCase):
    """Account pools and the round-robin rule."""

    def pooled(self, engine="codex", count=2):
        keys = [ready(self.store, engine, name=f"Acct{i}")[0] for i in range(count)]
        self.store.change("pool", engine, members=keys)
        self.store.change("policy", engine, model="m", policy="round_robin")
        return keys

    def picks(self, n, engine="codex", model="m"):
        return [self.store.select(engine, model).selected for _ in range(n)]

    def test_pool_legacy_index_loads_without_pools(self):
        key, _ = ready(self.store, "codex")
        self.store.change("bind", "codex", model="fixed", account=key)
        doc = json.loads(self.store.index.read_text("utf-8"))
        for field in ("pools", "policies", "cursors"):
            doc.pop(field)
        self.store.index.write_text(json.dumps(doc), "utf-8")
        view = self.store.view()
        self.assertEqual(view["pools"], {"agy": [], "codex": []})
        self.assertEqual(view["policies"], {"agy": {}, "codex": {}})
        self.assertEqual(view["bindings"]["codex"], {"fixed": key})
        self.assertNotIn("cursors", view)
        self.assertEqual(self.store.select("codex", "fixed").strategy, "fixed")
        other = self.store.select("codex", "other")
        self.assertEqual((other.account_id, other.strategy, other.reason, other.selected),
                         ("", "default", "system_default", "default"))
        self.assertEqual(self.store.lookup("codex", "fixed"), key)

    def test_pool_members_validated_and_default_only_when_added(self):
        a, b = (ready(self.store, "codex", name=n)[0] for n in ("A", "B"))
        agy, _ = ready(self.store, "agy", name="G")
        fresh = self.store.change("add", "codex", name="New")["accounts"][-1]["id"]
        with self.assertRaisesRegex(ValueError, "可用账号"):
            self.store.change("policy", "codex", model="m", policy="round_robin")
        for members in ([agy], [a, a], [fresh], ["f" * 20], [1], "default", [a] * 65):
            with self.subTest(members=members), self.assertRaises(ValueError):
                self.store.change("pool", "codex", members=members)
        with self.assertRaises(ValueError):
            self.store.change("rename", "codex", account=a, name="x", members=[a])
        self.store.change("pool", "codex", members=[b, "default", a])
        self.assertEqual(self.store.view()["pools"]["codex"], [b, "default", a])
        self.store.change("policy", "codex", model="m", policy="round_robin")
        self.assertEqual(self.picks(4), [b, "default", a, b])
        self.assertEqual(self.store.select("codex", "m").account_id, "")
        with self.assertRaisesRegex(ValueError, "不支持"):
            self.store.change("policy", "codex", model="m", policy="random")
        with self.assertRaisesRegex(ValueError, "取消"):
            self.store.change("pool", "codex", members=[])
        self.store.change("policy", "codex", model="m", policy="")
        self.store.change("pool", "codex", members=[])
        self.assertEqual(self.store.view()["pools"]["codex"], [])

    def test_pool_binding_and_policy_replace_each_other(self):
        a, b = self.pooled()
        self.store.change("bind", "codex", model="m", account=a)
        view = self.store.view()
        self.assertEqual((view["bindings"]["codex"], view["policies"]["codex"]), ({"m": a}, {}))
        self.store.change("policy", "codex", model="m", policy="round_robin")
        view = self.store.view()
        self.assertEqual((view["bindings"]["codex"], view["policies"]["codex"]), ({}, {"m": "round_robin"}))
        self.store.change("bind", "codex", model="m", account="")
        view = self.store.view()
        self.assertEqual((view["bindings"]["codex"], view["policies"]["codex"]), ({}, {}))
        self.assertEqual(self.store.select("codex", "m").strategy, "default")
        # A hand-edited index with both still gives the fixed account first, without a turn.
        doc = self.store._read()
        doc["bindings"]["codex"]["m"] = b
        doc["policies"]["codex"]["m"] = "round_robin"
        self.store._save(doc)
        for _ in range(3):
            pick = self.store.select("codex", "m")
            self.assertEqual((pick.account_id, pick.strategy, pick.reason), (b, "fixed", "model_binding"))
        self.assertNotIn("codex", self.store._read()["cursors"])

    def test_pool_corrupt_fields_fail_closed(self):
        a, b = self.pooled()
        good = json.loads(self.store.index.read_text("utf-8"))
        bad_values = {
            "pools": ([a], {"codex": a}, {"codex": [a, a]}, {"codex": ["f" * 20]}, {"agy": [a]},
                      {"codex": [None]}, {"other": []}),
            "policies": ([], {"codex": []}, {"codex": {"m": "random"}}, {"codex": {"": "round_robin"}}),
            "cursors": ([], {"codex": None}, {"codex": []}, {"codex": {"index": -1}}, {"codex": {"index": True}},
                        {"codex": {"index": "0"}}, {"codex": {"last": 3}}, {"codex": {"last": "x"}},
                        {"codex": {"index": 0, "extra": 1}}),
        }
        for field, values in bad_values.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    self.store.index.write_text(json.dumps({**good, field: value}), "utf-8")
                    for call in (self.store.view, lambda: self.store.select("codex", "m"),
                                 lambda: self.store.validate_selection("codex", "m"),
                                 lambda: self.store.lookup("codex", "m")):
                        with self.assertRaisesRegex(ValueError, "未回退到系统账号"):
                            call()

    def test_pool_stray_policy_rejected_on_other_actions(self):
        a, _ = ready(self.store, "codex")
        before = self.store.index.read_bytes()
        for action, kwargs in (("pool", dict(members=["default"])), ("bind", dict(model="m", account="")),
                               ("add", dict(name="Extra")), ("rename", dict(account=a, name="x"))):
            for policy in ("", "round_robin"):
                with self.subTest(action=action, policy=policy), self.assertRaisesRegex(ValueError, "参数无效"):
                    self.store.change(action, "codex", policy=policy, **kwargs)
        self.assertEqual(self.store.index.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, "参数无效"):
            self.store.change("policy", "codex", model="m", policy=1)
        # An empty policy on the policy action itself still returns the model to system default.
        self.store.change("policy", "codex", model="m", policy="")

    def test_pool_linked_home_or_parent_fails_closed(self):
        import shutil
        empty = self.root / "empty"
        empty.mkdir()
        cases = (("codex", ""), ("agy", ""), ("agy", ".gemini"), ("agy", ".gemini/antigravity-cli"))
        for number, (engine, part) in enumerate(cases):
            with self.subTest(engine=engine, part=part):
                key, home = ready(self.store, engine, name=f"Linked{number}")
                self.store.change("pool", engine, members=["default", key])
                self.store.change("policy", engine, model="m", policy="round_robin")
                self.store.select(engine, "m")  # The system default's turn; the account is next.
                before = self.store._read()["cursors"][engine]
                target = home / part if part else home
                shutil.rmtree(target)
                if os.name == "nt":
                    import _winapi
                    _winapi.CreateJunction(str(empty), str(target))
                else:
                    target.symlink_to(empty, target_is_directory=True)
                try:
                    for call in (lambda: self.store.select(engine, "m"),
                                 lambda: self.store.validate_selection(engine, "m"),
                                 lambda: self.store.change("pool", engine, members=["default"])):
                        with self.assertRaisesRegex(ValueError, "链接"):
                            call()
                    self.assertEqual(self.store._read()["cursors"][engine], before)
                finally:
                    # Every account's status is read on each change, so the link must go first.
                    os.unlink(target)
                doc = self.store._read()
                doc["pools"][engine], doc["policies"][engine] = [], {}
                doc["cursors"].pop(engine, None)
                self.store._save(doc)

    def test_pool_concurrent_selects_stay_balanced(self):
        for count in (2, 3):
            with self.subTest(count=count):
                self.store.index.unlink(missing_ok=True)
                keys = self.pooled(count=count)
                barrier = threading.Barrier(20)
                picks = []

                def pick():
                    barrier.wait()
                    picks.append(self.store.select("codex", "m").selected)

                threads = [threading.Thread(target=pick) for _ in range(20)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
                self.assertEqual(sorted(picks.count(k) for k in keys),
                                 sorted(20 // count + (i < 20 % count) for i in range(count)))
                # The rotation carries on exactly where the concurrent burst stopped.
                self.assertEqual(self.picks(count), keys[20 % count:] + keys[:20 % count])

    def test_pool_disabled_members_skipped_and_resumed(self):
        a, b, c = self.pooled(count=3)
        self.assertEqual(self.picks(1), [a])
        self.store.change("disable", "codex", account=b)
        self.assertEqual(self.picks(3), [c, a, c])
        pick = self.store.select("codex", "m")
        self.assertEqual((pick.selected, pick.pool_size, pick.eligible_count), (a, 3, 2))
        self.store.change("enable", "codex", account=b)
        self.assertEqual(self.picks(3), [b, c, a])
        # A paused member keeps its pool place while others are reordered.
        self.store.change("disable", "codex", account=b)
        self.store.change("pool", "codex", members=[c, b, a])
        self.assertEqual(self.store.view()["pools"]["codex"], [c, b, a])
        for key in (a, c):
            self.store.change("disable", "codex", account=key)
        for call in (lambda: self.store.select("codex", "m"),
                     lambda: self.store.validate_selection("codex", "m")):
            with self.assertRaisesRegex(ValueError, "轮询账号池当前没有可用账号"):
                call()
        self.assertEqual(self.store._read()["cursors"]["codex"]["last"], a)
        self.store.change("enable", "codex", account=c)
        self.assertEqual(self.picks(2), [c, c])
        # A disabled account may not newly join a pool.
        self.store.change("pool", "codex", members=[c])
        with self.assertRaisesRegex(ValueError, "已登录"):
            self.store.change("pool", "codex", members=[c, a])

    def test_pool_member_with_planted_link_fails_closed(self):
        a, b = self.pooled()
        path = _auth_path("codex", self.store.root / b)
        path.unlink()
        target = self.root / "elsewhere"
        target.mkdir()
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(path))
        else:
            path.symlink_to(target, target_is_directory=True)
        self.addCleanup(os.unlink, path)
        with self.assertRaisesRegex(ValueError, "链接"):
            self.store.select("codex", "m")
        with self.assertRaisesRegex(ValueError, "链接"):
            self.store.validate_selection("codex", "m")
        self.assertNotIn("codex", self.store._read()["cursors"])

    def test_pool_agy_effort_variants_share_base_policy(self):
        from session_manager import split_agy_model_id
        keys = [ready(self.store, "agy", name=f"G{i}")[0] for i in range(2)]
        self.store.change("pool", "agy", members=keys)
        self.store.change("policy", "agy", model="gemini-helium", policy="round_robin")
        bases = [split_agy_model_id(m)[0] for m in ("gemini-helium-low", "gemini-helium-high", "gemini-helium")]
        self.assertEqual(set(bases), {"gemini-helium"})
        self.assertEqual([self.store.select("agy", base).selected for base in bases], [keys[0], keys[1], keys[0]])
        self.assertEqual(self.store.select("codex", "gemini-helium").strategy, "default")

    def test_pool_request_key_restart_and_snapshot(self):
        a, b = self.pooled()
        first = self.store.select("codex", "m", request_key="req-1")
        self.assertEqual(self.store.select("codex", "m", request_key="req-1"), first)
        self.assertEqual(self.store._read()["cursors"]["codex"], {"index": 1, "last": a})
        self.assertEqual(self.store.select("codex", "m", request_key="req-2").selected, b)
        self.assertEqual(first.to_snapshot_routing(), {
            "strategy": "round_robin", "reason": "pool_round_robin", "rule_version": 1,
            "selected": a, "pool_size": 2, "eligible_count": 2})
        self.assertNotIn(str(self.store.root), repr(first.to_snapshot_routing()))
        # validate_selection and lookup never count.
        for _ in range(3):
            self.store.validate_selection("codex", "m")
            self.assertEqual(self.store.lookup("codex", "m"), "")
        self.assertEqual(self.store._read()["cursors"]["codex"]["last"], b)
        restarted = EngineAccounts(self.root, root=self.store.root)
        self.assertEqual([restarted.select("codex", "m").selected for _ in range(3)], [a, b, a])
        # A replayed request still reads the index first, so a corrupt one fails closed.
        good = self.store.index.read_bytes()
        self.store.index.write_text("{}", "utf-8")
        with self.assertRaisesRegex(ValueError, "未回退到系统账号"):
            self.store.select("codex", "m", request_key="req-1")
        self.store.index.write_bytes(good)
        self.assertEqual(self.store.select("codex", "m", request_key="req-1"), first)
        # The cache is keyed by engine and model too, and bounded: the oldest key is forgotten.
        self.assertEqual(self.store.select("codex", "other", request_key="req-1").strategy, "default")
        with patch("engine_accounts._RECENT_SELECTIONS", 2):
            k1, k2, k3 = (restarted.select("codex", "m", request_key=k).selected for k in ("x1", "x2", "x3"))
            self.assertEqual(len(restarted._recent_selections), 2)
            self.assertEqual(restarted.select("codex", "m", request_key="x3").selected, k3)
            self.assertEqual(restarted.select("codex", "m", request_key="x1").selected, k2)
            # A hit counts as recent use, so x3 outlives x1 when x4 pushes one key out.
            restarted.select("codex", "m", request_key="x3")
            restarted.select("codex", "m", request_key="x4")
            self.assertEqual(list(restarted._recent_selections), [("codex", "m", "x3"), ("codex", "m", "x4")])


class Scripted:
    """A deterministic rng stub: returns the queued draws in order."""

    def __init__(self, *draws):
        self.draws = list(draws)
        self.calls = 0

    def random(self):
        self.calls += 1
        return self.draws.pop(0)


class WeightedTests(StoreCase):
    """Member weights and the weighted_random rule."""

    def weighted(self, engine="codex", count=2, weights=None, rng=None):
        if rng is not None:
            self.store._rng = rng
        keys = [ready(self.store, engine, name=f"W{i}")[0] for i in range(count)]
        self.store.change("pool", engine, members=keys)
        for key, weight in zip(keys, weights or ()):
            self.store.change("weight", engine, member=key, weight=weight)
        self.store.change("policy", engine, model="m", policy="weighted_random")
        return keys

    def test_weighted_distribution_follows_weights(self):
        import random
        a, b = self.weighted(weights=(3, 1), rng=random.Random(20261219))
        picks = [self.store.select("codex", "m").selected for _ in range(4000)]
        share = picks.count(a) / len(picks)
        self.assertAlmostEqual(share, 0.75, delta=0.03)
        self.assertEqual(set(picks), {a, b})
        # Weighted draws never touch the round-robin cursor or write the index.
        self.assertNotIn("codex", self.store._read()["cursors"])

    def test_weighted_boundaries_are_deterministic(self):
        a, b = self.weighted(weights=(3, 1))
        # total 4: [0, 3) is a, [3, 4) is b; out-of-range stubs clamp to the ends.
        draws = (0.0, 0.7499, 0.75, 0.9999, 1.0, 1.5, -0.1)
        self.store._rng = Scripted(*draws)
        picks = [self.store.select("codex", "m") for _ in draws]
        self.assertEqual([p.selected for p in picks], [a, a, b, b, b, b, a])
        self.assertEqual(picks[0].to_snapshot_routing(), {
            "strategy": "weighted_random", "reason": "pool_weighted_random", "rule_version": 1,
            "selected": a, "pool_size": 2, "eligible_count": 2, "weight": 3, "total_weight": 4})
        self.assertEqual((picks[2].weight, picks[2].total_weight, picks[2].account_id), (1, 4, b))
        self.assertNotIn(str(self.store.root), repr(picks[0].to_snapshot_routing()))

    def test_zero_weight_skipped_only_by_weighted_random(self):
        a, b, c = self.weighted(count=3, weights=(1, 0, 2))
        self.store._rng = Scripted(0.0, 0.34, 0.99)
        picks = [self.store.select("codex", "m") for _ in range(3)]
        self.assertEqual([p.selected for p in picks], [a, c, c])
        self.assertEqual({(p.eligible_count, p.pool_size, p.total_weight) for p in picks}, {(2, 3, 3)})
        # Round-robin still rotates over the whole pool, zero weight included.
        self.store.change("policy", "codex", model="rr", policy="round_robin")
        self.assertEqual([self.store.select("codex", "rr").selected for _ in range(4)], [a, b, c, a])

    def test_single_positive_member_and_default_member(self):
        a, b = self.weighted(weights=(0, 5))
        self.store._rng = Scripted(0.0, 0.5, 0.999)
        for _ in range(3):
            pick = self.store.select("codex", "m")
            self.assertEqual((pick.selected, pick.weight, pick.total_weight, pick.eligible_count), (b, 5, 5, 1))
        self.store.change("pool", "codex", members=["default", a])
        self.assertEqual(self.store.view()["weights"]["codex"], {"default": 1, a: 0})
        self.store._rng = Scripted(0.3)
        pick = self.store.select("codex", "m")
        self.assertEqual((pick.account_id, pick.selected, pick.strategy), ("", "default", "weighted_random"))

    def test_all_zero_or_paused_fails_closed(self):
        a, b = self.weighted(weights=(2, 0))
        self.store.change("disable", "codex", account=a)
        for call in (lambda: self.store.select("codex", "m"), lambda: self.store.validate_selection("codex", "m")):
            with self.assertRaisesRegex(ValueError, "权重大于 0 的可用账号"):
                call()
        self.store.change("enable", "codex", account=a)
        self.store.change("weight", "codex", member=a, weight=0)
        rng = Scripted()
        self.store._rng = rng
        for call in (lambda: self.store.select("codex", "m"), lambda: self.store.validate_selection("codex", "m")):
            with self.assertRaisesRegex(ValueError, "权重大于 0 的可用账号"):
                call()
        self.assertEqual(rng.calls, 0)
        # A new weighted policy needs a positive usable member up front; round-robin does not.
        with self.assertRaisesRegex(ValueError, "权重大于 0"):
            self.store.change("policy", "codex", model="other", policy="weighted_random")
        self.store.change("policy", "codex", model="other", policy="round_robin")
        self.assertEqual(self.store.select("codex", "other").selected, a)

    def test_request_key_reuses_first_draw(self):
        a, b = self.weighted(weights=(1, 1))
        rng = Scripted(0.9, 0.1)
        self.store._rng = rng
        first = self.store.select("codex", "m", request_key="req-1")
        self.assertEqual(first.selected, b)
        for _ in range(3):
            self.assertEqual(self.store.select("codex", "m", request_key="req-1"), first)
        self.assertEqual(rng.calls, 1)
        self.assertEqual(self.store.select("codex", "m", request_key="req-2").selected, a)
        # validate_selection never draws or writes.
        before = self.store.index.read_bytes()
        for _ in range(3):
            self.store.validate_selection("codex", "m")
        self.assertEqual((rng.calls, self.store.index.read_bytes()), (2, before))
        # A replayed request still reads the index first.
        self.store.index.write_text("{}", "utf-8")
        with self.assertRaisesRegex(ValueError, "未回退到系统账号"):
            self.store.select("codex", "m", request_key="req-1")
        self.store.index.write_bytes(before)
        self.assertEqual(self.store.select("codex", "m", request_key="req-1"), first)

    def test_weight_action_validation_and_pruning(self):
        a, b = (ready(self.store, "codex", name=n)[0] for n in ("A", "B"))
        agy, _ = ready(self.store, "agy", name="G")
        self.store.change("pool", "codex", members=[a, b])
        self.assertEqual(self.store.view()["weights"], {"agy": {}, "codex": {a: 1, b: 1}})
        before = self.store.index.read_bytes()
        for kwargs in (dict(member=a, weight=True), dict(member=a, weight=False), dict(member=a, weight=1.0),
                       dict(member=a, weight=-1), dict(member=a, weight=101), dict(member=a, weight="3"),
                       dict(member=a, weight=None), dict(member=None, weight=3), dict(member=agy, weight=3),
                       dict(member="default", weight=3), dict(member="f" * 20, weight=3),
                       dict(member=a, weight=3, model="m"), dict(member=a, weight=3, account=a)):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.store.change("weight", "codex", **kwargs)
        # member and weight belong to the weight action only; members and policy never go with it.
        for action, kwargs in (("pool", dict(members=[a], member=a)), ("pool", dict(members=[a], weight=2)),
                               ("policy", dict(model="m", policy="round_robin", weight=2)),
                               ("bind", dict(model="m", account="", member=a)),
                               ("rename", dict(account=a, name="x", weight=0)),
                               ("weight", dict(member=a, weight=2, members=[a])),
                               ("weight", dict(member=a, weight=2, policy="round_robin"))):
            with self.subTest(action=action, kwargs=kwargs), self.assertRaisesRegex(ValueError, "参数无效"):
                self.store.change(action, "codex", **kwargs)
        self.assertEqual(self.store.index.read_bytes(), before)
        for weight in (0, 100, 7):
            view = self.store.change("weight", "codex", member=b, weight=weight)
            self.assertEqual(view["weights"]["codex"], {a: 1, b: weight})
        # Reordering keeps weights; removing a member prunes its weight; re-adding starts at 1.
        self.store.change("pool", "codex", members=[b, "default", a])
        self.assertEqual(self.store.view()["weights"]["codex"], {b: 7, "default": 1, a: 1})
        self.store.change("pool", "codex", members=[a])
        self.assertEqual(self.store._read()["weights"]["codex"], {})
        self.store.change("pool", "codex", members=[a, b])
        self.assertEqual(self.store.view()["weights"]["codex"], {a: 1, b: 1})

    def test_legacy_index_without_weights(self):
        a, b = self.weighted(weights=(4, 2))
        doc = json.loads(self.store.index.read_text("utf-8"))
        doc.pop("weights")
        self.store.index.write_text(json.dumps(doc), "utf-8")
        self.assertEqual(self.store.view()["weights"], {"agy": {}, "codex": {a: 1, b: 1}})
        self.store._rng = Scripted(0.49, 0.5)
        pick = self.store.select("codex", "m")
        self.assertEqual((pick.selected, pick.weight, pick.total_weight), (a, 1, 2))
        self.assertEqual(self.store.select("codex", "m").selected, b)
        # A legacy round-robin index with an engine missing from weights also loads.
        doc["weights"] = {"agy": {}}
        self.store.index.write_text(json.dumps(doc), "utf-8")
        self.assertEqual(self.store.view()["weights"]["codex"], {a: 1, b: 1})

    def test_corrupt_weights_fail_closed(self):
        a, b = self.weighted(weights=(2, 1))
        agy, _ = ready(self.store, "agy", name="G")
        good = json.loads(self.store.index.read_text("utf-8"))
        for value in (None, [], {"codex": None}, {"codex": []}, {"other": {}}, {"codex": {a: True}},
                      {"codex": {a: False}}, {"codex": {a: -1}}, {"codex": {a: 101}}, {"codex": {a: None}},
                      {"codex": {a: 1.0}}, {"codex": {a: "1"}}, {"codex": {"default": 1}},
                      {"codex": {"f" * 20: 1}}, {"codex": {agy: 1}}, {"agy": {agy: 1}}):
            with self.subTest(value=value):
                self.store.index.write_text(json.dumps({**good, "weights": value}), "utf-8")
                for call in (self.store.view, lambda: self.store.select("codex", "m"),
                             lambda: self.store.validate_selection("codex", "m"),
                             lambda: self.store.lookup("codex", "m"),
                             lambda: self.store.change("weight", "codex", member=a, weight=1)):
                    with self.assertRaisesRegex(ValueError, "未回退到系统账号"):
                        call()
        self.store.index.write_text(json.dumps(good), "utf-8")
        self.assertEqual(self.store.view()["weights"]["codex"], {a: 2, b: 1})

    def test_planted_link_fails_closed_even_on_zero_weight_member(self):
        a, b = self.weighted(weights=(1, 0))
        path = _auth_path("codex", self.store.root / b)
        path.unlink()
        target = self.root / "elsewhere"
        target.mkdir()
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(path))
        else:
            path.symlink_to(target, target_is_directory=True)
        self.addCleanup(os.unlink, path)
        rng = Scripted()
        self.store._rng = rng
        before = self.store.index.read_bytes()
        for call in (lambda: self.store.select("codex", "m", request_key="r"),
                     lambda: self.store.validate_selection("codex", "m"),
                     lambda: self.store.change("policy", "codex", model="n", policy="weighted_random")):
            with self.assertRaisesRegex(ValueError, "链接"):
                call()
        self.assertEqual((rng.calls, self.store.index.read_bytes()), (0, before))
        self.assertEqual(self.store._recent_selections, {})

    def test_change_builds_view_before_saving(self):
        a, b = self.weighted(weights=(1, 1))
        other, home = ready(self.store, "codex", name="Other")
        before = self.store.index.read_bytes()
        path = _auth_path("codex", home)
        path.unlink()
        target = self.root / "planted"
        target.mkdir()
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(path))
        else:
            path.symlink_to(target, target_is_directory=True)
        self.addCleanup(os.unlink, path)
        # None of these touch the tampered account, but each reply reads every account's status.
        for action, kwargs in (("weight", dict(member=a, weight=9)), ("rename", dict(account=a, name="Renamed")),
                               ("add", dict(name="Fresh")), ("bind", dict(model="x", account="")),
                               ("policy", dict(model="m", policy="")), ("disable", dict(account=b))):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "链接"):
                self.store.change(action, "codex", **kwargs)
            self.assertEqual(self.store.index.read_bytes(), before)

    def test_concurrent_weight_updates_and_draws(self):
        import random
        a, b = self.weighted(weights=(1, 1), rng=random.Random(7))
        barrier = threading.Barrier(16)
        picks, errors = [], []

        def draw():
            barrier.wait()
            try:
                for _ in range(10):
                    pick = self.store.select("codex", "m")
                    picks.append(pick)
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        def reweigh(weight):
            barrier.wait()
            try:
                for _ in range(10):
                    self.store.change("weight", "codex", member=b, weight=weight)
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=draw) for _ in range(12)]
        threads += [threading.Thread(target=reweigh, args=(w,)) for w in (0, 3, 0, 3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(picks), 120)
        # Every draw saw one consistent weight for b: 1 (initial), 0 or 3.
        for pick in picks:
            self.assertIn((pick.total_weight, pick.eligible_count), {(2, 2), (1, 1), (4, 2)})
            self.assertEqual(pick.weight, {a: 1, b: pick.total_weight - 1}[pick.selected])
        self.assertIn(self.store.view()["weights"]["codex"][b], (0, 3))
        self.assertNotIn("codex", self.store._read()["cursors"])

    def test_default_rng_is_system_random(self):
        import random
        self.assertIsInstance(EngineAccounts(self.root, root=self.store.root)._rng, random.SystemRandom)
        rng = random.Random(1)
        self.assertIs(EngineAccounts(self.root, root=self.store.root, rng=rng)._rng, rng)
