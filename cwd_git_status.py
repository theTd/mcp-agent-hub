"""Non-blocking Git status and checkout identity for session working directories."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from collections import OrderedDict
from pathlib import Path
from typing import Dict, Iterable, Tuple

from routing_critic_env import scrub_env

logger = logging.getLogger(__name__)


def _creationflags() -> int:
    return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


async def _reap_git(spawn, communication) -> None:
    try:
        proc = await spawn
    except (OSError, ValueError, NotImplementedError):
        return  # No child was created (or this loop cannot spawn one at all).
    try:
        proc.kill()
    except (ProcessLookupError, NotImplementedError):
        pass  # The child exited while we were cancelling.
    if communication is None:
        await proc.communicate()
    else:
        await communication


async def _run_git(path: str, *args: str, timeout: float = 10, identity: bool = False) -> Tuple[int, str]:
    env = os.environ.copy()
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})
    if identity:
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
            env.pop(name, None)
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        "git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", path, *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL if identity else asyncio.subprocess.STDOUT,
        env=scrub_env(env), creationflags=_creationflags(),
    ))
    # Keep ownership of the child if shutdown arrives while its pipes are being set up.
    communication = None
    try:
        async with asyncio.timeout(timeout):
            proc = await asyncio.shield(spawn)
            communication = asyncio.create_task(proc.communicate())
            out, _ = await asyncio.shield(communication)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        cleanup = asyncio.create_task(_reap_git(spawn, communication))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            # Shutdown can arrive during the cleanup for an already timed-out probe.
            await cleanup
            raise
        raise
    return proc.returncode or 0, out.decode("utf-8", "replace")


GitIdentity = Tuple[str | None, str | None, str | None]


class GitIdentityRecord(tuple):
    """Keep the three checkout fields positional for existing consumers."""

    project_root: str | None

    def __new__(cls, root: str | None, worktree: str | None, label: str | None, project_root: str | None):
        record = super().__new__(cls, (root, worktree, label))
        record.project_root = project_root
        return record


NO_GIT_IDENTITY = GitIdentityRecord(None, None, None, None)


async def _git_identity(cwd: str) -> GitIdentityRecord:
    try:
        code, output = await _run_git(
            cwd, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir",
            timeout=2.0, identity=True,
        )
    except asyncio.TimeoutError:
        raise
    except (OSError, ValueError, NotImplementedError):
        return NO_GIT_IDENTITY
    paths = output.splitlines()
    if code or len(paths) != 3 or any("\0" in path or not os.path.isabs(path) for path in paths):
        return NO_GIT_IDENTITY
    root, git_dir, common_dir = map(os.path.normpath, paths)
    checkout_name = os.path.basename(root) or None
    linked = os.path.normcase(git_dir) != os.path.normcase(common_dir)
    common_name = os.path.basename(common_dir)
    project_root = common_dir
    if os.path.normcase(common_name) == ".git":
        project_root = os.path.dirname(common_dir)
        label = os.path.basename(project_root)
    elif os.path.normcase(common_name).endswith(".git"):
        label = common_name[:-4]
    else:
        label = checkout_name
    return GitIdentityRecord(root, checkout_name if linked else None, label or checkout_name, project_root)


class GitIdentityCache:
    """Bounded stale-while-revalidate cache owned by the Hub event loop."""

    CAPACITY = 512
    QUEUE_SIZE = 64
    WORKERS = 2
    POSITIVE_TTL = 25.0
    NEGATIVE_TTL = 15.0
    STALE_TTL = 60.0
    RETRY_BACKOFF = 5.0

    def __init__(self, base_dir: str | Path):
        self._base_dir = os.path.abspath(base_dir)
        self._cache: OrderedDict[str, tuple[GitIdentity, float]] = OrderedDict()
        self._pending: set[str] = set()
        self._next_attempt: Dict[str, float] = {}
        self._queue: asyncio.Queue[tuple[str, str]] | None = None
        self._workers: list[asyncio.Task] = []

    def start(self) -> None:
        if any(not worker.done() for worker in self._workers):
            return  # Already running; replacing the queue would orphan the live worker pair.
        self._workers = []
        self._queue = asyncio.Queue(maxsize=self.QUEUE_SIZE)
        self._workers = [asyncio.create_task(self._worker(self._queue)) for _ in range(self.WORKERS)]

    async def stop(self) -> None:
        self._queue = None
        for worker in self._workers:
            worker.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        self._pending.clear()
        self._next_attempt.clear()
        self._cache.clear()

    def lookup(self, cwd: str | None) -> GitIdentity:
        if not cwd:
            return NO_GIT_IDENTITY
        drive, _ = os.path.splitdrive(cwd)
        if drive and not os.path.isabs(cwd):
            # "E:foo" is drive-relative: it is not `base/foo`, and guessing which one was meant
            # would probe (and report) a different checkout than the caller asked about.
            return NO_GIT_IDENTITY
        # `path` keeps the caller's casing for the probe; `key` folds case only for dedupe.
        path = os.path.normpath(os.path.join(self._base_dir, cwd))
        if not os.path.isabs(path):
            return NO_GIT_IDENTITY
        key = os.path.normcase(path)
        stale = NO_GIT_IDENTITY
        entry = self._cache.get(key)
        if entry is not None:
            self._cache.move_to_end(key)
            identity, completed = entry
            age = time.monotonic() - completed
            ttl = self.POSITIVE_TTL if identity[0] is not None else self.NEGATIVE_TTL
            if age < ttl:
                return identity
            if identity[0] is not None and age < ttl + self.STALE_TTL:
                stale = identity
        queue = self._queue
        if queue is not None and key not in self._pending:
            if self._next_attempt.get(key, 0.0) > time.monotonic():
                return stale  # A probe just timed out; let the slow cwd cool down.
            try:
                queue.put_nowait((key, path))
            except asyncio.QueueFull:
                pass  # The next poll can try again.
            else:
                self._pending.add(key)
        return stale

    def _backoff(self, key: str, now: float) -> None:
        self._next_attempt[key] = now + self.RETRY_BACKOFF
        if len(self._next_attempt) <= self.CAPACITY:
            return
        for expired in [k for k, until in self._next_attempt.items() if until <= now]:
            self._next_attempt.pop(expired, None)
        for oldest in list(self._next_attempt):
            if len(self._next_attempt) <= self.CAPACITY:
                break
            if oldest != key:
                self._next_attempt.pop(oldest, None)

    async def _worker(self, queue: asyncio.Queue[tuple[str, str]]) -> None:
        while True:
            key, path = await queue.get()
            try:
                try:
                    identity = await _git_identity(path)
                except asyncio.CancelledError:
                    raise
                except asyncio.TimeoutError:
                    # A slow probe does not tell us whether a known checkout still exists, and
                    # re-queueing it on every poll would just burn the workers. It is not an answer
                    # either: writing the (negative) cache entry here would hide a cold cwd behind
                    # the 15 s negative TTL, so the timeout keeps the 5 s backoff and leaves the
                    # cache untouched -- a stale checkout keeps answering while a cold key stays
                    # uncached (nulls) until the retry.
                    self._backoff(key, time.monotonic())
                    continue
                except Exception:
                    logger.exception("[git] identity probe failed for %s", path)
                    identity = NO_GIT_IDENTITY
                self._next_attempt.pop(key, None)  # This cwd answered; it may be polled again now.
                self._cache[key] = (identity, time.monotonic())
                self._cache.move_to_end(key)
                if len(self._cache) > self.CAPACITY:
                    evicted, _ = self._cache.popitem(last=False)
                    self._next_attempt.pop(evicted, None)
            finally:
                self._pending.discard(key)
                queue.task_done()


async def _status(path: str, *, search_children: bool = True) -> Dict[str, object]:
    try:
        code, output = await _run_git(path, "status", "--porcelain=v1", "--branch")
        lines = output.splitlines()
        if code == 0:
            return {"cwd": path, "ok": True, "lines": lines[:60]}
        first = (lines[0] if lines else "git status failed").strip()
        is_nonrepo = "not a git repository" in first.lower()
        if not is_nonrepo or not search_children:
            return {"cwd": path, "ok": False, "error": first}
        roots = await asyncio.to_thread(_find_repository_children, path)
        return {"cwd": path, "ok": False, "error": "not a git repository", "repositories": [await _status(str(p), search_children=False) for p in roots]}
    except asyncio.TimeoutError:
        return {"cwd": path, "ok": False, "error": "git status timed out"}
    except Exception as exc:
        return {"cwd": path, "ok": False, "error": str(exc).splitlines()[0]}


def _find_repository_children(path: str) -> list[Path]:
    """Scan at most 500 entries, stopping after five repositories."""
    roots = []
    try:
        for index, child in enumerate(Path(path).iterdir()):
            if index >= 500:
                break
            try:
                if not child.is_dir():
                    continue
                if (child / ".git").exists() or (child / "HEAD").exists():
                    roots.append(child)
                    if len(roots) >= 5:
                        break
            except OSError:
                continue
    except OSError:
        return []
    return sorted(roots, key=lambda p: p.name.lower())


async def collect_git_status(paths: Iterable[str]) -> Dict[str, Dict[str, object]]:
    results = await asyncio.gather(*(_status(str(p)) for p in paths), return_exceptions=False)
    return {str(item["cwd"]): item for item in results}
