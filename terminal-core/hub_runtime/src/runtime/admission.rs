//! Plan and recheck under the writer. The network step owns no database,
//! terminal slot or writer guard.
use super::*;
use crate::critic::{Batch, Checked, Outcome, Spec};

#[derive(Default)]
pub(super) struct Reviews {
    // A dropped HTTP request cannot leave the command locked forever.
    open: HashMap<(String, String), (String, std::sync::Weak<()>)>,
}

impl Reviews {
    pub(super) fn occupied(&self, actor: &str, cid: &str) -> bool {
        self.open
            .get(&(actor.into(), cid.into()))
            .is_some_and(|(_, lease)| lease.strong_count() > 0)
    }
}

pub struct Plans {
    actor: String,
    command: Command,
    tasks: Vec<Command>,
    pending: Vec<(usize, Session)>,
    settings: String,
    _lease: Arc<()>,
}

pub enum Admission {
    Done(Value),
    Review(Box<Plans>, Batch),
}

impl Runtime {
    fn specs(&self, plans: &mut Plans) -> Result<Vec<Spec>> {
        let quotas = self.quotas()?;
        plans
            .pending
            .iter_mut()
            .map(|(i, s)| {
                self.store.dispatchable(s)?;
                self.revalidate(s, true)?;
                if s.usage == Some("pick")
                    && s.account.as_deref().is_some_and(|id| {
                        self.set
                            .accounts
                            .rests(&s.engine, s.model.as_deref(), id, &quotas)
                            > now_ms()
                    })
                {
                    return Err(Error(503, "accounts_exhausted"));
                }
                let guide = self.set.routing.effective(s.spawn["cwd"].as_str(), &quotas);
                let mut route = guide.clone();
                if let Some(o) = route.as_object_mut() {
                    o.remove("instructions");
                    o.remove("until_ms");
                }
                if !engines::features(&s.engine).interactive && route != s.route {
                    return Err(STALE);
                }
                Spec::new(
                    s,
                    &plans.tasks[*i].payload,
                    self.set.routing.revision,
                    guide["instructions"].as_str().unwrap_or_default(),
                )
            })
            .collect()
    }

    pub fn prepare(&mut self, actor: &str, c: Command) -> Result<Admission> {
        self.prepare_from(actor, c, None)
    }
    pub fn prepare_from(
        &mut self,
        actor: &str,
        c: Command,
        peer: Option<crate::caller::Peer>,
    ) -> Result<Admission> {
        c.validate()?;
        if !c.target.is_null() {
            return Err(INVALID);
        }
        if let Some(v) = self.store.receipt(actor, &c.command_id, Some(&c))? {
            if v["state"] != "incomplete" {
                return Ok(Admission::Done(v));
            }
        }
        if self.restarting {
            return Err(UNAVAILABLE);
        }
        let key = (actor.to_owned(), c.command_id.clone());
        let fingerprint = c.fingerprint();
        self.reviews
            .open
            .retain(|_, (_, lease)| lease.strong_count() > 0);
        if let Some((old, _)) = self.reviews.open.get(&key) {
            return Err(if *old == fingerprint {
                Error(503, "review_pending")
            } else {
                Error(409, "key_reuse")
            });
        }
        let tasks = match c.action.as_str() {
            "spawn_subagent" => vec![c.clone()],
            "spawn_subagents" => Self::several(&c, "tasks")?
                .0
                .iter()
                .enumerate()
                .map(|(i, task)| Command {
                    v: 1,
                    command_id: format!("{}.{i}", c.command_id),
                    action: "spawn_subagent".into(),
                    target: Value::Null,
                    payload: task.clone(),
                })
                .collect(),
            _ => return Err(INVALID),
        };
        let mut pending = vec![];
        for (i, t) in tasks.iter().enumerate() {
            if self.reviews.occupied(actor, &t.command_id) {
                return Err(Error(409, "key_reuse"));
            }
            match self.store.receipt(actor, &t.command_id, Some(t))? {
                Some(v) if !v["wait_handle"].is_string() => return Err(STALE),
                Some(_) => continue,
                None => {}
            }
            let mut s = self.plan(actor, &t.payload, &pending)?;
            if let Some(p) = &peer {
                let parent = p.ancestors.iter().find_map(|pid| {
                    self.workers
                        .values()
                        .find(|w| w.pid == *pid && w.exit.is_none() && !w.leaving())
                });
                if let Some(parent) =
                    parent.and_then(|w| self.store.session(actor, &w.binding.session_id).ok())
                {
                    s.spawned_by = json!({"session_id":parent.binding.session_id,"title":parent.spawn["title"].as_str().unwrap_or(&parent.agent_type)});
                } else if !c.command_id.starts_with("web-") {
                    s.spawned_by = json!({"process":p.process,"pid":p.pid});
                }
            }
            if c.action == "spawn_subagents" {
                s.group = Some(format!("{actor}/{}", c.command_id));
            }
            pending.push((i, s));
        }
        let mut plans = Plans {
            actor: actor.to_owned(),
            command: c,
            tasks,
            pending,
            settings: digest(&self.settings),
            _lease: Arc::new(()),
        };
        if plans.pending.is_empty() {
            return self.commit_plans(plans).map(Admission::Done);
        }
        let batch = self
            .store
            .begin_review(&self.gate, actor, self.specs(&mut plans)?)?;
        if batch.local() {
            return self.finish(plans, batch.checked()?).map(Admission::Done);
        }
        let lease = Arc::downgrade(&plans._lease);
        for (index, _) in &plans.pending {
            let t = &plans.tasks[*index];
            self.reviews.open.insert(
                (actor.into(), t.command_id.clone()),
                (t.fingerprint(), lease.clone()),
            );
        }
        self.reviews.open.insert(key, (fingerprint, lease));
        Ok(Admission::Review(Box::new(plans), batch))
    }

    pub fn finish(&mut self, mut plans: Plans, checked: Checked) -> Result<Value> {
        let actor = plans.actor.clone();
        let c = &plans.command;
        if let Some(v) = self.store.receipt(&actor, &c.command_id, Some(c))? {
            if v["state"] != "incomplete" {
                return Ok(v);
            }
        }
        if self.restarting || plans.settings != digest(&self.settings) {
            return Err(STALE);
        }
        for (i, t) in plans.tasks.iter().enumerate() {
            let receipt = self.store.receipt(&actor, &t.command_id, Some(t))?;
            if receipt.as_ref().is_some_and(|v| v["state"] == "deleted")
                || receipt.is_none() != plans.pending.iter().any(|(j, _)| i == *j)
            {
                return Err(STALE);
            }
        }
        let specs = self.specs(&mut plans)?;
        match self.store.finish_review(
            &mut self.gate,
            &actor,
            specs,
            checked,
            &plans.command,
            &plans.pending,
        )? {
            Outcome::Rejected(body) => Ok(body),
            Outcome::Admit(permits) => {
                for ((_, s), permit) in plans.pending.iter_mut().zip(permits) {
                    s.routing_audit = permit;
                }
                self.commit_plans(plans)
            }
        }
    }

    fn commit_plans(&mut self, plans: Plans) -> Result<Value> {
        let (actor, c) = (&plans.actor, &plans.command);
        let mut next = plans.pending.into_iter().peekable();
        if c.action == "spawn_subagent" {
            let s = next.next().ok_or(STALE)?.1;
            return self.admit(actor, c, s, "spawn", None);
        }
        let (_, mode) = Self::several(c, "tasks")?;
        self.batch(actor, c, &plans.tasks, "incomplete")?;
        let mut members = vec![];
        for (i, t) in plans.tasks.iter().enumerate() {
            members.push(if let Some((_, s)) = next.next_if(|(j, _)| *j == i) {
                self.admit(actor, t, s, "spawn", None)?
            } else {
                self.store
                    .receipt(actor, &t.command_id, Some(t))?
                    .ok_or(STALE)?
            });
        }
        let handles = members
            .iter()
            .map(|m| m["wait_handle"].as_str().ok_or(STALE).map(str::to_owned))
            .collect::<Result<Vec<_>>>()?;
        self.save_group(actor, c, mode, &handles, json!(members))
    }
}
