"""Passive account usage telemetry, quota cooldowns and the usage_balanced pool rule."""
from contextlib import closing
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

from account_usage import (AGY_INFLIGHT_TOKEN_STEP, DEFAULT_COOLDOWN_SEC, MAX_COOLDOWN_SEC, AccountUsageStore)
from engine_accounts import EngineAccounts, _auth_path
from test_engine_accounts import Scripted, StoreCase, ready

A = "a" * 20
B = "b" * 20


class Clock:
    """A settable clock that starts at the real time, so local HH:MM in messages reads naturally."""

    def __init__(self):
        self.now = float(int(time.time()))

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def token_count(total=None, *, out=0, cached=0, primary=None, secondary=None, ts=None, camel=False):
    payload = {"type": "token_count"}
    if total is not None:
        payload["info"] = {"total_token_usage": {"input_tokens": total - out, "cached_input_tokens": cached,
                                                 "output_tokens": out, "total_tokens": total},
                           "last_token_usage": {"total_tokens": 1}}
    limits = {}
    for name, window in (("primary", primary), ("secondary", secondary)):
        if window is not None:
            pct, resets = window
            limits[name] = ({"usedPercent": pct, "resetsAt": resets} if camel
                            else {"used_percent": pct, "resets_at": resets})
    if limits:
        payload["rate_limits"] = limits
    rec = {"type": "event_msg", "payload": payload}
    if ts is not None:
        rec["timestamp"] = ts
    return rec


def planner(step=None, *, inp=0, cache=0, out=0, status="DONE", nested=False, **extra):
    rec = {"type": "PLANNER_RESPONSE", "status": status, "content": "", **extra}
    if step is not None:
        rec["step_index"] = step
    tokens = {"input_tokens": inp, "cache_read_tokens": cache, "output_tokens": out}
    if nested:
        rec["usage"] = tokens
    else:
        rec.update(tokens)
    return rec


class UsageStoreCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = os.path.realpath(temp.name)
        self.clock = Clock()
        self.usage = AccountUsageStore(Path(self.dir), clock=self.clock)

    def query(self, sql):
        with closing(sqlite3.connect(self.usage.path)) as conn:
            return conn.execute(sql).fetchall()

    def snap(self, engine, member, **kwargs):
        return self.usage.snapshot_for_engine(engine, [member], **kwargs)[member]


class CodexTelemetryTests(UsageStoreCase):
    def test_cumulative_totals_count_once_even_when_rescanned_or_out_of_order(self):
        records = [token_count(1000, out=100), token_count(1000, out=100), token_count(2500, out=300)]
        for rec in records:
            self.assertTrue(self.usage.observe_record("codex", A, "gpt-5", "s1", rec))
        for rec in records + list(reversed(records)):  # A re-scan from the start, then backwards.
            self.usage.observe_record("codex", A, "gpt-5", "s1", rec)
        info = self.snap("codex", A)
        self.assertEqual((info["window_tokens"], info["window_sessions"]), (2500, 1))
        # A second session on the same member counts its own growth.
        self.usage.observe_record("codex", A, "gpt-5", "s2", token_count(500))
        self.usage.observe_record("codex", B, "gpt-5", "s3", token_count(700))
        info = self.snap("codex", A)
        self.assertEqual((info["window_tokens"], info["window_sessions"], info["avg_session_tokens"]),
                         (3000, 2, 1500))
        self.assertEqual(self.snap("codex", B)["window_tokens"], 700)
        rows = self.query("SELECT total_tokens, input_tokens, output_tokens FROM usage_events"
                          " WHERE session_id = 's1' ORDER BY id")
        self.assertEqual(rows, [(1000, 900, 100), (1500, 1300, 200)])

    def test_out_of_order_first_read_never_double_counts(self):
        for total in (2500, 1000, 2500, 3000):
            self.usage.observe_record("codex", A, "m", "s", token_count(total))
        self.assertEqual(self.snap("codex", A)["window_tokens"], 3000)

    def test_rate_limits_parse_snake_camel_iso_and_relative_resets(self):
        now = self.clock.now
        self.usage.observe_record("codex", A, "m", "s", token_count(
            10, primary=(18.0, now + 3600), secondary=(6, now + 6 * 86400)))
        info = self.snap("codex", A)
        self.assertEqual((info["primary_used_pct"], info["secondary_used_pct"]), (18.0, 6.0))
        self.assertEqual((info["primary_resets_at"], info["secondary_resets_at"]), (now + 3600, now + 6 * 86400))
        self.assertEqual((info["fresh"], info["stale_reason"], info["rate_limit_observed_at"]), (True, None, now))
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 7200))
        self.clock.advance(1)
        self.usage.observe_record("codex", B, "m", "s2", token_count(
            primary=(42.5, iso), secondary=(3, (now + 86400) * 1000), camel=True))
        info = self.snap("codex", B)
        self.assertEqual((info["primary_used_pct"], info["primary_resets_at"]), (42.5, now + 7200))
        self.assertEqual(info["secondary_resets_at"], now + 86400)
        self.clock.advance(1)
        rec = {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
            "primary": {"used_percent": 7, "resets_in_seconds": 600}}}}
        self.usage.observe_record("codex", B, "m", "s2", rec)
        info = self.snap("codex", B)
        self.assertEqual((info["primary_used_pct"], info["primary_resets_at"], info["secondary_used_pct"]),
                         (7.0, self.clock.now + 600, None))

    def test_invalid_rate_values_are_ignored(self):
        now = self.clock.now
        for window in ((math.nan, now + 60), (math.inf, now + 60), (-1, now + 60), (5000, now + 60),
                       (True, now + 60), ("12", now + 60)):
            with self.subTest(window=window):
                self.assertFalse(self.usage.observe_record("codex", A, "m", "s", token_count(primary=window)))
        self.assertFalse(self.snap("codex", A)["fresh"])
        # A broken reset time keeps the percentage but no reset; an overage reads as 100.
        self.usage.observe_record("codex", A, "m", "s", token_count(primary=(130, "soon"), secondary=(1, math.nan)))
        info = self.snap("codex", A)
        self.assertEqual((info["primary_used_pct"], info["primary_resets_at"], info["secondary_resets_at"]),
                         (100.0, None, None))

    def test_an_older_record_never_replaces_a_newer_reading(self):
        now = self.clock.now
        newer = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
        older = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))
        self.usage.observe_record("codex", A, "m", "s", token_count(primary=(30, now + 3600), ts=newer))
        self.usage.observe_record("codex", A, "m", "s", token_count(primary=(90, now + 3600), ts=older))
        info = self.snap("codex", A)
        self.assertEqual((info["primary_used_pct"], info["rate_limit_observed_at"]), (30.0, now - 60))

    def test_exhausted_window_starts_a_cooldown_until_its_reset(self):
        now = self.clock.now
        self.usage.observe_record("codex", A, "m", "s", token_count(primary=(100, now + 1800), secondary=(40, now + 9e4)))
        cooldown = self.usage.active_cooldown("codex", A)
        self.assertEqual(cooldown, {"until_ts": now + 1800, "reason": "rate_limit_100", "source": "codex_rate_limit"})
        # Both windows spent: the later reset wins.
        self.usage.observe_record("codex", B, "m", "s2", token_count(primary=(100, now + 1800),
                                                                    secondary=(100, now + 90000)))
        self.assertEqual(self.usage.active_cooldown("codex", B)["until_ts"], now + 90000)
        # A spent window whose reset already passed starts nothing.
        self.usage.clear_cooldown("codex", A)
        self.usage.observe_record("codex", A, "m", "s", token_count(primary=(100, now - 5)))
        self.assertIsNone(self.usage.active_cooldown("codex", A))
        self.clock.advance(1801)
        self.assertIsNone(self.usage.active_cooldown("codex", A))

    def test_freshness_ttls_and_passed_resets(self):
        now = self.clock.now
        self.assertEqual((self.snap("codex", A)["fresh"], self.snap("codex", A)["stale_reason"]), (False, "no_data"))
        self.usage.observe_record("codex", A, "m", "s", token_count(500))
        # Tokens alone never make a Codex member fresh: only a rate-limit reading does.
        self.assertEqual(self.snap("codex", A)["stale_reason"], "no_data")
        for member, sid in ((A, "s"), ("default", "d")):
            self.usage.observe_record("codex", member, "m", sid, token_count(primary=(10, now + 4 * 3600)))
        self.clock.advance(10 * 60 + 1)
        self.assertTrue(self.snap("codex", A)["fresh"])
        self.assertEqual((self.snap("codex", "default")["fresh"], self.snap("codex", "default")["stale_reason"]),
                         (False, "expired"))
        self.clock.advance(20 * 60)
        self.assertEqual(self.snap("codex", A)["stale_reason"], "expired")
        # A reading taken before its window reset is stale even inside the TTL.
        self.usage.observe_record("codex", B, "m", "b", token_count(primary=(80, self.clock.now + 60)))
        self.assertTrue(self.snap("codex", B)["fresh"])
        self.clock.advance(61)
        self.assertEqual((self.snap("codex", B)["fresh"], self.snap("codex", B)["stale_reason"]),
                         (False, "reset_passed"))

    def test_refuses_members_that_are_not_ids(self):
        for member in ("", "Default", "C:\\Users\\x", "a" * 19, "g" * 20, None, "user@example.com"):
            with self.subTest(member=member):
                self.assertFalse(self.usage.observe_record("codex", member, "m", "s", token_count(5)))
                self.assertIsNone(self.usage.record_cooldown("codex", member))
                self.assertFalse(self.usage.record_passive_quota_snapshot("agy", member, primary_used_pct=5))
        self.assertFalse(self.usage.observe_record("claude", A, "m", "s", token_count(5)))
        self.assertFalse(self.usage.observe_record("codex", A, "m", "", token_count(5)))
        self.assertFalse(self.usage.observe_record("codex", A, "m", "s", {"type": "event_msg", "payload": {}}))
        self.assertFalse(self.usage.observe_record("codex", A, "m", "s", planner(1, inp=5)))


class AgyTelemetryTests(UsageStoreCase):
    def test_planner_steps_count_once_and_rescans_add_nothing(self):
        rows = [planner(1, inp=1000, cache=9000, out=200), planner(2, nested=True, inp=500, cache=0, out=100),
                planner(None, inp=10, cache=0, out=5, content="no index")]
        for rec in rows:
            self.assertTrue(self.usage.observe_record("agy", A, "gemini", "s1", rec))
        for rec in rows:  # A full re-scan of the same transcript.
            self.assertFalse(self.usage.observe_record("agy", A, "gemini", "s1", rec))
        info = self.snap("agy", A)
        self.assertEqual((info["window_tokens"], info["window_sessions"]), (10815, 1))
        self.assertTrue(info["fresh"])
        # A step that grows (a later row of the same index with more tokens) adds only the growth.
        self.usage.observe_record("agy", A, "gemini", "s1", planner(2, inp=500, cache=0, out=400))
        self.assertEqual(self.snap("agy", A)["window_tokens"], 11115)
        steps = self.query("SELECT step_count, last_total_tokens FROM session_usage_watermarks"
                           " WHERE session_id = 's1'")
        self.assertEqual(steps, [(3, 11115)])

    def test_in_flight_rows_are_ignored_and_done_without_tokens_only_refreshes(self):
        self.assertFalse(self.usage.observe_record("agy", A, "g", "s", planner(1, status="RUNNING")))
        self.assertFalse(self.snap("agy", A)["fresh"])
        self.assertTrue(self.usage.observe_record("agy", A, "g", "s", planner(1)))
        info = self.snap("agy", A)
        self.assertEqual((info["window_tokens"], info["fresh"], info["observed_at"]), (0, True, self.clock.now))
        # The same step finishing with tokens later still counts them.
        self.assertTrue(self.usage.observe_record("agy", A, "g", "s", planner(1, inp=40, out=2)))
        self.assertEqual(self.snap("agy", A)["window_tokens"], 42)

    def test_rolling_window_and_ttls(self):
        self.usage.observe_record("agy", A, "g", "s", planner(1, inp=100))
        self.usage.observe_record("agy", "default", "g", "d", planner(1, inp=50))
        self.clock.advance(10 * 60 + 1)
        self.assertTrue(self.snap("agy", A)["fresh"])
        self.assertEqual(self.snap("agy", "default")["stale_reason"], "expired")
        self.clock.advance(5 * 3600)
        info = self.snap("agy", A)
        self.assertEqual((info["window_tokens"], info["fresh"], info["stale_reason"]), (0, False, "expired"))

    def test_passive_quota_snapshot_makes_a_member_fresh_and_can_cool_it(self):
        now = self.clock.now
        self.assertEqual(self.snap("agy", B)["stale_reason"], "no_data")
        self.assertFalse(self.usage.record_passive_quota_snapshot("agy", B))
        self.assertTrue(self.usage.record_passive_quota_snapshot(
            "agy", B, primary_used_pct=35, primary_resets_at=now + 3600))
        info = self.snap("agy", B)
        self.assertEqual((info["fresh"], info["primary_used_pct"], info["window_tokens"]), (True, 35.0, 0))
        self.assertIsNone(self.usage.active_cooldown("agy", B))
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 7200))
        self.usage.record_passive_quota_snapshot("agy", B, secondary_used_pct=100, secondary_resets_at=iso,
                                                 source="statusline")
        self.assertEqual(self.usage.active_cooldown("agy", B),
                         {"until_ts": now + 7200, "reason": "rate_limit_100", "source": "passive_quota"})


class CooldownTests(UsageStoreCase):
    def test_default_explicit_and_capped_expiries(self):
        now = self.clock.now
        self.assertEqual(self.usage.record_cooldown("agy", A), now + DEFAULT_COOLDOWN_SEC)
        self.assertEqual(self.usage.active_cooldown("agy", A),
                         {"until_ts": now + DEFAULT_COOLDOWN_SEC, "reason": "quota_exhausted", "source": "engine_error"})
        self.assertEqual(self.usage.record_cooldown("agy", B, until_ts=now + 30 * 86400), now + MAX_COOLDOWN_SEC)
        # A past or broken explicit time falls back to the default.
        self.assertEqual(self.usage.record_cooldown("agy", "default", until_ts=now - 1), now + DEFAULT_COOLDOWN_SEC)
        self.assertEqual(self.usage.record_cooldown("codex", "default", until_ts=math.nan), now + DEFAULT_COOLDOWN_SEC)
        self.clock.advance(DEFAULT_COOLDOWN_SEC)
        self.assertIsNone(self.usage.active_cooldown("agy", A))
        self.assertEqual(self.usage.active_cooldowns("agy", [A, B, "default"]),
                         {B: {"until_ts": now + MAX_COOLDOWN_SEC, "reason": "quota_exhausted", "source": "engine_error"}})

    def test_codex_waits_for_the_spent_window_reset(self):
        now = self.clock.now
        self.usage.observe_record("codex", A, "m", "s", token_count(primary=(97, now + 1200), secondary=(99, now + 86400)))
        self.assertEqual(self.usage.record_cooldown("codex", A), now + 1200)
        self.usage.clear_cooldown("codex", A)
        # Only the 7d window is nearly spent: wait for that one.
        self.usage.observe_record("codex", B, "m", "s2", token_count(primary=(20, now + 1200), secondary=(96, now + 86400)))
        self.assertEqual(self.usage.record_cooldown("codex", B), now + 86400)
        # Nothing nearly spent: the primary reset; no fresh reading at all: the default.
        self.usage.observe_record("codex", "default", "m", "d", token_count(primary=(20, now + 4000)))
        self.assertEqual(self.usage.record_cooldown("codex", "default"), now + 4000)
        self.usage.clear_cooldown("codex", "default")
        self.clock.advance(11 * 60)  # The default member's reading is stale now.
        self.assertEqual(self.usage.record_cooldown("codex", "default"), self.clock.now + DEFAULT_COOLDOWN_SEC)

    def test_a_longer_active_cooldown_is_kept_unless_replaced(self):
        now = self.clock.now
        self.usage.record_cooldown("agy", A, until_ts=now + 7200)
        self.assertEqual(self.usage.record_cooldown("agy", A), now + 7200)
        self.assertEqual(self.usage.active_cooldown("agy", A)["until_ts"], now + 7200)
        self.assertEqual(self.usage.record_cooldown("agy", A, until_ts=now + 9000, reason="later"), now + 9000)
        self.assertEqual(self.usage.record_cooldown("agy", A, replace=True), now + DEFAULT_COOLDOWN_SEC)
        self.assertTrue(self.usage.clear_cooldown("agy", A))
        self.assertFalse(self.usage.clear_cooldown("agy", A))
        self.assertIsNone(self.usage.active_cooldown("agy", A))

    def test_database_failures_never_raise(self):
        broken = AccountUsageStore(Path(self.dir) / "missing" / "deeper", clock=self.clock)
        self.assertFalse(broken.observe_record("codex", A, "m", "s", token_count(5)))
        self.assertIsNone(broken.record_cooldown("agy", A))
        self.assertEqual(broken.active_cooldowns("agy", [A]), {})
        self.assertFalse(broken.snapshot_for_engine("agy", [A])[A]["fresh"])

    def test_pruning_drops_old_events(self):
        self.usage.observe_record("agy", A, "g", "old", planner(1, inp=100))
        self.clock.advance(8 * 86400)
        self.usage.observe_record("agy", A, "g", "new", planner(1, inp=7))
        self.assertEqual(self.query("SELECT session_id FROM usage_events"), [("new",)])
        # The old session's step key stays, so a late re-scan still adds nothing.
        self.assertEqual(self.query("SELECT COUNT(*) FROM agy_usage_steps"), [(2,)])


class BalancedCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.usage = AccountUsageStore(self.root, clock=self.clock)
        self.store = EngineAccounts(self.root, root=self.root / "accounts", usage_store=self.usage)

    def pooled(self, engine="codex", count=2, policy="usage_balanced", default=False):
        keys = [ready(self.store, engine, name=f"U{i}")[0] for i in range(count)]
        self.store.change("pool", engine, members=(["default"] if default else []) + keys)
        self.store.change("policy", engine, model="m", policy=policy)
        return keys

    def rate(self, member, primary, secondary=None, sid=None):
        now = self.clock.now
        self.usage.observe_record("codex", member, "m", sid or f"s-{member}", token_count(
            primary=(primary, now + 3 * 3600), secondary=None if secondary is None else (secondary, now + 5 * 86400)))

    def tokens(self, member, total, sid=None, step=1):
        self.usage.observe_record("agy", member, "g", sid or f"s-{member}", planner(step, inp=total))

    def plant(self, member):
        path = _auth_path("codex", self.store.root / member)
        path.unlink()
        target = self.root / f"elsewhere-{member}"
        target.mkdir()
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(path))
        else:
            path.symlink_to(target, target_is_directory=True)
        self.addCleanup(os.unlink, path)


class UsageBalancedTests(BalancedCase):
    def test_missing_data_falls_back_to_round_robin_and_advances_the_cursor(self):
        a, b = self.pooled()
        picks = [self.store.select("codex", "m") for _ in range(3)]
        self.assertEqual([p.selected for p in picks], [a, b, a])
        self.assertEqual(picks[0].to_snapshot_routing(), {
            "strategy": "usage_balanced", "reason": "usage_stale_fallback_rr", "rule_version": 1,
            "selected": a, "pool_size": 2, "eligible_count": 2, "fallback_strategy": "round_robin",
            "stale_members": [a, b]})
        self.assertEqual(self.store._read()["cursors"]["codex"]["last"], a)
        # One fresh member is not enough: missing data is never read as zero usage.
        self.rate(a, 90)
        pick = self.store.select("codex", "m")
        self.assertEqual((pick.selected, pick.reason, pick.stale_members), (b, "usage_stale_fallback_rr", (b,)))
        self.assertNotIn(str(self.store.root), repr(pick.to_snapshot_routing()))

    def test_fresh_codex_rates_pick_the_lowest_bottleneck(self):
        a, b = self.pooled()
        self.rate(a, 50, 10)
        self.rate(b, 20, 60)
        for _ in range(3):
            pick = self.store.select("codex", "m")
            self.assertEqual(pick.to_snapshot_routing(), {
                "strategy": "usage_balanced", "reason": "pool_usage_balanced", "rule_version": 1,
                "selected": a, "pool_size": 2, "eligible_count": 2, "metric": "codex_rate_limit",
                "effective_load": 50.0, "inflight": 0})
        # A clear winner never moves the round-robin cursor.
        self.assertNotIn("codex", self.store._read()["cursors"])

    def test_inflight_sessions_damp_a_burst(self):
        a, b = self.pooled()
        self.rate(a, 10)
        self.rate(b, 20)
        self.assertEqual(self.store.select("codex", "m", inflight={a: 1}).selected, a)  # 15 < 20
        pick = self.store.select("codex", "m", inflight={a: 3})  # 25 > 20
        self.assertEqual((pick.selected, pick.effective_load, pick.inflight), (b, 20.0, 0))
        pick = self.store.select("codex", "m", inflight={a: 3, b: 2})  # 25 < 30
        self.assertEqual((pick.selected, pick.effective_load, pick.inflight), (a, 25.0, 3))

    def test_equal_loads_rotate_with_the_cursor(self):
        a, b, c = self.pooled(count=3)
        for member in (a, b, c):
            self.rate(member, 30)
        self.assertEqual([self.store.select("codex", "m").selected for _ in range(4)], [a, b, c, a])
        # Only the tied members rotate: c is busier now and is skipped.
        self.rate(c, 40, sid="s-c2")
        self.clock.advance(1)
        self.rate(c, 40, sid="s-c3")
        self.assertEqual([self.store.select("codex", "m").selected for _ in range(3)], [b, a, b])

    def test_stale_default_and_passed_resets_fall_back(self):
        a, = self.pooled(count=1, default=True)
        self.rate("default", 5)
        self.rate(a, 50)
        self.assertEqual(self.store.select("codex", "m").selected, "default")
        self.clock.advance(10 * 60 + 1)  # The system default's reading expires first.
        pick = self.store.select("codex", "m")
        self.assertEqual((pick.reason, pick.stale_members), ("usage_stale_fallback_rr", ("default",)))
        self.rate("default", 5)
        self.usage.observe_record("codex", a, "m", "x", token_count(primary=(50, self.clock.now + 30)))
        self.assertEqual(self.store.select("codex", "m").reason, "pool_usage_balanced")
        self.clock.advance(31)
        pick = self.store.select("codex", "m")
        self.assertEqual((pick.reason, pick.stale_members), ("usage_stale_fallback_rr", (a,)))

    def test_agy_uses_observed_tokens_with_an_inflight_floor(self):
        a, b = self.pooled(engine="agy")
        self.tokens(a, 100_000)
        self.tokens(b, 30_000)
        pick = self.store.select("agy", "m")
        self.assertEqual((pick.selected, pick.metric, pick.effective_load), (b, "observed_tokens", 30000.0))
        # Each in-flight session weighs at least AGY_INFLIGHT_TOKEN_STEP.
        pick = self.store.select("agy", "m", inflight={b: 3})
        self.assertEqual((pick.selected, pick.effective_load), (a, 100000.0))
        self.assertEqual(self.store.select("agy", "m", inflight={b: 2}).selected, b)
        self.assertEqual(30_000 + 2 * AGY_INFLIGHT_TOKEN_STEP, 80_000)
        # A big average session weighs more than the floor.
        self.tokens(b, 200_000, sid="big")
        self.assertEqual(self.store.select("agy", "m", inflight={a: 1}).selected, a)  # 100k+115k... vs 230k
        # Fresh quota readings for every candidate switch AGY to the percentage metric, labelled
        # distinctly from Codex's rate-limit metric.
        self.usage.record_passive_quota_snapshot("agy", a, primary_used_pct=80)
        self.usage.record_passive_quota_snapshot("agy", b, primary_used_pct=10)
        pick = self.store.select("agy", "m")
        self.assertEqual((pick.selected, pick.metric, pick.effective_load), (b, "rate_limit", 10.0))

    def test_request_key_reuses_the_first_pick(self):
        a, b = self.pooled()
        self.rate(a, 10)
        self.rate(b, 20)
        first = self.store.select("codex", "m", request_key="r1")
        self.rate(a, 90, sid="later")
        self.assertEqual(self.store.select("codex", "m", request_key="r1"), first)
        self.assertEqual(self.store.select("codex", "m", request_key="r2").selected, b)

    def test_without_a_usage_store_it_is_round_robin(self):
        store = EngineAccounts(self.root, root=self.store.root)
        a, b = self.pooled()
        picks = [store.select("codex", "m") for _ in range(3)]
        self.assertEqual([p.selected for p in picks], [a, b, a])
        self.assertEqual({p.reason for p in picks}, {"usage_stale_fallback_rr"})
        self.assertNotIn("usage", store.view())
        with self.assertRaisesRegex(ValueError, "用量记录不可用"):
            store.change("clear_cooldown", "codex", member=a)

    def test_policy_needs_a_usable_member_and_validate_never_moves_the_cursor(self):
        a, = (ready(self.store, "codex", name="Solo")[0],)
        with self.assertRaisesRegex(ValueError, "可用账号"):
            self.store.change("policy", "codex", model="m", policy="usage_balanced")
        self.store.change("pool", "codex", members=[a])
        self.store.change("policy", "codex", model="m", policy="usage_balanced")
        before = self.store.index.read_bytes()
        for _ in range(3):
            self.store.validate_selection("codex", "m")
        self.assertEqual(self.store.index.read_bytes(), before)
        self.store.change("disable", "codex", account=a)
        for call in (lambda: self.store.select("codex", "m"), lambda: self.store.validate_selection("codex", "m")):
            with self.assertRaisesRegex(ValueError, "轮询账号池"):
                call()

    def test_view_reports_usage_without_paths_or_secrets(self):
        a, b = self.pooled()
        agy, _ = ready(self.store, "agy", name="G")
        self.rate(a, 18, 6)
        self.tokens(agy, 42_000)
        self.usage.record_cooldown("codex", b)
        view = self.store.view(inflight={"codex": {a: 2}, "agy": {"default": 1}})
        usage = view["usage"]
        self.assertEqual(set(usage), {"agy", "codex"})
        self.assertEqual(set(usage["codex"]), {"default", a, b})
        self.assertEqual(set(usage["agy"]), {"default", agy})
        self.assertEqual((usage["codex"][a]["primary_used_pct"], usage["codex"][a]["secondary_used_pct"],
                          usage["codex"][a]["inflight"], usage["codex"][a]["fresh"]), (18.0, 6.0, 2, True))
        self.assertEqual(usage["codex"][b]["cooldown_reason"], "quota_exhausted")
        self.assertEqual(usage["codex"][b]["cooldown_until"], self.clock.now + DEFAULT_COOLDOWN_SEC)
        self.assertEqual((usage["agy"][agy]["window_tokens"], usage["agy"]["default"]["inflight"]), (42000, 1))
        self.assertNotIn("fresh_rate", usage["codex"][a])
        text = repr(view)
        self.assertNotIn(str(self.store.root), text)
        self.assertNotIn("local-test-marker", text)
        self.assertEqual(self.store.usage_view(), {**usage, "codex": {
            **usage["codex"], a: {**usage["codex"][a], "inflight": 0}}, "agy": {
            **usage["agy"], "default": {**usage["agy"]["default"], "inflight": 0}}})


class PoolCooldownTests(BalancedCase):
    def test_every_pool_policy_skips_a_cooling_member(self):
        a, b, c = self.pooled(count=3, policy="round_robin")
        self.usage.record_cooldown("codex", b)
        picks = [self.store.select("codex", "m") for _ in range(3)]
        self.assertEqual([p.selected for p in picks], [a, c, a])
        self.assertEqual(picks[0].to_snapshot_routing()["cooled_count"], 1)
        self.assertEqual(picks[0].eligible_count, 2)
        self.store.change("policy", "codex", model="w", policy="weighted_random")
        self.store._rng = Scripted(0.0, 0.99)
        draws = [self.store.select("codex", "w") for _ in range(2)]
        self.assertEqual([(d.selected, d.total_weight) for d in draws], [(a, 2), (c, 2)])
        self.store.change("policy", "codex", model="u", policy="usage_balanced")
        for member, pct in ((a, 70), (b, 1), (c, 40)):
            self.rate(member, pct)
        self.assertEqual(self.store.select("codex", "u").selected, c)

    def test_all_cooling_fails_closed_with_the_earliest_recovery(self):
        a, b = self.pooled(policy="round_robin")
        self.store.change("policy", "codex", model="u", policy="usage_balanced")
        self.store.change("policy", "codex", model="w", policy="weighted_random")
        now = self.clock.now
        self.usage.record_cooldown("codex", a, until_ts=now + 3600)
        self.usage.record_cooldown("codex", b, until_ts=now + 1800)
        when = time.strftime("%H:%M", time.localtime(now + 1800))
        before = self.store.index.read_bytes()
        rng = Scripted()
        self.store._rng = rng
        for model in ("m", "u", "w"):
            for call in (lambda: self.store.select("codex", model, request_key="r-" + model),
                         lambda: self.store.validate_selection("codex", model)):
                with self.subTest(model=model), self.assertRaisesRegex(ValueError, f"冷却.*{when}"):
                    call()
        self.assertEqual((self.store.index.read_bytes(), rng.calls, len(self.store._recent_selections)),
                         (before, 0, 0))
        # Clearing one cooldown in settings makes the pool usable again.
        self.store.change("clear_cooldown", "codex", member=b)
        self.assertEqual(self.store.select("codex", "m").selected, b)

    def test_weighted_zero_weight_left_while_positive_members_cool(self):
        a, b = self.pooled(policy="weighted_random")
        self.store.change("weight", "codex", member=b, weight=0)
        self.usage.record_cooldown("codex", a)
        with self.assertRaisesRegex(ValueError, "冷却"):
            self.store.select("codex", "m")
        self.usage.clear_cooldown("codex", a)
        self.store.change("weight", "codex", member=a, weight=0)
        with self.assertRaisesRegex(ValueError, "权重大于 0"):
            self.store.select("codex", "m")

    def test_fixed_binding_never_reroutes_while_cooling(self):
        a, b = self.pooled(policy="round_robin")
        self.store.change("bind", "codex", model="fixed", account=a)
        self.usage.record_cooldown("codex", a)
        for _ in range(2):
            pick = self.store.select("codex", "fixed")
            self.assertEqual((pick.account_id, pick.strategy), (a, "fixed"))
        self.store.validate_selection("codex", "fixed")

    def test_planted_link_fails_closed_even_on_a_cooled_or_stale_member(self):
        a, b = self.pooled(policy="round_robin")
        self.store.change("policy", "codex", model="u", policy="usage_balanced")
        self.store.change("policy", "codex", model="w", policy="weighted_random")
        self.rate(a, 10)
        self.usage.record_cooldown("codex", b)
        self.plant(b)
        before = self.store.index.read_bytes()
        for model in ("m", "u", "w"):
            for call in (lambda: self.store.select("codex", model), lambda: self.store.validate_selection("codex", model),
                         lambda: self.store.change("clear_cooldown", "codex", member=b)):
                with self.subTest(model=model), self.assertRaisesRegex(ValueError, "链接"):
                    call()
        self.assertEqual(self.store.index.read_bytes(), before)
        self.assertIsNotNone(self.usage.active_cooldown("codex", b))

    def test_clear_cooldown_validation(self):
        a, b = self.pooled(policy="round_robin")
        agy, _ = ready(self.store, "agy", name="G")
        self.usage.record_cooldown("codex", a)
        self.usage.record_cooldown("codex", "default")
        before = self.store.index.read_bytes()
        for kwargs in (dict(member=agy), dict(member="f" * 20), dict(member=None), dict(member="Default"),
                       dict(member=a, account=a), dict(member=a, model="m"), dict(member=a, name="x")):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.store.change("clear_cooldown", "codex", **kwargs)
        for action, kwargs in (("clear_cooldown", dict(member=a, weight=1)),
                               ("clear_cooldown", dict(member=a, members=[a])),
                               ("clear_cooldown", dict(member=a, policy="round_robin")),
                               ("rename", dict(account=a, name="x", member=a))):
            with self.subTest(action=action, kwargs=kwargs), self.assertRaisesRegex(ValueError, "参数无效"):
                self.store.change(action, "codex", **kwargs)
        self.assertIsNotNone(self.usage.active_cooldown("codex", a))
        view = self.store.change("clear_cooldown", "codex", member=a)
        self.assertEqual(view["pools"]["codex"], [a, b])
        self.assertIsNone(self.usage.active_cooldown("codex", a))
        self.store.change("clear_cooldown", "codex", member="default")
        self.assertIsNone(self.usage.active_cooldown("codex", "default"))
        self.assertEqual(self.store.index.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
