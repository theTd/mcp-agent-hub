//! One terminal and its adapter. Native facts become committed state here, and
//! a committed claim or intent becomes input. Nothing is written before that.
use super::judge::Judge;
use crate::{
    config::group,
    contract::*,
    engines::{self, Adapter},
    routing::exhausted,
    store::{Receipt, Store},
};
use conpty_session::Core;
use serde_json::{json, Value};
use std::{
    collections::HashSet,
    fs, io,
    path::{Path, PathBuf},
    sync::{mpsc, Arc, Mutex, MutexGuard},
    time::{Duration, Instant},
};
use tokio::sync::Notify;

const RETRY: Duration = Duration::from_millis(250);
/// Continuous output is looked at this often while the screen matters.
const GLANCE: Duration = Duration::from_millis(200);
pub(super) const INPUT: Duration = Duration::from_millis(150);
const ROWS: usize = 100;
/// The engine's own record cannot be read at this moment.
const UNREADABLE: Error = Error(503, "engine_record_unavailable");
/// Replaced cards and untold reasons that one turn keeps.
const WORDS: usize = 16;

// Process effects can outlive the HTTP request. Only the writer consumes the
// result, and only a successful commit clears it. No process work is replayed.
pub(super) enum Effect {
    Running(mpsc::Receiver<Effect>),
    /// The turn has begun in this process, or why it could not.
    Launch(std::result::Result<u32, String>),
    Stop(bool),
    /// The adapter has let go of everything. Nothing is left to track.
    Closed,
}
impl Effect {
    pub fn start(
        wake: Arc<Notify>,
        work: impl FnOnce() -> Self + Send + 'static,
        failed: Self,
    ) -> Self {
        let (tx, rx) = mpsc::channel();
        let _job = std::thread::Builder::new()
            .name("hub-process".into())
            .spawn(move || {
                let result =
                    std::panic::catch_unwind(std::panic::AssertUnwindSafe(work)).unwrap_or(failed);
                let _ = tx.send(result);
                wake.notify_one();
            });
        // A thread creation error disconnects rx. The initial pump handles
        // it via the same durable failure path as a failed launch.
        Self::Running(rx)
    }
}

/// What an open turn counts against.
#[derive(Clone, PartialEq, Eq, Debug)]
pub(super) struct Slot {
    pub profile: String,
    pub engine: String,
    pub model: Option<String>,
    pub account: Option<String>,
}
impl Slot {
    pub fn of(s: &Session) -> Self {
        Self {
            profile: s.agent_type.clone(),
            engine: s.engine.clone(),
            model: s.model.clone(),
            account: s.account.clone(),
        }
    }
    pub fn group(&self) -> Option<&str> {
        group(self.model.as_deref())
    }
}

pub(super) type Engine = Arc<Mutex<Box<dyn Adapter>>>;
pub(super) fn lock(engine: &Engine) -> MutexGuard<'_, Box<dyn Adapter>> {
    engine.lock().unwrap_or_else(|e| e.into_inner())
}
fn try_lock_deadline(engine: &Engine, limit: Duration) -> Option<MutexGuard<'_, Box<dyn Adapter>>> {
    let end = Instant::now() + limit;
    loop {
        match engine.try_lock() {
            Ok(guard) => return Some(guard),
            Err(std::sync::TryLockError::Poisoned(e)) => return Some(e.into_inner()),
            Err(std::sync::TryLockError::WouldBlock) => {
                let rem = end.checked_duration_since(Instant::now())?;
                if rem.is_zero() {
                    return None;
                }
                std::thread::sleep(rem.min(Duration::from_millis(5)));
            }
        }
    }
}

/// Best-effort bounded graceful cancel before `core.kill` on `terminate_subagent`
/// (for engines whose local tools execute in a detached shared service).
/// Enforces a single overall end-to-end deadline across screen capture, engine locking,
/// input write, state persistence, and settle polling, and skips input when the screen
/// frame is cached/stale.
pub(super) fn cancel_before_kill(core: &Core, engine: &Engine, instance: &str) {
    cancel_before_kill_with(
        engine,
        Duration::from_millis(3500),
        |timeout| core.screen(instance, ROWS, timeout).ok(),
        |bytes, timeout| core.write(instance, bytes, timeout).is_ok(),
    );
}

fn cancel_before_kill_with(
    engine: &Engine,
    budget: Duration,
    mut read_screen: impl FnMut(Duration) -> Option<conpty_session::ScreenReply>,
    mut write_input: impl FnMut(&[u8], Duration) -> bool,
) {
    let deadline = Instant::now() + budget;
    let rem = |cap: Duration| -> Option<Duration> {
        let left = deadline.checked_duration_since(Instant::now())?;
        (!left.is_zero()).then(|| left.min(cap))
    };
    let Some(t) = rem(Duration::from_millis(100)) else {
        return;
    };
    let Some(screen) = read_screen(t) else {
        return;
    };
    if screen.cached {
        return;
    }
    let Some(t) = rem(Duration::from_millis(200)) else {
        return;
    };
    let Some(bytes) = try_lock_deadline(engine, t)
        .and_then(|mut g| g.cancel_before_kill(&screen.text))
        .filter(|b| !b.is_empty())
    else {
        return;
    };
    let Some(t) = rem(INPUT) else {
        return;
    };
    if !write_input(&bytes, t) {
        return;
    }
    if let Some(t) = rem(Duration::from_millis(200)) {
        if let Some(mut g) = try_lock_deadline(engine, t) {
            g.cancel_written();
        }
    }
    while let Some(sleep_for) = rem(Duration::from_millis(150)) {
        std::thread::sleep(sleep_for);
        let Some(t) = rem(Duration::from_millis(100)) else {
            return;
        };
        let Some(screen) = read_screen(t) else {
            return;
        };
        if screen.cached {
            continue;
        }
        let Some(t) = rem(Duration::from_millis(100)) else {
            return;
        };
        let Some(g) = try_lock_deadline(engine, t) else {
            return;
        };
        if g.cancel_settled(&screen.text) {
            return;
        }
    }
}

pub(super) struct Worker {
    pub usage: crate::config::accounts::Usage,
    pub owner: String,
    pub binding: Binding,
    pub pid: u32,
    pub slot: Slot,
    /// Where the conversation lives if an earlier instance began it.
    pub home: Option<String>,
    pub engine: Engine,
    pub pending: Option<Effect>,
    /// One observation that is not fully committed. No other is made until it is.
    pub facts: Option<Value>,
/// Coalesce native evidence between ordinary commits. Never sample frames.
    projection: Option<(Instant, Value, i64)>,
    /// Bounded structured transcript items awaiting commit to `transcript_items`,
    /// tagged with their originating binding so retries never cross turns.
    feed_pending: Vec<(Binding, Value)>,
    feed_retry: Option<Instant>,
    feed_failures: u32,
    feed_overflow_dropped: usize,
    feed_evicted: EvictedCalls,
    sent: HashSet<(Option<u64>, String)>,
    /// Input that was certainly not written, until that is on record.
    unsent: Vec<Value>,
    pub input_count: u64,
    pub clearing: Option<super::draft::Clearing>,
    /// The command of an interrupt that came before the engine could take it.
    pub interrupt: Option<String>,
    pub exit: Option<(u32, Option<i32>)>,
    pub due: Option<Instant>,
    pub failures: u32,
    pub dirty: bool,
    pub settled: bool,
    /// The reason of a refusal is still to be told, before any message.
    pub owes: bool,
    /// This process is of no more use. It ends, and its session does not.
    pub gone: bool,
    /// When its conversation is due to be taken up again.
    pub relink: Option<i64>,
    /// Since when there has been nothing to do.
    pub idle: Option<Instant>,
    pub retired: bool,
    watches: bool,
    /// Its open card waits for the approval policy.
    pub held: bool,
    pub judge: Option<Judge>,
    /// The files behind a judged card, by its request.
    pub disk: Option<(String, Value)>,
    /// The size a viewer asked for. It waits while a prompt is on the screen.
    // A late feedback update has authority over just one refusal in this turn.
    feedback_proofs: HashSet<(String, String, String)>,
    pub signalled: Arc<std::sync::atomic::AtomicBool>,
    answered_async: HashSet<String>,
    pub awaiting_answer: bool,
    pub output_at: Option<Instant>,
    pub size: Option<(u16, u16)>,
}
/// The adapter may invoke this under its own lock. Do not do I/O or call
/// into the runtime from here.
pub(super) fn notifier(
    bit: Arc<std::sync::atomic::AtomicBool>,
    wake: Arc<Notify>,
) -> impl Fn() + Send + Sync + 'static {
    move || {
        bit.store(true, std::sync::atomic::Ordering::Release);
        wake.notify_one();
    }
}
impl Worker {
    pub fn new(s: &Session, engine: Box<dyn Adapter>) -> Self {
        Self {
            feedback_proofs: HashSet::new(),
            signalled: Default::default(),
            answered_async: Default::default(),
            awaiting_answer: false,
            output_at: None,
            usage: Default::default(),
            owner: s.owner.clone(),
            binding: s.binding.clone(),
            pid: s.pid.unwrap_or_default(),
            slot: Slot::of(s),
            home: s.native_instance.clone(),
            engine: Arc::new(Mutex::new(engine)),
            pending: None,
            facts: None,
            projection: None,
            feed_pending: Vec::new(),
            feed_retry: None,
            feed_failures: 0,
            feed_overflow_dropped: 0,
            feed_evicted: EvictedCalls::default(),
            sent: HashSet::new(),
            unsent: vec![],
            input_count: s.input_count,
            clearing: None,
            interrupt: None,
            exit: None,
            due: None,
            failures: 0,
            dirty: true,
            settled: s.settled(),
            owes: false,
            gone: false,
            relink: None,
            idle: None,
            retired: false,
            watches: false,
            held: false,
            judge: None,
            disk: None,
            size: None,
        }
    }
    pub fn interactive(&self) -> bool {
        engines::features(&self.slot.engine).interactive
    }
    /// Whether it holds a slot.
    pub fn open(&self) -> bool {
        !self.settled && !self.interactive()
    }
    /// Whether its process can take a command now.
    pub fn ready(&self) -> bool {
        self.pending.is_none() && self.exit.is_none() && !self.retired && !self.gone
    }
    /// Its session is through with it. Only the adapter still has to let go.
    pub fn leaving(&self) -> bool {
        self.retired && matches!(self.pending, Some(Effect::Running(_)))
    }
    /// That may take seconds, which no other session has to wait for.
    pub fn leave(&mut self, wake: &Arc<Notify>, tmp: PathBuf) {
        (self.settled, self.retired) = (true, true);
        let engine = self.engine.clone();
        let work = move || {
            lock(&engine).close();
            // This Hub created it, and a link inside is removed, not followed.
            // A file still in use stays behind. Nobody waits for that.
            let clean = std::thread::Builder::new().name("hub-clean".into());
            let _ = clean.spawn(move || fs::remove_dir_all(tmp));
            Effect::Closed
        };
        self.pending = Some(Effect::start(wake.clone(), work, Effect::Closed));
        wake.notify_one();
    }
    /// Transfer any unresolved transcript projection items to a longer-lived retry owner (R2-2).
    pub(super) fn take_feed_pending(&mut self) -> Vec<(Binding, Value)> {
        self.feed_retry = None;
        self.feed_failures = 0;
        std::mem::take(&mut self.feed_pending)
    }
    /// Transfer retained evicted-call metadata alongside unresolved pending items (R4-2).
    pub(super) fn take_feed_evicted(&mut self) -> EvictedCalls {
        std::mem::take(&mut self.feed_evicted)
    }
    /// True when unresolved items exist without a worker-scoped retry scheduled (e.g. ending/archived).
    pub(super) fn feed_needs_handoff(&self) -> bool {
        !self.feed_pending.is_empty() && self.feed_retry.is_none()
    }
    /// The live process begins another turn. The caller has committed it.
    pub fn next_turn(&mut self, s: &Session, text: &str, core: &Core) {
        self.binding = s.binding.clone();
        self.facts = None;
        self.projection = None;
        // R4-1: A fresh turn clears any low-frequency failure cooldown so recovery resumes promptly.
        self.feed_retry = None;
        self.feed_failures = 0;
        self.sent.clear();
        self.feedback_proofs.clear();
        self.answered_async.clear();
        self.awaiting_answer = false;
        self.unsent.clear();
        self.interrupt = None;
        self.settled = false;
        self.owes = false;
        self.idle = None;
        self.dirty = true;
        let written = lock(&self.engine).follow_up(&self.binding, text);
        let result = written
            .map_err(|e| format!("follow_up: {:?}", e.kind()))
            .and_then(|bytes| match self.direct(core, &bytes) {
                true => Ok(self.pid),
                false => Err("follow_up: input refused".into()),
            });
        self.pending = Some(Effect::Launch(result));
    }
    /// False is a proof that nothing was written.
    pub fn write(&mut self, core: &Core, bytes: &[u8]) -> bool {
        if bytes.is_empty() {
            return true;
        }
        let sent = core
            .write(&self.binding.session_instance, bytes, INPUT)
            .is_ok();
        self.input_count += u64::from(sent);
        sent
    }
    /// Direct adapter writes are all-or-nothing at Core's queue. Only a
    /// definite refusal rolls back the adapter's staged keys and decisions.
    pub fn direct(&mut self, core: &Core, bytes: &[u8]) -> bool {
        if self.write(core, bytes) {
            return true;
        }
        if let Ok(input) = std::str::from_utf8(bytes) {
            self.refused(input);
        }
        false
    }
    fn refused(&self, input: &str) {
        let refused = json!({"action":"input_refused","input":input});
        let _ = lock(&self.engine).extra(&self.binding, &refused);
    }
    /// A key belongs to the screen that it was proposed for. After a failure it
    /// is given back: only the adapter, on a new look, may propose it again.
    fn take_back(&mut self, facts: &mut Value) {
        let Value::String(input) = facts["input"].take() else {
            return;
        };
        if self
            .sent
            .contains(&(facts["input_id"].as_u64(), input.clone()))
        {
            return;
        }
        let event = json!({"digest":digest(&input),"bytes":input.len()});
        self.refused(&input);
        self.unsent.push(event);
    }
    pub fn screen(&self, core: &Core) -> Result<String> {
        core.screen(
            &self.binding.session_instance,
            ROWS,
            Duration::from_millis(100),
        )
        .map(|screen| screen.text)
        .map_err(|_| UNAVAILABLE)
    }
    /// The idle Codex composer also needs a debounced screen check.
    pub fn printed(&mut self, now: Instant) {
        if (self.watches && !self.settled || self.slot.engine == "codex" && self.settled)
            && self.failures == 0
        {
            let at = now + GLANCE;
            self.due = Some(self.due.map_or(at, |old| old.min(at)));
        }
    }
    fn panel(&self) -> bool {
        matches!(self.slot.engine.as_str(), "agy" | "kimi")
    }
    pub(super) fn interrupt_input(&self, core: &Core) -> io::Result<Value> {
        let mut command = json!({"action":"interrupt"});
        if self.panel() {
            command["screen"] = json!(self.screen(core).map_err(|_| io::ErrorKind::Other)?);
        }
        lock(&self.engine).extra(&self.binding, &command)
    }
    pub fn request_size(&mut self, sizes: &[conpty_session::ResizeRequest]) {
        if let Some(last) = sizes.last() {
            self.size = last.propagate.then_some((last.cols, last.rows));
        }
    }
    pub fn resize(&mut self, core: &Core) {
        if !self.ready() || self.watches && !self.panel() {
            return;
        }
        if let Some((cols, rows)) = self.size.take() {
            // Agents draw their prompts for the terminal. Keep them legible.
            let (cols, rows) = if self.interactive() {
                (cols.max(20), rows.max(5))
            } else {
                (cols.clamp(100, 300), rows.clamp(30, ROWS as u16))
            };
            if core
                .resize(&self.binding.session_instance, cols, rows, INPUT)
                .is_ok()
                && self.panel()
            {
                self.due = Some(Instant::now() + GLANCE);
            }
        }
    }
    pub fn retry(&mut self) {
        self.due = Some(Instant::now() + RETRY * (1 << self.failures));
        self.failures = (self.failures + 1).min(3);
    }
}

/// The card that a command names. Anything else about it may have changed.
pub(super) fn request<'a>(s: &'a Session, target: &Value) -> Result<&'a Request> {
    let rid = target["request_id"].as_str().ok_or(INVALID)?;
    if target.as_object().map(|o| o.len()) != Some(2)
        || target["session_id"] != s.binding.session_id
    {
        return Err(INVALID);
    }
    s.request
        .as_ref()
        .filter(|r| r.request_id == rid && r.session_id == s.binding.session_id)
        .ok_or(STALE)
}

/// Native proof of what became of an answer, to the open card or to one that the
/// engine has replaced since. Proof of anything else changes nothing.
pub(super) fn resolve(
    store: &mut Store,
    s: &mut Session,
    b: &Binding,
    proof: &Value,
) -> Result<Option<(String, String, String)>> {
    let Some(approved) = proof["approved"].as_bool() else {
        return Ok(None);
    };
    if &s.binding != b
        || s.archived
        || (s.settled()
            && !(s.async_question()
                && s.request
                    .as_ref()
                    .is_some_and(|r| r.claim.is_some() && proof["call_id"] == r.call_id)))
    {
        return Err(STALE);
    }
    let names = |call: &str, command: &str| {
        proof["call_id"] == call && (proof["command"].is_null() || proof["command"] == command)
    };
    let open = s.request.take_if(|r| names(&r.call_id, &r.command));
    let (request_id, claim) = match open {
        Some(req) if s.pid != Some(req.root_pid) => return Err(STALE),
        Some(req) => (req.request_id, req.claim),
        None => {
            let mut old = s.replaced.iter();
            let Some(i) = old.position(|r| names(&r.call_id, &r.command)) else {
                return Ok(None);
            };
            let old = s.replaced.remove(i);
            (old.request_id, Some(old.claim))
        }
    };
    let denied = !approved && claim.as_ref().is_some_and(|c| c.decision == "deny");
    if let Some(claim) = claim.as_ref().filter(|c| denied && c.deny_reason.is_some()) {
        feed_back(s, claim, proof, store.admin(&claim.actor));
    }
    let confirmed = claim.as_ref().map(|c| {
        let agreed = approved == (c.decision != "deny");
        (c, if agreed { "confirmed" } else { "failed" })
    });
    let event = json!({"request_id":request_id,"call_id":proof["call_id"],"approved":approved,
        "input_count":s.input_count});
    store.save(s, "approval_resolved", event, None, confirmed)?;
    Ok(claim
        .filter(|c| denied && c.deny_reason.is_some() && proof["feedback"] == "unconfirmed")
        .map(|c| {
            (
                c.actor,
                c.command_id,
                proof["call_id"].as_str().unwrap_or_default().to_owned(),
            )
        }))
}
/// The refusal stands. What its model hears of the reason is another matter: the
/// adapter has seen to it, or leaves the words for a turn of their own.
fn feed_back(s: &mut Session, claim: &Claim, proof: &Value, admin: bool) {
    let origin = Origin {
        // Version 1 claims carry no actor. Only the owner could make them.
        actor: Some(&claim.actor)
            .filter(|actor| !actor.is_empty())
            .unwrap_or(&s.owner)
            .clone(),
        command_id: claim.command_id.clone(),
    };
    let state = match (proof["feedback"].as_str(), proof["feedback_text"].as_str()) {
        (Some("delivered"), _) => "delivered",
        (Some("failed"), _) => "failed",
        (Some(_), _) => "unconfirmed",
        (None, None) => return,
        (None, Some(said)) => {
            let reviewer_same_owner =
                origin.actor == REVIEWER && claim.owner.as_deref() == Some(s.owner.as_str());
            let can = !claim.transferred
                && !s.owner.is_empty()
                && (origin.actor == s.owner || reviewer_same_owner || admin)
                && engines::features(&s.engine).follow_up
                && s.feedback.len() < WORDS;
            if can && text(said).is_ok() {
                s.feedback.push(Feedback {
                    origin: origin.clone(),
                    text: said.into(),
                    turn_id: None,
                });
                "pending"
            } else {
                "failed"
            }
        }
    };
    s.told.push((origin, state));
}

pub(super) fn settle(
    store: &mut Store,
    s: &mut Session,
    b: &Binding,
    outcome: std::result::Result<String, (String, Option<String>)>,
) -> Result<()> {
    let open = s.request.as_ref().is_some_and(|r| r.claim.is_none());
    if &s.binding != b || s.settled() || open {
        return Err(STALE);
    }
    match outcome {
        Ok(answer) => {
            s.status = Status::Done;
            s.final_response = Some(answer);
        }
        Err((code, detail)) => {
            // AGY screen text is diagnostic only until the engine records a
            // native error. It never produces quota usage or routing changes.
            let screen_only = s.engine == "agy" && code == "screen_notice";
            s.usage = (!screen_only && exhausted(&code, detail.as_deref().unwrap_or_default()))
                .then_some("quota");
            s.status = Status::Failed;
            (s.error, s.error_detail) = (Some(code), detail);
        }
    }
    store.save(
        s,
        "turn_ended",
        json!({"status":s.status,"source":if s.engine == "doubao" {s.insights["answer_source"].clone()} else {json!("native")},
            "error":s.error,"final_response":s.final_response,"insights":s.insights}),
        None,
        None,
    )
}

/// What came of offering a claimed answer to the terminal.
pub(super) enum Delivery {
    /// The terminal took the answer's bytes.
    Taken,
    /// Nothing was written. `Some` is the adapter's explicit, fixed refusal.
    Refused(Option<engines::Refusal>),
}

// This is the irreversible boundary. Both an interrupted send and a lost
// completion leave exactly this same durable claim. Only evidence can clear it.
pub(super) fn handoff(
    store: &mut Store,
    s: &mut Session,
    actor: &str,
    c: &Command,
    answer: Answer,
    caller: Caller,
    deliver: impl FnOnce(&Request) -> Delivery,
) -> Result<Value> {
    let req = s.request.as_mut().ok_or(STALE)?;
    if req.claim.is_some() {
        return Err(Error(409, "already_resolved"));
    }
    answer.validate(req, caller)?;
    let claim = Claim {
        actor: actor.into(),
        owner: Some(s.owner.clone()),
        transferred: false,
        command_id: c.command_id.clone(),
        decision: answer.decision,
        deny_reason: answer.deny_reason,
        approval_principle: answer.approval_principle,
        text: answer.text,
    };
    // While the policy answers, there is nothing for the caller to do.
    req.held &= caller == Caller::Policy;
    req.claim = Some(claim.clone());
    let event = json!(req);
    let mut body = s.wait();
    body["state"] = json!("unconfirmed");
    body["delivery"] = json!("unconfirmed");
    body["revision"] = json!(s.revision + 1);
    store.save(
        s,
        "answer_claimed",
        event,
        Some(Receipt {
            actor,
            command: c,
            body: &body,
        }),
        None,
    )?;
    // The adapter's or the queue's explicit refusal is the only proof of zero input.
    if let Delivery::Refused(refusal) = deliver(s.request.as_ref().unwrap()) {
        let req = s.request.as_mut().unwrap();
        req.claim = None;
        if caller == Caller::Policy {
            // Persist the refusal before publication. On a failed second
            // commit the judge may only publish this card, never retry it.
            req.advice["action"] = json!("ask");
            req.advice["reason"] = json!("input_refused");
        } else {
            req.held = false;
        }
        let event = match refusal {
            Some(refusal) => json!({"request_id":req.request_id,"reason":refusal.code()}),
            None => json!({"request_id":req.request_id}),
        };
        store.save(s, "input_refused", event, None, Some((&claim, "failed")))?;
        return store.receipt(actor, &c.command_id, None)?.ok_or(UNKNOWN);
    }
    Ok(body)
}

/// Replace, publish or retire the open card.
pub(super) fn publish_card(
    store: &mut Store,
    s: &mut Session,
    pending: Option<Request>,
) -> Result<()> {
    let unchanged = match (&pending, &s.request) {
        (None, None) => true,
        (Some(a), Some(b)) => {
            a.option_digest == b.option_digest
                && a.call_id == b.call_id
                && a.command == b.command
                && a.tool == b.tool
                && a.options == b.options
                && a.details == b.details
                && a.incomplete_command == b.incomplete_command
                && a.native_session == b.native_session
                && a.native_pid == b.native_pid
        }
        _ => false,
    };
    if unchanged {
        return Ok(());
    }
    if let Some(old) = s.request.take() {
        // Another card is no proof of what became of the answer to this one.
        let open = old.claim.clone();
        if let Some(claim) = old.claim {
            s.replaced.truncate(WORDS - 1);
            let old = Replaced {
                request_id: old.request_id.clone(),
                call_id: old.call_id,
                command: old.command,
                claim,
            };
            s.replaced.insert(0, old);
        }
        store.save(
            s,
            "request_superseded",
            json!({"request_id":old.request_id}),
            None,
            open.as_ref().map(|claim| (claim, "unconfirmed")),
        )?;
    }
    if let Some(req) = pending {
        let payload = json!(req);
        s.request = Some(req);
        store.save(s, "approval_requested", payload, None, None)?;
    }
    Ok(())
}

/// The words of an engine, short enough for every view of its session.
fn remark(trace: &Value) -> Value {
    let raw = trace.to_string();
    if raw.len() <= 2048 {
        return trace.clone();
    }
    json!({"message":raw.chars().take(1024).collect::<String>()})
}

/// Commit one observation. Every part is safe to repeat after a failed commit.
fn apply(
    store: &mut Store,
    s: &mut Session,
    w: &mut Worker,
    core: Option<&Core>,
    facts: &Value,
) -> Result<()> {
    let b = w.binding.clone();
    if facts["session_instance"] != b.session_instance || facts["turn_id"] != b.turn_id {
        return Ok(());
    }
    s.input_count = w.input_count;
    if s.settled() {
        if facts["late_question"] != true
            || s.status != Status::Done
            || s.engine != "codex"
            || core.is_none()
            || s.archived
            || s.closing.is_some()
            || s.pid != Some(w.pid)
            || w.pid == 0
            || w.exit.is_some()
            || w.gone
            || w.retired
        {
            return Ok(());
        }
        // A late notification may only change the matching asynchronous
        // question. Do not apply input, evidence, or a second outcome.
        if s.request.is_some() && !s.async_question() {
            return Ok(());
        }
        if let Some(req) = &s.request {
            if req.claim.is_some() {
                if facts["resolved"]["call_id"] == req.call_id {
                    let call = req.call_id.clone();
                    resolve(store, s, &b, &facts["resolved"])?;
                    if s.request.is_none() {
                        w.answered_async.insert(call);
                    }
                }
                return Ok(());
            }
        }
        let Some(card) = facts.get("request") else {
            return Ok(());
        };
        if card.is_null() {
            return publish_card(store, s, None);
        }
        if card["details"]["async"] != true
            || card["details"]["question"] != true
            || card["tool"] != "request_user_input"
            || !s
                .native_session
                .as_deref()
                .is_some_and(|id| !id.is_empty() && card["native_session"] == id)
            || !card["call_id"]
                .as_str()
                .is_some_and(|id| !id.is_empty() && !w.answered_async.contains(id))
        {
            return Ok(());
        }
        return show_card(store, s, w, card);
    }
    if facts["late_question"] == true {
        return Ok(());
    }
    let broken = |store: &mut Store, s: &mut Session| {
        s.fail("invalid_engine_record");
        store.save(s, "invalid_engine_record", json!({}), None, None)
    };
    if let Some(pid) = facts["logger_pid"].as_u64() {
        if s.logger_pid.is_none() {
            store.pin(s, "logger_pid", &json!(pid))?;
            s.logger_pid = Some(pid);
        } else if s.logger_pid != Some(pid) {
            return broken(store, s);
        }
    }
    if let Some(native) = facts["native_session"].as_str().filter(|n| !n.is_empty()) {
        if s.native_session.is_none() {
            store.pin(s, "native_session", &json!(native))?;
            s.native_session = Some(native.into());
        } else if s.native_session.as_deref() != Some(native) {
            return broken(store, s);
        }
        if s.native_instance.is_none() {
            store.pin(s, "native_instance", &json!(b.session_instance))?;
            s.native_instance = Some(b.session_instance.clone());
        }
    }
    store.record_account(&w.usage, s, facts)?;
    if let Some(v) = facts.get("insights") {
        if v["session_instance"] == b.session_instance && v["turn_id"] == b.turn_id {
            if *v != s.insights {
                s.insights = v.clone();
                let at = w
                    .projection
                    .as_ref()
                    .map_or_else(|| Instant::now() + Duration::from_millis(250), |p| p.0);
                w.projection = Some((at, v.clone(), s.revision));
            }
        }
    }
    if let (Some(core), Some(text)) = (core, facts["input"].as_str()) {
        let key = (facts["input_id"].as_u64(), text.to_owned());
        if w.sent.insert(key.clone()) {
            let event = json!({"digest":digest(&text),"bytes":text.len()});
            let sent = store
                .save(s, "engine_input", event, None, None)
                .and_then(|()| match w.write(core, text.as_bytes()) {
                    true => Ok(()),
                    false => Err(UNAVAILABLE),
                });
            if sent.is_err() {
                w.sent.remove(&key);
                return sent;
            }
        }
    }
    if let Some(key) = resolve(store, s, &b, &facts["resolved"])? {
        w.feedback_proofs.insert(key);
    }
    let feedbacks: Vec<&Value> = match &facts["feedback"] {
        Value::Array(items) => items.iter().collect(),
        item if item.is_object() => vec![item],
        _ => vec![],
    };
    for feedback in feedbacks {
        if let (Some(actor), Some(cid), Some(call), Some(state)) = (
            feedback["actor"].as_str(),
            feedback["command_id"].as_str(),
            feedback["call_id"].as_str(),
            feedback["state"].as_str(),
        ) {
            let key = (actor.to_owned(), cid.to_owned(), call.to_owned());
            if w.feedback_proofs.contains(&key)
                && matches!(state, "delivered" | "failed" | "unconfirmed")
            {
                let state = match state {
                    "delivered" => "delivered",
                    "failed" => "failed",
                    _ => "unconfirmed",
                };
                s.told.push((
                    Origin {
                        actor: actor.into(),
                        command_id: cid.into(),
                    },
                    state,
                ));
                store.save(s, "feedback_observed", json!({"call_id":call}), None, None)?;
                w.feedback_proofs.remove(&key);
            }
        }
    }
    let outcome = match (facts["error"].as_str(), facts["final_response"].as_str()) {
        (Some(code), _) => {
            let trace = &facts["trace"];
            let said = ["status", "kind", "message"].map(|name| match &trace[name] {
                Value::String(said) => said.clone(),
                Value::Number(code) => code.to_string(),
                _ => String::new(),
            });
            let said = said.join(" ").trim().chars().take(1024).collect::<String>();
            Some(Err((code.into(), Some(said).filter(|s| !s.is_empty()))))
        }
        (None, Some(answer)) => Some(Ok(answer.into())),
        _ => None,
    };
    if let Some(outcome) = outcome {
        if s.request.as_ref().is_some_and(|r| r.claim.is_none()) {
            publish_card(store, s, None)?;
        }
        let unsent = facts["unsent"] == true;
        let lost = outcome.is_err() && (unsent || facts["trace"]["retryable"] == true);
        // An answer whose fate is open must not be buried under another turn.
        let clear = s.request.is_none() && s.replaced.is_empty() && s.closing.is_none();
        let known = unsent || s.native_session.is_some();
        let known = known && engines::features(&s.engine).resume;
        if lost && clear && known && s.owner != REVIEWER && s.relink.plan(unsent) {
            s.notice = json!({"relink":s.relink.tries+1,"at_ms":s.relink.due_ms});
        }
        settle(store, s, &b, outcome)?;
        // The next message would be typed behind the one that is still there.
        w.gone = facts["gone"] == true;
        if facts["draft"] == true && core.is_some() && !w.gone {
            w.pending = Some(Effect::Stop(false));
        }
        return Ok(());
    }
    // Without an error it is a remark, and changes nothing else.
    let remark = remark(&facts["trace"]);
    if !remark.is_null() && remark != s.notice {
        if s.engine == "doubao" && remark["dispatch"].is_object() {
            s.dispatch = remark["dispatch"]
                .as_object()
                .and_then(|m| m.values().next())
                .map(|stage| json!({"stage":stage,"at_ms":now_ms()}))
                .unwrap_or_default();
        }
        s.notice = remark.clone();
        store.save(s, "engine_notice", remark, None, None)?;
    }
    let Some(card) = facts.get("request").filter(|_| core.is_some()) else {
        return Ok(());
    };
    let claimed = s.request.as_ref().filter(|r| r.claim.is_some());
    // Until the answer is confirmed the engine may well repeat the card. Only
    // another call proves that it went on.
    if claimed.is_some_and(|r| card.is_null() || card["call_id"] == r.call_id) {
        return Ok(());
    }
    if card.is_null() {
        return publish_card(store, s, None);
    }
    show_card(store, s, w, card)
}
fn show_card(store: &mut Store, s: &mut Session, w: &Worker, card: &Value) -> Result<()> {
    let Ok(mut req) = serde_json::from_value::<Request>(card.clone()) else {
        if s.settled() {
            return Ok(());
        }
        s.fail("invalid_engine_record");
        return store.save(s, "invalid_engine_record", json!({}), None, None);
    };
    req.request_id = id("request-");
    req.session_id = w.binding.session_id.clone();
    req.root_pid = w.pid;
    req.claim = None;
    req.at_ms = now_ms();
    req.narrow();
    if !req.question {
        req.principle_required |= store.needs_principle(s)?;
    }
    let native_auto = matches!(s.engine.as_str(), "codex" | "claude")
        && s.spawn["approval_mode"] == "auto";
    req.held = !s.owner.is_empty()
        && s.judged
        && !native_auto
        && !req.incomplete_command
        && !req.question;
    publish_card(store, s, Some(req))
}

/// A process that leaves by itself may say why on its last screen. Nobody can
/// look twice at it, so it only names an error: it proves no answer and no result.
fn last_words(store: &mut Store, s: &mut Session, w: &mut Worker, core: &Core) -> Result<()> {
    let screen = w.screen(core).unwrap_or_default();
    let said = lock(&w.engine).observe(&w.binding, 0, &screen);
    let Ok(mut facts) = said else {
        return Ok(());
    };
    let known = ["session_instance", "turn_id", "error", "trace", "unsent"];
    if let Some(facts) = facts.as_object_mut() {
        facts.retain(|name, _| known.contains(&name.as_str()));
    }
    apply(store, s, w, None, &facts)
}

const FEED_WRITE_BATCH: usize = 64;
const FEED_BACKLOG_CAP: usize = 512;
const FEED_MAX_AUTO_RETRIES: u32 = 24;
const FEED_COOLDOWN: Duration = Duration::from_secs(30);
const FEED_EVICTED_META_CAP: usize = 256;

#[derive(Clone, Debug)]
struct EvictedCall {
    name: String,
    title: String,
    started_at: Option<Value>,
}

type EvictKey = (String, String, String, String);

fn evict_key(b: &Binding, key: &str) -> EvictKey {
    (
        b.session_id.clone(),
        b.session_instance.clone(),
        b.turn_id.clone(),
        key.to_owned(),
    )
}

/// Bounded per-(Binding, item_key) metadata for outstanding tool calls evicted during a
/// prolonged failed-write backlog so a later-arriving `tool_result` retains tool identity
/// and explicitly marks input omission instead of turning into an anonymous orphan (R4-2).
#[derive(Default)]
pub(super) struct EvictedCalls {
    map: std::collections::HashMap<EvictKey, EvictedCall>,
    order: std::collections::VecDeque<EvictKey>,
}

impl EvictedCalls {
    fn remember(&mut self, b: &Binding, key: &str, payload: &Value) {
        let map_key = evict_key(b, key);
        if !self.map.contains_key(&map_key) {
            if self.order.len() >= FEED_EVICTED_META_CAP {
                if let Some(old) = self.order.pop_front() {
                    self.map.remove(&old);
                }
            }
            self.order.push_back(map_key.clone());
        }
        self.map.insert(
            map_key,
            EvictedCall {
                name: payload["name"].as_str().unwrap_or("tool").to_owned(),
                title: payload["title"].as_str().unwrap_or_default().to_owned(),
                started_at: payload
                    .get("started_at")
                    .filter(|v| !v.is_null())
                    .cloned(),
            },
        );
    }

    fn take(&mut self, b: &Binding, key: &str) -> Option<EvictedCall> {
        let map_key = evict_key(b, key);
        let found = self.map.remove(&map_key)?;
        if let Some(pos) = self.order.iter().position(|k| *k == map_key) {
            self.order.remove(pos);
        }
        Some(found)
    }

    fn extend_from(&mut self, mut other: EvictedCalls) {
        while let Some(k) = other.order.pop_front() {
            if let Some(v) = other.map.remove(&k) {
                if !self.map.contains_key(&k) {
                    if self.order.len() >= FEED_EVICTED_META_CAP {
                        if let Some(old) = self.order.pop_front() {
                            self.map.remove(&old);
                        }
                    }
                    self.order.push_back(k.clone());
                }
                self.map.insert(k, v);
            }
        }
    }

    fn enrich_if_evicted(&mut self, b: &Binding, item: &mut Value) {
        if item["op"] != "tool_result" {
            return;
        }
        let Some(key) = item["key"].as_str().map(str::to_owned) else {
            return;
        };
        let Some(meta) = self.take(b, &key) else {
            return;
        };
        if let Some(payload) = item["payload"].as_object_mut() {
            let empty_name = payload
                .get("name")
                .and_then(Value::as_str)
                .map_or(true, str::is_empty);
            if empty_name && !meta.name.is_empty() {
                payload.insert("name".into(), json!(meta.name));
            }
            if payload
                .get("title")
                .and_then(Value::as_str)
                .map_or(true, str::is_empty)
                && !meta.title.is_empty()
            {
                payload.insert("title".into(), json!(meta.title));
            }
            if payload.get("started_at").map_or(true, Value::is_null) {
                if let Some(started) = meta.started_at {
                    payload.insert("started_at".into(), started);
                }
            }
            if payload.get("duration_ms").is_none() {
                if let (Some(s), Some(e)) = (
                    payload.get("started_at").and_then(Value::as_f64),
                    payload.get("ended_at").and_then(Value::as_f64),
                ) {
                    if e >= s {
                        payload.insert(
                            "duration_ms".into(),
                            json!(((e - s) * 1000.0).round() as u64),
                        );
                    }
                }
            }
            payload
                .entry("input".to_owned())
                .or_insert_with(|| json!("（写入重试队列溢出期间已省略工具入参）"));
            payload.insert("call_evicted".into(), json!(true));
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum RetryPolicy {
    /// Active worker: exponential backoff then low-frequency recovery cooldown (never permanent stall, R4-1).
    ActiveCooldown,
    /// Retired/recovery runtime queue: bounded attempts then discard dead backlog with diagnostic.
    RetireExhaust,
    /// Best-effort single pass without scheduling retries.
    Immediate,
}

/// Runtime-owned retry queue for transcript projection batches whose worker retired
/// or whose initial recovery write failed transiently (R2-2, R3-1, R4-2).
#[derive(Default)]
pub(super) struct FeedRetries {
    pub pending: Vec<(Binding, Value)>,
    pub due: Option<Instant>,
    pub failures: u32,
    pub overflow_dropped: usize,
    pub exhausted: bool,
    evicted: EvictedCalls,
}

impl FeedRetries {
    pub fn adopt(&mut self, items: Vec<(Binding, Value)>, now: Instant) {
        if items.is_empty() {
            return;
        }
        for (b, mut item) in items {
            self.evicted.enrich_if_evicted(&b, &mut item);
            self.pending.push((b, item));
        }
        self.exhausted = false;
        if self.failures > 0 {
            cap_failed_backlog(
                &mut self.pending,
                &mut self.evicted,
                &mut self.overflow_dropped,
            );
        }
        self.due = Some(self.due.map_or(now + RETRY, |old| old.min(now + RETRY)));
    }

    pub fn adopt_worker(&mut self, w: &mut Worker, now: Instant) {
        self.evicted.extend_from(w.take_feed_evicted());
        self.adopt(w.take_feed_pending(), now);
    }

    pub fn flush(&mut self, store: &mut Store) -> Option<Instant> {
        flush_feed_queue(
            store,
            &mut self.pending,
            &mut self.due,
            &mut self.failures,
            &mut self.overflow_dropped,
            &mut self.exhausted,
            &mut self.evicted,
            RetryPolicy::RetireExhaust,
        );
        self.due
    }

    pub fn flush_now(&mut self, store: &mut Store) {
        self.due = None;
        self.exhausted = false;
        flush_feed_queue(
            store,
            &mut self.pending,
            &mut self.due,
            &mut self.failures,
            &mut self.overflow_dropped,
            &mut self.exhausted,
            &mut self.evicted,
            RetryPolicy::Immediate,
        );
    }
}

fn facts_binding_matches(facts: &Value, b: &Binding) -> bool {
    facts.as_object().is_some_and(|m| m.is_empty())
        || (facts["session_instance"] == b.session_instance && facts["turn_id"] == b.turn_id)
}

/// Queue accepted deltas without pre-write truncation when healthy (R2-1), enrich late
/// results whose calls were previously evicted (R4-2), and keep memory bounded if the
/// worker is currently in a failed-write state (R4-1).
fn queue_feed(w: &mut Worker, items: Vec<Value>) {
    let b = w.binding.clone();
    for mut item in items {
        w.feed_evicted.enrich_if_evicted(&b, &mut item);
        w.feed_pending.push((b.clone(), item));
    }
    if w.feed_failures > 0 {
        cap_failed_backlog(
            &mut w.feed_pending,
            &mut w.feed_evicted,
            &mut w.feed_overflow_dropped,
        );
    }
}

/// Evict failed-backlog overflow by complete logical item `(sid, instance, turn, item_key)`
/// from the session holding the most queued deltas (R3-1). Retains compact metadata for
/// evicted outstanding `tool_call`s so late results remain identifiable (R4-2).
fn cap_failed_backlog(
    pending: &mut Vec<(Binding, Value)>,
    evicted: &mut EvictedCalls,
    overflow_dropped: &mut usize,
) {
    if pending.len() <= FEED_BACKLOG_CAP {
        return;
    }
    let mut dropped_now = 0usize;
    while pending.len() > FEED_BACKLOG_CAP {
        let mut counts: std::collections::HashMap<&str, usize> = std::collections::HashMap::new();
        for (b, _) in pending.iter() {
            *counts.entry(b.session_id.as_str()).or_default() += 1;
        }
        let Some((victim_sid, _)) = counts
            .into_iter()
            .max_by(|(sid_a, cnt_a), (sid_b, cnt_b)| cnt_a.cmp(cnt_b).then_with(|| sid_b.cmp(sid_a)))
        else {
            break;
        };
        let victim_sid = victim_sid.to_owned();
        let Some((victim_binding, victim_key)) = pending
            .iter()
            .find(|(b, _)| b.session_id == victim_sid)
            .map(|(b, v)| (b.clone(), v["key"].as_str().map(str::to_owned)))
        else {
            break;
        };
        let before = pending.len();
        if let Some(ref k) = victim_key {
            let mut call_payload: Option<Value> = None;
            let mut had_result = false;
            pending.retain(|(b, v)| {
                if *b == victim_binding && v["key"].as_str() == Some(k.as_str()) {
                    if v["op"] == "tool_call" {
                        call_payload = Some(v["payload"].clone());
                    } else if v["op"] == "tool_result" {
                        had_result = true;
                    }
                    false
                } else {
                    true
                }
            });
            // R4-2: If an outstanding tool_call was evicted without its result yet, remember its identity.
            if let Some(payload) = call_payload.filter(|_| !had_result) {
                evicted.remember(&victim_binding, k, &payload);
            }
        } else if let Some(pos) = pending.iter().position(|(b, _)| *b == victim_binding) {
            pending.remove(pos);
        }
        let removed = before.saturating_sub(pending.len());
        if removed == 0 {
            break;
        }
        dropped_now += removed;
    }
    if dropped_now > 0 {
        *overflow_dropped = overflow_dropped.saturating_add(dropped_now);
        eprintln!(
            "hub transcript backlog overflow: evicted {dropped_now} failed deltas (total dropped: {})",
            *overflow_dropped
        );
    }
}

#[allow(clippy::too_many_arguments)]
fn flush_feed_queue(
    store: &mut Store,
    pending: &mut Vec<(Binding, Value)>,
    due: &mut Option<Instant>,
    failures: &mut u32,
    overflow_dropped: &mut usize,
    exhausted: &mut bool,
    evicted: &mut EvictedCalls,
    policy: RetryPolicy,
) {
    if policy == RetryPolicy::RetireExhaust && *exhausted {
        return;
    }
    if pending.is_empty() {
        *due = None;
        *failures = 0;
        *exhausted = false;
        return;
    }
    // R2-2 / R4-1: Strictly respect scheduled backoff / cooldown deadlines independently of dirty notifications.
    if due.is_some_and(|at| at > Instant::now()) {
        return;
    }
    while !pending.is_empty() {
        let head = pending[0].0.clone();
        let chunk_len = pending
            .iter()
            .take(FEED_WRITE_BATCH)
            .take_while(|(b, _)| *b == head)
            .count();
        let batch: Vec<Value> = pending[..chunk_len]
            .iter()
            .map(|(_, item)| item.clone())
            .collect();
        match store.save_feed(&head.session_id, &head.session_instance, &head.turn_id, &batch) {
            Ok(()) => {
                pending.drain(..chunk_len);
                *failures = 0;
                *due = None;
                *exhausted = false;
            }
            Err(_) => {
                cap_failed_backlog(pending, evicted, overflow_dropped);
                *failures = failures.saturating_add(1);
                match policy {
                    RetryPolicy::ActiveCooldown => {
                        if *failures <= FEED_MAX_AUTO_RETRIES {
                            let delay = RETRY * (1u32 << failures.saturating_sub(1).min(4));
                            *due = Some(Instant::now() + delay);
                        } else {
                            if *failures == FEED_MAX_AUTO_RETRIES + 1 {
                                eprintln!(
                                    "hub transcript projection entering {}s recovery cooldown after {} failures ({} pending deltas)",
                                    FEED_COOLDOWN.as_secs(),
                                    *failures,
                                    pending.len()
                                );
                            }
                            *due = Some(Instant::now() + FEED_COOLDOWN);
                        }
                    }
                    RetryPolicy::RetireExhaust => {
                        if *failures <= FEED_MAX_AUTO_RETRIES {
                            let delay = RETRY * (1u32 << failures.saturating_sub(1).min(4));
                            *due = Some(Instant::now() + delay);
                        } else {
                            *due = None;
                            *exhausted = true;
                            let dropped = pending.len();
                            pending.clear();
                            *overflow_dropped = overflow_dropped.saturating_add(dropped);
                            eprintln!(
                                "hub transcript projection retries exhausted after {} attempts (dropped {} retired deltas)",
                                *failures, dropped
                            );
                        }
                    }
                    RetryPolicy::Immediate => {
                        *due = None;
                    }
                }
                break;
            }
        }
    }
}

/// Persist out-of-band read projections without ever stalling control-plane progress.
fn flush_projections(store: &mut Store, s: &Session, w: &mut Worker, ending: bool) {
    let mut unused_exhausted = false;
    let policy = if !ending && !s.archived && !w.retired {
        RetryPolicy::ActiveCooldown
    } else {
        RetryPolicy::Immediate
    };
    flush_feed_queue(
        store,
        &mut w.feed_pending,
        &mut w.feed_retry,
        &mut w.feed_failures,
        &mut w.feed_overflow_dropped,
        &mut unused_exhausted,
        &mut w.feed_evicted,
        policy,
    );
    if let Some((at, revision)) = w.projection.as_ref().map(|(at, _, r)| (*at, *r)) {
        if s.revision != revision || s.archived {
            w.projection = None;
        } else if at <= Instant::now() || ending {
            match store.save_insights(s) {
                Ok(()) => w.projection = None,
                Err(_) if ending => w.projection = None,
                Err(_) => {
                    let next_at = Instant::now() + RETRY;
                    if let Some((due, _, _)) = &mut w.projection {
                        *due = next_at;
                    }
                    w.due = Some(w.due.map_or(next_at, |t| t.min(next_at)));
                }
            }
        } else {
            w.due = Some(w.due.map_or(at, |t| t.min(at)));
        }
    }
}

/// Without `core` the process has ended: only what is on record counts.
pub(super) fn observe(
    store: &mut Store,
    s: &mut Session,
    w: &mut Worker,
    core: Option<&Core>,
) -> Result<()> {
    if let Some((_, pending, revision)) = &mut w.projection {
        *revision = s.revision;
        if s.binding == w.binding {
            s.insights = pending.clone();
        }
    }
    // One look may prove several steps, such as an answer and the next request.
    for _ in 0..8 {
        let late = s.status == Status::Done
            && s.engine == "codex"
            && s.closing.is_none()
            && core.is_some()
            && w.ready()
            && w.pid != 0
            && s.pid == Some(w.pid);
        if s.status == Status::Idle
            || s.settled() && !late
            || s.archived
            || s.opening()
            || s.binding != w.binding
        {
            break;
        }
        while let Some(event) = w.unsent.first() {
            store.save(s, "engine_input_refused", event.clone(), None, None)?;
            w.unsent.remove(0);
        }
        let before = s.revision;
        let fresh = w.facts.is_none();
        let mut drained = Vec::new();
        if fresh {
            let engine = w.engine.clone();
            let mut engine = lock(&engine);
            let screen = match core.filter(|_| engine.watches_screen()) {
                Some(core) => w.screen(core)?,
                None => String::new(),
            };
            let pid = core.map_or(0, |_| w.pid);
            match engine.observe(&w.binding, pid, &screen) {
                Ok(facts) => {
                    w.facts = Some(facts);
                    drained = engine.take_feed();
                }
                Err(_) if late => {
                    let _ = engine.take_feed();
                    break;
                }
                Err(e) if e.kind() == io::ErrorKind::InvalidData => {
                    let _ = engine.take_feed();
                    s.fail("invalid_engine_record");
                    return store.save(s, "invalid_engine_record", json!({}), None, None);
                }
                Err(e) if e.kind() == io::ErrorKind::NotFound => return Err(UNKNOWN),
                Err(_) => return Err(UNREADABLE),
            }
            w.watches = engine.watches_screen();
            w.due = engine.poll().map(|after| Instant::now() + after);
        }
        let mut facts = w.facts.take().unwrap();
        let allow_feed = !late
            && !s.settled()
            && !s.archived
            && s.binding == w.binding
            && facts["late_question"] != true
            && facts_binding_matches(&facts, &w.binding);
        if let Err(e) = apply(store, s, w, core, &facts) {
            if allow_feed && !drained.is_empty() {
                queue_feed(w, drained);
            }
            w.take_back(&mut facts);
            w.facts = Some(facts);
            return Err(e);
        }
        if allow_feed
            && !drained.is_empty()
            && s.error.as_deref() != Some("invalid_engine_record")
        {
            queue_feed(w, drained);
        }
        // What was left of an earlier look says nothing about this moment.
        if fresh && s.revision == before {
            break;
        }
    }
    flush_projections(store, s, w, core.is_none());
    if s.settled() && !(s.async_question() && s.request.as_ref().is_some_and(|r| r.claim.is_some()))
    {
        w.due = w.pending.as_ref().map(|_| Instant::now());
        w.watches = false;
    }
    if let Some(retry_at) = w.feed_retry {
        w.due = Some(w.due.map_or(retry_at, |t| t.min(retry_at)));
    }
    if let Some((proj_at, _, _)) = &w.projection {
        w.due = Some(w.due.map_or(*proj_at, |t| t.min(*proj_at)));
    }
    w.awaiting_answer = s.request.is_some() || !s.replaced.is_empty();
    w.held = s
        .request
        .as_ref()
        .is_some_and(|r| r.held && r.claim.is_none());
    Ok(())
}

/// Press a kept interrupt as soon as the engine takes it. On an open card the
/// key would be an answer, so it waits for that as well.
fn interrupt(store: &mut Store, s: &mut Session, w: &mut Worker, core: &Core) -> Result<()> {
    if s.request.is_some() || !w.ready() {
        return Ok(());
    }
    let asked = w.interrupt_input(core);
    if asked
        .as_ref()
        .is_err_and(|e| e.kind() == io::ErrorKind::WouldBlock)
    {
        let at = Instant::now() + GLANCE;
        w.due = Some(w.due.map_or(at, |old| old.min(at)));
        return Ok(());
    }
    // Whatever becomes of the commit, the key is not pressed twice.
    let command = w.interrupt.take();
    let input = asked.map(|v| v["input"].as_str().unwrap_or_default().to_owned());
    let sent = input.is_ok_and(|input| w.direct(core, input.as_bytes()));
    s.input_count = w.input_count;
    let event = json!({"command_id":command,"sent":sent});
    store.save(s, "input_ended", event, None, None)
}

// A worker stays tracked until its database transition and terminal retirement
// have both succeeded. A failed observation must not be overwritten by exit.
pub(super) fn step(
    store: &mut Store,
    core: &Core,
    w: &mut Worker,
    killed_all: bool,
) -> Result<bool> {
    let b = w.binding.clone();
    let mut s = store.session(&w.owner, &b.session_id)?;
    if s.binding != b {
        // Resumed meanwhile. This terminal stays until its end is known,
        // because the core gives up no session before that.
        if w.exit.is_none() {
            return Ok(false);
        }
        core.retire(&b.session_instance).map_err(|_| UNAVAILABLE)?;
        return Ok(true);
    }
    if let Some(Effect::Launch(result)) = &w.pending {
        match result {
            Ok(pid) => {
                s.pid = Some(*pid);
                s.status = if s.task.is_empty() && s.message_origin.is_none() {
                    Status::Idle
                } else {
                    Status::Running
                };
                s.input_count = w.input_count;
                store.save(&mut s, "started", json!({"pid":pid}), None, None)?;
                w.pid = *pid;
                w.pending = None;
            }
            Err(reason) if w.pid != 0 => {
                // The process is fine. It only did not take the message.
                let event = json!({"reason":reason});
                s.fail("follow_up_failed");
                store.save(&mut s, "follow_up_failed", event, None, None)?;
                w.pending = None;
            }
            Err(reason) => {
                let event = json!({"reason":reason});
                s.fail("launch_failed");
                s.archive();
                store.save(&mut s, "launch_failed", event, None, None)?;
                return Ok(true);
            }
        }
    }
    if w.exit.is_some_and(|(pid, _)| Some(pid) != s.pid) {
        w.exit = None;
    }
    let stopping = matches!(w.pending, Some(Effect::Stop(_)));
    if matches!(w.pending, Some(Effect::Stop(false))) && w.exit.is_none() && !killed_all {
        core.kill(&b.session_instance, Duration::from_millis(100))
            .map_err(|_| UNAVAILABLE)?;
        w.pending = Some(Effect::Stop(true));
    }
    if !s.archived && !w.retired {
        let ending = killed_all || stopping || s.closing.is_some() || w.exit.is_some();
        observe(store, &mut s, w, Some(core).filter(|_| !ending))?;
        if !ending && !w.gone {
            super::draft::observe_idle(store, core, w, &mut s)?;
        }
        if w.interrupt.is_some() && !ending && !s.settled() {
            interrupt(store, &mut s, w, core)?;
        }
        if w.gone && !ending {
            core.kill(&b.session_instance, Duration::from_millis(100))
                .map_err(|_| UNAVAILABLE)?;
        }
    }
    if !s.archived && stopping {
        if !s.settled() {
            s.fail("terminated");
        }
        s.archive();
        let terminal = crate::insights::history(core, &b.session_instance);
        store.save(&mut s, "archived", json!({"terminal":terminal}), None, None)?;
        w.pending = None;
    }
    w.settled = s.settled() || s.status == Status::Idle;
    w.owes = !s.feedback.is_empty();
    w.relink = s.relink.due_ms;
    if let Some((_, code)) = w.exit {
        if !s.archived && !w.retired {
            if !s.settled() && !w.interactive() && !killed_all {
                last_words(store, &mut s, w, core)?;
            }
            s.retire_question();
            s.exit_code = code;
            if !s.settled() && w.interactive() && code == Some(0) {
                s.status = Status::Done;
            } else if !s.settled() {
                s.fail("engine_exited");
            }
            // Nothing is left that could take them.
            s.cancel_messages();
            let terminal = crate::insights::history(core, &b.session_instance);
            store.save(
                &mut s,
                "exit",
                json!({"code":code,"terminal":terminal}),
                None,
                None,
            )?;
            w.settled = true;
            w.relink = s.relink.due_ms;
        }
        w.retired = true;
        core.retire(&b.session_instance).map_err(|_| UNAVAILABLE)?;
        return Ok(true);
    }
    Ok(w.retired)
}

/// What the engine recorded before this Hub started.
fn last_look(
    store: &mut Store,
    s: &mut Session,
    runs: &Path,
    profile: &Value,
    backlog: &mut Vec<(Binding, Value)>,
) -> Result<()> {
    let mut engine = engines::for_recovery(&s.engine, profile).ok_or(UNKNOWN)?;
    match engine.recover(runs, &s.binding, &json!(s)) {
        Ok(()) => {
            let mut w = Worker::new(s, engine);
            let res = observe(store, s, &mut w, None);
            backlog.extend(w.take_feed_pending());
            res
        }
        Err(e) => match e.kind() {
            io::ErrorKind::InvalidData => {
                s.fail("invalid_engine_record");
                Ok(())
            }
            io::ErrorKind::NotFound | io::ErrorKind::Unsupported => Err(UNKNOWN),
            _ => Err(UNREADABLE),
        },
    }
}

/// End every session whose terminal is gone, from its own records only. A start
/// that never began stays in the queue. `trusted` is the profile of a session as
/// its owner has it now. It is handed to the adapter and kept nowhere.
pub(super) fn recover(
    store: &mut Store,
    runs: &Path,
    trusted: impl Fn(&Session) -> Value,
    backlog: &mut Vec<(Binding, Value)>,
) -> Result<()> {
    for mut s in store.active()? {
        if s.status == Status::Queued {
            continue;
        }
        let mut looked = Ok(());
        if !s.settled() && !s.opening() {
            let profile = trusted(&s);
            looked = last_look(store, &mut s, runs, &profile, backlog);
            for _ in 0..4 {
                // A log that is busy now may be free in a moment.
                if looked == Err(UNREADABLE) {
                    std::thread::sleep(Duration::from_millis(100));
                    looked = last_look(store, &mut s, runs, &profile, backlog);
                }
            }
        }
        // One log that stays unreadable is no reason to keep every session from
        // its owner. A database that fails is.
        if !matches!(looked, Ok(()) | Err(UNKNOWN) | Err(UNREADABLE)) {
            return looked;
        }
        if !s.settled() {
            s.fail("interrupted");
            s.error_detail = looked.err().map(|e| e.1.into());
        }
        s.archive();
        store.save(&mut s, "recovered", json!({"replayed":false}), None, None)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::store::Signals;

    fn quota_report(s: &Session, code: &str, detail: &str) -> Value {
        json!({
            "error": code,
            "trace": {"message": detail},
            "session_instance": s.binding.session_instance,
            "turn_id": s.binding.turn_id,
        })
    }
    /// One observation through the same `apply` path the runtime uses.
    fn apply_report(store: &mut Store, s: &mut Session, facts: &Value) -> Result<()> {
        let mut w = Worker::new(s, Box::new(engines::Missing));
        apply(store, s, &mut w, None, facts)
    }
    fn quota_session(store: &mut Store, engine: &str, model: Option<&str>) -> Session {
        let mut s = Session::new("parent", "p", engine, "task");
        s.model = model.map(str::to_owned);
        s.route = json!({"id":"main","source":"global","revision":1});
        store
            .save(&mut s, "started", json!({}), None, None)
            .unwrap();
        s
    }
    fn fallback_routing() -> crate::routing::Routing {
        serde_json::from_value(json!({
            "revision": 1, "active": "main",
            "items": [
                {"id":"main","name":"Main","instructions":"use w"},
                {"id":"spare","name":"Spare","instructions":"use x"}
            ],
            "policy": {"fallbacks": {"main":"spare"}}
        }))
        .unwrap()
    }

    #[test]
    fn screen_notice_never_cools_or_degrades_routing() {
        let accounts = crate::routing::Accounts::default();
        let routing = fallback_routing();
        for (model, detail) in [
            (
                None,
                "Antigravity showed a quota-limit notice on screen; not confirmed by an engine error, so no account or routing change was made",
            ),
            (
                Some("gemini-4-neon"),
                "You've reached your Google AI Ultra quota limit. Resets 7:33 PM.",
            ),
        ] {
            let mut store =
                Store::open(Path::new(":memory:"), "desktop", Signals::default()).unwrap();
            let mut s = quota_session(&mut store, "agy", model);
            let mut facts = quota_report(&s, "screen_notice", detail);
            // Even a report that tries to name another model must not attribute
            // a screen notice to it.
            facts["quota_model"] = json!("claude-opus-5-5");
            apply_report(&mut store, &mut s, &facts).unwrap();
            assert!(s.settled());
            assert_eq!(s.error.as_deref(), Some("screen_notice"));
            assert_eq!(s.error_detail.as_deref(), Some(detail));
            assert_eq!(s.usage, None);
            let rows = store.quotas().unwrap();
            assert!(rows.is_empty(), "screen notice wrote a quota row: {detail}");
            assert_eq!(
                accounts.rests("agy", Some("gemini-4-neon"), "default", &rows),
                0
            );
            assert_eq!(
                accounts.rests("agy", Some("claude-opus-5-5"), "default", &rows),
                0
            );
            let route = routing.effective(Some("X:/work"), &rows);
            assert_eq!(route["id"], "main", "{detail}");
            assert_eq!(route["source"], "global", "{detail}");
        }
    }

    #[test]
    fn native_agy_quota_keeps_only_the_explicit_model() {
        let accounts = crate::routing::Accounts::default();
        let detail = "API error: quota limit reached";
        for (code, model, want) in [
            ("engine_error", Some("gemini-4-neon"), Some("gemini-4-neon")),
            (
                "quota_exhausted",
                Some("gemini-4-neon"),
                Some("gemini-4-neon"),
            ),
            ("engine_error", None, None),
            ("quota_exhausted", None, None),
        ] {
            let mut store =
                Store::open(Path::new(":memory:"), "desktop", Signals::default()).unwrap();
            let mut s = quota_session(&mut store, "agy", model);
            let mut facts = quota_report(&s, code, detail);
            // A report model is no substitute for the session's own model.
            facts["quota_model"] = json!("claude-opus-5-5");
            apply_report(&mut store, &mut s, &facts).unwrap();
            assert_eq!(s.error.as_deref(), Some(code));
            let rows = store.quotas().unwrap();
            assert_eq!(rows.len(), 1, "{code} {model:?}");
            assert_eq!(rows[0].model.as_deref(), want, "{code} {model:?}");
            if want.is_none() {
                assert_eq!(accounts.until(&rows[0]), 0, "{code} {model:?}");
                assert_eq!(
                    accounts.rests("agy", Some("gemini-4-neon"), "default", &rows),
                    0
                );
                assert_eq!(
                    accounts.rests("agy", Some("claude-opus-5-5"), "default", &rows),
                    0
                );
            } else {
                assert!(accounts.rests("agy", Some("gemini-4-neon"), "default", &rows) > 0);
                assert_eq!(
                    accounts.rests("agy", Some("claude-opus-5-5"), "default", &rows),
                    0
                );
            }
        }
    }

    #[test]
    fn quota_usage_keeps_the_explicit_model_and_never_widens_a_missing_one() {
        let mut store = Store::open(Path::new(":memory:"), "desktop", Signals::default()).unwrap();
        let named = |store: &mut Store, model: Option<&str>| {
            let mut s = Session::new("parent", "p", "agy", "task");
            s.model = model.map(str::to_owned);
            let b = s.binding.clone();
            store
                .save(&mut s, "started", json!({}), None, None)
                .unwrap();
            settle(
                store,
                &mut s,
                &b,
                Err((
                    "quota_exhausted".into(),
                    Some("Antigravity reached its quota limit".into()),
                )),
            )
            .unwrap();
            store.quotas().unwrap().pop().unwrap()
        };
        let accounts = crate::routing::Accounts::default();
        // The session's own model is the attribution, whatever the screen said.
        let row = named(&mut store, Some("claude-opus-5-5"));
        assert_eq!(row.engine, "agy");
        assert_eq!(row.model.as_deref(), Some("claude-opus-5-5"));
        let cooldown = 15 * 60_000;
        assert_eq!(
            accounts.rests(
                "agy",
                Some("claude-opus-5-5-high"),
                &row.account,
                &[row.clone()]
            ),
            row.at_ms + cooldown
        );
        assert_eq!(
            accounts.rests("agy", Some("gemini-4-neon"), &row.account, &[row.clone()]),
            0
        );
        assert_eq!(
            accounts.rests("agy", Some("claude-opus-5-5"), "other", &[row]),
            0
        );
        // Without a trustworthy model no new whole-account cooldown appears.
        let row = named(&mut store, None);
        assert_eq!(row.model, None);
        assert_eq!(accounts.until(&row), 0);
        assert_eq!(
            accounts.rests("agy", Some("gemini-4-neon"), &row.account, &[row.clone()]),
            0
        );
        assert_eq!(
            accounts.rests(
                "agy",
                Some("claude-opus-5-5-high"),
                &row.account,
                &[row.clone()]
            ),
            0
        );
        // A legacy row that explicitly names its deadline still rests the login.
        let legacy = crate::routing::Quota {
            at_ms: 1_000,
            engine: "agy".into(),
            model: None,
            account: "default".into(),
            preset: None,
            revision: 1,
            until_ms: Some(9_000),
        };
        assert_eq!(
            accounts.rests("agy", Some("gemini-4-neon"), "default", &[legacy]),
            9_000
        );
    }

    #[test]
    fn cancel_before_kill_skips_cached_screen_respects_write_failure_and_overall_budget() {
        use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

        struct Probe {
            written: Arc<AtomicUsize>,
            settle_at: usize,
            polls: Arc<AtomicUsize>,
        }
        impl Adapter for Probe {
            fn launch(
                &mut self,
                _: &Value,
                _: &Value,
                _: &Path,
                _: &Binding,
            ) -> io::Result<conpty_session::SpawnRequest> {
                Err(io::ErrorKind::Unsupported.into())
            }
            fn observe(&mut self, _: &Binding, _: u32, _: &str) -> io::Result<Value> {
                Ok(Value::Null)
            }
            fn respond(&mut self, _: &Binding, _: &Value, _: &str, _: &str) -> io::Result<Vec<u8>> {
                Err(io::ErrorKind::Unsupported.into())
            }
            fn cancel_before_kill(&mut self, _: &str) -> Option<Vec<u8>> {
                Some(b"\x1b".to_vec())
            }
            fn cancel_written(&mut self) {
                self.written.fetch_add(1, Ordering::SeqCst);
            }
            fn cancel_settled(&self, _: &str) -> bool {
                self.polls.fetch_add(1, Ordering::SeqCst) + 1 >= self.settle_at
            }
        }

        let frame = |cached: bool| conpty_session::ScreenReply {
            text: "busy".into(),
            cursor_x: 0,
            cursor_y: 0,
            cols: 80,
            rows: 24,
            rev: 1,
            cached,
        };

        // 1. Cached screen (lock timeout fallback) must emit NO input and NEVER call cancel_written.
        let written = Arc::new(AtomicUsize::new(0));
        let engine: Engine = Arc::new(Mutex::new(Box::new(Probe {
            written: written.clone(),
            settle_at: 1,
            polls: Arc::new(AtomicUsize::new(0)),
        })));
        let wrote = AtomicBool::new(false);
        cancel_before_kill_with(
            &engine,
            Duration::from_millis(200),
            |_| Some(frame(true)),
            |_, _| {
                wrote.store(true, Ordering::SeqCst);
                true
            },
        );
        assert!(!wrote.load(Ordering::SeqCst));
        assert_eq!(written.load(Ordering::SeqCst), 0);

        // 2. Rejected write must NOT call cancel_written.
        cancel_before_kill_with(
            &engine,
            Duration::from_millis(200),
            |_| Some(frame(false)),
            |_, _| false,
        );
        assert_eq!(written.load(Ordering::SeqCst), 0);

        // 3. Contended engine lock respects the overall deadline instead of hanging.
        let held = engine.lock().unwrap();
        let engine2 = engine.clone();
        let start = Instant::now();
        let handle = std::thread::spawn(move || {
            cancel_before_kill_with(
                &engine2,
                Duration::from_millis(80),
                |_| Some(frame(false)),
                |_, _| true,
            );
        });
        handle.join().unwrap();
        drop(held);
        assert!(start.elapsed() < Duration::from_millis(500));
        assert_eq!(written.load(Ordering::SeqCst), 0);

        // 4. Stalled CLI output (never settles) exits bounded by the overall budget after write.
        let written2 = Arc::new(AtomicUsize::new(0));
        let engine_stall: Engine = Arc::new(Mutex::new(Box::new(Probe {
            written: written2.clone(),
            settle_at: usize::MAX,
            polls: Arc::new(AtomicUsize::new(0)),
        })));
        let start = Instant::now();
        cancel_before_kill_with(
            &engine_stall,
            Duration::from_millis(120),
            |_| Some(frame(false)),
            |_, _| true,
        );
        assert!(start.elapsed() < Duration::from_millis(500));
        assert_eq!(written2.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn b4_projection_failure_never_stalls_control_plane_and_rejects_mismatched_binding() {
        struct StubEngine {
            facts: Vec<Value>,
            feeds: Vec<Vec<Value>>,
        }
        impl Adapter for StubEngine {
            fn launch(
                &mut self,
                _: &Value,
                _: &Value,
                _: &Path,
                _: &Binding,
            ) -> io::Result<conpty_session::SpawnRequest> {
                Err(io::ErrorKind::Unsupported.into())
            }
            fn observe(&mut self, _: &Binding, _: u32, _: &str) -> io::Result<Value> {
                if self.facts.is_empty() {
                    Ok(json!({}))
                } else {
                    Ok(self.facts.remove(0))
                }
            }
            fn take_feed(&mut self) -> Vec<Value> {
                if self.feeds.is_empty() {
                    Vec::new()
                } else {
                    self.feeds.remove(0)
                }
            }
            fn respond(&mut self, _: &Binding, _: &Value, _: &str, _: &str) -> io::Result<Vec<u8>> {
                Err(io::ErrorKind::Unsupported.into())
            }
            fn close(&mut self) {}
        }

        let dir = std::env::temp_dir().join(crate::contract::id("worker-b4-"));
        fs::create_dir_all(&dir).unwrap();
        let db_path = dir.join("runtime.db");
        let mut store = Store::open(&db_path, "owner", Signals::default()).unwrap();

        // Part A: transcript_items write failure must NOT prevent final_response settlement,
        // and must recover idempotently once storage is restored.
        let mut s = Session::new("owner", "codex", "codex", "do work");
        s.status = Status::Running;
        store
            .save(&mut s, "started", json!({"pid": 1}), None, None)
            .unwrap();
        let sid = s.binding.session_id.clone();
        let inst = s.binding.session_instance.clone();
        let turn = s.binding.turn_id.clone();
        let tool_delta = crate::insights::feed::delta_tool_call(
            "c1",
            "Read",
            &json!({"file_path": "src/main.rs"}),
            1000,
            "",
        );

        let raw = rusqlite::Connection::open(&db_path).unwrap();
        raw.execute_batch(
            "CREATE TRIGGER block_tx BEFORE INSERT ON transcript_items
             BEGIN SELECT RAISE(ABORT, 'injected_projection_failure'); END;",
        )
        .unwrap();

        let mut w = Worker::new(
            &s,
            Box::new(StubEngine {
                facts: vec![json!({
                    "session_instance": inst,
                    "turn_id": turn,
                    "final_response": "settled cleanly"
                })],
                feeds: vec![vec![tool_delta]],
            }),
        );
        observe(&mut store, &mut s, &mut w, None).unwrap();
        assert_eq!(s.status, Status::Done);
        assert_eq!(s.final_response.as_deref(), Some("settled cleanly"));
        let rev_after_settle = s.revision;
        assert_eq!(w.feed_pending.len(), 1);
        assert_eq!(w.feed_pending[0].0, s.binding);
        assert!(w.feed_failures >= 1);

        // Restore projection table and observe again: settles no second time, recovers feed item!
        raw.execute_batch("DROP TRIGGER block_tx;").unwrap();
        observe(&mut store, &mut s, &mut w, None).unwrap();
        assert_eq!(s.revision, rev_after_settle);
        assert!(w.feed_pending.is_empty());
        assert_eq!(w.feed_failures, 0);
        let feed = store.feed("owner", &sid, 80, None).unwrap();
        let tools: Vec<&Value> = feed["entries"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|e| e["kind"] == "tool")
            .collect();
        assert_eq!(tools.len(), 1);
        assert_eq!(tools[0]["tool"]["call_id"], "c1");

        // Part B: Mismatched binding facts MUST discard feed deltas without persisting foreign rows.
        let mut s2 = Session::new("owner", "codex", "codex", "task two");
        s2.status = Status::Running;
        store
            .save(&mut s2, "started", json!({"pid": 2}), None, None)
            .unwrap();
        let sid2 = s2.binding.session_id.clone();
        let foreign_delta = crate::insights::feed::delta_tool_call(
            "c_foreign",
            "Bash",
            &json!({"command": "echo foreign"}),
            2000,
            "",
        );
        let mut w2 = Worker::new(
            &s2,
            Box::new(StubEngine {
                facts: vec![json!({
                    "session_instance": "wrong-instance",
                    "turn_id": "wrong-turn",
                    "final_response": "hijack"
                })],
                feeds: vec![vec![foreign_delta]],
            }),
        );
        observe(&mut store, &mut s2, &mut w2, None).unwrap();
        assert_eq!(s2.status, Status::Running);
        assert!(w2.feed_pending.is_empty());
        let feed2 = store.feed("owner", &sid2, 80, None).unwrap();
        assert!(!feed2["entries"].to_string().contains("c_foreign"));

        // Part C: Legitimate empty control facts (`{}`) still persist valid feed-only deltas.
        let rev_before = s2.revision;
        let valid_delta = crate::insights::feed::delta_thinking("th1", "step 1", 2100).unwrap();
        let mut w3 = Worker::new(
            &s2,
            Box::new(StubEngine {
                facts: vec![json!({})],
                feeds: vec![vec![valid_delta]],
            }),
        );
        observe(&mut store, &mut s2, &mut w3, None).unwrap();
        assert_eq!(s2.revision, rev_before);
        let feed2_after = store.feed("owner", &sid2, 80, None).unwrap();
        assert!(feed2_after["entries"].to_string().contains("step 1"));

        drop(raw);
        drop(store);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn r2_1_large_healthy_observation_preserves_all_deltas_past_256() {
        struct BurstEngine {
            batches: Vec<Vec<Value>>,
        }
        impl Adapter for BurstEngine {
            fn launch(
                &mut self,
                _: &Value,
                _: &Value,
                _: &Path,
                _: &Binding,
            ) -> io::Result<conpty_session::SpawnRequest> {
                Err(io::ErrorKind::Unsupported.into())
            }
            fn observe(&mut self, _: &Binding, _: u32, _: &str) -> io::Result<Value> {
                Ok(json!({}))
            }
            fn take_feed(&mut self) -> Vec<Value> {
                if self.batches.is_empty() {
                    Vec::new()
                } else {
                    self.batches.remove(0)
                }
            }
            fn respond(&mut self, _: &Binding, _: &Value, _: &str, _: &str) -> io::Result<Vec<u8>> {
                Err(io::ErrorKind::Unsupported.into())
            }
            fn close(&mut self) {}
        }

        let dir = std::env::temp_dir().join(crate::contract::id("worker-r2-1-"));
        fs::create_dir_all(&dir).unwrap();
        let db_path = dir.join("runtime.db");

        // 1. Single observation draining 135 completed tool calls (270 deltas > 256).
        let mut batch1 = Vec::with_capacity(270);
        for i in 0..135usize {
            let cid = format!("call_{i:03}");
            batch1.push(crate::insights::feed::delta_tool_call(
                &cid,
                "Bash",
                &json!({"command": format!("echo step_{i}")}),
                10_000 + (i as i64) * 10,
                "",
            ));
            batch1.push(crate::insights::feed::delta_tool_result(
                &cid,
                "Bash",
                &json!(format!("out_{i}")),
                None,
                false,
                10_005 + (i as i64) * 10,
            ));
        }
        // 2. Second observation draining 260 distinct assistant items (> 256).
        let mut batch2 = Vec::with_capacity(260);
        for i in 0..260usize {
            batch2.push(
                crate::insights::feed::delta_assistant(
                    &format!("msg_{i:03}"),
                    &format!("update #{i}"),
                    20_000 + (i as i64) * 10,
                )
                .unwrap(),
            );
        }

        let sid = {
            let mut store = Store::open(&db_path, "owner", Signals::default()).unwrap();
            let mut s = Session::new("owner", "claude", "claude", "large recovery");
            s.status = Status::Running;
            store
                .save(&mut s, "started", json!({"pid": 1}), None, None)
                .unwrap();
            let sid = s.binding.session_id.clone();

            let mut w = Worker::new(
                &s,
                Box::new(BurstEngine {
                    batches: vec![batch1, batch2],
                }),
            );
            observe(&mut store, &mut s, &mut w, None).unwrap();
            assert!(w.feed_pending.is_empty());
            observe(&mut store, &mut s, &mut w, None).unwrap();
            assert!(w.feed_pending.is_empty());

            s.status = Status::Done;
            s.archive();
            store
                .save(&mut s, "archived", json!({}), None, None)
                .unwrap();
            sid
        };

        // Reopen database and verify EVERY paired tool and assistant message survived!
        let store = Store::open(&db_path, "owner", Signals::default()).unwrap();
        let feed = store.feed("owner", &sid, 400, None).unwrap();
        let entries = feed["entries"].as_array().unwrap();
        let tools: Vec<&Value> = entries.iter().filter(|e| e["kind"] == "tool").collect();
        let msgs: Vec<&Value> = entries.iter().filter(|e| e["kind"] == "assistant").collect();
        assert_eq!(tools.len(), 135, "none of the 135 tool calls may be dropped");
        assert_eq!(tools[0]["tool"]["call_id"], "call_000");
        assert_eq!(tools[0]["tool"]["title"], "echo step_0");
        assert_eq!(tools[0]["tool"]["output"], "out_0");
        assert_eq!(tools[0]["tool"]["status"], "ok");
        assert_eq!(tools[134]["tool"]["call_id"], "call_134");
        assert_eq!(tools[134]["tool"]["output"], "out_134");
        assert_eq!(msgs.len(), 260, "all 260 distinct assistant items must survive");
        assert_eq!(msgs[0]["text"], "update #0");
        assert_eq!(msgs[259]["text"], "update #259");

        drop(store);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn r3_1_failed_backlog_eviction_preserves_pairs_isolates_sessions_and_tracks_exhaustion() {
        let dir = std::env::temp_dir().join(crate::contract::id("worker-r3-1-"));
        fs::create_dir_all(&dir).unwrap();
        let db_path = dir.join("runtime.db");
        let mut store = Store::open(&db_path, "owner", Signals::default()).unwrap();

        let mut noisy = Session::new("owner", "codex", "codex", "noisy");
        noisy.status = Status::Running;
        store
            .save(&mut noisy, "started", json!({"pid": 1}), None, None)
            .unwrap();
        let noisy_b = noisy.binding.clone();

        let mut quiet = Session::new("owner", "codex", "codex", "quiet");
        quiet.status = Status::Done;
        quiet.archive();
        store
            .save(&mut quiet, "archived", json!({}), None, None)
            .unwrap();
        let quiet_b = quiet.binding.clone();

        // Build >512 failed backlog with interleaved parallel calls A/B on noisy session
        // plus an identical call ID "A" on the separate quiet archived session.
        let mut items: Vec<(Binding, Value)> = Vec::new();
        items.push((
            noisy_b.clone(),
            crate::insights::feed::delta_tool_call(
                "A",
                "Bash",
                &json!({"command": "echo noisy_A"}),
                1000,
                "",
            ),
        ));
        items.push((
            noisy_b.clone(),
            crate::insights::feed::delta_tool_call(
                "B",
                "Bash",
                &json!({"command": "echo noisy_B"}),
                1001,
                "",
            ),
        ));
        items.push((
            noisy_b.clone(),
            crate::insights::feed::delta_tool_result("A", "Bash", &json!("out_A"), None, false, 1002),
        ));
        items.push((
            noisy_b.clone(),
            crate::insights::feed::delta_tool_result("B", "Bash", &json!("out_B"), None, false, 1003),
        ));
        // Quiet session uses the exact same native call ID "A" — must never be evicted or paired with noisy!
        items.push((
            quiet_b.clone(),
            crate::insights::feed::delta_tool_call(
                "A",
                "Read",
                &json!({"file_path": "quiet.rs"}),
                1004,
                "",
            ),
        ));
        items.push((
            quiet_b.clone(),
            crate::insights::feed::delta_tool_result("A", "Read", &json!("quiet_ok"), None, false, 1005),
        ));
        for i in 0..512usize {
            items.push((
                noisy_b.clone(),
                crate::insights::feed::delta_assistant(
                    &format!("m{i}"),
                    &format!("noisy msg {i}"),
                    2000 + i as i64,
                )
                .unwrap(),
            ));
        }

        let raw = rusqlite::Connection::open(&db_path).unwrap();
        raw.execute_batch(
            "CREATE TRIGGER block_tx_r3_1 BEFORE INSERT ON transcript_items
             BEGIN SELECT RAISE(ABORT, 'injected_r3_1'); END;",
        )
        .unwrap();

        let mut retries = FeedRetries::default();
        retries.adopt(items, Instant::now());
        retries.due = Some(Instant::now() - Duration::from_millis(1));
        retries.flush(&mut store);

        assert!(retries.overflow_dropped >= 2, "overflow must be observable");
        assert!(retries.pending.len() <= FEED_BACKLOG_CAP);
        // Quiet session's pair MUST survive completely intact!
        let quiet_left: Vec<&Value> = retries
            .pending
            .iter()
            .filter(|(b, _)| *b == quiet_b)
            .map(|(_, v)| v)
            .collect();
        assert_eq!(quiet_left.len(), 2);
        // Noisy session's interleaved pair A must be evicted atomically (zero orphan result A!).
        let noisy_a: Vec<&Value> = retries
            .pending
            .iter()
            .filter(|(b, v)| *b == noisy_b && v["key"] == "tool:A")
            .map(|(_, v)| v)
            .collect();
        assert!(
            noisy_a.is_empty(),
            "interleaved tool_result A must not survive without tool_call A"
        );

        // Restore storage and verify both sessions recover cleanly with complete tool records!
        raw.execute_batch("DROP TRIGGER block_tx_r3_1;").unwrap();
        retries.due = Some(Instant::now() - Duration::from_millis(1));
        retries.flush(&mut store);
        assert!(retries.pending.is_empty());

        let quiet_feed = store.feed("owner", &quiet_b.session_id, 80, None).unwrap();
        let q_tools: Vec<&Value> = quiet_feed["entries"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|e| e["kind"] == "tool")
            .collect();
        assert_eq!(q_tools.len(), 1);
        assert_eq!(q_tools[0]["tool"]["title"], "quiet.rs");
        assert_eq!(q_tools[0]["tool"]["output"], "quiet_ok");

        // Verify directly against SQLite rows (not top-400 slice) that zero orphan tool rows exist.
        let mut stmt = raw
            .prepare("SELECT payload FROM transcript_items WHERE sid=? AND kind='tool'")
            .unwrap();
        let noisy_tool_payloads: Vec<Value> = stmt
            .query_map([&noisy_b.session_id], |r| {
                let s: String = r.get(0)?;
                Ok(serde_json::from_str::<Value>(&s).unwrap())
            })
            .unwrap()
            .map(std::result::Result::unwrap)
            .collect();
        for p in &noisy_tool_payloads {
            assert!(
                !p["title"].as_str().unwrap_or("").is_empty(),
                "every surviving noisy tool row must retain its call title/input: {p}"
            );
        }
        drop(stmt);

        // Verify clean retired-queue retry exhaustion stops hammering SQLite and clears dead backlog.
        raw.execute_batch(
            "CREATE TRIGGER block_tx_exhaust BEFORE INSERT ON transcript_items
             BEGIN SELECT RAISE(ABORT, 'still_broken'); END;",
        )
        .unwrap();
        let mut ex = FeedRetries::default();
        ex.adopt(
            vec![(
                quiet_b.clone(),
                crate::insights::feed::delta_thinking("t_ex", "persist me", 9000).unwrap(),
            )],
            Instant::now(),
        );
        for _ in 0..(FEED_MAX_AUTO_RETRIES + 5) {
            if ex.due.is_some() {
                ex.due = Some(Instant::now() - Duration::from_millis(1));
            }
            ex.flush(&mut store);
        }
        assert!(ex.exhausted);
        assert!(ex.due.is_none());
        assert!(ex.pending.is_empty(), "exhausted retired backlog must not leak memory");
        assert!(ex.overflow_dropped >= 1);
        assert_eq!(ex.failures, FEED_MAX_AUTO_RETRIES + 1);

        drop(raw);
        drop(store);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn r4_1_and_r4_2_active_worker_cooldown_bounds_memory_recovers_and_reconstructs_evicted_call() {
        struct ScriptedFeed {
            steps: std::collections::VecDeque<(Value, Vec<Value>)>,
        }
        impl Adapter for ScriptedFeed {
            fn launch(
                &mut self,
                _: &Value,
                _: &Value,
                _: &Path,
                _: &Binding,
            ) -> io::Result<conpty_session::SpawnRequest> {
                Err(io::ErrorKind::Unsupported.into())
            }
            fn observe(&mut self, _: &Binding, _: u32, _: &str) -> io::Result<Value> {
                Ok(self
                    .steps
                    .front()
                    .map(|(f, _)| f.clone())
                    .unwrap_or_else(|| json!({})))
            }
            fn take_feed(&mut self) -> Vec<Value> {
                self.steps.pop_front().map(|(_, d)| d).unwrap_or_default()
            }
            fn respond(&mut self, _: &Binding, _: &Value, _: &str, _: &str) -> io::Result<Vec<u8>> {
                Err(io::ErrorKind::Unsupported.into())
            }
            fn close(&mut self) {}
        }

        let dir = std::env::temp_dir().join(crate::contract::id("worker-r4-12-"));
        fs::create_dir_all(&dir).unwrap();
        let db_path = dir.join("runtime.db");
        let mut store = Store::open(&db_path, "owner", Signals::default()).unwrap();

        let mut s = Session::new("owner", "codex", "codex", "active resilience");
        s.status = Status::Running;
        store
            .save(&mut s, "started", json!({"pid": 1}), None, None)
            .unwrap();
        let sid = s.binding.session_id.clone();

        // Separate session sharing identical native call_id "A" to prove strict binding isolation.
        let mut s2 = Session::new("owner", "codex", "codex", "peer session");
        s2.status = Status::Running;
        store
            .save(&mut s2, "started", json!({"pid": 2}), None, None)
            .unwrap();
        let sid2 = s2.binding.session_id.clone();

        let raw = rusqlite::Connection::open(&db_path).unwrap();
        raw.execute_batch(
            "CREATE TRIGGER block_tx_r4 BEFORE INSERT ON transcript_items
             BEGIN SELECT RAISE(ABORT, 'injected_r4'); END;",
        )
        .unwrap();

        // 1. Queue outstanding `tool_call A` + 515 assistant items so `tool_call A` is evicted while
        //    `tool_result A` has NOT arrived yet, then drive past FEED_MAX_AUTO_RETRIES failures!
        let mut burst = Vec::with_capacity(516);
        burst.push(crate::insights::feed::delta_tool_call(
            "A",
            "Bash",
            &json!({"command": "long_running_build --release"}),
            1000,
            "",
        ));
        for i in 0..515usize {
            burst.push(
                crate::insights::feed::delta_assistant(
                    &format!("m{i}"),
                    &format!("progress {i}"),
                    2000 + i as i64,
                )
                .unwrap(),
            );
        }
        let mut steps = std::collections::VecDeque::new();
        steps.push_back((json!({}), burst));
        // Push 600 extra items in a later observation while in cooldown (must stay <= FEED_BACKLOG_CAP!).
        let mut overflow_burst = Vec::with_capacity(600);
        for i in 0..600usize {
            overflow_burst.push(
                crate::insights::feed::delta_assistant(
                    &format!("over_{i}"),
                    &format!("overflow {i}"),
                    10_000 + i as i64,
                )
                .unwrap(),
            );
        }
        steps.push_back((json!({}), overflow_burst));

        let mut w = Worker::new(&s, Box::new(ScriptedFeed { steps }));
        // Drive first observation + 25 consecutive failed retries -> enters 30s low-frequency cooldown!
        let mut flush_calls = 0usize;
        for _ in 0..=(FEED_MAX_AUTO_RETRIES + 1) {
            w.feed_retry = None;
            flush_projections(&mut store, &s, &mut w, false);
            if flush_calls == 0 {
                // Inject initial burst through queue_feed + flush_projections via observe on step 0
                let drained = lock(&w.engine).take_feed();
                queue_feed(&mut w, drained);
                flush_projections(&mut store, &s, &mut w, false);
            }
            flush_calls += 1;
        }
        assert!(w.feed_failures > FEED_MAX_AUTO_RETRIES);
        let cooldown_at = w.feed_retry.expect("active worker must schedule low-frequency cooldown");
        assert!(
            cooldown_at > Instant::now() + Duration::from_secs(20),
            "cooldown must be low-frequency, not tight polling"
        );
        assert!(w.feed_pending.len() <= FEED_BACKLOG_CAP);

        // 2. While in cooldown, receive 600 more deltas: memory MUST remain strictly <= FEED_BACKLOG_CAP
        //    and failures MUST NOT increment before cooldown deadline!
        let fails_before = w.feed_failures;
        let drained_overflow = lock(&w.engine).take_feed();
        queue_feed(&mut w, drained_overflow);
        flush_projections(&mut store, &s, &mut w, false);
        assert!(
            w.feed_pending.len() <= FEED_BACKLOG_CAP,
            "active worker memory must stay bounded even after exhaustion: {}",
            w.feed_pending.len()
        );
        assert_eq!(
            w.feed_failures, fails_before,
            "ordinary observation during cooldown must not hammer SQLite"
        );

        // 3. Restore SQLite, advance cooldown, and deliver late `tool_result A` in a later observation!
        raw.execute_batch("DROP TRIGGER block_tx_r4;").unwrap();
        w.feed_retry = Some(Instant::now() - Duration::from_millis(1));
        flush_projections(&mut store, &s, &mut w, false);
        assert!(w.feed_pending.is_empty(), "active worker must recover once storage heals");
        assert_eq!(w.feed_failures, 0);

        let late_res = crate::insights::feed::delta_tool_result(
            "A",
            "",
            &json!("build succeeded"),
            None,
            false,
            25_000,
        );
        queue_feed(&mut w, vec![late_res]);
        flush_projections(&mut store, &s, &mut w, false);
        assert!(w.feed_pending.is_empty());

        // Peer session uses the exact same native call ID "A" and MUST NOT inherit evicted metadata!
        let peer_call = crate::insights::feed::delta_tool_call(
            "A",
            "Read",
            &json!({"file_path": "peer.rs"}),
            30_000,
            "",
        );
        let peer_res = crate::insights::feed::delta_tool_result(
            "A",
            "Read",
            &json!("peer contents"),
            None,
            false,
            30_100,
        );
        store
            .save_feed(
                &sid2,
                &s2.binding.session_instance,
                &s2.binding.turn_id,
                &[peer_call, peer_res],
            )
            .unwrap();

        let feed1 = store.feed("owner", &sid, 400, None).unwrap();
        let late_tool = feed1["entries"]
            .as_array()
            .unwrap()
            .iter()
            .find(|e| e["kind"] == "tool" && e["tool"]["call_id"] == "A")
            .expect("late result A must appear in recovered feed");
        assert_eq!(late_tool["tool"]["name"], "Bash");
        assert_eq!(late_tool["tool"]["title"], "long_running_build --release");
        assert_eq!(late_tool["tool"]["output"], "build succeeded");
        assert_eq!(late_tool["tool"]["call_evicted"], true);
        assert!(late_tool["tool"]["input"]
            .as_str()
            .unwrap()
            .contains("队列溢出"));

        let feed2 = store.feed("owner", &sid2, 80, None).unwrap();
        let peer_tool = feed2["entries"]
            .as_array()
            .unwrap()
            .iter()
            .find(|e| e["kind"] == "tool" && e["tool"]["call_id"] == "A")
            .unwrap();
        assert_eq!(peer_tool["tool"]["name"], "Read");
        assert_eq!(peer_tool["tool"]["title"], "peer.rs");
        assert!(peer_tool["tool"].get("call_evicted").is_none());

        drop(raw);
        drop(store);
        let _ = fs::remove_dir_all(&dir);
    }
}
