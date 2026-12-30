//! The approval policy at work. A card it may answer is held until it has been
//! judged. Whatever it does not answer goes to the caller, with the reason.
use super::*;
use crate::policy;

const INSPECT: Duration = Duration::from_secs(5);
/// How soon a review that found no room asks again.
const AGAIN: Duration = Duration::from_secs(1);

/// One card on its way through the policy.
pub(super) struct Judge {
    request_id: String,
    step: Step,
    /// The review that has ended, and what it said.
    verdict: Option<(String, Option<String>)>,
}
impl Judge {
    /// The session that reads the card right now.
    pub fn reviewer(self) -> Option<String> {
        match self.step {
            Step::Review { reviewer, .. } => reviewer,
            Step::Backend { task, .. } => {
                task.abort();
                None
            }
            _ => None,
        }
    }
}
enum Step {
    /// The files behind the card, read away from the writer.
    Facts(mpsc::Receiver<Value>, Instant),
    /// A model reads it in a session of its own.
    Review {
        id: String,
        reviewer: Option<String>,
        until: Instant,
    },
    Backend {
        id: String,
        task: tokio::task::JoinHandle<()>,
        result: mpsc::Receiver<Option<String>>,
        until: Instant,
    },
    Later(Instant),
}

/// What the Hub itself knows. Nothing here comes from the engine's text.
pub(super) fn context(s: &Session, set: Option<&Switches>, data: &Path) -> Value {
    let b = &s.binding;
    let private = set.map(|set| {
        let profile = set.profiles.get(&s.agent_type);
        let own = profile.into_iter().flat_map(|p| {
            let home = p.env.get("CODEX_HOME").map(PathBuf::from);
            [Some(p.home.clone()), home]
        });
        own.flatten()
            .chain(set.logins().cloned())
            .collect::<Vec<_>>()
    });
    let request = s.request.as_ref();
    json!({"now_ms":now_ms(),"requested_at_ms":request.map(|r| r.at_ms),"task_id":b.task_id,
        "session_id":b.session_id,"session_instance":b.session_instance,"turn_id":b.turn_id,
        "engine":s.engine,"cwd":s.spawn["cwd"],"extra_roots":s.spawn["extra_roots"],
        "engine_private":private,"forbidden":[data],
        "group":s.group,
        "task":{"review_notes":s.spawn["approval_reviewer_notes"],"title":s.spawn["title"],"text":s.task,
            "turn_id":s.intent.as_ref().map(|i| &i.turn_id),"message":s.intent.as_ref().map(|i| &i.text)},
        "screen_matched":request.is_some_and(|r| !r.incomplete_command)})
}
/// The file with the tokens of this Hub is as closed as its data.
pub(super) fn forbid(context: &mut Value, secret: Option<&Path>) {
    if let (Some(list), Some(file)) = (context["forbidden"].as_array_mut(), secret) {
        list.push(json!(file));
    }
}
pub(super) fn command(action: &str, target: Value, payload: Value) -> Command {
    Command {
        v: 1,
        command_id: id("policy-"),
        action: action.into(),
        target,
        payload,
    }
}

impl Runtime {
    /// Take every held card one step on. Returns when to look again.
    pub(super) fn judge(&mut self) -> Option<Instant> {
        let held = self
            .workers
            .iter()
            .filter(|(_, w)| !w.owner.is_empty() && (w.judge.is_some() || w.held && w.ready()));
        let held = held.map(|(id, _)| id.clone()).collect::<Vec<_>>();
        let looks = held.iter().filter_map(|id| match self.judge_one(id) {
            Ok(next) => next,
            Err(_) => Some(Instant::now() + Duration::from_millis(500)),
        });
        looks.min()
    }
    fn judge_one(&mut self, instance: &str) -> Result<Option<Instant>> {
        let now = Instant::now();
        let w = self.workers.get_mut(instance).ok_or(UNKNOWN)?;
        let (owner, sid) = (w.owner.clone(), w.binding.session_id.clone());
        let s = self.store.session(&owner, &sid)?;
        let live = s.binding == w.binding && !s.settled() && s.closing.is_none();
        let held = |r: &&Request| live && r.held && r.claim.is_none();
        let open = s.request.as_ref().filter(held);
        let same = |j: &Judge| open.is_some_and(|r| r.request_id == j.request_id);
        if let Some(old) = w.judge.take_if(|j| !same(j)) {
            // Someone answered, or the engine went on.
            self.store
                .rule(&context(&s, None, &self.data), &Audit::Withdraw)?;
            self.dismiss(old.reviewer());
            self.wake.notify_one();
            return Ok(None);
        }
        let Some(req) = open else {
            w.held = false;
            return Ok(None);
        };
        let request = json!(req);
        let judge_id = req.request_id.clone();
        let mut context = context(&s, Some(&self.set), &self.data);
        forbid(&mut context, self.secret.as_deref());
        if req.advice["reason"] == "input_refused" {
            let mut advice = req.advice.clone();
            advice["principle_required"] = json!(req.principle_required);
            return self.release(s, &context, &request, advice);
        }
        let verdict = match w.judge.as_mut() {
            None => None,
            Some(judge) => match &judge.step {
                Step::Facts(facts, until) => {
                    context["facts"] = match facts.try_recv() {
                        Ok(facts) => facts,
                        Err(mpsc::TryRecvError::Empty) if now < *until => return Ok(Some(*until)),
                        Err(_) => Value::Null,
                    };
                    let verdict = judge.verdict.take();
                    w.judge = None;
                    w.disk = Some((judge_id, context["facts"].clone()));
                    return self.rule(s, context, request, verdict);
                }
                Step::Backend {
                    id,
                    result,
                    until,
                    task,
                } => {
                    let reply = match result.try_recv() {
                        Ok(v) if now < *until => v,
                        Err(mpsc::TryRecvError::Empty) if now < *until => return Ok(Some(*until)),
                        _ => {
                            task.abort();
                            None
                        }
                    };
                    Some((id.clone(), reply))
                }
                Step::Later(at) if now < *at => return Ok(Some(*at)),
                Step::Later(_) => None,
                Step::Review {
                    id,
                    reviewer,
                    until,
                } => {
                    let Some(reply) = self.store.reviewed(reviewer.as_deref(), now >= *until)?
                    else {
                        return Ok(Some(*until));
                    };
                    let (id, reviewer) = (id.clone(), reviewer.clone());
                    self.dismiss(reviewer);
                    Some((id, reply))
                }
            },
        };
        // The files are read again for every judgement.
        let (tx, facts) = mpsc::channel();
        let wake = self.wake.clone();
        // Without a thread the channel is closed, and the caller is asked.
        let _ = std::thread::Builder::new()
            .name("hub-inspect".into())
            .spawn(move || {
                let _ = tx.send(policy::inspect(&context, &request));
                wake.notify_one();
            });
        let until = now + INSPECT;
        self.workers.get_mut(instance).ok_or(UNKNOWN)?.judge = Some(Judge {
            request_id: judge_id,
            step: Step::Facts(facts, until),
            verdict,
        });
        Ok(Some(until))
    }
    /// All facts are known. Answer, start a review, or ask the caller.
    fn rule(
        &mut self,
        mut s: Session,
        context: Value,
        request: Value,
        verdict: Option<(String, Option<String>)>,
    ) -> Result<Option<Instant>> {
        let mut review = self.set.approval.review.clone();
        if let Some(n) = s.spawn["approval_reviewer_max_auto_approvals"].as_u64() {
            review["max_auto_approvals_per_session"] = json!(n);
        }
        let mut advice = self.store.advise(&context, &review, &request)?;
        let sid = s.binding.session_id.clone();
        let target = json!({"session_id":sid,"request_id":request["request_id"]});
        let payload = match advice["action"].as_str() {
            Some("deny") => json!({"decision":"deny","deny_reason":advice["deny_reason"]}),
            _ => json!({"decision":"approve"}),
        };
        let c = command("respond_to_subagent", target, payload);
        let close = |approve: bool| {
            let (review_id, reply) = verdict.clone()?;
            Some(Audit::Close {
                request: request.clone(),
                review: review.clone(),
                review_id,
                reply,
                command_id: c.command_id.clone(),
                approve,
            })
        };
        let claim = match advice["action"].as_str() {
            Some("approve" | "deny") => Some(Audit::Claim {
                request: request.clone(),
                review: review.clone(),
                digest: advice["digest"].as_str().unwrap_or_default().into(),
                command_id: c.command_id.clone(),
            }),
            Some("review") => match &verdict {
                None => return self.review(s, &context, &request, advice),
                Some((id, Some(reply)))
                    if self.store.approving(id, reply, &advice["digest"])? =>
                {
                    close(true)
                }
                _ => None,
            },
            _ => None,
        };
        if let Some(claim) = claim {
            let owner = s.owner.clone();
            let answer = serde_json::from_value(c.payload.clone()).map_err(|_| INVALID)?;
            let ground = |s: &mut Session| {
                if let Some(req) = &mut s.request {
                    req.advice = brief(&advice);
                    req.principle_required |= advice["principle_required"] == true;
                }
                s.audit.push((context.clone(), claim));
            };
            match self.deliver(REVIEWER, &c, s, answer, ground) {
                Ok(body) if body["delivery"] == "failed" => {
                    let s = self.store.session(&owner, &sid)?;
                    advice["reason"] = json!("input_refused");
                    return self.release(s, &context, &request, advice);
                }
                Ok(_) => return Ok(None),
                Err(UNAVAILABLE) => return Err(UNAVAILABLE),
                // Refused, or something has changed. No key is tried again.
                Err(_) => s = self.store.session(&owner, &sid)?,
            }
            advice["action"] = json!("ask");
            advice["reason"] = json!("stale");
        }
        if let Some(close) = close(false) {
            match self.store.rule(&context, &close) {
                Ok(end) => merge(&mut advice, &end),
                Err(STALE) => drop(self.store.rule(&context, &Audit::Withdraw)?),
                Err(e) => return Err(e),
            }
        }
        self.release(s, &context, &request, advice)
    }
    /// Whoever wrote the card may address its reviewer, so that one is started
    /// without any tool. What is left is a text that answers a text.
    pub(super) fn reviewer(&self, agent: &str, task: &Value) -> Command {
        let payload = json!({"agent_type":agent,"task":task,"leaf_worker":true,
            "approval_mode":"ask","approval_reviewer":false});
        command("spawn_subagent", Value::Null, payload)
    }
    /// Let a model read the card. It has no say but the verdict it returns.
    fn review(
        &mut self,
        s: Session,
        context: &Value,
        request: &Value,
        mut advice: Value,
    ) -> Result<Option<Instant>> {
        let mut review = self.set.approval.review.clone();
        if let Some(n) = s.spawn["approval_reviewer_max_auto_approvals"].as_u64() {
            review["max_auto_approvals_per_session"] = json!(n);
        }
        let backend = self
            .review_backend
            .as_ref()
            .filter(|b| b.enabled())
            .cloned();
        let agent = self.set.approval.agent.clone().unwrap_or_default();
        if backend.is_none() && agent.is_empty() {
            advice["reason"] = json!("reviewer_unavailable");
            return self.release(s, context, request, advice);
        };
        if backend.is_none() {
            // The subject cannot finish and release capacity until we answer.
            // Decline locally before opening a review or charging its budget.
            let preview = self.reviewer(&agent, &json!("review"));
            let reason = match self.plan(REVIEWER, &preview.payload, &[]) {
                Ok(plan)
                    if self.workers.len() < self.config.limits.terminals
                        && self.fits(&Slot::of(&plan)) =>
                {
                    None
                }
                Ok(_) => Some("reviewer_busy"),
                Err(_) => Some("reviewer_unavailable"),
            };
            if let Some(reason) = reason {
                advice["reason"] = json!(reason);
                return self.release(s, context, request, advice);
            }
        }
        let audit = Audit::Open {
            request: request.clone(),
            review,
        };
        let engine = self.set.profiles.get(&agent).map_or("", |p| &p.engine);
        let mut judged = context.clone();
        judged["reviewer"] = if backend.is_some() {
            json!({"engine":"http","toolless":true})
        } else {
            json!({"engine":engine,"toolless":engines::toolless(engine)})
        };
        let open = self.store.rule(&judged, &audit)?;
        let now = Instant::now();
        let step = match open["state"].as_str() {
            Some("open") => {
                let left = open["deadline_ms"].as_i64().unwrap_or(0) - now_ms();
                let until = now + Duration::from_millis(left.max(0) as u64);
                let id = open["review_id"].as_str().ok_or(STALE)?.to_owned();
                if let Some(backend) = backend {
                    let (sender, result) = mpsc::channel();
                    let wake = self.wake.clone();
                    let prompt = open["ticket"]["task"].as_str().ok_or(STALE)?.to_owned();
                    let handle = tokio::runtime::Handle::try_current().map_err(|_| UNAVAILABLE)?;
                    let task = handle.spawn(async move {
                        let ask = backend.ask(
                            "Review this approval request. Return a JSON object.",
                            &prompt,
                        );
                        let value = tokio::time::timeout_at(until.into(), ask)
                            .await
                            .ok()
                            .and_then(|v| v.ok());
                        let _ = sender.send(value);
                        wake.notify_one();
                    });
                    Step::Backend {
                        id,
                        task,
                        result,
                        until,
                    }
                } else {
                    let started =
                        self.spawn(REVIEWER, &self.reviewer(&agent, &open["ticket"]["task"]));
                    let reviewer = started
                        .ok()
                        .and_then(|v| v["session_id"].as_str().map(String::from));
                    if reviewer.is_none() {
                        self.store.rule(context, &Audit::Withdraw)?;
                        advice["reason"] = json!("reviewer_unavailable");
                        return self.release(s, context, request, advice);
                    }
                    Step::Review {
                        id,
                        reviewer,
                        until,
                    }
                }
            }
            Some("busy") => Step::Later(now + AGAIN),
            _ => {
                advice["reason"] = open["reason"].clone();
                return self.release(s, context, request, advice);
            }
        };
        let worker = self.workers.get_mut(&s.binding.session_instance);
        worker.ok_or(STALE)?.judge = Some(Judge {
            request_id: request["request_id"].as_str().unwrap_or_default().into(),
            step,
            verdict: None,
        });
        self.wake.notify_one();
        Ok(None)
    }
    /// Ask the caller after all.
    fn release(
        &mut self,
        mut s: Session,
        context: &Value,
        request: &Value,
        mut advice: Value,
    ) -> Result<Option<Instant>> {
        let same =
            |r: &&mut Request| r.held && r.claim.is_none() && request["request_id"] == r.request_id;
        let Some(req) = s.request.as_mut().filter(same) else {
            return Ok(None);
        };
        advice["action"] = json!("ask");
        req.held = false;
        req.principle_required |= advice["principle_required"] == true;
        req.advice = brief(&advice);
        let event = json!({"request_id":req.request_id,"advice":req.advice,
            "principle_required":req.principle_required});
        if !advice["shadow"].is_null() || !advice["suggestion"].is_null() {
            let note = Audit::Note {
                request: request.clone(),
                advice,
            };
            s.audit.push((context.clone(), note));
        }
        self.store
            .save(&mut s, "approval_published", event, None, None)?;
        Ok(None)
    }
    /// End a reviewer, whatever it is doing. One that is just starting ends on
    /// the next try, and at the latest with the Hub.
    fn dismiss(&mut self, reviewer: Option<String>) {
        let Some(sid) = reviewer else { return };
        let c = command("terminate_subagent", json!({"session_id":sid}), json!({}));
        match self.close(REVIEWER, &c) {
            Err(Error(409, "transition_pending")) | Err(UNAVAILABLE) => self.dismissed.push(sid),
            _ => {}
        }
    }
    /// What could not be ended at once. Returns when to try again.
    pub(super) fn sweep(&mut self) -> Option<Instant> {
        for sid in std::mem::take(&mut self.dismissed) {
            self.dismiss(Some(sid));
        }
        let store = &mut self.store;
        self.orphans
            .retain(|of| store.rule(of, &Audit::Withdraw).is_err());
        (!self.orphans.is_empty()).then(|| Instant::now() + AGAIN)
    }
}
/// The part of the advice that a card carries.
fn brief(advice: &Value) -> Value {
    let mut out = json!({});
    for name in [
        "action",
        "reason",
        "source",
        "rule_id",
        "principle_id",
        "suggestion",
        "summary",
        "detail",
        "risk_tags",
        "replay",
    ] {
        if !advice[name].is_null() {
            out[name] = advice[name].clone();
        }
    }
    out
}
