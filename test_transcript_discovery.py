"""P0 regression tests: transcript discovery is bounded-depth and runs off the event loop.

The Kimi / Claude / Codex watchers used to call `Path.rglob()` on the asyncio event loop
(~/.kimi-code/sessions holds thousands of nested dirs), freezing the whole hub for seconds per
poll.  These tests pin down the bounded layouts that are still discovered and prove the scan
helpers never descend into the deep unrelated subtrees.
"""
import asyncio
import contextlib
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import session_manager
from session_manager import HubSessionManager


def make_wire(session_dir: Path) -> Path:
    wire = session_dir / "agents" / "main" / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    wire.touch()
    return wire


def make_file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


def make_transcript(root: Path, relative: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


def spawned_session(anchor: float) -> SimpleNamespace:
    return SimpleNamespace(spawned_at=anchor, created_at=anchor)


class RecordingScandir:
    """Records every folder `os.scandir` is pointed at while delegating to the real one."""

    def __init__(self):
        self.visited = []
        self._real = os.scandir

    def __call__(self, path="."):
        self.visited.append(Path(path))
        return self._real(path)


@contextlib.contextmanager
def recording_scandir():
    recorder = RecordingScandir()
    with patch.object(session_manager.os, "scandir", side_effect=recorder):
        yield recorder


class KimiTranscriptDiscoveryTests(unittest.TestCase):
    def test_finds_flat_and_workdir_sessions_started_after_the_spawn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_wire(root / "wd__project" / "session_old")
            make_wire(root / "session_old_flat")
            time.sleep(0.05)
            session = spawned_session(time.time())
            time.sleep(0.05)
            nested = make_wire(root / "wd__project" / "session_new")
            flat = make_wire(root / "session_flat")
            # None of these may ever be returned: hidden dot dirs, hidden session dirs, active
            # session payload subdirs, and deeper decoys below a workdir.
            make_wire(root / ".index-cache" / "session_hidden")
            make_wire(root / "wd__project" / ".hidden_session")
            make_wire(root / "wd__project" / "nested" / "session_deep")
            make_wire(root / "wd__project" / "session_new" / "agents" / "sub1" / "sub2" / "session_x")
            make_wire(root / "session_new" / "notify" / "decoy")
            (root / "stray.jsonl").touch()

            found = HubSessionManager._kimi_new_transcripts(session, root)

            self.assertEqual(sorted(found), sorted([nested, flat]))

    def test_scan_never_descends_into_the_payload_subtrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            time.sleep(0.05)
            session = spawned_session(time.time())
            time.sleep(0.05)
            session_dir = root / "wd__project" / "session_new"
            wire = make_wire(session_dir)
            for nested in ("agents/sub1/sub2", "blobs", "tool-results", "file-history",
                           "logs", "notify", "media", "presence"):
                make_file(session_dir / nested / "wire.jsonl")

            with recording_scandir() as recorder:
                found = HubSessionManager._kimi_new_transcripts(session, root)

            self.assertEqual(found, [wire])
            visited = recorder.visited
            self.assertIn(root, visited)
            self.assertIn(root / "wd__project", visited)
            forbidden = {"agents", "sub1", "sub2", "blobs", "tool-results", "file-history",
                         "logs", "notify", "media", "presence"}
            for path in visited:
                self.assertFalse(forbidden.intersection(path.parts), path)

    def test_missing_root_finds_nothing(self):
        session = spawned_session(0.0)
        self.assertEqual(HubSessionManager._kimi_new_transcripts(session, Path("Z:/no-such-kimi-root")), [])


class KimiExactTranscriptTests(unittest.TestCase):
    def test_exact_match_probes_only_flat_and_one_workdir_level(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flat = make_wire(root / "session_flat")
            nested = make_wire(root / "wd__project" / "session_nested")
            make_wire(root / "wd__project" / "deeper" / "session_deep")

            self.assertEqual(HubSessionManager._kimi_exact_transcript(root, "session_flat"), flat)
            self.assertEqual(HubSessionManager._kimi_exact_transcript(root, "session_nested"), nested)
            self.assertIsNone(HubSessionManager._kimi_exact_transcript(root, "session_deep"))
            self.assertIsNone(HubSessionManager._kimi_exact_transcript(root, "session_missing"))
            self.assertIsNone(HubSessionManager._kimi_exact_transcript(root / "absent", "session_flat"))
            for bad in ("", "  ", ".", "..", "../session_flat", "wd/session_flat", "wd\\session_flat"):
                self.assertIsNone(HubSessionManager._kimi_exact_transcript(root, bad), bad)


class ClaudeTranscriptDiscoveryTests(unittest.TestCase):
    def test_finds_flat_and_project_transcripts_started_after_the_spawn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_transcript(root, "-old-project/old-uuid.jsonl")
            time.sleep(0.05)
            session = spawned_session(time.time())
            time.sleep(0.05)
            project = make_transcript(root, "-new-project/new-uuid.jsonl")
            flat = make_transcript(root, "flat-uuid.jsonl")
            # Hidden project dirs, non-jsonl siblings and nested subagent/tool-result trees.
            make_transcript(root, ".hidden-project/hidden-uuid.jsonl")
            make_transcript(root, "-new-project/subagents/agent-uuid.jsonl")
            make_transcript(root, "-new-project/tool-results/tool-uuid.jsonl")
            make_transcript(root, "-new-project/nested/deeper/deep-uuid.jsonl")
            (root / "-new-project" / "notes.txt").touch()

            found = HubSessionManager._claude_new_transcripts(session, root)

            self.assertEqual(sorted(found), sorted([project, flat]))

    def test_scan_never_descends_into_project_subdirectories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            time.sleep(0.05)
            session = spawned_session(time.time())
            time.sleep(0.05)
            transcript = make_transcript(root, "-project/transcript-uuid.jsonl")
            for nested in ("subagents", "tool-results", "nested/deeper", ".cache"):
                make_transcript(root, f"-project/{nested}/decoy-uuid.jsonl")

            with recording_scandir() as recorder:
                found = HubSessionManager._claude_new_transcripts(session, root)

            self.assertEqual(found, [transcript])
            self.assertIn(root, recorder.visited)
            self.assertIn(root / "-project", recorder.visited)
            forbidden = {"subagents", "tool-results", "nested", "deeper", ".cache"}
            for path in recorder.visited:
                self.assertFalse(forbidden.intersection(path.parts), path)

    def test_missing_root_finds_nothing(self):
        session = spawned_session(0.0)
        self.assertEqual(HubSessionManager._claude_new_transcripts(session, Path("Z:/no-such-claude-root")), [])


class ClaudeExactTranscriptTests(unittest.TestCase):
    def test_exact_match_checks_root_and_one_project_level(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flat = make_transcript(root, "flat-uuid.jsonl")
            project = make_transcript(root, "-project/project-uuid.jsonl")
            make_transcript(root, "-project/subagents/deep-uuid.jsonl")

            self.assertEqual(HubSessionManager._claude_exact_transcript(root, "flat-uuid"), flat)
            self.assertEqual(HubSessionManager._claude_exact_transcript(root, "project-uuid"), project)
            self.assertIsNone(HubSessionManager._claude_exact_transcript(root, "deep-uuid"))
            self.assertIsNone(HubSessionManager._claude_exact_transcript(root, "missing-uuid"))
            self.assertIsNone(HubSessionManager._claude_exact_transcript(root / "absent", "flat-uuid"))
            for bad in ("", "  ", ".", "..", "../flat-uuid", "-project/flat-uuid", "-project\\flat-uuid"):
                self.assertIsNone(HubSessionManager._claude_exact_transcript(root, bad), bad)


class CodexBoundedRolloutTests(unittest.TestCase):
    def test_bounded_scan_checks_root_and_three_folder_levels_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flat = make_file(root / "rollout-flat.jsonl")
            dated = make_file(root / "2026" / "12" / "24" / "rollout-dated.jsonl")
            level_three = make_file(root / "a" / "b" / "c" / "rollout-level-three.jsonl")
            make_file(root / "a" / "b" / "c" / "d" / "rollout-too-deep.jsonl")
            make_file(root / ".hidden" / "rollout-hidden.jsonl")
            make_file(root / "2026" / "12" / "24" / "notes.jsonl")

            found = HubSessionManager._codex_bounded_rollouts(root)

            self.assertEqual(sorted(found), sorted([flat, dated, level_three]))

    def test_bounded_scan_of_missing_root_is_empty(self):
        self.assertEqual(HubSessionManager._codex_bounded_rollouts(Path("Z:/no-such-codex-root")), [])


class CodexNewRolloutTests(unittest.TestCase):
    def test_uses_the_dated_spawn_folders_when_they_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            time.sleep(0.05)
            session = spawned_session(time.time())
            time.sleep(0.05)
            now = time.localtime()
            day_folder = root / time.strftime("%Y", now) / time.strftime("%m", now) / time.strftime("%d", now)
            today = make_file(day_folder / "rollout-today.jsonl")
            other_day = make_file(root / "1999" / "01" / "01" / "rollout-other.jsonl")
            # A newer rollout straight in the root is ignored once a dated folder exists: the
            # dated spawn folders are the only place Codex resumes can write.
            make_file(root / "rollout-flat.jsonl")

            found = HubSessionManager._codex_new_rollouts(session, root)

            self.assertEqual(found, [today])
            self.assertNotIn(other_day, found)
            self.assertEqual(HubSessionManager._codex_new_rollouts(session, root, str(today)), [])

    def test_falls_back_to_the_bounded_scan_without_dated_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = make_file(root / "rollout-old.jsonl")
            time.sleep(0.05)
            session = spawned_session(time.time())
            time.sleep(0.05)
            flat = make_file(root / "rollout-flat.jsonl")
            deep_decoy = make_file(root / "x" / "y" / "z" / "w" / "rollout-deep.jsonl")

            found = HubSessionManager._codex_new_rollouts(session, root)

            self.assertEqual(found, [flat])
            self.assertNotIn(old, found)
            self.assertNotIn(deep_decoy, found)
            self.assertEqual(
                HubSessionManager._codex_new_rollouts(session, root, str(flat)), []
            )


@contextlib.contextmanager
def recording_to_thread():
    """Records (callee name, worker thread id) for every `asyncio.to_thread` call made inside."""
    calls = []
    real_to_thread = asyncio.to_thread

    async def recording(func, /, *args, **kwargs):
        def run():
            calls.append((getattr(func, "__name__", type(func).__name__), threading.get_ident()))
            return func(*args, **kwargs)

        return await real_to_thread(run)

    with patch.object(session_manager.asyncio, "to_thread", side_effect=recording):
        yield calls


class _FakeWatcherHub:
    """The minimal hub surface the watcher loops need before they hand off to the tail loop."""

    _transcript_scan_interval = staticmethod(lambda elapsed: 0.0)

    def __init__(self):
        self.polls = 0
        self.claimed = False
        self.claim_calls = []

    def _transcript_watch_alive(self, session):
        self.polls += 1
        return not self.claimed and self.polls < 50

    async def _claim_transcript(self, session, path):
        self.claim_calls.append(path)
        self.claimed = True
        session.transcript_path = path
        return True

    async def _claim_conversation(self, session, candidates, levels_up=0):
        if candidates:
            self.claimed = True
            session.transcript_path = candidates[0]
            return candidates[0]
        return None

    async def persist_session(self, session):
        return None


class _FakeKimiWatcherHub(_FakeWatcherHub):
    _kimi_exact_transcript = HubSessionManager._kimi_exact_transcript
    _kimi_new_transcripts = HubSessionManager._kimi_new_transcripts
    _watch_kimi_session = HubSessionManager._watch_kimi_session

    def __init__(self, screen_text=""):
        super().__init__()
        self.screen_text = screen_text
        self.levels_up = None

    async def _claim_conversation(self, session, candidates, levels_up=0):
        self.levels_up = levels_up
        return await super()._claim_conversation(session, candidates, levels_up=levels_up)


class _FakeClaudeWatcherHub(_FakeWatcherHub):
    _claude_exact_transcript = HubSessionManager._claude_exact_transcript
    _claude_new_transcripts = HubSessionManager._claude_new_transcripts
    _watch_claude_session = HubSessionManager._watch_claude_session


class _FakeCodexWatcherHub(_FakeWatcherHub):
    _codex_new_rollouts = HubSessionManager._codex_new_rollouts
    _watch_codex_rollout = HubSessionManager._watch_codex_rollout


class WatcherDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_kimi_watcher_scans_candidates_in_a_worker_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            time.sleep(0.05)
            anchor = time.time()
            time.sleep(0.05)
            wire = make_wire(root / "wd__project" / "session_new")
            session = spawned_session(anchor)
            session.session_id = "hub-kimi-1"
            session.engine = "kimi"
            session.resume_attach = False
            session.conversation_ref = {}
            session.transcript_path = None
            session._kimi_wire_interaction_offset = 0
            session.read_screen = lambda max_lines=35: SimpleNamespace(text="")
            hub = _FakeKimiWatcherHub()
            main_thread = threading.get_ident()

            with recording_to_thread() as calls:
                await hub._watch_kimi_session(session, root)

            self.assertEqual(session.transcript_path, wire)
            self.assertEqual(hub.levels_up, 2)
            dispatched = dict(calls)
            self.assertIn("_kimi_new_transcripts", dispatched)
            self.assertNotEqual(dispatched["_kimi_new_transcripts"], main_thread)

    async def test_kimi_watcher_resolves_the_banner_session_in_a_worker_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sid = "session_0123456789abcdef01234567"
            wire = make_wire(root / "wd__project" / sid)
            session = spawned_session(time.time())
            session.session_id = "hub-kimi-2"
            session.engine = "kimi"
            session.resume_attach = False
            session.conversation_ref = {}
            session.transcript_path = None
            session._kimi_wire_interaction_offset = 0
            session.read_screen = lambda max_lines=35: SimpleNamespace(text=f"Session: {sid}\n")
            hub = _FakeKimiWatcherHub(screen_text=f"Session: {sid}\n")
            main_thread = threading.get_ident()

            with recording_to_thread() as calls:
                await hub._watch_kimi_session(session, root)

            self.assertEqual(session.transcript_path, wire)
            dispatched = dict(calls)
            self.assertIn("_kimi_exact_transcript", dispatched)
            self.assertNotEqual(dispatched["_kimi_exact_transcript"], main_thread)

    async def test_claude_watcher_scans_candidates_in_a_worker_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            time.sleep(0.05)
            anchor = time.time()
            time.sleep(0.05)
            transcript = make_transcript(root, "-project/new-uuid.jsonl")
            session = spawned_session(anchor)
            session.session_id = "hub-claude-1"
            session.engine = "claude"
            session.resume_attach = False
            session.conversation_ref = {}
            hub = _FakeClaudeWatcherHub()
            main_thread = threading.get_ident()

            with recording_to_thread() as calls:
                await hub._watch_claude_session(session, root)

            self.assertEqual(session.transcript_path, transcript)
            dispatched = dict(calls)
            self.assertIn("_claude_new_transcripts", dispatched)
            self.assertNotEqual(dispatched["_claude_new_transcripts"], main_thread)

    async def test_claude_watcher_resolves_the_expected_uuid_in_a_worker_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transcript = make_transcript(root, "-project/expected-uuid.jsonl")
            session = spawned_session(time.time())
            session.session_id = "hub-claude-2"
            session.engine = "claude"
            session.resume_attach = False
            session.conversation_ref = {"session_id": "expected-uuid"}
            hub = _FakeClaudeWatcherHub()
            main_thread = threading.get_ident()

            with recording_to_thread() as calls:
                await hub._watch_claude_session(session, root)

            self.assertEqual(session.transcript_path, transcript)
            dispatched = dict(calls)
            self.assertIn("_claude_exact_transcript", dispatched)
            self.assertNotEqual(dispatched["_claude_exact_transcript"], main_thread)

    async def test_codex_watcher_scans_rollouts_in_a_worker_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            time.sleep(0.05)
            anchor = time.time()
            time.sleep(0.05)
            now = time.localtime()
            day_folder = root / time.strftime("%Y", now) / time.strftime("%m", now) / time.strftime("%d", now)
            rollout = make_file(day_folder / "rollout-today.jsonl")
            session = spawned_session(anchor)
            session.session_id = "hub-codex-1"
            session.engine = "codex"
            session.conversation_ref = {}
            session.resume_attach = False
            session.codex_thread_id = ""
            session.transcript_path = None
            hub = _FakeCodexWatcherHub()
            main_thread = threading.get_ident()

            with recording_to_thread() as calls:
                await hub._watch_codex_rollout(session, root)

            self.assertEqual(session.transcript_path, rollout)
            dispatched = dict(calls)
            self.assertIn("_codex_new_rollouts", dispatched)
            self.assertNotEqual(dispatched["_codex_new_rollouts"], main_thread)

    async def test_codex_resume_and_upgrade_stat_rollouts_in_a_worker_thread(self):
        import json as _json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = time.localtime()
            day_folder = root / time.strftime("%Y", now) / time.strftime("%m", now) / time.strftime("%d", now)
            current = make_file(day_folder / "rollout-old.jsonl")
            time.sleep(0.05)
            anchor = time.time()
            time.sleep(0.05)
            new_rollout = make_file(day_folder / "rollout-2026-12-24T00-00-00-11111111-2222-3333-4444-555555555555.jsonl")
            new_rollout.write_text(
                _json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "[Hub Session: session_id=hub-codex-2]"}}) + "\n",
                encoding="utf-8",
            )
            session = spawned_session(anchor)
            session.session_id = "hub-codex-2"
            session.engine = "codex"
            session.conversation_ref = {"session_id": "11111111-2222-3333-4444-555555555555"}
            session.codex_thread_id = ""

            class _RescanHub(_FakeWatcherHub):
                _codex_date_dirs = HubSessionManager._codex_date_dirs
                _codex_rollouts_in = staticmethod(HubSessionManager._codex_rollouts_in)
                _codex_dated_rollouts = HubSessionManager._codex_dated_rollouts
                _codex_dated_new_rollouts = HubSessionManager._codex_dated_new_rollouts
                _codex_dated_marked_rollouts = HubSessionManager._codex_dated_marked_rollouts
                _codex_resume_new_rollout = HubSessionManager._codex_resume_new_rollout
                _codex_upgrade_to_marked_rollout = HubSessionManager._codex_upgrade_to_marked_rollout
                _codex_session_id_from_rollout = HubSessionManager._codex_session_id_from_rollout
                _codex_user_marker_ids = staticmethod(HubSessionManager._codex_user_marker_ids)
                _conversation_created_after = HubSessionManager._conversation_created_after
                _conversation_creation_time = HubSessionManager._conversation_creation_time
                _session_spawn_anchor = HubSessionManager._session_spawn_anchor
                _CODEX_ROLLOUT_UUID_RE = HubSessionManager._CODEX_ROLLOUT_UUID_RE
                _transcript_key = staticmethod(HubSessionManager._transcript_key)

                def __init__(self):
                    super().__init__()
                    self._transcript_lock = threading.Lock()
                    self._claimed_transcripts = {}

                def _codex_rollout_ownership_problem(self, sess, path, check_cwd=True):
                    return ""

                def _transcript_claimed_by_other(self, path, sess):
                    return False

            hub = _RescanHub()
            main_thread = threading.get_ident()
            stat_threads = []
            orig_created_after = HubSessionManager._conversation_created_after

            def tracked_created_after(path, sess, levels_up=0):
                stat_threads.append(threading.get_ident())
                return orig_created_after(path, sess, levels_up)

            with patch.object(HubSessionManager, "_conversation_created_after", side_effect=tracked_created_after):
                chosen = await hub._codex_resume_new_rollout(session, root, current, time.time())
                self.assertEqual(chosen, new_rollout)
                upgraded = await hub._codex_upgrade_to_marked_rollout(session, root, current, time.time())
                self.assertEqual(upgraded, new_rollout)

            self.assertGreaterEqual(len(stat_threads), 2)
            self.assertNotIn(main_thread, stat_threads)


if __name__ == "__main__":
    unittest.main()