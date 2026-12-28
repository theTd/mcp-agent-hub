//! Numeric evidence only. A missing reading is never treated as zero.
//! Workers and successive settings overlays of a single runtime share a meter.
use super::*;
use rusqlite::{params, Connection};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeSet,
    sync::{Arc, Mutex},
};

const MINUTE: i64 = 60_000;
const WINDOW: i64 = 300 * MINUTE;
#[derive(Clone, Default)]
pub(crate) struct Usage {
    readings: Arc<Mutex<BTreeMap<(String, String), Reading>>>,
    codex: Arc<BTreeSet<String>>,
}

#[derive(Default)]
struct Reading {
    rate: Option<Rate>,
    pruned_ms: i64,
    // A re-read of the same planner step must not refresh its observation.
    steps: BTreeMap<(String, i64), (i64, u64)>,
}

#[derive(Default, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Rate {
    at_ms: i64,
    primary_used_pct: Option<f64>,
    secondary_used_pct: Option<f64>,
    primary_resets_at_ms: Option<i64>,
    secondary_resets_at_ms: Option<i64>,
}

#[derive(Default, Serialize)]
struct Snapshot {
    #[serde(flatten)]
    rate: Rate,
    window_tokens: u64,
    avg_session_tokens: u64,
    fresh_rate: bool,
    fresh_tokens: bool,
    fresh: bool,
}

impl Reading {
    fn snapshot(&self, id: &str, now: i64) -> Snapshot {
        let recent = |at: i64, ttl: i64| {
            at > 0 && at <= now && now - at <= if id == DEFAULT { 10 * MINUTE } else { ttl }
        };
        let rate = self.rate.clone().unwrap_or_default();
        let fresh_rate = recent(rate.at_ms, 30 * MINUTE)
            && [rate.primary_resets_at_ms, rate.secondary_resets_at_ms]
                .into_iter()
                .flatten()
                .all(|reset| reset > now);
        let mut sessions = BTreeSet::new();
        let mut window_tokens = 0u64;
        let mut fresh_tokens = false;
        for ((sid, _), &(at, total)) in &self.steps {
            if at >= now - WINDOW && at <= now {
                sessions.insert(sid);
                window_tokens = window_tokens.saturating_add(total);
                fresh_tokens |= recent(at, WINDOW);
            }
        }
        let avg_session_tokens = window_tokens / sessions.len().max(1) as u64;
        Snapshot {
            rate,
            window_tokens,
            avg_session_tokens,
            fresh_rate,
            fresh_tokens,
            fresh: fresh_rate || fresh_tokens,
        }
    }
}

impl Rate {
    fn from_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            at_ms: row.get(1)?,
            primary_used_pct: row.get(2)?,
            secondary_used_pct: row.get(3)?,
            primary_resets_at_ms: row.get(4)?,
            secondary_resets_at_ms: row.get(5)?,
        })
    }

    fn valid(&self, now: i64) -> bool {
        self.at_ms > 0
            && self.at_ms <= now
            && (self.primary_used_pct.is_some() || self.secondary_used_pct.is_some())
            && [
                (self.primary_used_pct, self.primary_resets_at_ms),
                (self.secondary_used_pct, self.secondary_resets_at_ms),
            ]
            .into_iter()
            .all(|(pct, reset)| {
                pct.is_none_or(|p| (0.0..=100.0).contains(&p))
                    && reset.is_none_or(|at| pct.is_some() && at > self.at_ms)
            })
    }
}

impl Usage {
    // Settings share readings, but each worker keeps its own approved logins.
    pub(crate) fn scoped(&self, accounts: &Accounts) -> Self {
        let ids = accounts
            .accounts
            .keys()
            .filter(|id| accounts.known("codex", id))
            .cloned()
            .collect();
        Self {
            readings: self.readings.clone(),
            codex: Arc::new(ids),
        }
    }
    fn known_codex(&self, id: &str) -> bool {
        id == DEFAULT || self.codex.contains(id)
    }
    fn publish(&self, engine: &str, id: &str, rate: Rate) {
        let mut all = self.readings.lock().unwrap();
        let r = all.entry((engine.into(), id.into())).or_default();
        if r.rate.as_ref().is_none_or(|old| old.at_ms <= rate.at_ms) {
            r.rate = Some(rate);
        }
    }
    pub fn import(&self, rows: &Value) {
        for row in rows.as_array().into_iter().flatten() {
            let (Some(engine), Some(id)) = (row["engine"].as_str(), row["account"].as_str()) else {
                continue;
            };
            if !key(id) || !(engine == "agy" || engine == "codex" && self.known_codex(id)) {
                continue;
            }
            let Value::Object(mut fields) = row.clone() else {
                continue;
            };
            fields.remove("engine");
            fields.remove("account");
            if let Ok(rate) = Rate::deserialize(&Value::Object(fields)) {
                if rate.valid(now_ms()) {
                    self.publish(engine, id, rate);
                }
            }
        }
    }
    /// One database per runtime. An old watermark prevents replay even
    /// after the step has left the five-hour window. Preserve imported rates.
    pub(crate) fn restore(&self, db: &Connection) -> rusqlite::Result<()> {
        db.execute_batch(
            "CREATE TABLE IF NOT EXISTS codex_account_rates(
            account TEXT PRIMARY KEY, at_ms INTEGER NOT NULL,
            primary_used_pct REAL, secondary_used_pct REAL,
            primary_resets_at_ms INTEGER, secondary_resets_at_ms INTEGER
            ) STRICT, WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS agy_account_steps(
            account TEXT NOT NULL, session TEXT NOT NULL, step INTEGER NOT NULL,
            at_ms INTEGER NOT NULL, tokens INTEGER NOT NULL,
            PRIMARY KEY(account, session, step)) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS agy_account_time ON agy_account_steps(at_ms);",
        )?;
        let now = now_ms();
        db.execute(
            "DELETE FROM agy_account_steps WHERE at_ms < ?",
            [now - 30 * 24 * 60 * MINUTE],
        )?;
        let mut query = db.prepare(
            "SELECT account,session,step,at_ms,tokens FROM agy_account_steps
            WHERE at_ms BETWEEN ? AND ? AND tokens > 0 AND step >= 0",
        )?;
        let mut rows = query.query(params![now - WINDOW, now])?;
        while let Some(row) = rows.next()? {
            let id: String = row.get(0)?;
            let sid: String = row.get(1)?;
            if key(&id) && key(&sid) {
                self.step(
                    &id,
                    &sid,
                    row.get(2)?,
                    row.get(3)?,
                    row.get::<_, i64>(4)? as u64,
                );
            }
        }
        // Retain the latest timestamp even after expiry. An older imported
        // reading must not become current again when a window resets.
        let mut query = db.prepare(
            "SELECT account,at_ms,primary_used_pct,secondary_used_pct,
            primary_resets_at_ms,secondary_resets_at_ms FROM codex_account_rates",
        )?;
        let mut rows = query.query([])?;
        while let Some(row) = rows.next()? {
            let (Ok(id), Ok(rate)) = (row.get::<_, String>(0), Rate::from_row(row)) else {
                continue;
            };
            if self.known_codex(&id) && rate.valid(now) {
                self.publish("codex", &id, rate);
            }
        }
        Ok(())
    }

    fn step(&self, id: &str, sid: &str, step: i64, at: i64, n: u64) {
        let mut all = self.readings.lock().unwrap();
        let reading = all.entry(("agy".into(), id.into())).or_default();
        let now = now_ms();
        if now - reading.pruned_ms >= MINUTE {
            reading.steps.retain(|_, (at, _)| *at >= now - WINDOW);
            reading.pruned_ms = now;
        }
        let pair = reading.steps.entry((sid.into(), step)).or_default();
        if pair.1 < n {
            *pair = (at, n);
        }
    }

    /// Called only after verifying the worker, turn and native session.
    pub(crate) fn record(
        &self,
        db: &Connection,
        s: &Session,
        facts: &Value,
    ) -> rusqlite::Result<()> {
        let id = s.account.as_deref().unwrap_or(DEFAULT);
        let sid = &s.binding.session_id;
        if !key(id) || !key(sid) {
            return Ok(());
        }
        if s.engine == "codex" {
            let Some(raw @ Value::Object(_)) = facts.get("account_rate") else {
                return Ok(());
            };
            let Ok(rate) = Rate::deserialize(raw) else {
                return Ok(());
            };
            if !self.known_codex(id) || !rate.valid(now_ms()) {
                return Ok(());
            }
            let tx = db.unchecked_transaction()?;
            let changed = tx.execute(
                "INSERT INTO codex_account_rates
                (account,at_ms,primary_used_pct,secondary_used_pct,primary_resets_at_ms,secondary_resets_at_ms)
                VALUES(?,?,?,?,?,?) ON CONFLICT(account) DO UPDATE SET
                at_ms=excluded.at_ms,primary_used_pct=excluded.primary_used_pct,
                secondary_used_pct=excluded.secondary_used_pct,
                primary_resets_at_ms=excluded.primary_resets_at_ms,
                secondary_resets_at_ms=excluded.secondary_resets_at_ms
                WHERE excluded.at_ms > codex_account_rates.at_ms",
                params![id, rate.at_ms, rate.primary_used_pct, rate.secondary_used_pct,
                    rate.primary_resets_at_ms, rate.secondary_resets_at_ms],
            )?;
            tx.commit()?;
            if changed != 0 {
                self.publish("codex", id, rate);
            }
            return Ok(());
        }
        if s.engine != "agy" {
            return Ok(());
        }
        let Some(rows) = facts.get("account_tokens").and_then(Value::as_array) else {
            return Ok(());
        };
        let mut steps = BTreeMap::new();
        for row in rows {
            if let (Some(step), Some(n)) = (row[0].as_i64(), row[1].as_i64()) {
                if step >= 0 && n > 0 {
                    let total = steps.entry(step).or_insert(0);
                    *total = n.max(*total);
                }
            }
        }
        if steps.is_empty() {
            return Ok(());
        }
        let now = now_ms();
        let tx = db.unchecked_transaction()?;
        {
            let mut put = tx.prepare("INSERT INTO agy_account_steps(account,session,step,at_ms,tokens)
                VALUES(?,?,?,?,?) ON CONFLICT(account,session,step) DO UPDATE
                SET at_ms=excluded.at_ms,tokens=excluded.tokens WHERE excluded.tokens > agy_account_steps.tokens")?;
            for (&step, total) in &mut steps {
                if put.execute(params![id, sid, step, now, *total])? == 0 {
                    *total = 0;
                }
            }
        }
        tx.commit()?;
        // No meter mutex is held across SQL and no failed write is published.
        for (step, n) in steps {
            if n != 0 {
                self.step(id, sid, step, now, n as u64);
            }
        }
        Ok(())
    }
    pub fn view(&self, accounts: &Accounts) -> Value {
        let mut out = json!({});
        for ((engine, id), r) in self.readings.lock().unwrap().iter() {
            if accounts.known(engine, id) {
                out[engine][id] = json!(r.snapshot(id, now_ms()));
            }
        }
        out
    }
    pub fn balance<'a>(
        &self,
        engine: &str,
        pool: Vec<&'a String>,
        now: i64,
        busy: impl Fn(&str) -> usize,
    ) -> Option<&'a String> {
        let first = *pool.first()?;
        let all = self.readings.lock().unwrap();
        let readings = pool.iter().map(|id| {
            all.get(&(engine.into(), (*id).clone()))
                .map(|r| r.snapshot(id, now))
        });
        let Some(readings) = readings.collect::<Option<Vec<_>>>() else {
            return Some(first);
        };
        drop(all);
        let rate = readings.iter().all(|s| s.fresh_rate);
        if !rate && (engine != "agy" || !readings.iter().all(|s| s.fresh_tokens)) {
            return Some(first);
        }
        let load = |id: &str, s: &Snapshot| {
            let active = busy(id) as f64;
            if rate {
                let r = &s.rate;
                r.primary_used_pct
                    .unwrap_or_default()
                    .max(r.secondary_used_pct.unwrap_or_default())
                    + 5.0 * active
            } else {
                s.window_tokens as f64 + s.avg_session_tokens.max(25_000) as f64 * active
            }
        };
        pool.into_iter()
            .zip(&readings)
            .map(|(id, s)| (id, load(id, s)))
            .min_by(|a, b| a.1.total_cmp(&b.1))
            .map(|(id, _)| id)
    }
}

/// Strip the native response down to two percentages and reset times at
/// receipt. A different limit id is not comparable to the main Codex plan.
pub(crate) fn codex_rate(rate: &Value) -> Option<Value> {
    if !rate["limitId"].is_null() && rate["limitId"] != "codex" {
        return None;
    }
    let mut out = json!({"at_ms":now_ms()});
    for name in ["primary", "secondary"] {
        let window = &rate[name];
        if window.is_null() {
            continue;
        }
        let used = window["usedPercent"]
            .as_f64()
            .filter(|v| (0.0..=100.0).contains(v))?;
        out[format!("{name}_used_pct")] = json!(used);
        if !window["resetsAt"].is_null() {
            out[format!("{name}_resets_at_ms")] =
                json!(window["resetsAt"].as_i64()?.checked_mul(1000)?);
        }
    }
    (out.get("primary_used_pct").is_some() || out.get("secondary_used_pct").is_some())
        .then_some(out)
}

pub(crate) fn agy_tokens(row: &Value) -> Option<(i64, u64)> {
    let count = |v: &Value| {
        ["input_tokens", "cache_read_tokens", "output_tokens"]
            .into_iter()
            .filter_map(|k| v[k].as_u64())
            .try_fold(0u64, u64::checked_add)
            .filter(|n| *n > 0)
    };
    Some((
        row["step_index"].as_i64()?,
        count(row).or_else(|| count(&row["usage"]))?,
    ))
}
