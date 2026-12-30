//! The single writer. It admits commands, owns the terminals and the queue, and
//! is the only one that starts, answers or ends anything.
use crate::{
    config::{merge, Concurrency, Config, Profile, Switches},
    contract::*,
    desktop::{self, Payload},
    engines,
    routing::Quota,
    store::{Receipt, Signals, Store},
    watch::{Changes, Watch},
};
use conpty_session::{Core, CoreOptions};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, HashMap},
    fs, io,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicU64, Ordering},
        mpsc, Arc,
    },
    time::{Duration, Instant},
};
use tokio::sync::{mpsc as pipe, Notify};
use worker::*;

mod admission;
#[path = "control/runtime.rs"]
mod control;
mod draft;
pub use admission::Admission;
mod judge;
pub mod link;
mod places;
#[cfg(test)]
mod tests;
mod worker;
#[cfg(test)]
pub use tests::flow::{script, script_again, SCRIPT};

/// Messages that one session may have waiting.
const MESSAGES: usize = 16;
const BATCH: usize = 32;

/// A start or a message that waits for a slot, by ticket.
#[derive(Clone)]
struct Waiting {
    sid: String,
    owner: String,
    slot: Slot,
    since: Instant,
    message: bool,
}

pub struct Runtime {
    pub store: Store,
    pub gate: crate::critic::Gate,
    review_backend: Option<crate::critic::Backend>,
    reviews: admission::Reviews,
    config: Config,
    /// The stored switches of the owner, and what holds with them.
    settings: Value,
    set: Switches,
    /// Reviewers that are still to be ended.
    dismissed: Vec<String>,
    /// Reviews of ended sessions that are still to be withdrawn.
    orphans: Vec<Value>,
    data: PathBuf,
    runs: PathBuf,
    core: Arc<Core>,
    /// By session instance.
    workers: HashMap<String, Worker>,
    services: engines::Services,
    queue: BTreeMap<i64, Waiting>,
    /// Sessions whose conversation is to be taken up again, and when.
    relinks: BTreeMap<String, i64>,
    /// Unresolved transcript projection items transferred from retiring/recovery workers (R2-2).
    feed_retries: FeedRetries,
    ticket: i64,
    watcher: Option<Watch>,
    wake: Arc<Notify>,
    pub supervised: bool,
    /// The file with the tokens of this Hub. No engine may work beside it.
    pub secret: Option<PathBuf>,
    pub drops: Drops,
    /// Leads to the desktop app, if that started this process.
    pub desktop: Option<pipe::Sender<desktop::Request>>,
    restarting: bool,
    _lock: fs::File,
}
/// What terminal clients lost since this Hub started, because they read too
/// slowly. A socket reports its own total each time, and once more as it ends.
#[derive(Default)]
pub struct Drops {
    /// Only sockets that lost something, by session instance and handle.
    seen: HashMap<(String, u64), u64>,
    pub total: Arc<AtomicU64>,
}
impl Drops {
    fn note(&mut self, instance: &str, sockets: &[(u64, u64)]) {
        for (handle, bytes) in sockets {
            let seen = self.seen.entry((instance.into(), *handle)).or_default();
            let more = bytes.saturating_sub(*seen);
            *seen += more;
            self.total.fetch_add(more, Ordering::Relaxed);
        }
    }
}
fn io<T>(v: io::Result<T>) -> Result<T> {
    v.map_err(|_| UNAVAILABLE)
}
fn session_id(c: &Command) -> Result<&str> {
    c.target["session_id"]
        .as_str()
        .filter(|_| c.target.as_object().map(|o| o.len()) == Some(1))
        .ok_or(INVALID)
}
fn empty(c: &Command) -> Result<()> {
    if c.payload == json!({}) {
        Ok(())
    } else {
        Err(INVALID)
    }
}
/// The immediate reply to an accepted command, as its receipt keeps it.
fn reply(s: &Session, c: &Command, state: &str) -> Value {
    let mut body = s.view();
    body["revision"] = json!(s.revision + 1);
    body["command_id"] = json!(c.command_id);
    body["state"] = json!(state);
    body
}

impl Runtime {
    pub fn open(
        mut config: Config,
        data: &Path,
        wake: Arc<Notify>,
        changes: Signals,
    ) -> Result<Self> {
        io(fs::create_dir_all(data))?;
        let lock = io(fs::OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(data.join("hub.lock")))?;
        lock.try_lock().map_err(|_| Error(409, "data_in_use"))?;
        // An import that was cut short must be finished or removed first.
        let incomplete = |_| Error(503, "import_incomplete");
        crate::import::check(data).map_err(incomplete)?;
        let mut backend = Config::provider(config.routing_critic.take())?;
        let review_backend = Config::provider(config.review_backend.take())?;
        if let Some(imported) = crate::import::settings(data).map_err(incomplete)? {
            config.adopt(&imported)?;
            if let Some(updated) = backend
                .as_ref()
                .and_then(|b| b.adopt(&imported["routing_critic"]).ok())
            {
                config.unused.retain(|name| *name != "routing_critic");
                backend = Some(updated);
            }
        }
        let runs = data.join("runs");
        io(fs::create_dir_all(&runs))?;
        let mut store = Store::open(&data.join("runtime.db"), &config.actor, changes)?;
        let gate = store.open_gate(backend)?;
        config.account_root = Some(data.to_owned());
        store.detach_missing(&config.actors())?;
        let settings = store.settings()?;
        let set = config.load_settings(&settings)?;
        store.restore_accounts(&set.accounts.usage)?;
        store.review = set.approval.review.clone();
        store.update_display(&set, review_backend.as_ref().is_some_and(|b| b.enabled()));
        let mut feed_backlog = Vec::new();
        recover(
            &mut store,
            &runs,
            |s| {
                if s.owner.is_empty() {
                    Value::Null
                } else {
                    trusted(&set, s)
                }
            },
            &mut feed_backlog,
        )?;
        let mut feed_retries = FeedRetries::default();
        feed_retries.adopt(feed_backlog, Instant::now());
        if !feed_retries.pending.is_empty() {
            wake.notify_one();
        }
        store.restore_accounts(&set.accounts.usage)?;
        let watcher = Watch::start(&runs, wake.clone()).ok();
        let signal = wake.clone();
        let core = Core::new(
            Box::new(move || {
                signal.notify_one();
                true
            }),
            Box::new(|_| {}),
            CoreOptions::default(),
        )
        .map_err(|_| UNAVAILABLE)?;
        let mut rt = Self {
            store,
            gate,
            review_backend,
            reviews: Default::default(),
            config,
            settings,
            set,
            dismissed: vec![],
            orphans: vec![],
            data: data.into(),
            runs,
            core,
            workers: HashMap::new(),
            services: Default::default(),
            relinks: BTreeMap::new(),
            feed_retries,
            queue: BTreeMap::new(),
            ticket: 0,
            watcher,
            wake,
            supervised: false,
            secret: None,
            drops: Drops::default(),
            desktop: None,
            restarting: false,
            _lock: lock,
        };
        // What had not begun before a restart keeps its place.
        for s in rt.store.active()? {
            if let Some(ticket) = s.ticket {
                rt.ticket = rt.ticket.max(ticket);
                rt.enqueue(ticket, &s, false);
            }
            rt.store.announce(&s);
        }
        // Only now has the restart succeeded.
        rt.store.restarted()?;
        rt.wake.notify_one();
        Ok(rt)
    }

    pub fn command(&mut self, actor: &str, mut c: Command) -> Result<Value> {
        c.validate()?;
        if c.action == "desktop" {
            // Written out or left out, a default is the same request.
            if let Some(payload) = Payload::parse(&c.payload) {
                c.payload = json!(payload);
            }
        }
        if let Some(receipt) = self.store.receipt(actor, &c.command_id, Some(&c))? {
            // A batch that was cut short goes on where it stopped.
            if receipt["state"] != "incomplete" {
                return Ok(receipt);
            }
        }
        if self.restarting {
            return Err(UNAVAILABLE);
        }
        if !matches!(c.action.as_str(), "spawn_subagent" | "spawn_subagents")
            && self.reviews.occupied(actor, &c.command_id)
        {
            return Err(Error(409, "key_reuse"));
        }
        match c.action.as_str() {
            "spawn_subagent" | "spawn_subagents" => match self.prepare(actor, c)? {
                Admission::Done(v) => Ok(v),
                Admission::Review(..) => Err(UNAVAILABLE), // async boundary is mandatory
            },
            "create_wait_group" => self.group(actor, &c),
            "respond_to_subagent" => self.respond(actor, &c),
            "send_to_subagent" => self.send(actor, &c),
            "clear_session_draft" => self.clear_draft(actor, &c),
            "resume_subagent" => self.resume(actor, &c),
            "interrupt_subagent" => self.interrupt(actor, &c),
            "cancel_queue" => self.cancel(actor, &c),
            "collect_and_terminate" | "terminate_subagent" => self.close(actor, &c),
            "configure_approvals" => self.approvals(actor, &c),
            "pause_dispatch" | "resume_dispatch" | "handoff" | "release_control"
            | "delete_archive" => self.control(actor, &c),
            "configure" => self.configure(actor, &c),
            "restart" => self.restart(actor, &c),
            "desktop" => self.relay(actor, &c),
            _ => Err(INVALID),
        }
    }

    // ---- starting ----

    /// Check a request against the trusted profile and fix every option of the start.
    fn plan(&self, actor: &str, payload: &Value, pending: &[(usize, Session)]) -> Result<Session> {
        let mut launch = payload.clone();
        let fields = launch.as_object_mut().ok_or(INVALID)?;
        for key in [
            "review_token",
            "routing_override_reason",
            "routing_reason",
            "user_directive",
        ] {
            fields.remove(key);
        }
        if let Some(brief) = fields.remove("brief_markdown").filter(|v| !v.is_null()) {
            let brief = brief.as_str().ok_or(INVALID)?;
            if !brief.trim().is_empty() {
                let task = fields
                    .get("task")
                    .map_or(Ok(""), |v| v.as_str().ok_or(INVALID))?;
                fields.insert(
                    "task".into(),
                    json!(if task.is_empty() {
                        brief.into()
                    } else {
                        format!("{task}\n\n{brief}")
                    }),
                );
            }
        }
        if fields.get("leaf_worker") == Some(&json!(false))
            && fields
                .get("task")
                .and_then(Value::as_str)
                .is_some_and(|s| s.trim().is_empty())
        {
            fields.insert("task".into(), json!(""));
        }
        let spec: Spawn = serde_json::from_value(launch).map_err(|_| INVALID)?;
        let profile = self.set.profiles.get(&spec.agent_type).ok_or(INVALID)?;
        let features = engines::features(&profile.engine);
        if features.interactive && !self.store.admin(actor) {
            return Err(Error(403, "owner_only"));
        }
        if !self.store.admin(actor)
            && (spec.env.is_some()
                || spec.extra_args.is_some()
                || spec.approval_reviewer_notes.is_some()
                || spec.approval_reviewer_max_auto_approvals.is_some()
                || spec
                    .mcp_servers
                    .values()
                    .any(|v| v.get("command").is_some()))
        {
            return Err(INVALID);
        }
        if spec
            .approval_reviewer_max_auto_approvals
            .is_some_and(|v| v > 1000)
            || spec
                .approval_reviewer_notes
                .as_ref()
                .is_some_and(|v| v.chars().count() > 2000 || v.contains('\0'))
            || spec
                .env
                .iter()
                .flatten()
                .any(|(k, v)| !engines::settable(k) || v.contains(char::is_control))
            || spec.extra_args.iter().flatten().any(|a| {
                a.is_empty()
                    || a.contains(char::is_control)
                    || crate::config::reserved_arg(&profile.engine, a)
                    || (profile.engine == "codex" && crate::config::codex_transport(a))
            })
        {
            return Err(INVALID);
        }
        if spec.leaf_worker || !spec.task.is_empty() {
            text(&spec.task)?;
        }
        match spec.approval_mode.as_deref() {
            None | Some("ask" | "auto") => {}
            Some("bypass") if profile.bypass_approvals => {}
            Some("bypass") => return Err(Error(403, "bypass_not_allowed")),
            _ => return Err(INVALID),
        }
        if !profile.valid_level(spec.thinking_level.as_deref()) {
            return Err(INVALID);
        }
        let model = match spec.model.as_deref() {
            Some(id) if self.store.admin(actor) && crate::discovery::known(profile, id) => {
                Some(id.into())
            }
            _ => profile.model(spec.model.as_deref())?,
        };
        let mut effort = None;
        if profile.engine == "agy" {
            if let Some(name) = spec.model.as_deref() {
                if let Some((_, level)) = crate::routing::agy_effort(name) {
                    if !self.set.offers(profile, name) {
                        return Err(Error(409, "model_disabled"));
                    }
                    effort = Some(level.to_owned());
                }
            }
        }
        let cwd = self.directory(profile, spec.cwd.as_deref())?;
        if !spec.auto_approve_once_prefixes.is_empty()
            && !matches!(profile.engine.as_str(), "omp" | "agy")
        {
            return Err(Error(400, "setting_unsupported"));
        }
        crate::policy::check_prefixes(&spec.auto_approve_once_prefixes)?;
        let mut settings = spec.settings()?;
        let mut asked = settings.iter();
        if !asked.all(|(name, value)| engines::honours(&profile.engine, name, value)) {
            return Err(Error(400, "setting_unsupported"));
        }
        if let Some(roots) = settings.get_mut("extra_roots") {
            *roots = json!(self.roots(profile, &cwd, &spec.extra_roots)?);
        }
        let mut s = Session::new(actor, &spec.agent_type, &profile.engine, &spec.task);
        if spec.agent_type.starts_with("legacy_") {
            return Err(INVALID);
        }
        self.store.dispatchable(&s)?;
        s.model = model;
        self.usable(&s)?;
        if !features.interactive {
            self.sign_in(&mut s, &cwd, pending)?;
        }
        let first = spec.task.lines().find(|line| !line.trim().is_empty());
        let title = first.map(|line| line.trim().chars().take(80).collect::<String>());
        let thinking = spec
            .thinking_level
            .or(effort)
            .or(profile.thinking_level.clone());
        let asked = spec.approval_mode.as_deref();
        let mode = engines::mode(&s.engine, asked, profile.bypass_approvals);
        let source = asked.map_or("profile", |_| "caller");
        s.spawn = json!({"task":spec.task,"leaf_worker":spec.leaf_worker,"model":s.model,
            "title":spec.title.or(title),"approval_mode":mode,"mode_source":source,
            "thinking_level":thinking,"cwd":cwd});
        s.spawn.as_object_mut().unwrap().extend(settings);
        for field in [
            "env",
            "extra_args",
            "approval_reviewer_notes",
            "approval_reviewer_max_auto_approvals",
        ] {
            if !payload[field].is_null() {
                s.spawn[field] = payload[field].clone();
            }
        }
        if actor == REVIEWER {
            s.spawned_by = json!({"process":"审批代理","pid":null});
        }
        let approval_reviewer = match spec.approval_reviewer {
            Some(choice) => choice,
            None if actor != REVIEWER && !features.interactive => {
                crate::policy::default_reviewer(&self.set.approval.review, &s.engine)
            }
            None => false,
        };
        s.judged = approval_reviewer || !spec.auto_approve_once_prefixes.is_empty();
        let set = json!({"approval_mode":mode,"approval_reviewer":approval_reviewer,
            "approve_once_prefixes":spec.auto_approve_once_prefixes});
        s.audit
            .push((judge::context(&s, None, &self.data), Audit::Configure(set)));
        Ok(s)
    }
    /// Whether the profile, its engine, the model and the login may be used now.
    fn usable(&self, s: &Session) -> Result<()> {
        let profile = self.set.profiles.get(&s.agent_type).ok_or(INVALID)?;
        let (model, account) = (s.model.as_deref(), s.account.as_deref());
        let refused = self.set.refuses(&s.agent_type, model, account);
        match refused.or_else(|| profile.missing()) {
            Some(reason) => Err(Error(409, reason)),
            None => Ok(()),
        }
    }
    /// Every login that has run out, here or in the old Hub.
    fn quotas(&self) -> Result<Vec<Quota>> {
        let mut all = self.store.quotas()?;
        all.extend(self.config.resting.iter().cloned());
        Ok(all)
    }
    /// Fix the login of a new session, and the guide that its caller had read.
    fn sign_in(&self, s: &mut Session, cwd: &Path, pending: &[(usize, Session)]) -> Result<()> {
        let quotas = self.quotas()?;
        let (accounts, model) = (&self.set.accounts, s.model.as_deref());
        // Earlier members of the same batch count as reservations even
        // though nobody has written a usage row or taken a slot yet.
        let prior = || {
            pending
                .iter()
                .map(|(_, p)| p)
                .filter(|p| p.engine == s.engine)
        };
        let last = match prior().rev().find(|p| p.usage == Some("pick")) {
            Some(p) => p.account.clone(),
            None => self.store.picked(&s.engine)?,
        };
        let busy = |id: &str| {
            let open = self.workers.values().filter(|w| w.open()).map(|w| &w.slot);
            let slots = open.chain(self.queue.values().map(|item| &item.slot));
            slots
                .filter(|slot| {
                    slot.engine == s.engine
                        && slot.account.as_deref().unwrap_or(crate::routing::DEFAULT) == id
                })
                .count()
                + prior()
                    .filter(|p| p.account.as_deref().unwrap_or(crate::routing::DEFAULT) == id)
                    .count()
        };
        let picked = accounts.choose(&s.engine, model, last.as_deref(), &quotas, busy)?;
        if picked
            .as_deref()
            .is_some_and(|id| id != crate::routing::DEFAULT)
            && self
                .set
                .launch_profile(&s.agent_type, picked.as_deref(), &s.spawn)
                .is_none()
        {
            return Err(Error(409, "account_profile_incompatible"));
        }
        let pooled = picked.is_some() && accounts.bound(&s.engine, model).is_none();
        s.usage = pooled.then_some("pick");
        s.account = picked;
        if s.owner != REVIEWER {
            s.route = self.set.routing.effective(cwd.to_str(), &quotas);
            for name in ["instructions", "until_ms"] {
                s.route.as_object_mut().and_then(|route| route.remove(name));
            }
        }
        Ok(())
    }
    fn spawn(&mut self, actor: &str, c: &Command) -> Result<Value> {
        if actor != REVIEWER || !c.target.is_null() {
            return Err(INVALID);
        }
        let s = self.plan(actor, &c.payload, &[])?;
        self.admit(actor, c, s, "spawn", None)
    }
    /// Commit a start, now or in the queue. `from` is the identity it replaces.
    fn admit(
        &mut self,
        actor: &str,
        c: &Command,
        mut s: Session,
        kind: &str,
        from: Option<(Binding, bool)>,
    ) -> Result<Value> {
        // Serialize a new account reference with the online login busy check.
        // Once committed, the non-archived session itself protects the home.
        let _account_guard = s
            .account
            .as_deref()
            .filter(|id| self.set.accounts.managed.contains_key(*id))
            .map(|id| crate::config::accounts::account_lock(&self.data, id))
            .transpose()?;
        self.store.dispatchable(&s)?;
        let interactive = engines::features(&s.engine).interactive;
        // The previous terminal of a resumed session leaves first.
        let mut all = self.workers.values();
        let leaving = all.any(|w| w.binding.session_id == s.binding.session_id);
        let room = self.workers.len() - usize::from(leaving) < self.config.limits.terminals;
        // Whatever fits has already left the queue, so this overtakes nobody
        // but a session that waits for its own terminal to leave.
        let fits = room && (interactive || self.fits(&Slot::of(&s)));
        if actor == REVIEWER && !fits {
            return Err(Error(503, "reviewer_busy"));
        }
        if !fits && (interactive || self.queue.len() >= self.set.concurrency.max_queue) {
            return Err(Error(503, "queue_full"));
        }
        let now = fits && !leaving;
        s.launching = Some(Origin::new(actor, c));
        let (state, event) = if now {
            s.status = Status::Starting;
            ("starting", format!("{kind}_accepted"))
        } else {
            self.ticket += 1;
            s.status = Status::Queued;
            s.ticket = Some(self.ticket);
            // Without a line to wait in, it is as good as started: a caller that
            // just ended the session need not tell the two apart.
            let state = if fits { "starting" } else { "queued" };
            (state, format!("{kind}_queued"))
        };
        let body = reply(&s, c, state);
        let receipt = Some(Receipt {
            actor,
            command: c,
            body: &body,
        });
        let payload = if kind == "resume" {
            json!({"command_id": c.command_id, "text": s.spawn["task"]})
        } else {
            json!({"command_id": c.command_id})
        };
        match from {
            None => self.store.save(&mut s, &event, payload, receipt, None)?,
            Some(from) => self.store.advance(&mut s, &event, payload, receipt, from)?,
        }
        if now {
            self.launch(&s);
        } else {
            self.enqueue(self.ticket, &s, false);
        }
        Ok(body)
    }
    /// The start is committed. From here only its result is.
    fn launch(&mut self, s: &Session) {
        let signal = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let engine = self.services.create_with_wake(
            &s.engine,
            worker::notifier(signal.clone(), self.wake.clone()),
        );
        let profile = self
            .set
            .launch_profile(&s.agent_type, s.account.as_deref(), &s.spawn);
        let (Some(engine), Some(mut profile)) = (engine, profile) else {
            // The profile was checked before the commit. Report a late change.
            let mut w = Worker::new(s, Box::new(engines::Missing));
            w.pending = Some(Effect::Launch(Err("profile unavailable".into())));
            self.workers.insert(s.binding.session_instance.clone(), w);
            return self.wake.notify_one();
        };
        if s.owner == REVIEWER {
            // Not every engine lets a session be stricter than its profile.
            profile["bypass_approvals"] = json!(false);
        }
        let mut worker = Worker::new(s, engine);
        worker.signalled = signal;
        worker.usage = self.set.accounts.usage.clone();
        worker.pid = 0;
        let mut spawn = s.spawn.clone();
        // Only runtime ownership, never a caller-provided flag, grants stdio.
        if self.store.admin(&s.owner)
            && spawn["mcp_servers"]
                .as_object()
                .is_some_and(|m| m.values().any(|v| v["command"].is_string()))
        {
            spawn["owner_stdio"] = json!(true);
        }
        if s.engine == "codex"
            && !profile["mcp_servers"]
                .as_object()
                .is_none_or(|v| v.is_empty())
        {
            let overrides = spawn["mcp_servers"].take();
            spawn["mcp_servers"] = profile["mcp_servers"].clone();
            if let Some(m) = overrides.as_object() {
                spawn["mcp_servers"]
                    .as_object_mut()
                    .unwrap()
                    .extend(m.clone());
            }
        }
        if s.owner == REVIEWER {
            // Decided by who owns it. No caller can ask for it, or for less.
            spawn["toolless"] = json!(true);
        }
        spawn["native_session"] = json!(s.native_session);
        spawn["native_instance"] = json!(s.native_instance);
        let engine = worker.engine.clone();
        let (runs, core, b) = (self.runs.clone(), self.core.clone(), s.binding.clone());
        worker.pending = Some(Effect::start(
            self.wake.clone(),
            move || {
                let Ok(_guard) = crate::config::accounts::agy_launch(&profile) else {
                    return Effect::Launch(Err("prepare: agy_private_login_unsupported".into()));
                };
                let prepared = lock(&engine).launch(&profile, &spawn, &runs, &b);
                let result = prepared
                    // Only an adapter words its own errors. The rest may name files.
                    .map_err(|e| match e.get_ref() {
                        Some(said) => format!("prepare: {said}"),
                        None => format!("prepare: {:?}", e.kind()),
                    })
                    .and_then(|req| {
                        if req.session_id != b.session_instance {
                            return Err("prepare: foreign terminal".into());
                        }
                        core.spawn(req)
                            .map(|reply| reply.pid)
                            .map_err(|e| format!("spawn: {e}"))
                    });
                Effect::Launch(result)
            },
            Effect::Launch(Err("launch interrupted".into())),
        ));
        self.workers
            .insert(s.binding.session_instance.clone(), worker);
        self.wake.notify_one();
    }

    // ---- the queue ----

    fn enqueue(&mut self, ticket: i64, s: &Session, message: bool) {
        self.queue.insert(
            ticket,
            Waiting {
                sid: s.binding.session_id.clone(),
                owner: s.owner.clone(),
                slot: Slot::of(s),
                since: Instant::now(),
                message,
            },
        );
    }
    fn fits(&self, slot: &Slot) -> bool {
        let (mut engine, mut group, mut profile) = (0, 0, 0);
        for other in self.workers.values().filter(|w| w.open()).map(|w| &w.slot) {
            if other.engine == slot.engine {
                engine += 1;
                group += usize::from(other.group() == slot.group());
            }
            profile += usize::from(other.profile == slot.profile);
        }
        let limits = &self.set.concurrency;
        let shared = limits
            .model_groups
            .get(&slot.engine)
            .zip(slot.group())
            .and_then(|(g, name)| g.get(name));
        let own = self.set.profiles.get(&slot.profile);
        let own = own.and_then(|p| p.max_concurrency);
        limits.engine(&slot.engine).is_none_or(|max| engine < max)
            && shared.is_none_or(|max| group < *max)
            && own.is_none_or(|max| profile < max)
    }
    /// Begin whatever fits, in ticket order. A blocked head holds up only its
    /// own slot. A cancel runs on this same thread, so each ticket has one fate.
    fn dispatch(&mut self) -> Result<Option<Instant>> {
        let mut next: Option<Instant> = None;
        if self.restarting {
            return Ok(next);
        }
        for ticket in self.queue.keys().copied().collect::<Vec<_>>() {
            let item = self.queue[&ticket].clone();
            let worker = self
                .workers
                .values_mut()
                .find(|w| w.binding.session_id == item.sid);
            let limit = self.set.concurrency.queue_timeout_sec;
            let expires = item.since + Duration::from_secs(limit);
            let (model, account) = (item.slot.model.as_deref(), item.slot.account.as_deref());
            if let Some(reason) = self.set.refuses(&item.slot.profile, model, account) {
                self.drop_ticket(ticket, &item, reason)?;
                continue;
            }
            if limit > 0 && expires <= Instant::now() {
                self.drop_ticket(ticket, &item, "queue_timeout")?;
                continue;
            }
            if limit > 0 {
                next = Some(next.map_or(expires, |old| old.min(expires)));
            }
            let can_begin = if item.message {
                match worker {
                    Some(w) => w.settled && !w.owes && w.ready(),
                    // The process ended, and its last commit cancelled the message.
                    None => {
                        self.queue.remove(&ticket);
                        continue;
                    }
                }
            } else {
                // The previous terminal of a resumed session leaves first.
                worker.is_none() && self.workers.len() < self.config.limits.terminals
            };
            if !can_begin || !self.fits(&item.slot) {
                continue;
            }
            let mut s = self.store.session(&item.owner, &item.sid)?;
            if self.store.stopped(&s)? {
                continue;
            }
            if let Err(Error(_, reason)) = self.revalidate(&mut s, !item.message) {
                self.drop_ticket(ticket, &item, reason)?;
                continue;
            }
            if item.message {
                if let Err(error) = self.store.check_turn(&s) {
                    if error != Error(409, "transition_pending") {
                        return Err(error);
                    }
                    self.drop_ticket(ticket, &item, "answer_unconfirmed")?;
                    continue;
                }
                let known = s.messages.iter().position(|m| m.ticket == ticket);
                if let Some(i) = known {
                    let message = s.messages.remove(i);
                    self.begin(&mut s, message)?;
                }
            } else if s.ticket == Some(ticket) {
                s.ticket = None;
                s.status = Status::Starting;
                s.finish
                    .extend(s.launching.clone().map(|o| (o, "starting")));
                self.store
                    .save(&mut s, "dequeued", json!({"ticket":ticket}), None, None)?;
                self.launch(&s);
            }
            self.queue.remove(&ticket);
        }
        Ok(next)
    }
    /// The next turn of a live process.
    fn begin(&mut self, s: &mut Session, message: Message) -> Result<()> {
        let from = (s.binding.clone(), false);
        let event = json!({"command_id":message.origin.command_id,"text":message.text});
        s.finish.push((message.origin.clone(), "starting"));
        if s.status == Status::Idle {
            s.task = message.text.clone();
            s.spawn["task"] = json!(message.text);
        }
        s.next_turn(Some(message.origin), message.text.clone());
        s.message_origin = s.launching.clone();
        self.store.advance(s, "turn_started", event, None, from)?;
        self.follow(s, &message.text)
    }
    fn follow(&mut self, s: &Session, text: &str) -> Result<()> {
        let worker = self.workers.get_mut(&s.binding.session_instance);
        worker.ok_or(STALE)?.next_turn(s, text, &self.core);
        self.wake.notify_one();
        Ok(())
    }
    /// Reasons that an engine could not take with the refusal itself open the
    /// next turn, before any message. They are committed first and written once.
    fn feed_back(&mut self) -> Result<()> {
        let open = |w: &&Worker| w.owes && w.settled && w.ready() && self.fits(&w.slot);
        if self.restarting {
            return Ok(());
        }
        let mut next = self.workers.values().filter(open);
        let mut s = loop {
            let Some(w) = next.next() else { return Ok(()) };
            let s = self.store.session(&w.owner, &w.binding.session_id)?;
            if !s.feedback.is_empty()
                && s.closing.is_none()
                && !self.store.stopped(&s)?
                && self.store.check_turn(&s).is_ok()
            {
                break s;
            }
        };
        let from = (s.binding.clone(), false);
        let said = s.feedback.iter().map(|f| f.text.as_str());
        let said = said.collect::<Vec<_>>().join("\n");
        // It narrows what the turn before was asked for, and replaces nothing.
        let before = s.intent.take().map(|intent| intent.text);
        let intent = [Some(said.clone()), before].into_iter().flatten();
        let intent = intent.collect::<Vec<_>>().join("\n\n");
        s.next_turn(None, intent.chars().take(16_000).collect());
        for f in &mut s.feedback {
            f.turn_id = Some(s.binding.turn_id.clone());
            s.told.push((f.origin.clone(), "unconfirmed"));
        }
        self.store
            .advance(&mut s, "feedback_started", json!({"text":said}), None, from)?;
        self.follow(&s, &said)
    }
    fn drop_ticket(&mut self, ticket: i64, item: &Waiting, reason: &str) -> Result<()> {
        let mut s = self.store.session(&item.owner, &item.sid)?;
        let state = if reason == "queue_timeout" {
            "failed"
        } else {
            "cancelled"
        };
        let event = json!({"ticket":ticket,"reason":reason});
        if let Some(i) = s.messages.iter().position(|m| m.ticket == ticket) {
            let message = s.messages.remove(i);
            s.finish.push((message.origin, state));
            self.store
                .save(&mut s, "message_dropped", event, None, None)?;
        } else if s.ticket == Some(ticket) {
            s.fail(if state == "failed" {
                reason
            } else {
                "cancelled"
            });
            s.error_detail = Some(reason.into());
            s.archive();
            self.store.save(&mut s, "queue_ended", event, None, None)?;
        }
        self.queue.remove(&ticket);
        Ok(())
    }
    fn cancel(&mut self, actor: &str, c: &Command) -> Result<Value> {
        empty(c)?;
        let mut s = self.store.session(actor, session_id(c)?)?;
        let queued = s.status == Status::Queued;
        if s.archived || !queued && s.messages.is_empty() {
            return Err(Error(409, "not_queued"));
        }
        if queued {
            s.fail("cancelled");
            s.archive();
        } else {
            s.cancel_messages();
        }
        self.end(actor, c, s, "queue_cancelled", "cancelled")
    }
    /// Commit a command that is complete at once and leaves nothing in the queue.
    fn end(
        &mut self,
        actor: &str,
        c: &Command,
        mut s: Session,
        event: &str,
        state: &str,
    ) -> Result<Value> {
        let body = reply(&s, c, state);
        let receipt = Receipt {
            actor,
            command: c,
            body: &body,
        };
        let payload = json!({"command_id": c.command_id});
        self.store
            .save(&mut s, event, payload, Some(receipt), None)?;
        self.queue
            .retain(|_, item| item.sid != s.binding.session_id);
        Ok(body)
    }

    // ---- running sessions ----

    fn respond(&mut self, actor: &str, c: &Command) -> Result<Value> {
        let sid = c.target["session_id"].as_str().ok_or(INVALID)?;
        let answer: Answer = serde_json::from_value(c.payload.clone()).map_err(|_| INVALID)?;
        let s = self.store.session(actor, sid)?;
        if s.owner.is_empty() {
            return Err(Error(409, "needs_takeover"));
        }
        let req = request(&s, &c.target)?;
        if req.claim.is_some() {
            return Err(Error(409, "already_resolved"));
        }
        let answer = answer.choose(req)?;
        answer.validate(req, self.caller(actor))?;
        let mut context = judge::context(&s, Some(&self.set), &self.data);
        judge::forbid(&mut context, self.secret.as_deref());
        // A principle covers the folders that this card was found to touch.
        let worker = self.workers.get(&s.binding.session_instance);
        let disk = worker.and_then(|w| w.disk.as_ref());
        if let Some((_, facts)) = disk.filter(|(id, _)| *id == req.request_id) {
            context["facts"] = facts.clone();
        }
        let (principle, once) = answer.standing(req);
        let record = json!({"actor":actor,"command_id":c.command_id,"decision":answer.decision,
            "deny_reason":answer.deny_reason,"approval_principle":principle,
            "one_off":once,"share":answer.principle_group_scope});
        self.deliver(actor, c, s, answer, |s| {
            let request = json!(s.request);
            s.audit.push((
                context,
                Audit::Answered {
                    request,
                    answer: record,
                },
            ));
        })
    }
    /// The bearer has proved who this is.
    fn caller(&self, actor: &str) -> Caller {
        match actor {
            REVIEWER => Caller::Policy,
            _ if self.store.admin(actor) => Caller::Person,
            _ => Caller::Agent,
        }
    }
    /// The one way to an open card, for a caller and for the policy.
    /// `ground` adds what the answer rests on to the same commit.
    fn deliver(
        &mut self,
        actor: &str,
        c: &Command,
        mut s: Session,
        answer: Answer,
        ground: impl FnOnce(&mut Session),
    ) -> Result<Value> {
        let caller = self.caller(actor);
        if s.owner.is_empty() {
            return Err(Error(409, "needs_takeover"));
        }
        let worker = self
            .workers
            .get_mut(&s.binding.session_instance)
            .filter(|w| w.ready() && w.binding == s.binding && w.owner == s.owner)
            .ok_or(STALE)?;
        if s.closing.is_some() || s.archived || (s.settled() && !s.async_question()) {
            return Err(STALE);
        }
        // Look once more before the claim. The look may consume the very log
        // edge the pump was about to read, so it commits what it finds.
        worker.dirty = true;
        self.wake.notify_one();
        observe(&mut self.store, &mut s, worker, Some(&self.core))?;
        request(&s, &c.target)?;
        ground(&mut s);
        let core = &self.core;
        handoff(&mut self.store, &mut s, actor, c, answer, caller, |req| {
            let engine = worker.engine.clone();
            let Ok(screen) = worker.screen(core) else {
                return Delivery::Refused(None);
            };
            let decision = &req.claim.as_ref().unwrap().decision;
            let reply = lock(&engine).respond(&worker.binding, &json!(req), decision, &screen);
            match reply {
                Ok(bytes) if worker.direct(core, &bytes) => Delivery::Taken,
                Ok(_) => Delivery::Refused(None),
                Err(e) => Delivery::Refused(engines::Refusal::of(&e)),
            }
        })
    }

    fn send(&mut self, actor: &str, c: &Command) -> Result<Value> {
        let s = self.store.session(actor, session_id(c)?)?;
        let raw = Self::message(c)?;
        let features = engines::features(&s.engine);
        if s.archived {
            return Err(Error(409, "already_archived"));
        }
        if s.status == Status::Queued {
            return Err(Error(409, "session_queued"));
        }
        if !features.follow_up {
            return Err(Error(409, "unsupported"));
        }
        let instance = &s.binding.session_instance;
        let live = self.workers.get(instance).is_some_and(|w| w.exit.is_none());
        if !live || s.closing.is_some() {
            return Err(Error(409, "not_running"));
        }
        // A live turn may still prove its current answer before dequeue.
        // A replaced card or a settled turn has no such reservation.
        if s.settled() || !s.replaced.is_empty() || features.interactive {
            self.store.check_turn(&s)?;
        }
        if features.interactive {
            return self.inject(actor, c, s, |w, _| {
                lock(&w.engine).follow_up(&w.binding, raw)
            });
        }
        self.queue_message(actor, c, s, raw)
    }
    fn message(c: &Command) -> Result<&str> {
        let raw = c.payload["text"].as_str().ok_or(INVALID)?;
        let intent = c.action == "send_to_subagent" && c.payload.get("intent").is_some();
        if intent && !matches!(c.payload["intent"].as_str(), Some("queue" | "interject")) {
            return Err(INVALID);
        }
        if c.payload.as_object().map(|o| o.len()) != Some(1 + usize::from(intent)) {
            return Err(INVALID);
        }
        text(raw)?;
        Ok(raw)
    }
    fn queue_message(
        &mut self,
        actor: &str,
        c: &Command,
        mut s: Session,
        raw: &str,
    ) -> Result<Value> {
        self.store.dispatchable(&s)?;
        if s.clear_pending || s.draft_rev.is_some() {
            return Err(Error(409, "draft_pending"));
        }
        if s.messages.len() >= MESSAGES || self.queue.len() >= self.set.concurrency.max_queue.max(1)
        {
            return Err(Error(503, "queue_full"));
        }
        let interject =
            c.payload["intent"] == "interject" && !s.settled() && s.status != Status::Idle;
        let mut claimed = false;
        if interject
            && s.status == Status::Running
            && s.request.is_none()
            && s.messages.is_empty()
            && self.store.check_turn(&s).is_ok()
        {
            let w = self
                .workers
                .get_mut(&s.binding.session_instance)
                .ok_or(STALE)?;
            if w.ready()
                && !w.awaiting_answer
                && w.binding == s.binding
                && w.interrupt.is_none()
                && w.facts.is_none()
            {
                let pending = reply(&s, c, "unconfirmed");
                self.store.save(
                    &mut s,
                    "interject_claimed",
                    json!({"command_id":c.command_id}),
                    Some(Receipt {
                        actor,
                        command: c,
                        body: &pending,
                    }),
                    None,
                )?;
                claimed = true;
                let screen = w.screen(&self.core).unwrap_or_default();
                let sent = lock(&w.engine).steer(&s.binding, &c.command_id, raw, &screen);
                if sent
                    .as_ref()
                    .is_err_and(|e| e.kind() == io::ErrorKind::TimedOut)
                {
                    return Ok(pending);
                }
                if sent.is_ok_and(|bytes| w.direct(&self.core, &bytes)) {
                    w.dirty = true;
                    s.input_count = w.input_count;
                    s.finish.push((Origin::new(actor, c), "accepted"));
                    self.store.save(
                        &mut s,
                        "interject_sent",
                        json!({"text":raw,"command_id":c.command_id}),
                        None,
                        None,
                    )?;
                    self.wake.notify_one();
                    return self
                        .store
                        .receipt(actor, &c.command_id, None)?
                        .ok_or(UNKNOWN);
                }
            }
        }
        self.ticket += 1;
        let ticket = self.ticket;
        s.messages.push(Message {
            origin: Origin::new(actor, c),
            ticket,
            text: raw.into(),
        });
        let mut body = reply(&s, c, "queued");
        if interject {
            body["fallback_reason"] = json!("queued_until_turn_end");
        }
        if claimed {
            s.finish.push((Origin::new(actor, c), "queued"));
        }
        let receipt = Receipt {
            actor,
            command: c,
            body: &body,
        };
        let event = json!({"command_id":c.command_id,"ticket":ticket});
        self.store.save(
            &mut s,
            "message_queued",
            event,
            (!claimed).then_some(receipt),
            None,
        )?;
        self.enqueue(ticket, &s, true);
        // An idle session begins at once. A failed commit leaves it queued.
        let _ = self.dispatch();
        self.wake.notify_one();
        self.store
            .receipt(actor, &c.command_id, None)?
            .ok_or(UNKNOWN)
    }
    fn resume(&mut self, actor: &str, c: &Command) -> Result<Value> {
        let mut s = self.store.session(actor, session_id(c)?)?;
        let raw = Self::message(c)?.to_owned();
        if s.clear_pending {
            return Err(Error(409, "draft_pending"));
        }
        if s.archived {
            self.store.check_archived(&s)?;
        } else {
            self.store.check_turn(&s)?;
        }
        if s.opening() && !s.archived {
            return Err(Error(409, "session_starting"));
        }
        // One that has ended may still be tracked until its terminal and its
        // adapter are gone.
        let worker = self.workers.get(&s.binding.session_instance);
        if !s.archived && worker.is_some_and(|w| !w.retired) {
            return self.send(actor, c);
        }
        if s.closing.is_some() {
            return Err(Error(409, "transition_pending"));
        }
        let again = s.repeats(&raw);
        let known = again || s.native_session.is_some();
        if !known || !engines::features(&s.engine).resume {
            return Err(Error(409, "not_resumable"));
        }
        // The options are those of the first start, as far as the profile still has them.
        self.revalidate(&mut s, true)?;
        let from = (s.binding.clone(), s.archived);
        s.next_turn(Some(Origin::new(actor, c)), raw.clone());
        let old = std::mem::replace(&mut s.binding.session_instance, id("instance-"));
        s.spawn["relaunch_of"] = json!(again.then_some(old));
        s.archived = false;
        s.pid = None;
        s.logger_pid = None;
        s.spawn["task"] = json!(raw);
        self.admit(actor, c, s, "resume", Some(from))
    }

    fn interrupt(&mut self, actor: &str, c: &Command) -> Result<Value> {
        empty(c)?;
        let mut s = self.store.session(actor, session_id(c)?)?;
        if s.request.is_some() {
            return Err(Error(409, "answer_required"));
        }
        if s.relink.due_ms.take().is_some() {
            // The turn has ended. It only is not taken up again.
            s.notice = Value::Null;
            let body = reply(&s, c, "accepted");
            let receipt = Receipt {
                actor,
                command: c,
                body: &body,
            };
            let event = json!({"command_id":c.command_id});
            self.store
                .save(&mut s, "relink_cancelled", event, Some(receipt), None)?;
            return Ok(body);
        }
        if s.status != Status::Running || s.archived || s.closing.is_some() {
            return Err(Error(409, "not_running"));
        }
        if !engines::features(&s.engine).interrupt {
            return Err(Error(409, "unsupported"));
        }
        self.inject(actor, c, s, |w, core| {
            let reply = w.interrupt_input(core)?;
            Ok(reply["input"].as_str().unwrap_or_default().into())
        })
    }
    /// Input outside a turn. The receipt says `unconfirmed` until the terminal took it.
    fn inject(
        &mut self,
        actor: &str,
        c: &Command,
        mut s: Session,
        input: impl FnOnce(&Worker, &Core) -> io::Result<Vec<u8>>,
    ) -> Result<Value> {
        let worker = self
            .workers
            .get_mut(&s.binding.session_instance)
            .filter(|w| w.ready() && w.binding == s.binding)
            .ok_or(Error(409, "not_running"))?;
        let body = reply(&s, c, "unconfirmed");
        let receipt = Receipt {
            actor,
            command: c,
            body: &body,
        };
        let event = json!({"command_id":c.command_id,"action":c.action});
        self.store
            .save(&mut s, "input_claimed", event, Some(receipt), None)?;
        let bytes = input(worker, &self.core);
        // An interrupt that comes before the engine can take it is kept.
        let early = |e: &io::Error| e.kind() == io::ErrorKind::WouldBlock;
        let kept = c.action == "interrupt_subagent" && bytes.as_ref().is_err_and(early);
        if kept {
            worker.interrupt = Some(c.command_id.clone());
        }
        let sent = bytes.is_ok_and(|bytes| worker.direct(&self.core, &bytes));
        if sent && s.status == Status::Idle && worker.interactive() {
            s.status = Status::Running;
            worker.settled = false;
        }
        s.input_count = worker.input_count;
        worker.dirty = true;
        self.wake.notify_one();
        let state = if sent || kept { "accepted" } else { "failed" };
        s.finish.push((Origin::new(actor, c), state));
        let event = json!({"command_id":c.command_id,"sent":sent,"kept":kept});
        self.store.save(&mut s, "input_ended", event, None, None)?;
        self.store
            .receipt(actor, &c.command_id, None)?
            .ok_or(UNKNOWN)
    }

    fn close(&mut self, actor: &str, c: &Command) -> Result<Value> {
        empty(c)?;
        let mut s = match c.target["wait_handle"].as_str() {
            Some(handle) if c.target.as_object().map(|o| o.len()) == Some(1) => {
                self.store.by_handle(actor, handle)?
            }
            _ => self.store.session(actor, session_id(c)?)?,
        };
        if s.archived {
            return Err(Error(409, "already_archived"));
        }
        let idle = (s.settled() || s.status == Status::Idle)
            && !s.owes()
            && s.request.is_none()
            && s.replaced.is_empty();
        if !idle && c.action == "collect_and_terminate" {
            return Err(Error(409, "still_running"));
        }
        if s.status == Status::Queued {
            s.fail("cancelled");
            s.archive();
            return self.end(actor, c, s, "archived", "closed");
        }
        if s.closing.is_some() || s.launching.is_some() {
            return Err(Error(409, "transition_pending"));
        }
        let instance = s.binding.session_instance.clone();
        s.closing = Some(Origin::new(actor, c));
        let body = reply(&s, c, "closing");
        self.store.save(
            &mut s,
            "close_requested",
            json!({"command_id":c.command_id}),
            Some(Receipt {
                actor,
                command: c,
                body: &body,
            }),
            None,
        )?;
        let core = self.core.clone();
        let worker = self.workers.entry(instance.clone()).or_insert_with(|| {
            // Its process has already gone.
            let mut w = Worker::new(&s, Box::new(engines::Missing));
            w.retired = true;
            w
        });
        worker.pending = Some(if worker.retired || worker.exit.is_some() {
            Effect::Stop(true)
        } else {
            let engine = worker.engine.clone();
            let active = !s.settled() || s.request.is_some();
            Effect::start(
                self.wake.clone(),
                move || {
                    if active {
                        worker::cancel_before_kill(&core, &engine, &instance);
                    }
                    Effect::Stop(core.kill(&instance, Duration::from_secs(3)).is_ok())
                },
                Effect::Stop(false),
            )
        });
        worker.dirty = true;
        self.wake.notify_one();
        Ok(body)
    }

    /// The standing answers of one session. They never widen what an engine may do by itself.
    fn approvals(&mut self, actor: &str, c: &Command) -> Result<Value> {
        let mut s = self.store.session(actor, session_id(c)?)?;
        if s.owner.is_empty() {
            return Err(Error(409, "needs_takeover"));
        }
        let mut change = c.payload.clone();
        let fields = change
            .as_object_mut()
            .filter(|f| !f.is_empty())
            .ok_or(INVALID)?;
        if s.archived || engines::features(&s.engine).interactive {
            return Err(Error(409, "unsupported"));
        }
        let context = judge::context(&s, None, &self.data);
        let revoked = fields.remove("revoke_principles").unwrap_or(json!([]));
        for id in revoked.as_array().ok_or(INVALID)? {
            let id = id.as_str().ok_or(INVALID)?.into();
            s.audit.push((context.clone(), Audit::Revoke(id)));
        }
        if let Some(prefixes) = fields.remove("auto_approve_once_prefixes") {
            fields.insert("approve_once_prefixes".into(), prefixes);
        }
        let known = [
            "approval_reviewer",
            "gate_mode",
            "rules",
            "approve_once_prefixes",
        ];
        if fields.keys().any(|k| !known.contains(&k.as_str())) {
            return Err(INVALID);
        }
        if !fields.is_empty() {
            s.judged = true;
            s.audit.push((context, Audit::Configure(change)));
        }
        let body = reply(&s, c, "accepted");
        let receipt = Receipt {
            actor,
            command: c,
            body: &body,
        };
        let event = json!({"command_id":c.command_id});
        self.store
            .save(&mut s, "approvals_configured", event, Some(receipt), None)?;
        Ok(body)
    }

    // ---- several sessions ----

    /// Fix what a batch consists of before any member has an effect. The same
    /// id with another content is refused here, and the receipt finds the members.
    pub fn batch(&mut self, actor: &str, c: &Command, of: &[Command], state: &str) -> Result<()> {
        if self.restarting {
            return Err(UNAVAILABLE);
        }
        if self.store.receipt(actor, &c.command_id, Some(c))?.is_some() {
            return Ok(());
        }
        let ids = of.iter().map(|m| &m.command_id).collect::<Vec<_>>();
        let body =
            json!({"v":1,"command_id":c.command_id,"state":state,"accepted":true,"commands":ids});
        let receipt = Receipt {
            actor,
            command: c,
            body: &body,
        };
        if c.action == "respond_to_subagents" {
            if std::iter::once(c)
                .chain(of)
                .any(|m| self.reviews.occupied(actor, &m.command_id))
            {
                return Err(Error(409, "key_reuse"));
            }
            self.store.reserve_answers(receipt, of)
        } else {
            self.store.record(receipt)
        }
    }
    pub(crate) fn respond_batch(
        &mut self,
        actor: &str,
        c: &Command,
        members: &[Command],
    ) -> Result<Value> {
        if let Some(saved) = self.store.receipt(actor, &c.command_id, Some(c))? {
            return Ok(saved);
        }
        self.batch(actor, c, members, "accepted")?;
        for command in members {
            if let Err(e) = command
                .validate()
                .and_then(|()| self.respond(actor, command))
            {
                // A write may already have been claimed. Never replace that evidence.
                let saved = self
                    .store
                    .receipt(actor, &command.command_id, Some(command))?
                    .ok_or(STALE)?;
                if saved["state"] == "not_accepted" {
                    let mut body = e.body();
                    body["accepted"] = json!(false);
                    body["state"] = json!("rejected");
                    body["command_id"] = json!(command.command_id);
                    self.store.record(Receipt {
                        actor,
                        command,
                        body: &body,
                    })?;
                }
            }
        }
        self.store
            .receipt(actor, &c.command_id, Some(c))?
            .ok_or(STALE)
    }
    fn group(&mut self, actor: &str, c: &Command) -> Result<Value> {
        let (handles, mode) = Self::several(c, "handles")?;
        let mut known: Vec<String> = vec![];
        for handle in handles {
            let handle = handle.as_str().ok_or(INVALID)?;
            for member in self.store.members(actor, handle)? {
                self.store.by_handle(actor, &member)?;
                if !known.contains(&member) {
                    known.push(member);
                }
            }
        }
        let members = known.iter().map(|h| json!({"wait_handle":h})).collect();
        self.save_group(actor, c, mode, &known, members)
    }
    fn several<'a>(c: &'a Command, list: &str) -> Result<(&'a Vec<Value>, &'a str)> {
        let fields = c.payload.as_object().ok_or(INVALID)?;
        let mode = c.payload.get("mode").map_or(Some("all"), Value::as_str);
        let items = c.payload[list].as_array().ok_or(INVALID)?;
        let last = format!("{}.{BATCH}", c.command_id);
        if !c.target.is_null()
            || fields.keys().any(|k| k != list && k != "mode")
            || !(1..=BATCH).contains(&items.len())
            || !key(&last)
        {
            return Err(INVALID);
        }
        match mode {
            Some(mode @ ("all" | "any")) => Ok((items, mode)),
            _ => Err(INVALID),
        }
    }
    fn save_group(
        &mut self,
        actor: &str,
        c: &Command,
        mode: &str,
        handles: &[String],
        members: Value,
    ) -> Result<Value> {
        let handle = id(GROUP);
        let body = json!({"v":1,"command_id":c.command_id,"state":"accepted","accepted":true,
            "wait_handle":handle,"mode":mode,"members":members});
        let receipt = Receipt {
            actor,
            command: c,
            body: &body,
        };
        self.store.create_group(&handle, mode, handles, receipt)?;
        Ok(body)
    }

    // ---- the owner ----

    fn owner(&self, actor: &str, target: &Value) -> Result<()> {
        if !self.store.admin(actor) {
            return Err(Error(403, "owner_only"));
        }
        if target.is_null() {
            Ok(())
        } else {
            Err(INVALID)
        }
    }
    fn configure(&mut self, actor: &str, c: &Command) -> Result<Value> {
        self.owner(actor, &c.target)?;
        if let Some(id) = c.payload["remove_profile"].as_str() {
            if self.store.active()?.iter().any(|s| s.agent_type == id)
                || self.workers.values().any(|w| w.slot.profile == id)
                || self.queue.values().any(|w| w.slot.profile == id)
                || self.set.approval.agent.as_deref() == Some(id)
            {
                return Err(Error(409, "profile_in_use"));
            }
        }
        let settings = self.config.amend(&self.set, &self.settings, &c.payload)?;
        let set = self.config.load_settings(&settings)?;
        if let Some(create) = c
            .payload
            .get("create_profile")
            .filter(|v| v["home"].is_null() && v["template"].is_null())
        {
            let home = &set.profiles[create["id"].as_str().ok_or(INVALID)?].home;
            crate::config::accounts::safe(home)?;
            io(fs::create_dir_all(home))?;
        }
        let mut remove = None;
        let _delete_guard;
        if let Some(id) = c
            .payload
            .pointer("/accounts/delete/account")
            .and_then(Value::as_str)
        {
            if self
                .store
                .active()?
                .iter()
                .any(|s| s.account.as_deref() == Some(id))
                || self
                    .workers
                    .values()
                    .any(|w| w.slot.account.as_deref() == Some(id))
            {
                return Err(Error(409, "account_in_use"));
            }
            _delete_guard = crate::config::accounts::account_lock(&self.data, id)?;
            let codex = self.set.accounts.accounts[id].engine == "codex";
            let path = if codex {
                crate::config::layout::home(Some(&self.data), id)?
            } else {
                self.data.join("accounts").join(id)
            };
            if crate::config::accounts::safe(&path)? {
                if self.set.accounts.accounts[id].home.as_ref() != Some(&path)
                    || !path.is_dir()
                    || set
                        .profiles
                        .values()
                        .any(|p| p.home.starts_with(&path) || p.cwd.starts_with(&path))
                    || set
                        .accounts
                        .accounts
                        .values()
                        .any(|a| a.home.as_ref() == Some(&path))
                {
                    return Err(Error(409, "account_conflict"));
                }
                remove = Some((path, codex.then_some(id)));
            }
        }
        let body = json!({"v":1,"command_id":c.command_id,"state":"accepted","accepted":true,
            "routing_revision":set.routing.revision});
        let receipt = Receipt {
            actor,
            command: c,
            body: &body,
        };
        self.store.configure(&settings, receipt, move || {
            if let Some((path, short_id)) = remove {
                let mut pins = Vec::new();
                crate::insights::pin_local_directory(path.parent().ok_or(INVALID)?, &mut pins)
                    .ok_or(Error(409, "account_home_unsafe"))?;
                // All ancestors and the literal child were checked for reparse points.
                // remove_dir_all on Windows unlinks nested reparse points without descending.
                if crate::config::accounts::safe(&path)? {
                    if let Some(id) = short_id {
                        if !crate::config::accounts::plain(&path) {
                            return Err(Error(409, "account_home_unsafe"));
                        }
                        crate::config::accounts::check_owner(&path, id)?;
                    }
                    io(fs::remove_dir_all(&path))?;
                }
            }
            Ok(())
        })?;
        self.store.review = set.approval.review.clone();
        self.store.update_display(
            &set,
            self.review_backend.as_ref().is_some_and(|b| b.enabled()),
        );
        (self.settings, self.set) = (settings, set);
        self.wake.notify_one();
        Ok(body)
    }
    fn restart(&mut self, actor: &str, c: &Command) -> Result<Value> {
        self.owner(actor, &c.target)?;
        empty(c)?;
        if !self.supervised {
            return Err(Error(409, "restart_unsupervised"));
        }
        // Idle terminals can be resumed. An open turn or a transition cannot.
        let busy = |w: &Worker| !w.leaving() && (!w.settled || !w.ready());
        if self.workers.values().any(busy) {
            return Err(Error(409, "busy"));
        }
        let open = self.store.active()?;
        let open = open
            .iter()
            .map(|s| (s.binding.session_id.clone(), s.standing()));
        let body = json!({"v":1,"command_id":c.command_id,"state":"restarting","accepted":true,
            "sessions":desktop::remember(&open.collect::<Vec<_>>())});
        self.store.record(Receipt {
            actor,
            command: c,
            body: &body,
        })?;
        self.restarting = true;
        Ok(body)
    }

    // ---- reading ----

    pub fn checkout(&self, actor: &str, sid: &str) -> Result<(Binding, PathBuf)> {
        self.owner(actor, &Value::Null)?;
        let s = self.store.session(actor, sid)?;
        let cwd = s.spawn["cwd"].as_str().ok_or(UNKNOWN)?;
        let profile = self
            .set
            .profiles
            .get(&s.agent_type)
            .filter(|p| p.enabled && p.engine == s.engine)
            .ok_or(UNKNOWN)?;
        let dir = self.directory(profile, Some(cwd))?;
        if dir != Path::new(cwd) || s.owner == REVIEWER {
            return Err(UNKNOWN);
        }
        Ok((s.binding, dir))
    }
    pub fn screen(&self, actor: &str, sid: &str) -> Result<Value> {
        let s = self.store.session(actor, sid)?;
        let instance = s.binding.session_instance;
        let screen = self
            .core
            .screen(&instance, 48, Duration::from_millis(100))
            .map_err(|_| UNKNOWN)?;
        Ok(
            json!({"session_id":sid,"session_instance":instance,"screen":crate::insights::clean(&terminal_stream::strip_terminal_replies(&screen.text)),"screen_rev":screen.rev}),
        )
    }
    /// A console for this incarnation. Only the owner's own shell may be typed
    /// into. The terminal core enforces that, not the page.
    pub fn terminal(&self, actor: &str, sid: &str, origin: &str) -> Result<Value> {
        let s = self.store.session(actor, sid)?;
        let instance = s.binding.session_instance;
        let input = engines::features(&s.engine).interactive && self.store.admin(actor);
        let (url, expires_at) = self
            .core
            .ws_ticket_for(&instance, Duration::from_secs(30), origin, input)
            .map_err(|_| UNKNOWN)?;
        Ok(json!({"url":url,"session_instance":instance,"expires_at":expires_at,"input":input}))
    }
    /// Everything the owner has set, and what of the old settings has no effect.
    pub fn reviewer_probe(&self, actor: &str) -> Result<(Option<crate::critic::Backend>, Value)> {
        self.owner(actor, &Value::Null)?;
        if let Some(b) = self.review_backend.as_ref().filter(|b| b.enabled()) {
            let info = b.summary();
            return Ok((
                Some(b.clone()),
                json!({"mode":"api","model":info["model"],"protocol":info["protocol"]}),
            ));
        }
        let Some(id) = &self.set.approval.agent else {
            return Ok((
                None,
                json!({"ok":false,"mode":"none","latency_ms":0,"model":null,"protocol":null,"error_code":"not_configured","detail":"尚未配置外部审批 API 或本机评审 Agent"}),
            ));
        };
        let p = self.set.profiles.get(id);
        let code = match p {
            None => Some("profile_missing"),
            Some(p) if !engines::toolless(&p.engine) => Some("agent_not_toolless"),
            Some(p) if !p.executable.is_file() => Some("executable_missing"),
            _ => self.set.refuses(id, None, None),
        };
        Ok((
            None,
            json!({"mode":"agent","protocol":"agent","model":p.and_then(|p|p.model.as_ref()),"agent":id,"latency_ms":0,"ok":code.is_none(),"error_code":code,"detail":code}),
        ))
    }
    pub fn settings(&self, actor: &str) -> Result<Value> {
        self.owner(actor, &Value::Null)?;
        let mut settings = self.set.view(&self.quotas()?);
        for (id, p) in &self.set.profiles {
            let mut profile = json!(p);
            profile.as_object_mut().unwrap().remove("path");
            profile["editable"] = json!(true);
            if let Some(template) = self.set.templates.get(id) {
                profile["template"] = json!(template);
            }
            settings["profiles"][id] = profile;
        }
        settings["approval"]["backend"] = json!(self.review_backend.as_ref().map(|b| b.summary()));
        if let Some(backend) = &self.review_backend {
            settings["approval"]["review"]["backend"] = backend.settings();
        }
        Ok(json!({"v":1,"can_edit_profiles":true,"settings":settings,
            "not_applied":self.config.unused,"load":self.load()}))
    }
    /// Open turns and waiting ones, by engine and by group of models.
    fn load(&self) -> Value {
        let mut all = BTreeMap::new();
        let open = self.workers.values().filter(|w| w.open());
        let open = open.map(|w| (&w.slot, true));
        for (slot, runs) in open.chain(self.queue.values().map(|item| (&item.slot, false))) {
            for group in [None, slot.group()]
                .into_iter()
                .take(1 + usize::from(slot.group().is_some()))
            {
                let n: &mut (usize, usize) = all
                    .entry((slot.engine.clone(), group.map(String::from)))
                    .or_default();
                n.0 += usize::from(runs);
                n.1 += usize::from(!runs);
            }
        }
        let limits = &self.set.concurrency;
        let rows = all.into_iter().map(|((engine, group), (running, queued))| {
            let limit = match &group {
                Some(group) => limits
                    .model_groups
                    .get(&engine)
                    .and_then(|g| g.get(group))
                    .copied(),
                None => limits.engine(&engine),
            };
            json!({"engine":engine,"group":group,"running":running,"queued":queued,"limit":limit})
        });
        rows.collect()
    }
    /// The profiles, and the guide for choosing among them in `cwd`.
    pub fn scan_targets(&self, actor: &str) -> Result<Vec<Profile>> {
        self.owner(actor, &Value::Null)?;
        Ok(self.set.profiles.values().cloned().collect())
    }
    pub fn profiles(&self, actor: &str, cwd: Option<&str>) -> Result<Value> {
        let admin = self.store.admin(actor);
        let profiles = self
            .set
            .profiles
            .iter()
            .filter(|(_, p)| admin || !engines::features(&p.engine).interactive)
            .map(|(id, p)| {
                let f = engines::features(&p.engine);
                let reason = self.set.refuses(id, None, None).or_else(|| p.missing());
                let engine = self.set.engines.get(&p.engine);
                let open = |w: &&Worker| w.slot.profile == *id && !w.settled;
                let models = p.model.iter().chain(&p.models).filter(|m| self.set.offers(p, m));
                let models = models.collect::<std::collections::BTreeSet<_>>();
                let notes = engine.map(|e| e.model_notes.iter().filter(|(m, _)| models.contains(m)));
                let mut row=json!({"id":id,"engine":p.engine,"enabled":p.enabled,"available":reason.is_none(),
                    "reason":reason,"model":p.model,"models":models,
                    "model_notes":notes.map(|n| n.collect::<BTreeMap<_, _>>()),
                    "name":p.name,"description":p.description,"when_to_use":p.when_to_use,
                    "thinking_level":p.thinking_level,
                    "capabilities":{"follow_up":f.follow_up,"resume":f.resume,"interrupt":f.interrupt,
                        "interactive":f.interactive,"bypass":p.bypass_approvals,
                        "user_rules_can_skip_hub_cards":matches!(p.engine.as_str(), "kimi" | "agy")},
                    "running":self.workers.values().filter(open).count(),
                    "queued":self.queue.values().filter(|q| q.slot.profile == *id).count(),
                    "limit":effective_limit(p, &self.set.concurrency)});
                if admin {
                    let mut fields=json!(p);
                    fields.as_object_mut().unwrap().remove("path");
                    row.as_object_mut().unwrap().extend(fields.as_object().unwrap().clone());
                    row["editable"]=json!(true);
                    row["removable"]=json!(self.set.templates.contains_key(id) || self.settings["created"][id] == true);
                }
                crate::discovery::attach(&mut row,p,|id|self.set.offers(p,id));
                row
            })
            .collect::<Vec<_>>();
        let guide = self.set.routing.effective(cwd, &self.quotas()?);
        Ok(
            json!({"v":1,"default_cwd":if admin {self.store.default_cwd()} else {String::new()},"can_edit_profiles":admin,"profiles":profiles,"concurrency":self.set.concurrency,"load":self.load(),"routing":guide}),
        )
    }
    /// Compact MCP projection of `profiles`: omits disabled profiles/engines,
    /// redundant default/empty fields, and inactive engine concurrency rows
    /// while keeping HTTP `/api/profiles` and `view="full"` unchanged.
    pub fn profiles_compact(&self, actor: &str, cwd: Option<&str>) -> Result<Value> {
        let admin = self.store.admin(actor);
        let mut active_engines = std::collections::BTreeSet::new();
        let profiles = self
            .set
            .profiles
            .iter()
            .filter(|(_, p)| {
                (admin || !engines::features(&p.engine).interactive)
                    && p.enabled
                    && self.set.engines.get(&p.engine).is_none_or(|e| e.enabled)
            })
            .map(|(id, p)| {
                active_engines.insert(p.engine.clone());
                let f = engines::features(&p.engine);
                let reason = self.set.refuses(id, None, None).or_else(|| p.missing());
                let engine = self.set.engines.get(&p.engine);
                let open = |w: &&Worker| w.slot.profile == *id && !w.settled;
                let models = p
                    .model
                    .iter()
                    .chain(&p.models)
                    .filter(|m| self.set.offers(p, m))
                    .collect::<std::collections::BTreeSet<_>>();
                let notes = engine
                    .map(|e| {
                        e.model_notes
                            .iter()
                            .filter(|(m, _)| models.contains(m))
                            .collect::<BTreeMap<_, _>>()
                    })
                    .unwrap_or_default();
                let running = self.workers.values().filter(open).count();
                let queued = self
                    .queue
                    .values()
                    .filter(|q| q.slot.profile == *id)
                    .count();
                let limit = effective_limit(p, &self.set.concurrency);
                let mut item = serde_json::Map::new();
                item.insert("id".into(), json!(id));
                item.insert("engine".into(), json!(p.engine));
                if let Some(reason) = reason {
                    item.insert("available".into(), json!(false));
                    item.insert("reason".into(), json!(reason));
                }
                if let Some(model) = &p.model {
                    item.insert("model".into(), json!(model));
                }
                if !models.is_empty() {
                    item.insert("models".into(), json!(models));
                }
                if !notes.is_empty() {
                    item.insert("model_notes".into(), json!(notes));
                }
                if let Some(level) = &p.thinking_level {
                    item.insert("thinking_level".into(), json!(level));
                }
                let when = p.when_to_use.trim();
                if !when.is_empty() {
                    item.insert("when_to_use".into(), json!(when));
                }
                let desc = p.description.trim();
                if !desc.is_empty() && desc != id && desc != p.name.trim() {
                    item.insert("description".into(), json!(desc));
                }
                let mut caps = serde_json::Map::new();
                if !f.follow_up {
                    caps.insert("follow_up".into(), json!(false));
                }
                if !f.resume {
                    caps.insert("resume".into(), json!(false));
                }
                if !f.interrupt {
                    caps.insert("interrupt".into(), json!(false));
                }
                if f.interactive {
                    caps.insert("interactive".into(), json!(true));
                }
                if p.bypass_approvals {
                    caps.insert("bypass".into(), json!(true));
                }
                if matches!(p.engine.as_str(), "kimi" | "agy") {
                    caps.insert("user_rules_can_skip_hub_cards".into(), json!(true));
                }
                if !caps.is_empty() {
                    item.insert("capabilities".into(), Value::Object(caps));
                }
                if running > 0 {
                    item.insert("running".into(), json!(running));
                }
                if queued > 0 {
                    item.insert("queued".into(), json!(queued));
                }
                if let Some(limit) = limit {
                    item.insert("limit".into(), json!(limit));
                }
                Value::Object(item)
            })
            .collect::<Vec<_>>();
        let limits = &self.set.concurrency;
        let mut concurrency = serde_json::Map::new();
        if let Some(default) = limits.default {
            concurrency.insert("default".into(), json!(default));
        }
        let engines: BTreeMap<_, _> = limits
            .engines
            .iter()
            .filter(|(eng, lim)| active_engines.contains(*eng) && Some(**lim) != limits.default)
            .map(|(eng, lim)| (eng.clone(), *lim))
            .collect();
        if !engines.is_empty() {
            concurrency.insert("engines".into(), json!(engines));
        }
        let groups: BTreeMap<_, _> = limits
            .model_groups
            .iter()
            .filter(|(eng, g)| active_engines.contains(*eng) && !g.is_empty())
            .map(|(eng, g)| (eng.clone(), g.clone()))
            .collect();
        if !groups.is_empty() {
            concurrency.insert("model_groups".into(), json!(groups));
        }
        concurrency.insert("max_queue".into(), json!(limits.max_queue));
        if limits.queue_timeout_sec > 0 {
            concurrency.insert("queue_timeout_sec".into(), json!(limits.queue_timeout_sec));
        }
        concurrency.insert(
            "idle_timeout_minutes".into(),
            json!(self.set.idle_timeout_minutes),
        );
        let mut guide = self.set.routing.effective(cwd, &self.quotas()?);
        if let Some(obj) = guide.as_object_mut() {
            if obj.get("until_ms").is_some_and(Value::is_null) {
                obj.remove("until_ms");
            }
        }
        let load = self.load();
        let mut out = serde_json::Map::new();
        out.insert("v".into(), json!(1));
        out.insert("profiles".into(), Value::Array(profiles));
        out.insert("concurrency".into(), Value::Object(concurrency));
        if load.as_array().is_some_and(|rows| !rows.is_empty()) {
            out.insert("load".into(), load);
        }
        out.insert("routing".into(), guide);
        Ok(Value::Object(out))
    }

    // ---- the pump ----

    /// Handle every edge since the last call. Returns when to look again without one.
    pub fn pump(&mut self) -> Result<Option<Duration>> {
        let now = Instant::now();
        // Capture *every* edge before doing fallible work on any one session.
        for rec in self.core.drain() {
            self.drops.note(&rec.session_id, &rec.socket_drops);
            if let Some(w) = self.workers.get_mut(&rec.session_id) {
                w.request_size(&rec.resize_requests);
                if rec.alive {
                    w.printed(now);
                    if w.output_at
                        .is_none_or(|at| now.duration_since(at) >= Duration::from_millis(500))
                    {
                        if self.store.printed(&w.binding, now_ms()).is_ok() {
                            w.output_at = Some(now);
                        }
                    }
                } else {
                    w.exit = Some((rec.pid, rec.exit_code));
                    w.dirty = true;
                }
            }
        }
        let lost = self.watcher.as_ref().is_none_or(Watch::lost);
        let changes = match &self.watcher {
            Some(watcher) if !lost => watcher.changed(),
            _ => Changes {
                all: true,
                ..Default::default()
            },
        };
        let mut next: Option<Instant> = None;
        let mut soonest = |at: Option<Instant>| {
            if let Some(at) = at {
                next = Some(next.map_or(at, |old| old.min(at)));
            }
        };
        let (store, core, runs) = (&mut self.store, &self.core, &self.runs);
        let (dismissed, orphans) = (&mut self.dismissed, &mut self.orphans);
        let (relinks, feed_retries, wake) = (&mut self.relinks, &mut self.feed_retries, &self.wake);
        self.workers.retain(|id, w| {
            if let Some(Effect::Running(rx)) = &w.pending {
                match rx.try_recv() {
                    Ok(effect) => w.pending = Some(effect),
                    Err(mpsc::TryRecvError::Empty) => return true,
                    Err(mpsc::TryRecvError::Disconnected) => {
                        w.pending = Some(if w.retired {
                            Effect::Closed
                        } else if w.pid == 0 {
                            Effect::Launch(Err("launch unavailable".into()))
                        } else {
                            Effect::Stop(false)
                        })
                    }
                }
                w.dirty = true;
            }
            if matches!(w.pending, Some(Effect::Closed)) {
                feed_retries.adopt_worker(w, now);
                return false;
            }
            let named = |name: &String| changes.names.contains(name);
            w.dirty |= w.signalled.swap(false, Ordering::AcqRel);
            w.dirty |=
                !w.settled && (changes.all || named(id) || w.home.as_ref().is_some_and(named));
            // Repeated terminal output must not defeat a failed commit's
            // backoff. Keep the dirty bit and the exit until the retry.
            if (w.dirty && w.failures == 0) || w.due.is_some_and(|t| t <= now) {
                w.dirty = false;
                w.due = None;
                let done = step(store, core, w, false);
                if let Some(due) = w.relink.take().filter(|_| done.is_ok()) {
                    relinks.insert(w.binding.session_id.clone(), due);
                }
                match done {
                    Ok(true) => {
                        feed_retries.adopt_worker(w, now);
                        if let Some(judge) = w.judge.take() {
                            orphans
                                .push(json!({"session_id":w.binding.session_id,"now_ms":now_ms()}));
                            dismissed.extend(judge.reviewer());
                        }
                        w.leave(wake, runs.join(id).join("tmp"));
                        return true;
                    }
                    Ok(false) => {
                        w.failures = 0;
                        if w.settled && w.feed_needs_handoff() {
                            feed_retries.adopt_worker(w, now);
                        }
                    }
                    Err(e) => {
                        if w.failures == 0 {
                            eprintln!("hub observation {id}: {}, retrying", e.1);
                        }
                        w.retry();
                    }
                }
            }
            w.resize(core);
            soonest(w.due);
            true
        });
        soonest(self.feed_retries.flush(&mut self.store));
        if lost && self.workers.values().any(|w| !w.settled) {
            soonest(Some(now + Duration::from_millis(750)));
        }
        soonest(self.sweep());
        soonest(self.retire_idle());
        soonest(self.judge());
        soonest(self.relink());
        if self.feed_back().is_err() {
            soonest(Some(now + Duration::from_millis(500)));
        }
        if !self.queue.is_empty() {
            soonest(
                self.dispatch()
                    .unwrap_or(Some(now + Duration::from_millis(500))),
            );
        }
        // Keep the scheduler lock through maintenance. If any operation or
        // recovery evidence is uncertain, the service stays untouched.
        self.services.maintain(|| {
            !self.restarting
                && self.workers.is_empty()
                && self.queue.is_empty()
                && self.relinks.is_empty()
                && self.store.idle().unwrap_or(false)
        });
        Ok(next.map(|at| at.saturating_duration_since(Instant::now())))
    }

    /// Take up the conversations whose engine lost its service, one at a time:
    /// they often lose it together. Returns when the next one is due.
    fn relink(&mut self) -> Option<Instant> {
        const GAP_MS: i64 = 2000;
        if self.restarting || self.relinks.is_empty() {
            return None;
        }
        let (now, hub) = (now_ms(), self.config.actor.clone());
        let due = self.relinks.iter().filter(|(_, due)| **due <= now);
        if let Some(sid) = due.min_by_key(|(_, due)| **due).map(|(sid, _)| sid.clone()) {
            let old = |s: &Session| self.workers.get(&s.binding.session_instance);
            let later = match self.store.session(&hub, &sid) {
                // The caller went on, or ended it.
                Ok(s) if s.relink.due_ms.is_none() => false,
                // The process without a service is still on its way out.
                Ok(s) if old(&s).is_some_and(|w| !w.ready()) => true,
                Ok(mut s) => {
                    let task = s.intent.as_ref().filter(|_| s.relink.unsent);
                    let c = judge::command(
                        "resume_subagent",
                        json!({"session_id":sid}),
                        json!({"text":task.map_or(CONTINUE, |i| &i.text)}),
                    );
                    match self.resume(&hub, &c) {
                        Ok(_) => {
                            for other in self.relinks.values_mut() {
                                *other = (*other).max(now + GAP_MS);
                            }
                            false
                        }
                        Err(Error(503, _) | Error(_, "transition_pending" | "dispatch_paused")) => {
                            true
                        }
                        Err(Error(_, reason)) => {
                            s.relink.due_ms = None;
                            s.notice = json!({"message":reason});
                            let event = json!({"reason":reason});
                            let kept = self.store.save(&mut s, "relink_refused", event, None, None);
                            kept.is_err()
                        }
                    }
                }
                Err(e) => e != UNKNOWN,
            };
            if later {
                self.relinks.insert(sid, now + 1000);
            } else {
                self.relinks.remove(&sid);
            }
        }
        let next = self.relinks.values().min()?;
        Some(Instant::now() + Duration::from_millis((next - now).max(0) as u64))
    }

    /// Close the terminals that have had nothing to do for too long. Their
    /// conversations can still be resumed. Returns when the next one is due.
    fn retire_idle(&mut self) -> Option<Instant> {
        let minutes = self.set.idle_timeout_minutes;
        let limit = Duration::from_secs(minutes.min(1 << 32) * 60);
        let now = Instant::now();
        let mut next: Option<Instant> = None;
        let mut over = vec![];
        for w in self.workers.values_mut().filter(|w| !w.interactive()) {
            if minutes == 0 || !w.settled || !w.ready() || w.awaiting_answer {
                w.idle = None;
                continue;
            }
            let due = *w.idle.get_or_insert(now) + limit;
            if due <= now {
                over.push(w.binding.session_id.clone());
            } else {
                next = Some(next.map_or(due, |old| old.min(due)));
            }
        }
        let hub = self.config.actor.clone();
        for sid in over {
            // It refuses whatever has just been given something to do.
            let c = judge::command(
                "collect_and_terminate",
                json!({"session_id":sid}),
                json!({}),
            );
            if self.close(&hub, &c).is_err() {
                next = Some(now + Duration::from_secs(1));
            }
        }
        next
    }

    pub fn shutdown(&mut self) -> Result<()> {
        // No further commands can be admitted. Finish already committed
        // launches before taking the process snapshot for collective stop.
        self.restarting = true;
        for w in self.workers.values_mut() {
            if let Some(Effect::Running(rx)) = &w.pending {
                // Bounded wait so a stalled effect cannot block collective kill_all.
                if let Ok(effect) = rx.recv_timeout(Duration::from_secs(10)) {
                    w.pending = Some(effect);
                }
            }
            // Last chance to attest a child before the job is killed, even
            // when the watcher has not delivered the log change yet.
            if w.pending.is_some() || !w.settled {
                w.due = Some(Instant::now());
            }
        }
        self.pump()?;
        self.core
            .kill_all(Duration::from_secs(2))
            .map_err(|_| UNAVAILABLE)?;
        for w in self.workers.values_mut() {
            // During orderly shutdown the reason is interrupted, even if a
            // death edge is waiting in Core. Preserve any final native proof.
            w.exit = None;
            if w.pending.is_some() && !w.leaving() {
                step(&mut self.store, &self.core, w, true)?;
            }
        }
        // Each may take seconds, so they do it side by side.
        std::thread::scope(|all| {
            for engine in self.workers.values().map(|w| &w.engine) {
                let close = move || lock(engine).close();
                let thread = std::thread::Builder::new().name("hub-close".into());
                if thread.spawn_scoped(all, close).is_err() {
                    close();
                }
            }
        });
        let mut backlog = Vec::new();
        for w in self.workers.values_mut() {
            self.feed_retries.adopt_worker(w, Instant::now());
        }
        let set = &self.set;
        recover(&mut self.store, &self.runs, |s| trusted(set, s), &mut backlog)?;
        self.feed_retries.adopt(backlog, Instant::now());
        self.feed_retries.flush_now(&mut self.store);
        self.core.shutdown();
        Ok(())
    }
}
fn effective_limit(profile: &Profile, concurrency: &Concurrency) -> Option<usize> {
    match (profile.max_concurrency, concurrency.engine(&profile.engine)) {
        (Some(a), Some(b)) => Some(a.min(b)),
        (a, b) => a.or(b),
    }
}
/// The profile that a session was started with, as far as it still may be. Null
/// if it was removed, switched off or changed to another engine.
fn trusted(set: &Switches, s: &Session) -> Value {
    let (model, account) = (s.model.as_deref(), s.account.as_deref());
    let profile = set.profiles.get(&s.agent_type);
    let same = profile.is_some_and(|p| p.engine == s.engine);
    let refused = set.refuses(&s.agent_type, model, account).is_some();
    let profile = set.signed_in(&s.agent_type, account);
    profile.filter(|_| same && !refused).unwrap_or(Value::Null)
}
impl Drop for Runtime {
    fn drop(&mut self) {
        // A start that is under way must not outlive the runtime.
        for w in self.workers.values().filter(|w| !w.retired) {
            if let Some(Effect::Running(rx)) = &w.pending {
                let _ = rx.recv_timeout(Duration::from_secs(5));
            }
        }
        let _ = self.core.kill_all(Duration::from_secs(2));
        self.core.shutdown();
    }
}
