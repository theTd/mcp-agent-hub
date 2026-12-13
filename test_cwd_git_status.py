import asyncio
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import cwd_git_status


class CwdGitStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_repo_and_non_repo(self):
        with tempfile.TemporaryDirectory() as root:
            repo = Path(root) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            result = await cwd_git_status.collect_git_status([str(repo), str(Path(root) / "missing")])
        self.assertTrue(result[str(repo)]["ok"])
        self.assertFalse(result[str(Path(root) / "missing")]["ok"])

    async def test_repository_after_more_than_five_non_repo_folders(self):
        with tempfile.TemporaryDirectory() as root:
            for i in range(7):
                (Path(root) / f"empty{i}").mkdir()
            repo = Path(root) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            result = await cwd_git_status.collect_git_status([root])
        self.assertEqual(result[root]["repositories"][0]["cwd"], str(repo))

    async def test_timeout_is_reported(self):
        with patch.object(cwd_git_status, "_run_git", new=AsyncMock(side_effect=asyncio.TimeoutError)):
            result = await cwd_git_status.collect_git_status(["C:/slow"])
        self.assertIn("timed out", result["C:/slow"]["error"])

    async def test_windows_child_has_no_window_and_prompt_disabled(self):
        class Proc:
            returncode = 0
            async def communicate(self):
                return b"", b""
        with patch.object(cwd_git_status.os, "name", "nt"), patch.object(cwd_git_status.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True), patch.object(cwd_git_status.asyncio, "create_subprocess_exec", new=AsyncMock(return_value=Proc())) as launch:
            await cwd_git_status._run_git("C:/repo", "status")
        kwargs = launch.call_args.kwargs
        self.assertEqual(kwargs["creationflags"], 0x08000000)
        self.assertEqual(kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")

    async def test_child_scan_is_threaded_and_bounded(self):
        with patch.object(cwd_git_status, "_run_git", new=AsyncMock(return_value=(128, "fatal: not a git repository"))):
            with patch.object(cwd_git_status.asyncio, "to_thread", new=AsyncMock(return_value=[])) as threaded:
                await cwd_git_status._status("C:/cwd")
        threaded.assert_awaited_once()


class GitIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_primary_linked_external_and_bare_repositories(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            primary, linked = root / "primary", root / "feature-checkout"
            nested = primary / ".worktrees" / "feat-a"
            bare_checkout = root / "bare-checkout"
            external, external_git = root / "external-checkout", root / "external-name.git"
            bare = root / "bare.git"

            def git(*args):
                subprocess.run(["git", *map(str, args)], check=True, capture_output=True)

            git("init", primary)
            git("-C", primary, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                "commit", "--allow-empty", "--no-gpg-sign", "-m", "Initial")
            git("-C", primary, "worktree", "add", "--detach", linked)
            git("init", "--separate-git-dir", external_git, external)
            git("-C", primary, "worktree", "add", "--detach", nested)
            git("clone", "--bare", primary, bare)
            git("-C", bare, "worktree", "add", "--detach", bare_checkout)
            subdir = primary / "nested"
            subdir.mkdir()
            with patch.dict(os.environ, {key: str(bare) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")}):
                for cwd, checkout, worktree, label, project in (
                    (subdir, primary, None, "primary", primary),
                    (nested, nested, "feat-a", "primary", primary),
                    (linked, linked, "feature-checkout", "primary", primary),
                    (bare_checkout, bare_checkout, "bare-checkout", "bare", bare),
                    (external, external, None, "external-name", external_git),
                ):
                    with self.subTest(cwd=cwd):
                        identity = await cwd_git_status._git_identity(str(cwd))
                        git_root, name, repo = identity
                        self.assertEqual(identity, (git_root, worktree, label))
                        self.assertEqual(identity.project_root, str(project))
                        self.assertEqual(Path(git_root), checkout)
                        self.assertEqual((name, repo), (worktree, label))
                for cwd in (root, bare, root / "missing"):
                    self.assertEqual(await cwd_git_status._git_identity(str(cwd)), cwd_git_status.NO_GIT_IDENTITY)

    async def test_malformed_output_and_missing_git_are_negative(self):
        for result in ((0, "relative\npaths\nonly\n"), (0, ""), FileNotFoundError("git")):
            with patch.object(cwd_git_status, "_run_git", side_effect=[result]):
                self.assertEqual(await cwd_git_status._git_identity("missing"), cwd_git_status.NO_GIT_IDENTITY)

    async def test_timeout_kills_and_reaps_process(self):
        killed, reaped = asyncio.Event(), asyncio.Event()

        async def communicate():
            await killed.wait()
            reaped.set()
            return b"", None

        proc = Mock(communicate=AsyncMock(side_effect=communicate), kill=Mock(side_effect=killed.set))
        with patch.object(cwd_git_status.asyncio, "create_subprocess_exec", new=AsyncMock(return_value=proc)) as spawn:
            with self.assertRaises(asyncio.TimeoutError):
                await cwd_git_status._git_identity("a")
        self.assertEqual(spawn.call_args.args, ("git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C",
                                               "a", "rev-parse", "--path-format=absolute", "--show-toplevel",
                                               "--git-dir", "--git-common-dir"))
        proc.kill.assert_called_once_with()
        proc.communicate.assert_awaited_once()
        self.assertTrue(reaped.is_set())

    async def test_shutdown_reaps_a_process_whose_start_is_in_flight(self):
        starting, release = asyncio.Event(), asyncio.Event()
        proc = Mock(communicate=AsyncMock(return_value=(b"", None)))

        async def spawn(*args, **kwargs):
            starting.set()
            await release.wait()
            return proc

        cache = cwd_git_status.GitIdentityCache(os.curdir)
        cache.start()
        self.addAsyncCleanup(cache.stop)
        with patch.object(cwd_git_status.asyncio, "create_subprocess_exec", side_effect=spawn):
            cache.lookup("startup")
            await asyncio.wait_for(starting.wait(), 1)
            stopping = asyncio.create_task(cache.stop())
            await asyncio.sleep(0)
            release.set()
            await asyncio.wait_for(stopping, 1)
        proc.kill.assert_called_once_with()
        proc.communicate.assert_awaited_once()
        self.assertFalse(cache._pending)
        self.assertFalse(cache._workers)


class GitIdentityCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cache = cwd_git_status.GitIdentityCache(os.curdir)
        self.cache.start()
        self.addAsyncCleanup(self.cache.stop)
        self.empty = cwd_git_status.NO_GIT_IDENTITY

    async def test_thirty_cold_keys_are_fifo_and_lexical_equivalents_deduplicate(self):
        keys = [f"repo{i}" for i in range(30)]
        with patch.object(cwd_git_status, "_git_identity", return_value=self.empty) as probe:
            path = Mock(wraps=os.path)
            for name in ("exists", "realpath", "abspath"):
                getattr(path, name).side_effect = AssertionError(f"path lookup: {name}")
            with patch.object(cwd_git_status, "os", Mock(path=path, stat=Mock(side_effect=AssertionError("stat")))):
                for key in keys:
                    self.assertEqual(self.cache.lookup(key), self.empty)
                duplicates = ["unused/../repo0", os.path.join(self.cache._base_dir, "repo0", ".")]
                if os.name == "nt":
                    duplicates.append(self.cache._base_dir.upper().replace("\\", "/") + "/REPO0")
                for duplicate in duplicates:
                    self.assertEqual(self.cache.lookup(duplicate), self.empty)
                probe.assert_not_called()
            await self.cache._queue.join()
        self.assertEqual([os.path.basename(call.args[0]) for call in probe.await_args_list], keys)

    async def test_two_workers_sixty_four_waiting_and_saturated_admission_retries(self):
        release, busy = asyncio.Event(), asyncio.Event()
        active = 0

        async def probe(key):
            nonlocal active
            active += 1
            if active == 2:
                busy.set()
            try:
                await release.wait()
                return self.empty
            finally:
                active -= 1

        with patch.object(cwd_git_status, "_git_identity", side_effect=probe) as lookup:
            self.cache.lookup("a")
            self.cache.lookup("b")
            await asyncio.wait_for(busy.wait(), 1)
            self.cache.lookup("a")
            for i in range(64):
                self.cache.lookup(f"wait{i}")
            self.cache.lookup("overflow")
            self.assertEqual(self.cache._queue.qsize(), 64)
            self.assertEqual(len(self.cache._pending), 66)
            self.assertEqual(lookup.await_count, 2)
            release.set()
            await self.cache._queue.join()
            self.assertEqual(lookup.await_count, 66)
            self.assertFalse(self.cache._pending)
            self.cache.lookup("overflow")
            await self.cache._queue.join()
            self.assertEqual(lookup.await_count, 67)

    async def test_lru_evicts_the_least_recently_used_of_512_entries(self):
        with patch.object(cwd_git_status, "_git_identity", return_value=self.empty) as probe:
            for start in range(0, 512, 64):
                for index in range(start, start + 64):
                    self.cache.lookup(f"repo{index}")
                await self.cache._queue.join()
            self.cache.lookup("repo0")
            self.cache.lookup("repo512")
            await self.cache._queue.join()
            self.assertEqual(len(self.cache._cache), 512)
            self.cache.lookup("repo0")
            self.cache.lookup("repo1")
            await self.cache._queue.join()
        self.assertEqual(probe.await_count, 514)
        self.assertEqual(os.path.basename(probe.await_args.args[0]), "repo1")

    async def test_expiry_completion_time_stale_refresh_and_negative_ttl(self):
        now = 0.0
        identity = ("root", None, "repo")
        refresh = asyncio.Event()

        async def positive(_key):
            nonlocal now
            now = 10.0
            return identity

        async def negative(_key):
            await refresh.wait()
            return self.empty

        with patch.object(cwd_git_status, "time", Mock(monotonic=lambda: now)), \
             patch.object(cwd_git_status, "_git_identity", side_effect=positive) as probe:
            self.assertEqual(self.cache.lookup("repo"), self.empty)
            await self.cache._queue.join()
            now = 34.9
            self.assertEqual(self.cache.lookup("repo"), identity)
            self.assertEqual(probe.await_count, 1)
            probe.side_effect = negative
            now = 35.0
            self.assertEqual(self.cache.lookup("repo"), identity)
            now = 94.9
            self.assertEqual(self.cache.lookup("repo"), identity)
            now = 95.0
            self.assertEqual(self.cache.lookup("repo"), self.empty)
            refresh.set()
            await self.cache._queue.join()
            self.assertEqual(probe.await_count, 2)
            now = 109.9
            self.assertEqual(self.cache.lookup("repo"), self.empty)
            self.assertEqual(self.cache._queue.qsize(), 0)
            now = 110.0
            self.assertEqual(self.cache.lookup("repo"), self.empty)
            await self.cache._queue.join()
            self.assertEqual(probe.await_count, 3)

    async def test_refresh_timeout_keeps_a_stale_checkout_until_a_confirmed_negative(self):
        now = 0.0
        identity = ("root", None, "repo")
        with patch.object(cwd_git_status, "time", Mock(monotonic=lambda: now)), \
             patch.object(cwd_git_status, "_git_identity", side_effect=[identity, asyncio.TimeoutError, self.empty]):
            self.cache.lookup("repo")
            await self.cache._queue.join()
            now = 25.0
            self.assertEqual(self.cache.lookup("repo"), identity)
            await self.cache._queue.join()
            # The timeout backs the cwd off for 5s, so this poll is served from the stale entry.
            self.assertEqual(self.cache.lookup("repo"), identity)
            self.assertEqual(self.cache._queue.qsize(), 0)
            await self.cache._queue.join()
            now = 30.0
            self.assertEqual(self.cache.lookup("repo"), identity)
            await self.cache._queue.join()
            self.assertEqual(self.cache.lookup("repo"), self.empty)

    async def test_probe_timeout_backs_off_before_retrying_the_same_cwd(self):
        now = 0.0
        identity = ("root", None, "repo")
        with patch.object(cwd_git_status, "time", Mock(monotonic=lambda: now)), \
             patch.object(cwd_git_status, "_git_identity", side_effect=[identity, asyncio.TimeoutError, self.empty]) as probe:
            self.cache.lookup("slow")
            await self.cache._queue.join()
            now = 25.0
            self.assertEqual(self.cache.lookup("slow"), identity)
            await self.cache._queue.join()
            self.assertEqual(probe.await_count, 2)
            for offset in (25.1, 27.5, 29.9):
                now = offset
                self.assertEqual(self.cache.lookup("slow"), identity)
                self.assertEqual(self.cache._queue.qsize(), 0)
                await self.cache._queue.join()
            self.assertEqual(probe.await_count, 2)
            now = 30.0
            self.cache.lookup("slow")
            await self.cache._queue.join()
            self.assertEqual(probe.await_count, 3)

    async def test_a_cold_timeout_keeps_the_five_second_backoff_instead_of_a_negative_cache(self):
        """A cold cwd that times out must retry 5 s later, not hide behind the 15 s negative TTL."""
        now = 0.0
        identity = ("root", None, "repo")
        key = os.path.normcase(os.path.join(self.cache._base_dir, "cold"))
        with patch.object(cwd_git_status, "time", Mock(monotonic=lambda: now)), \
             patch.object(cwd_git_status, "_git_identity",
                          side_effect=[asyncio.TimeoutError, asyncio.TimeoutError, identity]) as probe:
            self.assertEqual(self.cache.lookup("cold"), self.empty)
            await self.cache._queue.join()
            # The timeout is a backoff, not an answer: nothing is cached and the row stays null.
            self.assertEqual(probe.await_count, 1)
            self.assertNotIn(key, self.cache._cache)
            self.assertEqual(self.cache._next_attempt[key], 5.0)
            for offset in (0.0, 4.9):
                now = offset
                self.assertEqual(self.cache.lookup("cold"), self.empty)
                self.assertEqual(self.cache._queue.qsize(), 0)  # Suppressed, not cached.
                await self.cache._queue.join()
            self.assertEqual(probe.await_count, 1)
            now = 5.0  # Five seconds after the timeout, not fifteen.
            self.assertEqual(self.cache.lookup("cold"), self.empty)
            await self.cache._queue.join()
            self.assertEqual(probe.await_count, 2)
            self.assertEqual(self.cache._next_attempt[key], 10.0)
            now = 10.0  # A definitive answer caches normally and clears the backoff.
            self.assertEqual(self.cache.lookup("cold"), self.empty)
            await self.cache._queue.join()
            self.assertEqual(probe.await_count, 3)
            self.assertNotIn(key, self.cache._next_attempt)
            self.assertEqual(self.cache._cache[key][0], identity)
            self.assertEqual(self.cache.lookup("cold"), identity)

    async def test_probe_uses_the_callers_casing_and_only_the_key_is_folded(self):
        base = os.path.join(os.getcwd(), "MixedCase", "Repo")
        cache = cwd_git_status.GitIdentityCache(base)
        cache.start()
        self.addAsyncCleanup(cache.stop)
        with patch.object(cwd_git_status, "_git_identity", return_value=self.empty) as probe:
            cache.lookup("Sub")
            await cache._queue.join()
            self.assertEqual(probe.await_args.args[0], os.path.join(base, "Sub"))
            if os.name == "nt":
                # A differently cased spelling of the same directory is the same cache entry.
                cache.lookup("sub")
                await cache._queue.join()
                self.assertEqual(probe.await_count, 1)
                self.assertIn(os.path.normcase(os.path.join(base, "Sub")), cache._cache)

    async def test_windows_drive_relative_cwd_is_never_rebased_onto_the_base(self):
        with patch.object(cwd_git_status, "_git_identity", return_value=self.empty) as probe:
            with patch.object(cwd_git_status.os.path, "splitdrive", return_value=("E:", "foo")):
                self.assertEqual(self.cache.lookup("E:foo"), self.empty)
            if os.name == "nt":
                self.assertEqual(self.cache.lookup("E:foo"), self.empty)
        probe.assert_not_called()
        self.assertEqual(self.cache._queue.qsize(), 0)

    async def test_worker_survives_an_unexpected_probe_error(self):
        with patch.object(cwd_git_status.logger, "exception") as logged, \
             patch.object(cwd_git_status, "_git_identity", side_effect=[RuntimeError("boom"), self.empty]) as probe:
            self.cache.lookup("a")
            self.cache.lookup("b")
            await self.cache._queue.join()
        self.assertEqual(probe.await_count, 2)
        self.assertTrue(logged.called)
        for name in ("a", "b"):
            self.assertEqual(self.cache._cache[os.path.normcase(os.path.join(self.cache._base_dir, name))][0], self.empty)
        self.assertFalse(self.cache._pending)
        self.assertEqual([worker.done() for worker in self.cache._workers], [False, False])

    async def test_start_twice_keeps_the_live_worker_pair_on_the_live_queue(self):
        cache = cwd_git_status.GitIdentityCache(os.curdir)
        cache.start()
        self.addAsyncCleanup(cache.stop)
        queue, workers = cache._queue, list(cache._workers)
        cache.start()
        self.assertIs(cache._queue, queue)
        self.assertEqual(cache._workers, workers)
        with patch.object(cwd_git_status, "_git_identity", return_value=self.empty) as probe:
            cache.lookup("repo")
            await cache._queue.join()
        self.assertEqual(probe.await_count, 1)
        self.assertFalse(cache._pending)

