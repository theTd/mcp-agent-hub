"""Passive per-account usage telemetry and quota cooldowns for pooled engine logins.

The store only listens: it reads token counts and rate-limit snapshots the native CLIs already write to
their own transcripts, and cooldowns the Hub records when an engine reports an exhausted quota. It never
probes a provider. Rows carry the engine, the pool member ("default" or an account id), the model and
the Hub session id: never a credential, token, email or file path.

Every operation opens its own short-lived SQLite connection (WAL, busy_timeout) under one process lock,
so no handle outlives the call and a test's temporary data folder can always be removed.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

USAGE_WINDOW_SEC = 5 * 3600
# A pinned extra Codex login keeps its rate-limit snapshot for 30 minutes. The system default gets a
# shorter one: an outside account switcher may have swapped the identity behind it meanwhile.
RATE_LIMIT_TTL_SEC = 30 * 60
DEFAULT_MEMBER_TTL_SEC = 10 * 60
AGY_OBSERVED_TTL_SEC = 5 * 3600
DEFAULT_COOLDOWN_SEC = 15 * 60
MAX_COOLDOWN_SEC = 7 * 24 * 3600
# Virtual load per session already running or queued on a member, so a burst does not pile onto one.
CODEX_INFLIGHT_PCT_STEP = 5.0
AGY_INFLIGHT_TOKEN_STEP = 25_000
# Usage rows older than this are pruned; watermarks and step keys live longer so a late re-scan of an
# old transcript still finds them and adds nothing.
EVENT_RETENTION_SEC = 7 * 86400
WATERMARK_RETENTION_SEC = 30 * 86400
_PRUNE_EVERY_SEC = 3600
# A window that would rather near-exhaust than stop counts toward a quota cooldown's expiry.
_NEAR_EXHAUSTED_PCT = 95.0
_EXHAUSTED_PCT = 100.0

ENGINES = ("agy", "codex")
DEFAULT_MEMBER = "default"
_MEMBER = re.compile(r"[0-9a-f]{20}")
_AGY_EFFORT_SUFFIX_RE = re.compile(r"-(?:low|medium|high|xhigh|minimal|max)$", re.IGNORECASE)
_SESSION_MAX = 200
_MODEL_MAX = 250
_STEP_KEY_MAX = 80
# Plausibility bounds for parsed timestamps: after 2020, and not more than ~400 days ahead.
_MIN_EPOCH = 1_577_836_800.0
_MAX_AHEAD_SEC = 400 * 86400

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS session_usage_watermarks (
        session_id TEXT PRIMARY KEY, engine TEXT NOT NULL, member TEXT NOT NULL, model TEXT,
        last_total_tokens INTEGER NOT NULL DEFAULT 0, step_count INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        last_input_tokens INTEGER NOT NULL DEFAULT 0, last_cache_read_tokens INTEGER NOT NULL DEFAULT 0,
        last_output_tokens INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS usage_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, engine TEXT NOT NULL,
        member TEXT NOT NULL, model TEXT, session_id TEXT NOT NULL,
        input_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0, total_tokens INTEGER NOT NULL DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS usage_events_member_ts ON usage_events (engine, member, ts)",
    # One row per AGY planner step already counted, so a re-scanned transcript adds nothing.
    """CREATE TABLE IF NOT EXISTS agy_usage_steps (
        session_id TEXT NOT NULL, step_key TEXT NOT NULL, total_tokens INTEGER NOT NULL DEFAULT 0,
        input_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0, ts REAL NOT NULL,
        PRIMARY KEY (session_id, step_key))""",
    """CREATE TABLE IF NOT EXISTS account_rate_limits (
        engine TEXT NOT NULL, member TEXT NOT NULL,
        primary_used_pct REAL, primary_resets_at REAL, secondary_used_pct REAL, secondary_resets_at REAL,
        observed_at REAL NOT NULL, source TEXT, PRIMARY KEY (engine, member))""",
    """CREATE TABLE IF NOT EXISTS account_cooldowns (
        engine TEXT NOT NULL, member TEXT NOT NULL, until_ts REAL NOT NULL, reason TEXT, source TEXT,
        created_at REAL NOT NULL, PRIMARY KEY (engine, member))""",
    # Per-model quota cooldowns for engines whose quota buckets are model-scoped (AGY: e.g. Claude
    # Opus hitting quota while Gemini Neon runs normally on the same login). Account-wide cooldowns
    # still live in `account_cooldowns` and apply to every model.
    """CREATE TABLE IF NOT EXISTS account_model_cooldowns (
        engine TEXT NOT NULL, member TEXT NOT NULL, model TEXT NOT NULL,
        until_ts REAL NOT NULL, reason TEXT, source TEXT,
        created_at REAL NOT NULL, PRIMARY KEY (engine, member, model))""",
)


def _valid_member(engine, member) -> bool:
    return engine in ENGINES and isinstance(member, str) and (
        member == DEFAULT_MEMBER or _MEMBER.fullmatch(member) is not None)


def normalize_cooldown_model(engine: str, model) -> str:
    """Model scope key for per-model cooldowns (AGY base model; empty for Codex or account-wide)."""
    if engine != "agy" or not isinstance(model, str):
        return ""
    text = model.strip()
    if not text or len(text) > _MODEL_MAX or not text.isprintable():
        return ""
    base = _AGY_EFFORT_SUFFIX_RE.sub("", text).strip().lower()
    return base if base else text.lower()


def _int0(value) -> int:
    """A non-negative token count; bools, strings, floats and garbage read as 0."""
    if type(value) is int:
        return max(0, value)
    if isinstance(value, float) and math.isfinite(value):
        return max(0, int(value))
    return 0


def _finite(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _pct(value) -> Optional[float]:
    """A used percentage. Over 100 (an overage report) reads as 100; negative or absurd is ignored."""
    number = _finite(value)
    if number is None or number < 0 or number > 1000:
        return None
    return min(number, 100.0)


def _epoch(value, now: float) -> Optional[float]:
    """Epoch seconds (or milliseconds), or an ISO-8601 string, as plausible epoch seconds."""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                return None  # A naive time names no instant.
            number = parsed.timestamp()
    else:
        number = _finite(value)
        if number is None:
            return None
    if number > 1e12:
        number /= 1000.0
    if not math.isfinite(number) or number < _MIN_EPOCH or number > now + _MAX_AHEAD_SEC:
        return None
    return number


def _record_ts(rec: Mapping, now: float) -> float:
    """When a native record was written, never later than now; now when it says nothing usable."""
    for key in ("timestamp", "created_at", "createdAt", "time"):
        if key in rec:
            ts = _epoch(rec.get(key), now)
            if ts is not None:
                return min(ts, now)
    return now


def _window(raw, observed: float) -> tuple[Optional[float], Optional[float]]:
    """(used_pct, resets_at) of one Codex rate-limit window, accepting snake and camel case."""
    if not isinstance(raw, Mapping):
        return None, None
    pct = _pct(raw.get("used_percent", raw.get("usedPercent")))
    resets = None
    for key in ("resets_at", "resetsAt"):
        if raw.get(key) is not None:
            resets = _epoch(raw.get(key), observed)
            break
    if resets is None:
        for key in ("resets_in_seconds", "resetsInSeconds"):
            delta = _finite(raw.get(key))
            if delta is not None and 0 <= delta <= MAX_COOLDOWN_SEC * 2:
                resets = observed + delta
                break
    return pct, resets


def _step_key(rec: Mapping) -> str:
    """A stable identity for one AGY planner step: its index when it has one, else a content hash."""
    for key in ("step_index", "stepIndex"):
        value = rec.get(key)
        if type(value) is int or (isinstance(value, str) and value.isdigit() and len(value) <= 18):
            return f"step:{int(value)}"
    for key in ("step_id", "stepId", "id"):
        value = rec.get(key)
        if isinstance(value, str) and 0 < len(value) <= 64 and value.isprintable():
            return "id:" + hashlib.sha256(value.encode()).hexdigest()[:32]
    blob = json.dumps(rec, sort_keys=True, ensure_ascii=False, default=str)
    return "fp:" + hashlib.sha256(blob.encode()).hexdigest()[:32]


def _agy_tokens(rec: Mapping) -> tuple[int, int, int]:
    """(input, cache_read, output) of a PLANNER_RESPONSE, top-level first, then its usage dict."""
    inp, cache, out = (_int0(rec.get(k)) for k in ("input_tokens", "cache_read_tokens", "output_tokens"))
    if inp + cache + out <= 0 and isinstance(rec.get("usage"), Mapping):
        usage = rec["usage"]
        inp, cache, out = (_int0(usage.get(k)) for k in ("input_tokens", "cache_read_tokens", "output_tokens"))
    return inp, cache, out


def _clip(text, limit: int) -> str:
    return text[:limit] if isinstance(text, str) else ""


class AccountUsageStore:
    """Thread-safe, passive usage and cooldown records in ``data_dir / account_usage.db``."""

    def __init__(self, data_dir: Path, *, clock=time.time):
        self.path = Path(data_dir) / "account_usage.db"
        self._clock = clock
        self._lock = threading.RLock()
        self._schema_ready = False
        self._last_prune = 0.0

    # ---- connection -------------------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            if not self._schema_ready:
                conn.execute("PRAGMA journal_mode=WAL")
                for statement in _SCHEMA:
                    conn.execute(statement)
                self._schema_ready = True
        except BaseException:
            conn.close()
            raise
        return conn

    def _run(self, work, *, write: bool, default=None):
        """Run ``work(conn)`` under the lock in one transaction. A database error is logged, not raised:
        telemetry must never break a launch or a session."""
        with self._lock:
            try:
                conn = self._connect()
            except (sqlite3.Error, OSError) as exc:
                logger.warning("Account usage store unavailable: %s", exc)
                return default
            try:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                result = work(conn)
                if write:
                    self._maybe_prune(conn)
                    conn.execute("COMMIT")
                return result
            except (sqlite3.Error, OSError) as exc:
                if write and conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                logger.warning("Account usage store error: %s", exc)
                return default
            finally:
                conn.close()

    def _maybe_prune(self, conn: sqlite3.Connection) -> None:
        now = self._clock()
        if now - self._last_prune < _PRUNE_EVERY_SEC:
            return
        self._last_prune = now
        conn.execute("DELETE FROM usage_events WHERE ts < ?", (now - EVENT_RETENTION_SEC,))
        conn.execute("DELETE FROM agy_usage_steps WHERE ts < ?", (now - WATERMARK_RETENTION_SEC,))
        conn.execute("DELETE FROM session_usage_watermarks WHERE updated_at < ?",
                     (now - WATERMARK_RETENTION_SEC,))
        conn.execute("DELETE FROM account_cooldowns WHERE until_ts <= ?", (now,))
        conn.execute("DELETE FROM account_model_cooldowns WHERE until_ts <= ?", (now,))

    # ---- passive observation ---------------------------------------------------------------------

    def observe_record(self, engine: str, member: str, model, session_id: str, rec) -> bool:
        """Read one native transcript record of a pooled engine. Returns whether anything was stored.

        Codex ``token_count`` events carry a cumulative ``total_token_usage``: only the growth past this
        session's watermark is counted. AGY ``PLANNER_RESPONSE`` rows are counted once per step. Either
        way, reading the same transcript again adds nothing.
        """
        if not isinstance(rec, Mapping) or not _valid_member(engine, member):
            return False
        if not isinstance(session_id, str) or not session_id or len(session_id) > _SESSION_MAX:
            return False
        model = _clip(model, _MODEL_MAX)
        if engine == "codex":
            payload = rec.get("payload")
            if rec.get("type") != "event_msg" or not isinstance(payload, Mapping) \
                    or payload.get("type") != "token_count":
                return False
            return self._observe_codex(member, model, session_id, rec, payload)
        if rec.get("type") != "PLANNER_RESPONSE":
            return False
        return self._observe_agy(member, model, session_id, rec)

    def _observe_codex(self, member, model, session_id, rec, payload) -> bool:
        now = self._clock()
        ts = _record_ts(rec, now)
        info = payload.get("info")
        usage = info.get("total_token_usage") if isinstance(info, Mapping) else None
        tokens = None
        if isinstance(usage, Mapping):
            inp, cache, out = (_int0(usage.get(k)) for k in ("input_tokens", "cached_input_tokens",
                                                             "output_tokens"))
            total = usage.get("total_tokens")
            # Codex input_tokens already include the cached ones: never add cached_input_tokens again.
            total = _int0(total) if type(total) is int else inp + out
            if total > 0 or "input_tokens" in usage or "output_tokens" in usage:
                tokens = (inp, cache, out, total)
        limits = payload.get("rate_limits")
        if limits is None and isinstance(info, Mapping):
            limits = info.get("rate_limits")
        windows = None
        if isinstance(limits, Mapping):
            primary = _window(limits.get("primary"), ts)
            secondary = _window(limits.get("secondary"), ts)
            if primary[0] is not None or secondary[0] is not None:
                windows = (primary, secondary)
        if tokens is None and windows is None:
            return False

        def work(conn):
            stored = False
            if tokens is not None:
                stored |= self._codex_tokens(conn, member, model, session_id, ts, tokens)
            if windows is not None:
                (p_pct, p_reset), (s_pct, s_reset) = windows
                stored |= self._store_limits(conn, "codex", member, p_pct, p_reset, s_pct, s_reset, ts,
                                             "codex_token_count", "codex_rate_limit")
            return stored

        return bool(self._run(work, write=True, default=False))

    def _codex_tokens(self, conn, member, model, session_id, ts, tokens) -> bool:
        inp, cache, out, total = tokens
        row = conn.execute(
            "SELECT last_total_tokens, last_input_tokens, last_cache_read_tokens, last_output_tokens,"
            " step_count, updated_at FROM session_usage_watermarks WHERE session_id = ?",
            (session_id,)).fetchone()
        prev = row or (0, 0, 0, 0, 0, 0.0)
        delta = max(0, total - prev[0])
        d_in, d_cache, d_out = max(0, inp - prev[1]), max(0, cache - prev[2]), max(0, out - prev[3])
        # The watermark only grows, so records read out of order never count twice.
        conn.execute(
            "INSERT INTO session_usage_watermarks (session_id, engine, member, model, last_total_tokens,"
            " step_count, updated_at, last_input_tokens, last_cache_read_tokens, last_output_tokens)"
            " VALUES (?, 'codex', ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET"
            " last_total_tokens = excluded.last_total_tokens, step_count = excluded.step_count,"
            " updated_at = excluded.updated_at, last_input_tokens = excluded.last_input_tokens,"
            " last_cache_read_tokens = excluded.last_cache_read_tokens,"
            " last_output_tokens = excluded.last_output_tokens, model = excluded.model",
            (session_id, member, model, max(total, prev[0]), prev[4] + (1 if delta > 0 else 0),
             max(ts, prev[5]), max(inp, prev[1]), max(cache, prev[2]), max(out, prev[3])))
        if delta > 0:
            conn.execute(
                "INSERT INTO usage_events (ts, engine, member, model, session_id, input_tokens,"
                " cache_read_tokens, output_tokens, total_tokens) VALUES (?, 'codex', ?, ?, ?, ?, ?, ?, ?)",
                (ts, member, model, session_id, d_in, d_cache, d_out, delta))
        return True

    def _observe_agy(self, member, model, session_id, rec) -> bool:
        inp, cache, out = _agy_tokens(rec)
        total = inp + cache + out
        if total <= 0 and rec.get("status") != "DONE":
            return False  # A step still in flight: its final row is the one that counts.
        now = self._clock()
        ts = _record_ts(rec, now)
        key = _step_key(rec)[:_STEP_KEY_MAX]

        def work(conn):
            seen = conn.execute(
                "SELECT total_tokens, input_tokens, cache_read_tokens, output_tokens FROM agy_usage_steps"
                " WHERE session_id = ? AND step_key = ?", (session_id, key)).fetchone()
            if seen is not None and total <= seen[0]:
                return False  # Already counted: a re-scan adds nothing and refreshes nothing.
            prev = seen or (0, 0, 0, 0)
            delta = total - prev[0]
            conn.execute(
                "INSERT INTO agy_usage_steps (session_id, step_key, total_tokens, input_tokens,"
                " cache_read_tokens, output_tokens, ts) VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id, step_key) DO UPDATE SET total_tokens = excluded.total_tokens,"
                " input_tokens = excluded.input_tokens, cache_read_tokens = excluded.cache_read_tokens,"
                " output_tokens = excluded.output_tokens, ts = excluded.ts",
                (session_id, key, total, inp, cache, out, ts))
            mark = conn.execute("SELECT last_total_tokens, step_count, updated_at FROM session_usage_watermarks"
                                " WHERE session_id = ?", (session_id,)).fetchone() or (0, 0, 0.0)
            conn.execute(
                "INSERT INTO session_usage_watermarks (session_id, engine, member, model, last_total_tokens,"
                " step_count, updated_at) VALUES (?, 'agy', ?, ?, ?, ?, ?) ON CONFLICT(session_id) DO UPDATE"
                " SET last_total_tokens = excluded.last_total_tokens, step_count = excluded.step_count,"
                " updated_at = excluded.updated_at, model = excluded.model",
                (session_id, member, model, mark[0] + delta, mark[1] + (0 if seen else 1), max(ts, mark[2])))
            if delta > 0:
                conn.execute(
                    "INSERT INTO usage_events (ts, engine, member, model, session_id, input_tokens,"
                    " cache_read_tokens, output_tokens, total_tokens) VALUES (?, 'agy', ?, ?, ?, ?, ?, ?, ?)",
                    (ts, member, model, session_id, max(0, inp - prev[1]), max(0, cache - prev[2]),
                     max(0, out - prev[3]), delta))
            return True

        return bool(self._run(work, write=True, default=False))

    def record_passive_quota_snapshot(self, engine: str, member: str, *, primary_used_pct=None,
                                      primary_resets_at=None, secondary_used_pct=None,
                                      secondary_resets_at=None, source: str = "passive_snapshot") -> bool:
        """Store a quota reading another passive feed already had (a status line, a CLI's own report).

        Never a reason to probe a provider. An exhausted window with a known future reset also starts a
        cooldown until that reset.
        """
        if not _valid_member(engine, member):
            return False
        now = self._clock()
        p_pct, s_pct = _pct(primary_used_pct), _pct(secondary_used_pct)
        if p_pct is None and s_pct is None:
            return False
        p_reset = _epoch(primary_resets_at, now) if primary_resets_at is not None else None
        s_reset = _epoch(secondary_resets_at, now) if secondary_resets_at is not None else None
        source = _clip(source, 40) or "passive_snapshot"
        return bool(self._run(
            lambda conn: self._store_limits(conn, engine, member, p_pct, p_reset, s_pct, s_reset, now,
                                            source, "passive_quota"),
            write=True, default=False))

    def _store_limits(self, conn, engine, member, p_pct, p_reset, s_pct, s_reset, observed, source,
                      cooldown_source) -> bool:
        row = conn.execute("SELECT observed_at FROM account_rate_limits WHERE engine = ? AND member = ?",
                           (engine, member)).fetchone()
        if row is not None and row[0] > observed:
            return False  # An older record read late never replaces a newer snapshot.
        conn.execute(
            "INSERT INTO account_rate_limits (engine, member, primary_used_pct, primary_resets_at,"
            " secondary_used_pct, secondary_resets_at, observed_at, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(engine, member) DO UPDATE SET primary_used_pct = excluded.primary_used_pct,"
            " primary_resets_at = excluded.primary_resets_at, secondary_used_pct = excluded.secondary_used_pct,"
            " secondary_resets_at = excluded.secondary_resets_at, observed_at = excluded.observed_at,"
            " source = excluded.source",
            (engine, member, p_pct, p_reset, s_pct, s_reset, observed, source))
        now = self._clock()
        exhausted = [reset for pct, reset in ((p_pct, p_reset), (s_pct, s_reset))
                     if pct is not None and pct >= _EXHAUSTED_PCT and reset is not None and reset > now]
        if exhausted:
            # Both windows spent: usable again only once the later one resets.
            self._cooldown(conn, engine, member, max(exhausted), "rate_limit_100", cooldown_source, now)
        return True

    # ---- cooldowns -------------------------------------------------------------------------------

    def record_cooldown(self, engine: str, member: str, *, until_ts=None, reason: str = "quota_exhausted",
                        source: str = "engine_error", replace: bool = False, model="") -> Optional[float]:
        """Hold a member out of pool picks until its quota is back; returns the expiry, None if refused.

        An explicit future ``until_ts`` is used (capped at MAX_COOLDOWN_SEC). Without one, a Codex member
        waits for the earliest future reset of a nearly spent window in a fresh rate-limit snapshot, else
        its primary reset; anything else waits DEFAULT_COOLDOWN_SEC. An active cooldown that already
        lasts longer is kept unless ``replace`` is set.

        For AGY, passing ``model`` scopes the cooldown to that base model (effort suffix stripped) so
        exhausting one model family (e.g. Claude Opus) never blocks unrelated models (e.g. Gemini Neon)
        on the same account. Passing no model records an account-wide cooldown as before.
        """
        if not _valid_member(engine, member):
            return None
        reason, source = _clip(reason, 40) or "quota_exhausted", _clip(source, 40) or "engine_error"
        explicit = _finite(until_ts)
        scope = normalize_cooldown_model(engine, model)

        def work(conn):
            now = self._clock()
            if explicit is not None and explicit > now:
                until = explicit
            elif engine == "codex":
                until = self._codex_reset(conn, member, now) or now + DEFAULT_COOLDOWN_SEC
            else:
                until = now + DEFAULT_COOLDOWN_SEC
            if scope:
                return self._model_cooldown(conn, engine, member, scope, until, reason, source, now,
                                            replace=replace)
            return self._cooldown(conn, engine, member, until, reason, source, now, replace=replace)

        return self._run(work, write=True, default=None)

    def _codex_reset(self, conn, member, now) -> Optional[float]:
        row = conn.execute(
            "SELECT primary_used_pct, primary_resets_at, secondary_used_pct, secondary_resets_at, observed_at"
            " FROM account_rate_limits WHERE engine = 'codex' AND member = ?", (member,)).fetchone()
        if row is None or now - row[4] > self._rate_ttl(member):
            return None
        p_pct, p_reset, s_pct, s_reset, _ = row
        spent = [reset for pct, reset in ((p_pct, p_reset), (s_pct, s_reset))
                 if pct is not None and pct >= _NEAR_EXHAUSTED_PCT and reset is not None and reset > now]
        if spent:
            return min(spent)
        return p_reset if p_reset is not None and p_reset > now else None

    def _cooldown(self, conn, engine, member, until, reason, source, now, *, replace=False) -> float:
        until = min(until, now + MAX_COOLDOWN_SEC)
        row = conn.execute("SELECT until_ts FROM account_cooldowns WHERE engine = ? AND member = ?",
                           (engine, member)).fetchone()
        if row is not None and row[0] > now and row[0] >= until and not replace:
            return row[0]
        conn.execute(
            "INSERT INTO account_cooldowns (engine, member, until_ts, reason, source, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(engine, member) DO UPDATE SET until_ts = excluded.until_ts,"
            " reason = excluded.reason, source = excluded.source, created_at = excluded.created_at",
            (engine, member, until, reason, source, now))
        return until

    def _model_cooldown(self, conn, engine, member, model, until, reason, source, now,
                        *, replace=False) -> float:
        until = min(until, now + MAX_COOLDOWN_SEC)
        row = conn.execute(
            "SELECT until_ts FROM account_model_cooldowns WHERE engine = ? AND member = ? AND model = ?",
            (engine, member, model)).fetchone()
        if row is not None and row[0] > now and row[0] >= until and not replace:
            return row[0]
        conn.execute(
            "INSERT INTO account_model_cooldowns (engine, member, model, until_ts, reason, source, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(engine, member, model) DO UPDATE SET"
            " until_ts = excluded.until_ts, reason = excluded.reason, source = excluded.source,"
            " created_at = excluded.created_at",
            (engine, member, model, until, reason, source, now))
        return until

    def clear_cooldown(self, engine: str, member: str, *, model="") -> bool:
        if not _valid_member(engine, member):
            return False
        scope = normalize_cooldown_model(engine, model)

        def work(conn):
            if scope:
                return conn.execute(
                    "DELETE FROM account_model_cooldowns WHERE engine = ? AND member = ? AND model = ?",
                    (engine, member, scope)).rowcount > 0
            r1 = conn.execute("DELETE FROM account_cooldowns WHERE engine = ? AND member = ?",
                              (engine, member)).rowcount
            r2 = conn.execute("DELETE FROM account_model_cooldowns WHERE engine = ? AND member = ?",
                              (engine, member)).rowcount
            return (r1 + r2) > 0

        return bool(self._run(work, write=True, default=False))

    def active_cooldown(self, engine: str, member: str, *, model="") -> Optional[dict]:
        return self.active_cooldowns(engine, [member], model=model).get(member)

    def active_cooldowns(self, engine: str, members: Iterable[str], *, model="") -> dict:
        """{member: {"until_ts", "reason", "source"}} for every listed member cooling down right now."""
        wanted = [m for m in dict.fromkeys(members) if _valid_member(engine, m)]
        if not wanted:
            return {}
        scope = normalize_cooldown_model(engine, model)

        def work(conn):
            now = self._clock()
            rows = conn.execute("SELECT member, until_ts, reason, source FROM account_cooldowns"
                                " WHERE engine = ? AND until_ts > ?", (engine, now)).fetchall()
            active = {m: {"until_ts": u, "reason": r, "source": s} for m, u, r, s in rows if m in wanted}
            if scope:
                mrows = conn.execute(
                    "SELECT member, until_ts, reason, source FROM account_model_cooldowns"
                    " WHERE engine = ? AND model = ? AND until_ts > ?",
                    (engine, scope, now)).fetchall()
                for m, u, r, s in mrows:
                    if m in wanted and (m not in active or u > active[m]["until_ts"]):
                        active[m] = {"until_ts": u, "reason": r, "source": s}
            return active

        return self._run(work, write=False, default={}) or {}

    # ---- summaries -------------------------------------------------------------------------------

    @staticmethod
    def _rate_ttl(member: str) -> int:
        return DEFAULT_MEMBER_TTL_SEC if member == DEFAULT_MEMBER else RATE_LIMIT_TTL_SEC

    @staticmethod
    def _observed_ttl(member: str) -> int:
        return DEFAULT_MEMBER_TTL_SEC if member == DEFAULT_MEMBER else AGY_OBSERVED_TTL_SEC

    def snapshot_for_engine(self, engine: str, members: Iterable[str], *, inflight=None) -> dict:
        """Per member: rolling-window tokens, latest quota reading, freshness and cooldown.

        ``fresh`` is never granted for missing data: Codex needs a rate-limit reading inside its TTL whose
        windows have not reset since; AGY needs a token observation (or a passive quota reading) inside
        its TTL. ``fresh_rate``/``fresh_tokens`` say which kind of reading made it fresh.
        """
        wanted = [m for m in dict.fromkeys(members) if _valid_member(engine, m)]
        counts = inflight if isinstance(inflight, Mapping) else {}
        now = self._clock()

        def work(conn):
            since = now - USAGE_WINDOW_SEC
            tokens = {m: (t, s) for m, t, s in conn.execute(
                "SELECT member, COALESCE(SUM(total_tokens), 0), COUNT(DISTINCT session_id) FROM usage_events"
                " WHERE engine = ? AND ts >= ? GROUP BY member", (engine, since))}
            observed = dict(conn.execute("SELECT member, MAX(updated_at) FROM session_usage_watermarks"
                                         " WHERE engine = ? GROUP BY member", (engine,)).fetchall())
            limits = {row[0]: row[1:] for row in conn.execute(
                "SELECT member, primary_used_pct, primary_resets_at, secondary_used_pct, secondary_resets_at,"
                " observed_at FROM account_rate_limits WHERE engine = ?", (engine,))}
            cooling = {m: (u, r) for m, u, r in conn.execute(
                "SELECT member, until_ts, reason FROM account_cooldowns WHERE engine = ? AND until_ts > ?",
                (engine, now))}
            model_cooling: dict = {}
            for m, mod, u, r in conn.execute(
                "SELECT member, model, until_ts, reason FROM account_model_cooldowns"
                " WHERE engine = ? AND until_ts > ?",
                (engine, now)):
                model_cooling.setdefault(m, {})[mod] = {"until_ts": u, "reason": r}
            return tokens, observed, limits, cooling, model_cooling

        tokens, observed, limits, cooling, model_cooling = (
            self._run(work, write=False, default=None) or ({}, {}, {}, {}, {})
        )
        result = {}
        for member in wanted:
            window_tokens, window_sessions = tokens.get(member, (0, 0))
            seen_at = observed.get(member)
            p_pct, p_reset, s_pct, s_reset, limit_at = limits.get(member, (None,) * 5)
            fresh_rate, rate_reason = self._rate_fresh(member, now, p_pct, p_reset, s_pct, s_reset, limit_at)
            fresh_tokens = seen_at is not None and now - seen_at <= self._observed_ttl(member)
            if engine == "codex":
                fresh, reason = fresh_rate, rate_reason
            else:
                fresh = fresh_tokens or fresh_rate
                reason = None if fresh else ("no_data" if seen_at is None and limit_at is None else "expired")
            n = counts.get(member, 0)
            until, why = cooling.get(member, (None, None))
            entry = {
                "window_tokens": int(window_tokens),
                "window_sessions": int(window_sessions),
                "avg_session_tokens": int(window_tokens / window_sessions) if window_sessions else 0,
                "inflight": int(n) if type(n) is int and n > 0 else 0,
                "observed_at": seen_at,
                "primary_used_pct": p_pct,
                "primary_resets_at": p_reset,
                "secondary_used_pct": s_pct,
                "secondary_resets_at": s_reset,
                "rate_limit_observed_at": limit_at,
                "fresh": bool(fresh),
                "fresh_rate": bool(fresh_rate),
                "fresh_tokens": bool(fresh_tokens),
                "stale_reason": reason,
                "cooldown_until": until,
                "cooldown_reason": why,
            }
            if member in model_cooling:
                entry["model_cooldowns"] = model_cooling[member]
            result[member] = entry
        return result

    def _rate_fresh(self, member, now, p_pct, p_reset, s_pct, s_reset, observed_at):
        if observed_at is None:
            return False, "no_data"
        if p_pct is None and s_pct is None:
            return False, "no_rate_limits"
        if now - observed_at > self._rate_ttl(member):
            return False, "expired"
        # A reading taken before a window reset says nothing about the new window.
        if any(reset is not None and reset <= now for reset in (p_reset, s_reset)):
            return False, "reset_passed"
        return True, None
