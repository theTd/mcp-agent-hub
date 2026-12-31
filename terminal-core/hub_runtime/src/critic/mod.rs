//! Pre-admission review. Only the model call leaves the single writer.
mod backend;
pub(crate) use backend::Backend;
mod decision;
mod ledger;
#[cfg(test)]
pub(crate) mod tests;
pub(crate) use ledger::{init, lookup, recent, refund, Permit};

use crate::contract::{
    digest, id, now_ms, Binding, Error, Result, Session, INVALID, REVIEWER, STALE,
};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use std::{
    collections::{HashMap, HashSet},
    time::{Duration, Instant},
};
use tokio::{sync::watch, task::JoinSet};

const BAD_TOKEN: Error = Error(400, "invalid_routing_override");
const PASS_TTL: Duration = Duration::from_secs(300);

pub(crate) const NEXT_ACTIONS_SINGLE: &str = "Both WARNING and HIGH_RISK rejections can be overridden. Prefer following the recommendation: skip the spawn if unnecessary, or reroute and call again with a new command_id (without review_token). If this is a false positive or you must keep this route, resubmit with a new command_id, the exact same specification, rejected_specs[0].review_token, and a concrete single-line routing_override_reason (do not modify task/model/fields or reuse command_id).";
pub(crate) const NEXT_ACTIONS_BATCH: &str = "Both WARNING and HIGH_RISK rejections can be overridden. No new workers were started for the rejected specs. For each entry in rejected_specs (matched by index), either follow the recommendation (drop or reroute it without review_token), or keep that task unchanged and attach its review_token plus a concrete single-line routing_override_reason, then resubmit with a new command_id. Unchanged passing tasks stay cached for 5 minutes.";
pub(crate) const NEXT_ACTIONS_REPLAY: &str = "This rejection receipt is final and omits the one-use review_token(s) issued on the first rejection. Both WARNING and HIGH_RISK rejections can be overridden: submit a new command_id, either rerouting per recommendation (without review_token) or resubmitting the exact same specification(s) with the original review_token(s) and a concrete single-line routing_override_reason.";

struct Proof {
    hash: String,
    reason: String,
}

/// Call only on new plans. Never include a generated session id in the route
/// fingerprint: the second attempt has a fresh binding even on a perfect match.
pub(crate) struct Spec {
    actor: String,
    binding: Binding,
    launch: String,
    key: String,
    selected: Value,
    input: Value,
    proof: Option<Proof>,
    work: bool,
}

fn launch(s: &Session) -> String {
    digest(&(
        &s.agent_type,
        &s.engine,
        &s.task,
        &s.model,
        &s.account,
        &s.route,
        &s.spawn,
    ))
}

impl Spec {
    pub fn new(s: &Session, payload: &Value, revision: i64, instructions: &str) -> Result<Self> {
        let field = |name: &str| match payload.get(name) {
            None | Some(Value::Null) => Ok(""),
            Some(Value::String(v)) => Ok(v.as_str()),
            _ => Err(INVALID),
        };
        let token = field("review_token")?;
        let reason = field("routing_override_reason")?;
        let proof = if token.trim().is_empty() && reason.trim().is_empty() {
            None
        } else {
            if !token
                .strip_prefix("rtok_")
                .is_some_and(|t| t.len() == 32 && t.bytes().all(|b| b.is_ascii_hexdigit()))
                || !decision::plain(reason, 300)
                || reason.chars().filter(|c| c.is_alphanumeric()).count() < 2
                || matches!(
                    reason.trim().to_ascii_lowercase().as_str(),
                    "ok" | "n/a" | "none" | "null" | "todo" | "test" | "无理由"
                )
            {
                return Err(BAD_TOKEN);
            }
            Some(Proof {
                hash: digest(&token),
                reason: reason.trim().into(),
            })
        };
        let brief = field("brief_markdown")?;
        let selected = json!({"agent_type":s.agent_type,"engine":s.engine,"effective_model":s.model,
            "effective_thinking_level":s.spawn["thinking_level"]});
        let input = json!({"instructions":instructions,"task":s.task,"brief_markdown":brief,
            "routing_reason":field("routing_reason")?,"user_directive":field("user_directive")?,
            "effective_selection":{"agent_type":s.agent_type,"engine":s.engine,"model":s.model,
                "thinking_level":s.spawn["thinking_level"]}});
        let launch = launch(s);
        let key = digest(&(
            &s.owner,
            &launch,
            revision,
            &input,
            &payload["approval_reviewer"],
            &payload["auto_approve_once_prefixes"],
            &payload["extra_args"],
        ));
        let work = s.engine != "pwsh" && (!s.task.trim().is_empty() || !brief.trim().is_empty());
        Ok(Self {
            actor: s.owner.clone(),
            binding: s.binding.clone(),
            launch,
            key,
            selected,
            input,
            proof,
            work,
        })
    }
    fn stamp(&self) -> String {
        digest(&(&self.key, self.proof.as_ref().map(|p| (&p.hash, &p.reason))))
    }
}

pub(crate) struct Gate {
    owner: String,
    backend: Option<Backend>,
    enabled: bool,
    epoch: String,
    changed: watch::Sender<()>,
    passes: HashMap<String, (Instant, Value)>,
    refusals: u64,
}

impl Gate {
    pub fn open(db: &Connection, owner: &str, backend: Option<Backend>) -> Result<Self> {
        ledger::init(db)?;
        let config = digest(&(owner, backend.as_ref().map(Backend::identity)));
        let enabled = db
            .query_row(
                "SELECT enabled FROM critic_switch WHERE config=?",
                [&config],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or_else(|| backend.as_ref().is_some_and(Backend::enabled));
        let epoch = id("gate-");
        db.execute(
            "INSERT OR REPLACE INTO critic_switch VALUES(1,?,?,?)",
            params![config, enabled, epoch],
        )?;
        Ok(Self {
            owner: owner.into(),
            backend,
            enabled,
            epoch,
            changed: watch::channel(()).0,
            passes: HashMap::new(),
            refusals: 0,
        })
    }
    fn owner(&self, actor: &str) -> Result<()> {
        if actor != self.owner {
            Err(Error(403, "owner_only"))
        } else {
            Ok(())
        }
    }
    pub fn settings(&self, actor: &str) -> Result<Value> {
        self.owner(actor)?;
        let mut v = self
            .backend
            .as_ref()
            .map(Backend::settings)
            .unwrap_or_else(|| json!({}));
        v["configured"] = json!(self.backend.is_some());
        v["enabled"] = json!(self.enabled);
        Ok(v)
    }
    pub fn probe(&self, actor: &str) -> Result<Backend> {
        self.owner(actor)?;
        self.backend
            .clone()
            .ok_or(Error(409, "critic_not_configured"))
    }
    pub fn enable(&mut self, db: &Connection, actor: &str, enabled: bool) -> Result<Value> {
        self.owner(actor)?;
        if enabled && self.backend.is_none() {
            return Err(Error(409, "critic_not_configured"));
        }
        if self.enabled != enabled {
            let epoch = id("gate-");
            if db.execute(
                "UPDATE critic_switch SET enabled=?,epoch=? WHERE epoch=?",
                params![enabled, epoch, self.epoch],
            )? != 1
            {
                return Err(STALE);
            }
            self.epoch = epoch;
            self.enabled = enabled;
            self.passes.clear();
            self.changed.send_replace(());
        }
        self.settings(actor)
    }

    /// Validate the entire vector (including every token) before the first call.
    pub fn begin(&self, db: &Connection, actor: &str, specs: Vec<Spec>) -> Result<Batch> {
        if specs.is_empty() || specs.len() > 32 {
            return Err(INVALID);
        }
        let mut seen = HashSet::new();
        let mut items = vec![];
        let mut jobs = HashMap::new();
        for (i, mut s) in specs.into_iter().enumerate() {
            if s.actor != actor {
                return Err(STALE);
            }
            let stamp = s.stamp();
            s.key = digest(&(&self.epoch, &s.key));
            let active = self.enabled && s.work && actor != self.owner && actor != REVIEWER;
            let review = if let Some(p) = &s.proof {
                if !active
                    || !seen.insert(p.hash.clone())
                    || self
                        .backend
                        .as_ref()
                        .is_some_and(|b| b.sensitive(&p.reason))
                {
                    return Err(BAD_TOKEN);
                }
                Some(ledger::granted(db, &s)?)
            } else if !active {
                None
            } else if let Some((_, row)) = self
                .passes
                .get(&s.key)
                .filter(|(t, _)| t.elapsed() < PASS_TTL)
            {
                Some(row.clone())
            } else {
                // One answer per identical spec in a batch, even with a nondeterministic provider.
                let entry = jobs.entry(s.key).or_insert_with(|| (Vec::new(), s.input));
                entry.0.push(i);
                Some(fault("internal_error"))
            };
            items.push((stamp, review));
        }
        let mut jobs: Vec<_> = jobs.into_values().collect();
        jobs.sort_by_key(|(indices, _)| indices[0]);
        Ok(Batch {
            checked: Checked {
                epoch: self.epoch.clone(),
                refusals: self.refusals,
                items,
            },
            jobs,
            backend: self.backend.clone(),
            changed: self.changed.subscribe(),
        })
    }

    /// Re-resolve plans and call under the writer lock. Keep it through admission.
    #[cfg(test)]
    fn finish(
        &mut self,
        db: &mut Connection,
        actor: &str,
        specs: Vec<Spec>,
        checked: Checked,
    ) -> Result<Outcome> {
        self.finish_with(db, actor, specs, checked, |_, _| Ok(()))
    }

    pub fn finish_with(
        &mut self,
        db: &mut Connection,
        actor: &str,
        specs: Vec<Spec>,
        checked: Checked,
        rejected: impl FnOnce(&rusqlite::Transaction<'_>, &mut Value) -> Result<()>,
    ) -> Result<Outcome> {
        let changed = self.epoch != checked.epoch;
        if checked.items.len() != specs.len() || (changed && self.enabled) {
            return Err(STALE);
        }
        let mut all = vec![];
        let mut fresh = vec![];
        for (mut s, (stamp, mut review)) in specs.into_iter().zip(checked.items) {
            if s.actor != actor || stamp != s.stamp() {
                return Err(STALE);
            }
            s.key = digest(&(&self.epoch, &s.key));
            if s.proof.is_some() {
                if changed {
                    return Err(BAD_TOKEN);
                }
                review = Some(ledger::granted(db, &s)?);
            } else if changed && review.is_some() {
                review = Some(fault("disabled_during_review"));
            } else if let Some(cached) = review
                .as_ref()
                .filter(|r| r.get("reviewed_at_ms").is_some())
            {
                if self
                    .passes
                    .get(&s.key)
                    .is_none_or(|(time, row)| time.elapsed() >= PASS_TTL || row != cached)
                {
                    return Err(STALE);
                }
            }
            if let Some(row) = review
                .as_mut()
                .filter(|r| r.get("reviewed_at_ms").is_none())
            {
                row["reviewed_at_ms"] = json!(now_ms());
                if row["status"] == "complete" {
                    row["selected"] = s.selected.take();
                    // Only new model passes qualify, including the model's OVERRIDE.
                    // Caller grants and cache hits never populate or renew the cache.
                    if s.proof.is_none()
                        && self.refusals == checked.refusals
                        && matches!(
                            row["verdict"].as_str(),
                            Some("MATCH" | "UNCERTAIN" | "OVERRIDE")
                        )
                    {
                        fresh.push((s.key.clone(), row.clone()));
                    }
                }
            }
            all.push((s, review));
        }
        let blocks = |v: &Value| {
            v["overridden"] != true
                && matches!(v["verdict"].as_str(), Some("WARNING" | "HIGH_RISK"))
        };
        let mut refusal = None;
        let mut blocked = all
            .iter()
            .filter(|(_, r)| r.as_ref().is_some_and(blocks))
            .peekable();
        if blocked.peek().is_some() {
            // Older in-flight batches must not refill an invalidated pass.
            self.refusals += 1;
            for (s, _) in blocked {
                self.passes.remove(&s.key);
            }
            let tx = db.transaction()?;
            let mut denied = vec![];
            for (i, (s, row)) in all.iter().enumerate() {
                let Some(row) = row else { continue };
                if blocks(row) {
                    let mut entry = ledger::prelaunch(&tx, s, row, true)?;
                    entry["index"] = json!(i);
                    entry["override_allowed"] = json!(true);
                    denied.push(entry);
                } else if row["status"] == "unreviewed" {
                    ledger::prelaunch(&tx, s, row, false)?;
                }
            }
            let mut body = Error(409, "routing_audit_rejected").body();
            body["state"] = json!("rejected");
            body["rejected_count"] = json!(denied.len());
            body["passed_count"] = json!(all.len() - denied.len());
            body["rejected_specs"] = Value::Array(denied);
            body["next_actions"] = json!(if all.len() == 1 {
                NEXT_ACTIONS_SINGLE
            } else {
                NEXT_ACTIONS_BATCH
            });
            rejected(&tx, &mut body)?;
            tx.commit()?;
            refusal = Some(body);
        }
        if !fresh.is_empty() {
            self.passes.retain(|_, (t, _)| t.elapsed() < PASS_TTL);
            for (key, row) in fresh {
                if self.passes.len() >= 512 {
                    break;
                }
                self.passes
                    .entry(key)
                    .or_insert_with(|| (Instant::now(), row));
            }
        }
        if let Some(body) = refusal {
            return Ok(Outcome::Rejected(body));
        }
        Ok(Outcome::Admit(
            all.into_iter()
                .map(|(s, v)| v.map(|r| Permit::new(s, &self.epoch, r)))
                .collect(),
        ))
    }
}

fn fault(code: &str) -> Value {
    json!({"status":"unreviewed","reason_code":code})
}

pub(crate) enum Outcome {
    Admit(Vec<Option<Permit>>),
    Rejected(Value),
}
pub(crate) struct Checked {
    epoch: String,
    refusals: u64,
    items: Vec<(String, Option<Value>)>,
}
pub(crate) struct Batch {
    checked: Checked,
    jobs: Vec<(Vec<usize>, Value)>,
    backend: Option<Backend>,
    changed: watch::Receiver<()>,
}

impl Batch {
    pub fn local(&self) -> bool {
        self.jobs.is_empty()
    }
    pub fn checked(self) -> Result<Checked> {
        if !self.local() {
            return Err(STALE);
        }
        Ok(self.checked)
    }
    /// No database, writer guard, credentials from the caller or engine runtime here.
    pub async fn review(mut self) -> Checked {
        if self.changed.has_changed().unwrap_or(true) {
            return self.checked;
        }
        let mut set = JoinSet::new();
        if let Some(backend) = self.backend {
            for (i, data) in self.jobs {
                let b = backend.clone();
                set.spawn(async move {
                    let start = std::time::Instant::now();
                    let mut row = decision::review(b, data).await.unwrap_or_else(fault);
                    row["latency_ms"] = json!(start.elapsed().as_millis());
                    (i, row)
                });
            }
        }
        while !set.is_empty() {
            tokio::select! {
                _=self.changed.changed()=>break,
                result=set.join_next()=>if let Some(Ok((indices,row)))=result {
                    for i in indices {self.checked.items[i].1=Some(row.clone());}
                }
            }
        }
        self.checked
    }
}
