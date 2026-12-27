use crate::{
    contract::*,
    omp::{Omp, Profile},
    store::{Receipt, Signals, Store},
    watch::Watch,
};
use conpty_session::{Core, CoreOptions};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    fs, io,
    path::{Path, PathBuf},
    sync::{mpsc, Arc},
    time::{Duration, Instant},
};
use tokio::sync::Notify;

#[cfg(test)]
mod tests;

const MAX_ACTIVE: usize = 32;
const RETRY: Duration = Duration::from_millis(250);
// Process effects can outlive the HTTP request. Only the writer consumes the
// result, and only a successful commit clears it. No process work is replayed.
enum Effect {
    Running(mpsc::Receiver<Effect>),
    Launch(std::result::Result<u32, String>),
    Stop(bool),
}
impl Effect {
    fn start(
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
struct Worker {
    actor: String,
    omp: Omp,
    pending: Option<Effect>,
    exit: Option<(u32, Option<i32>)>,
    due: Option<Instant>,
    failures: u32,
    dirty: bool,
    settled: bool,
    retired: bool,
}
impl Worker {
    fn new(s: &Session, runs: &Path) -> Self {
        Self {
            actor: s.owner.clone(),
            omp: Omp::new(runs, &s.binding, s.pid.unwrap_or_default()),
            pending: None,
            exit: None,
            due: None,
            failures: 0,
            dirty: true,
            settled: s.settled(),
            retired: false,
        }
    }
}

pub struct Runtime {
    pub store: Store,
    config: Profile,
    runs: PathBuf,
    core: Arc<Core>,
    engines: HashMap<String, Worker>,
    watcher: Option<Watch>,
    wake: Arc<Notify>,
    _lock: fs::File,
}
fn io<T>(v: io::Result<T>) -> Result<T> {
    v.map_err(|_| UNAVAILABLE)
}

fn request<'a>(s: &'a Session, target: &Value) -> Result<&'a Request> {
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
fn resolve(store: &mut Store, s: &mut Session, b: &Binding, approved: bool) -> Result<()> {
    if &s.binding != b || s.settled() || s.archived {
        return Err(STALE);
    }
    let req = s.request.take().ok_or(STALE)?;
    if s.pid != Some(req.root_pid) {
        return Err(STALE);
    }
    s.logger_pid = Some(req.native_pid);
    let confirmed = req.claim.as_ref().map(|c| {
        (
            c.command_id.as_str(),
            if approved == (c.decision == "approve") {
                "confirmed"
            } else {
                "failed"
            },
        )
    });
    store.save(
        s,
        "approval_resolved",
        json!({"request_id":req.request_id,"call_id":req.call_id,"approved":approved,"input_count":s.input_count}),
        None,
        confirmed,
    )
}

fn settle(
    store: &mut Store,
    s: &mut Session,
    b: &Binding,
    outcome: std::result::Result<String, String>,
) -> Result<()> {
    if &s.binding != b || s.settled() || s.request.is_some() {
        return Err(STALE);
    }
    match outcome {
        Ok(answer) => {
            s.status = Status::Done;
            s.final_response = Some(answer);
        }
        Err(code) => {
            s.status = Status::Failed;
            s.error = Some(code);
        }
    }
    store.save(
        s,
        "turn_ended",
        json!({"status":s.status,"source":"omp_transcript","error":s.error}),
        None,
        None,
    )
}

// This is the irreversible boundary. Both an interrupted send and a lost
// completion leave exactly this same durable claim. Only evidence can clear it.
fn handoff(
    store: &mut Store,
    s: &mut Session,
    c: &Command,
    answer: Answer,
    enqueue: impl FnOnce(&[u8]) -> bool,
) -> Result<Value> {
    let req = s.request.as_mut().ok_or(STALE)?;
    if req.claim.is_some() {
        return Err(Error(409, "already_resolved"));
    }
    answer.validate(req)?;
    let key = if answer.decision == "approve" {
        b"\x11"
    } else {
        b"\x1b"
    };
    req.claim = Some(Claim {
        command_id: c.command_id.clone(),
        decision: answer.decision,
        deny_reason: answer.deny_reason,
        approval_principle: answer.approval_principle,
    });
    let event = json!(req);
    let mut body = s.wait();
    body["delivery"] = json!("unconfirmed");
    body["revision"] = json!(s.revision + 1);
    store.save(
        s,
        "answer_claimed",
        event,
        Some(Receipt {
            command: c,
            body: &body,
        }),
        None,
    )?;
    // A stale focus or explicit queue refusal is the only proof of zero input.
    if !enqueue(key) {
        let req = s.request.as_mut().unwrap();
        req.claim = None;
        let event = json!({"request_id":req.request_id});
        store.save(
            s,
            "input_refused",
            event,
            None,
            Some((&c.command_id, "failed")),
        )?;
        return store.receipt(&s.owner, &c.command_id, None)?.ok_or(UNKNOWN);
    }
    Ok(body)
}

fn recover(store: &mut Store, runs: &Path) -> Result<()> {
    for mut s in store.active()? {
        // The old terminal is gone. Read only evidence from its unique directory.
        let mut engine = Omp::new(runs, &s.binding, s.pid.unwrap_or_default());
        // A pre-upgrade card can also attest the logger. Without a witness
        // even the old launcher's PID is not proof of who wrote the log.
        engine.recovered_logger = s.logger_pid.or_else(|| {
            s.request
                .as_ref()
                .filter(|r| r.root_pid == engine.root_pid && r.session_id == s.binding.session_id)
                .map(|r| r.native_pid)
        });
        if !s.settled() && engine.recovered_logger.is_some() {
            if let Err(e) = engine.refresh() {
                match e.kind() {
                    io::ErrorKind::InvalidData => s.fail("invalid_engine_record"),
                    io::ErrorKind::NotFound => s.fail("interrupted"),
                    // A busy log must not become a permanent negative result.
                    _ => return Err(UNAVAILABLE),
                }
            }
        }
        if !s.settled() {
            if let Some(result) = s.request.as_ref().and_then(|r| engine.resolution(r)) {
                resolve(store, &mut s, &engine.binding, result)?;
            }
            if s.request.is_none() && engine.finished() {
                settle(
                    store,
                    &mut s,
                    &engine.binding,
                    engine.outcome.take().unwrap(),
                )?;
            }
        }
        if !s.settled() {
            s.fail("interrupted");
        }
        s.archived = true;
        store.save(&mut s, "recovered", json!({"replayed":false}), None, None)?;
    }
    Ok(())
}

impl Runtime {
    pub fn open(config: Profile, data: &Path, wake: Arc<Notify>, changes: Signals) -> Result<Self> {
        io(fs::create_dir_all(data))?;
        let lock = io(fs::OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(data.join("hub.lock")))?;
        lock.try_lock().map_err(|_| Error(409, "data_in_use"))?;
        let runs = data.join("runs");
        io(fs::create_dir_all(&runs))?;
        let mut store = Store::open(&data.join("runtime.db"), changes)?;
        recover(&mut store, &runs)?;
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
        Ok(Self {
            store,
            config,
            runs,
            core,
            engines: HashMap::new(),
            watcher,
            wake,
            _lock: lock,
        })
    }

    pub fn command(&mut self, owner: &str, c: Command) -> Result<Value> {
        c.validate()?;
        if let Some(receipt) = self.store.receipt(owner, &c.command_id, Some(&c))? {
            return Ok(receipt);
        }
        match c.action.as_str() {
            "spawn_subagent" => self.spawn(owner, &c),
            "respond_to_subagent" => self.respond(owner, &c),
            "collect_and_terminate" | "terminate_subagent" => self.close(owner, &c),
            _ => Err(INVALID),
        }
    }
    fn spawn(&mut self, owner: &str, c: &Command) -> Result<Value> {
        let spec: Spawn = serde_json::from_value(c.payload.clone()).map_err(|_| INVALID)?;
        if !c.target.is_null()
            || spec.agent_type != "omp"
            || spec.approval_reviewer
            || !matches!(spec.approval_mode.as_deref(), None | Some("ask" | "auto"))
            || spec
                .cwd
                .as_ref()
                .is_some_and(|cwd| Path::new(cwd) != self.config.cwd)
            || spec.task.trim().is_empty()
            || spec.task.contains('\0')
            || spec.task.encode_utf16().count() > 16000
        {
            return Err(INVALID);
        }
        if self.engines.len() >= MAX_ACTIVE {
            return Err(UNAVAILABLE);
        }
        let mut s = Session::new(owner, &spec.task);
        s.launching = Some(c.command_id.clone());
        let b = s.binding.clone();
        let mut body = s.view();
        body["revision"] = json!(1);

        body["command_id"] = json!(c.command_id);
        body["state"] = json!("starting");
        self.store.save(
            &mut s,
            "spawn_accepted",
            json!({"command_id":c.command_id}),
            Some(Receipt {
                command: c,
                body: &body,
            }),
            None,
        )?;
        let mut worker = Worker::new(&s, &self.runs);
        let profile = self.config.clone();
        let runs = self.runs.clone();
        let core = self.core.clone();
        worker.pending = Some(Effect::start(
            self.wake.clone(),
            move || {
                let result = profile
                    .launch(&runs, &b, &spec.task, spec.leaf_worker)
                    .map_err(|e| format!("prepare: {:?}", e.kind()))
                    .and_then(|req| {
                        core.spawn(req)
                            .map(|reply| reply.pid)
                            .map_err(|e| format!("spawn: {e}"))
                    });
                Effect::Launch(result)
            },
            Effect::Launch(Err("launch interrupted".into())),
        ));
        self.engines
            .insert(s.binding.session_instance.clone(), worker);
        self.wake.notify_one();
        Ok(body)
    }

    fn respond(&mut self, owner: &str, c: &Command) -> Result<Value> {
        let Some(sid) = c.target["session_id"].as_str() else {
            return Err(INVALID);
        };
        let answer: Answer = serde_json::from_value(c.payload.clone()).map_err(|_| INVALID)?;
        let mut s = self.store.session(owner, sid)?;
        let req = request(&s, &c.target)?;
        if req.claim.is_some() {
            return Err(Error(409, "already_resolved"));
        }
        answer.validate(req)?;
        let instance = s.binding.session_instance.clone();
        let worker = self.engines.get_mut(&instance).ok_or(STALE)?;
        if worker.pending.is_some() || worker.exit.is_some() || s.closing.is_some() {
            return Err(STALE);
        }
        let engine = &mut worker.omp;
        if s.binding != engine.binding || s.archived || s.settled() {
            return Err(STALE);
        }
        // OMP ignores Ctrl+Q for the first 500ms. The card is only published
        // once stable, then checked again immediately before the actual input.
        let wanted = req.option_digest.clone();
        // A direct recheck may consume the very log edge the pump was about
        // to read. Reconcile the instance even on an early stale/IO return.
        worker.dirty = true;
        self.wake.notify_one();
        let valid = |engine: &mut Omp| -> Result<bool> {
            io(engine.refresh())?;
            let screen = self
                .core
                .screen(&instance, 48, Duration::from_millis(100))
                .map_err(|_| UNAVAILABLE)?;
            Ok(engine
                .prompt(&screen.text)
                .is_some_and(|p| p.option_digest == wanted)
                && engine.guard().is_zero())
        };
        if !valid(engine)? {
            return Err(STALE);
        }
        handoff(&mut self.store, &mut s, c, answer, |key| {
            if !valid(engine).unwrap_or(false) {
                return false;
            }
            let sent = self
                .core
                .write(&instance, key, Duration::from_millis(150))
                .is_ok();
            if sent {
                engine.input_count += 1;
            }
            sent
        })
    }

    fn close(&mut self, owner: &str, c: &Command) -> Result<Value> {
        if c.payload != json!({}) || c.target.as_object().map(|o| o.len()) != Some(1) {
            return Err(INVALID);
        }
        let mut s = if let Some(sid) = c.target["session_id"].as_str() {
            self.store.session(owner, sid)?
        } else if let Some(handle) = c.target["wait_handle"].as_str() {
            let v = self.store.wait(owner, handle)?;
            self.store
                .session(owner, v["session_id"].as_str().ok_or(UNKNOWN)?)?
        } else {
            return Err(INVALID);
        };
        if s.archived {
            return Err(Error(409, "already_archived"));
        }
        if !s.settled() && c.action == "collect_and_terminate" {
            return Err(Error(409, "still_running"));
        }
        if s.closing.is_some() || s.launching.is_some() {
            return Err(Error(409, "transition_pending"));
        }
        let instance = s.binding.session_instance.clone();
        s.closing = Some(c.command_id.clone());
        let mut body = s.view();
        body["revision"] = json!(s.revision + 1);
        body["command_id"] = json!(c.command_id);
        body["state"] = json!("closing");
        self.store.save(
            &mut s,
            "close_requested",
            json!({"command_id":c.command_id}),
            Some(Receipt {
                command: c,
                body: &body,
            }),
            None,
        )?;
        let core = self.core.clone();
        let worker = self.engines.entry(instance.clone()).or_insert_with(|| {
            let mut w = Worker::new(&s, &self.runs);
            w.retired = true;
            w
        });
        worker.pending = Some(if worker.retired || worker.exit.is_some() {
            Effect::Stop(true)
        } else {
            Effect::start(
                self.wake.clone(),
                move || Effect::Stop(core.kill(&instance, Duration::from_secs(3)).is_ok()),
                Effect::Stop(false),
            )
        });
        worker.dirty = true;
        self.wake.notify_one();
        Ok(body)
    }

    pub fn screen(&self, owner: &str, sid: &str) -> Result<Value> {
        let s = self.store.session(owner, sid)?;
        let screen = self
            .core
            .screen(&s.binding.session_instance, 48, Duration::from_millis(100))
            .map_err(|_| UNKNOWN)?;
        Ok(
            json!({"session_id":sid,"screen":terminal_stream::strip_terminal_replies(&screen.text),"screen_rev":screen.rev}),
        )
    }

    pub fn pump(&mut self) -> Result<Option<Duration>> {
        // Capture *every* edge before doing fallible work on any one session.
        for rec in self.core.drain() {
            if let Some(w) = self.engines.get_mut(&rec.session_id) {
                if !rec.alive {
                    w.exit = Some((rec.pid, rec.exit_code));
                }
                w.dirty |= !rec.alive || !w.settled && (w.omp.pending() || w.omp.logs_changed());
            }
        }
        let lost = self.watcher.as_ref().is_none_or(Watch::lost);
        let logs = lost || self.watcher.as_ref().is_some_and(Watch::changed);
        let mut next = None;
        let now = Instant::now();
        self.engines.retain(|id, w| {
            if let Some(Effect::Running(rx)) = &w.pending {
                match rx.try_recv() {
                    Ok(effect) => w.pending = Some(effect),
                    Err(mpsc::TryRecvError::Empty) => return true,
                    Err(mpsc::TryRecvError::Disconnected) => {
                        w.pending = Some(if w.omp.root_pid == 0 {
                            Effect::Launch(Err("launch unavailable".into()))
                        } else {
                            Effect::Stop(false)
                        })
                    }
                }
                w.dirty = true;
            }
            if !w.settled && logs && w.omp.logs_changed() {
                w.dirty = true;
            }
            // Repeated terminal output must not defeat a failed commit's
            // backoff. Keep the dirty bit and the exit until the retry.
            if (w.dirty && w.failures == 0) || w.due.is_some_and(|t| t <= now) {
                w.dirty = false;
                w.due = None;
                match step(&mut self.store, &self.core, w, false) {
                    Ok(true) => return false,
                    Ok(false) => w.failures = 0,
                    Err(e) => {
                        if w.failures == 0 {
                            eprintln!("hub observation {id}: {}, retrying", e.1);
                        }
                        w.due = Some(Instant::now() + RETRY * (1 << w.failures));
                        w.failures = (w.failures + 1).min(3);
                    }
                }
            }
            if let Some(at) = w.due {
                next = Some(next.map_or(at, |old: Instant| old.min(at)));
            }
            true
        });
        if lost && self.engines.values().any(|w| !w.settled) {
            let fallback = now + Duration::from_millis(750);
            next = Some(next.map_or(fallback, |old| old.min(fallback)));
        }
        Ok(next.map(|at| at.saturating_duration_since(Instant::now())))
    }

    pub fn shutdown(&mut self) -> Result<()> {
        // No further commands can be admitted. Finish already committed
        // launches before taking the process snapshot for collective stop.
        for w in self.engines.values_mut() {
            if let Some(Effect::Running(rx)) = &w.pending {
                // Leave a disconnected receiver for the normal pump failure path.
                if let Ok(effect) = rx.recv() {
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
        for w in self.engines.values_mut() {
            // During orderly shutdown the reason is interrupted, even if a
            // death edge is waiting in Core. Preserve any final native proof.
            w.exit = None;
            if w.pending.is_some() {
                step(&mut self.store, &self.core, w, true)?;
            }
        }
        recover(&mut self.store, &self.runs)?;
        self.core.shutdown();
        Ok(())
    }
}
fn observe(
    store: &mut Store,
    s: &mut Session,
    worker: &mut Worker,
    core: &Core,
    ending: bool,
) -> Result<()> {
    let engine = &mut worker.omp;
    if s.settled() || s.archived || s.binding != engine.binding {
        return Ok(());
    }
    // Once the terminal has exited, a fresh OS lookup could see a reused
    // PID. Only a logger already verified by this worker can supply results.
    if ending && engine.logger_pid().is_none() {
        return Ok(());
    }
    s.input_count = engine.input_count;
    if let Err(e) = engine.refresh() {
        if e.kind() != io::ErrorKind::InvalidData {
            return Err(UNAVAILABLE);
        }
        s.fail("invalid_engine_record");
        return store.save(s, "invalid_engine_record", json!({}), None, None);
    }
    if let Some(pid) = engine.logger_pid() {
        if s.pid != Some(engine.root_pid) || s.logger_pid.is_some_and(|known| known != pid) {
            return Err(STALE);
        }
        if s.logger_pid.is_none() {
            store.remember_logger(s, pid)?;
        }
    }
    if let Some(result) = s.request.as_ref().and_then(|r| engine.resolution(r)) {
        resolve(store, s, &engine.binding, result)?;
    }
    if engine.finished() && s.request.is_none() {
        return settle(store, s, &engine.binding, engine.outcome.clone().unwrap());
    }
    if ending
        || s.request.as_ref().is_some_and(|r| r.claim.is_some())
        || (!engine.pending() && s.request.is_none())
    {
        return Ok(());
    }
    let screen = core
        .screen(
            &engine.binding.session_instance,
            48,
            Duration::from_millis(100),
        )
        .map_err(|_| UNAVAILABLE)?;
    let pending = engine.prompt(&screen.text);
    worker.due = publish_card(store, s, pending, engine.guard())?;
    Ok(())
}
fn publish_card(
    store: &mut Store,
    s: &mut Session,
    pending: Option<Request>,
    guard: Duration,
) -> Result<Option<Instant>> {
    if pending.as_ref().map(|r| &r.option_digest) != s.request.as_ref().map(|r| &r.option_digest) {
        if let Some(old) = s.request.take() {
            store.save(
                s,
                "request_superseded",
                json!({"request_id":old.request_id}),
                None,
                None,
            )?;
        }
        if let Some(req) = pending {
            if !guard.is_zero() {
                return Ok(Some(Instant::now() + guard));
            }
            let payload = json!(req);
            s.request = Some(req);
            store.save(s, "approval_requested", payload, None, None)?;
        }
    }
    Ok(None)
}

// A worker stays tracked until its database transition and terminal retirement
// have both succeeded. A failed observation must not be overwritten by exit.
fn step(store: &mut Store, core: &Core, w: &mut Worker, killed_all: bool) -> Result<bool> {
    let b = w.omp.binding.clone();
    let mut s = store.session(&w.actor, &b.session_id)?;
    if s.binding != b {
        return Ok(true);
    }
    if let Some(Effect::Launch(result)) = &w.pending {
        match result {
            Ok(pid) => {
                s.pid = Some(*pid);
                s.status = Status::Running;
                store.save(&mut s, "started", json!({"pid":pid}), None, None)?;
                w.omp.root_pid = *pid;
                w.pending = None;
            }
            Err(reason) => {
                s.fail("launch_failed");
                s.archived = true;
                store.save(
                    &mut s,
                    "launch_failed",
                    json!({"reason":reason}),
                    None,
                    None,
                )?;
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
        let ending = killed_all || stopping || w.exit.is_some();
        observe(store, &mut s, w, core, ending)?;
    }
    if !s.archived && stopping {
        if !s.settled() {
            s.fail("terminated");
        }
        s.archived = true;
        store.save(&mut s, "archived", json!({}), None, None)?;
        w.pending = None;
    }
    w.settled = s.settled();
    if let Some((_, code)) = w.exit {
        if !s.archived && !w.retired {
            if !s.settled() {
                s.fail("engine_exited");
            }
            store.save(&mut s, "exit", json!({"code":code}), None, None)?;
        }
        w.retired = true;
        core.retire(&b.session_instance).map_err(|_| UNAVAILABLE)?;
        return Ok(true);
    }
    Ok(w.retired)
}
impl Drop for Runtime {
    fn drop(&mut self) {
        let _ = self.core.kill_all(Duration::from_secs(2));
        self.core.shutdown();
    }
}
