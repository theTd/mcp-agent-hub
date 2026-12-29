//! One shared app-server daemon per CODEX_HOME and one connection to it.
//! Sessions leave the daemon running. Only an exclusive managed login retires it.
use super::{
    socket::{Place, Wire},
    thread::{input, Thread},
};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    fs,
    io::{self, ErrorKind::*, Read},
    os::windows::process::CommandExt,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::{mpsc, Arc, LazyLock, Mutex, MutexGuard, PoisonError, Weak},
    thread::{sleep, Builder},
    time::{Duration, Instant},
};

/// Calls with this limit share the runtime's single writer.
pub const PROMPT: Duration = Duration::from_millis(500);
const CREATE_NO_WINDOW: u32 = 0x0800_0000;
/// The first start in a new home unpacks a private copy of Codex.
const START: Duration = Duration::from_secs(45);
/// Codex restarts its daemon for an update within seconds. After this long it
/// is gone, and with it every turn that it ran.
const OUTAGE: Duration = Duration::from_secs(if cfg!(test) { 3 } else { 30 });
/// For calls that may load a conversation from disk.
pub const SETUP: Duration = Duration::from_secs(30);
/// How long closing a session may hold up the others.
const PARTING: Duration = Duration::from_millis(100);
/// Streams that prove nothing. Without them an idle hub stays idle.
const QUIET: [&str; 7] = [
    "item/agentMessage/delta",
    "item/plan/delta",
    "item/commandExecution/outputDelta",
    "item/fileChange/outputDelta",
    "item/reasoning/summaryTextDelta",
    "item/reasoning/summaryPartAdded",
    "item/reasoning/textDelta",
];

pub type Shared = Arc<Mutex<Thread>>;

pub fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}
pub fn fail(kind: io::ErrorKind, why: impl Into<String>) -> io::Error {
    io::Error::new(kind, why.into())
}
pub fn same_path(a: &Path, b: &Path) -> bool {
    match (fs::canonicalize(a), fs::canonicalize(b)) {
        (Ok(a), Ok(b)) => a
            .as_os_str()
            .to_ascii_lowercase()
            .eq(&b.as_os_str().to_ascii_lowercase()),
        _ => false,
    }
}

/// Compare Codex control socket paths across Windows directory junctions and verbatim `\\?\`
/// prefixes. Canonicalizes the parent directory rather than the AF_UNIX socket reparse point.
pub(super) fn same_socket(a: &Path, b: &Path) -> bool {
    fn strip(p: &Path) -> &Path {
        p.to_str()
            .and_then(|s| s.strip_prefix(r"\\?\"))
            .map_or(p, Path::new)
    }
    let (a, b) = (strip(a), strip(b));
    if a == b {
        return true;
    }
    if !a.is_absolute() || !b.is_absolute() {
        return false;
    }
    match (a.file_name(), b.file_name(), a.parent(), b.parent()) {
        (Some(fa), Some(fb), Some(pa), Some(pb)) => {
            fa.eq_ignore_ascii_case(fb) && same_path(pa, pb)
        }
        _ => false,
    }
}

/// What became of a call. Only `Unsent` and `Refused` prove no effect.
#[derive(Debug)]
pub enum Fault {
    Unsent,
    Refused(String),
    Unknown,
}
impl From<Fault> for io::Error {
    fn from(f: Fault) -> Self {
        match f {
            Fault::Unsent => fail(NotConnected, "the Codex daemon is not connected"),
            Fault::Refused(why) => fail(Other, format!("Codex refused: {why}")),
            Fault::Unknown => fail(TimedOut, "the Codex daemon did not answer"),
        }
    }
}

enum Waiting {
    Call(mpsc::Sender<Value>),
    /// An interrupt of this turn. Codex answers once it has ended.
    Stop(Shared, Value),
    /// The reason for a refusal, by call.
    Note(Shared, String, String),
    /// The processes that this conversation runs.
    Processes(Shared, String),
    Nothing,
}

#[derive(Default)]
struct State {
    wire: Option<Arc<Wire>>,
    denied: bool,
    calls: u64,
    waiting: HashMap<u64, Waiting>,
    threads: HashMap<String, Shared>,
}

pub struct Link {
    /// Whose daemon it is. A server elsewhere has a home of its own.
    home: Option<PathBuf>,
    place: Mutex<Option<Place>>,
    state: Mutex<State>,
}

static LINKS: LazyLock<Mutex<HashMap<PathBuf, Weak<Link>>>> = LazyLock::new(Mutex::default);

impl Link {
    fn of(key: PathBuf, home: Option<&Path>) -> Arc<Self> {
        let mut links = lock(&LINKS);
        links.retain(|_, link| link.strong_count() > 0);
        if let Some(link) = links.get(&key).and_then(Weak::upgrade) {
            return link;
        }
        let link = Arc::new(Self {
            home: home.map(Path::to_owned),
            place: Mutex::default(),
            state: Mutex::default(),
        });
        links.insert(key, Arc::downgrade(&link));
        link
    }
    fn local(home: &Path) -> io::Result<Arc<Self>> {
        let key = fs::canonicalize(home)?.as_os_str().to_ascii_lowercase();
        Ok(Self::of(key.into(), Some(home)))
    }

    /// Start or reuse the daemon. Returns the program that speaks its protocol.
    pub fn start(
        home: &Path,
        program: &Path,
        env: &HashMap<String, String>,
        socket: &Path,
    ) -> io::Result<(Arc<Self>, PathBuf)> {
        let link = Self::local(home)?;
        // One launch at a time per home. The others then find it running.
        let mut known = lock(&link.place);
        let run = |verb: &str| daemon(home, program, env, verb);
        let info = match run("version")? {
            Ok(info) if info["status"] == "running" => info,
            Ok(_) => run("start")?.map_err(|e| fail(Other, e))?,
            // Only a dead socket means "not running". Any other failure could
            // hide a live daemon.
            Err(e) if e.contains("failed to connect to") => {
                run("start")?.map_err(|e| fail(Other, e))?
            }
            Err(e) => return Err(fail(Other, e)),
        };
        let path = |key: &str| info[key].as_str().map(PathBuf::from);
        let reported = info["socketPath"].as_str().ok_or(InvalidData)?;
        if !same_socket(Path::new(reported), socket) {
            return Err(fail(InvalidData, "unexpected Codex control socket"));
        }
        let running = info["appServerVersion"].as_str().ok_or(InvalidData)?;
        // The TUI must match the daemon, which can be older or newer.
        let program = if info["cliVersion"] == running {
            program.to_owned()
        } else {
            path("managedCodexPath")
                .filter(|_| info["managedCodexVersion"] == running)
                .filter(|p| {
                    let inside = |p: PathBuf| Some(p.starts_with(fs::canonicalize(home).ok()?));
                    p.is_file() && fs::canonicalize(p).ok().and_then(inside) == Some(true)
                })
                .ok_or_else(|| {
                    fail(
                        Unsupported,
                        format!("this Codex cannot join the running daemon {running}"),
                    )
                })?
        };
        link.connect(&mut known, &Place::Socket(socket.to_owned()))?;
        Ok((link.clone(), program))
    }

    /// Reach a daemon that already runs, without starting one.
    pub fn attach(home: &Path, place: &Place) -> io::Result<Arc<Self>> {
        let link = match place {
            Place::Socket(_) => Self::local(home)?,
            Place::Server(url, _) => Self::of(url.as_str().into(), None),
        };
        link.connect(&mut lock(&link.place), place)?;
        Ok(link)
    }

    fn connect(self: &Arc<Self>, known: &mut Option<Place>, place: &Place) -> io::Result<()> {
        if let Some(active) = known {
            // Do not borrow a connection authenticated by a different profile.
            if active != place {
                return Err(fail(PermissionDenied, "another Codex connection is active"));
            }
            // The reader thread is alive and reconnects by itself.
            let end = Instant::now() + Duration::from_secs(10);
            while lock(&self.state).wire.is_none() {
                if lock(&self.state).denied {
                    return Err(PermissionDenied.into());
                }
                if Instant::now() > end {
                    return Err(Fault::Unsent.into());
                }
                sleep(Duration::from_millis(50));
            }
            return Ok(());
        }
        let home = self.home.clone();
        let first = open(home.as_deref(), place)?;
        lock(&self.state).wire = Some(first.clone());
        let (link, to) = (Arc::downgrade(self), place.clone());
        Builder::new()
            .name("codex-daemon".into())
            .spawn(move || listen(link, home.as_deref(), &to, first))?;
        *known = Some(place.clone());
        Ok(())
    }

    fn post(&self, method: &str, params: &Value, waiting: Waiting) -> Result<u64, Fault> {
        let mut state = lock(&self.state);
        let wire = state.wire.clone().ok_or(Fault::Unsent)?;
        state.calls += 1;
        let id = state.calls;
        state.waiting.insert(id, waiting);
        drop(state);
        let body = json!({"id":id,"method":method,"params":params}).to_string();
        wire.send(body).map_err(|_| {
            lock(&self.state).waiting.remove(&id);
            // The write can fail after the peer has already received bytes.
            Fault::Unknown
        })?;
        Ok(id)
    }
    pub fn call(&self, method: &str, params: Value, limit: Duration) -> Result<Value, Fault> {
        let (tx, rx) = mpsc::channel();
        let id = self.post(method, &params, Waiting::Call(tx))?;
        let mut answer = rx.recv_timeout(limit).map_err(|_| {
            lock(&self.state).waiting.remove(&id);
            Fault::Unknown
        })?;
        if answer.get("error").is_some() && self.home.is_none() {
            return Err(Fault::Refused("remote request refused".into()));
        }
        match answer["error"]["message"].as_str() {
            Some(why) => Err(Fault::Refused(why.chars().take(300).collect())),
            None => Ok(answer["result"].take()),
        }
    }
    /// After a send attempt only native evidence can settle this answer.
    pub fn reply(&self, message: &Value) -> Result<(), Fault> {
        let wire = lock(&self.state).wire.clone().ok_or(Fault::Unsent)?;
        wire.send(message.to_string()).map_err(|_| Fault::Unknown)
    }

    /// Two sessions must never drive one conversation.
    pub fn claim(&self, thread: Thread) -> io::Result<Shared> {
        let end = Instant::now() + Duration::from_secs(5);
        loop {
            let mut state = lock(&self.state);
            let Some(holder) = state.threads.get(&thread.id).cloned() else {
                let id = thread.id.clone();
                let shared = Arc::new(Mutex::new(thread));
                state.threads.insert(id, shared.clone());
                return Ok(shared);
            };
            drop(state);
            // One that is only leaving will be gone in a moment.
            if !lock(&holder).closing || Instant::now() > end {
                return Err(fail(
                    AlreadyExists,
                    "another session holds this conversation",
                ));
            }
            sleep(Duration::from_millis(20));
        }
    }
    fn release(&self, thread: &Shared) {
        let (id, all) = {
            let thread = lock(thread);
            (thread.id.clone(), thread.conversations())
        };
        for thread in all {
            let params = json!({"threadId":thread});
            let _ = self.post("thread/unsubscribe", &params, Waiting::Nothing);
        }
        lock(&self.state).threads.remove(&id);
    }

    /// Interrupt what this session began: its current turn and what that led
    /// to, or `all`. Codex checks the turn id, so no later turn can be hit.
    pub fn stop(&self, thread: &Shared, all: bool) -> Result<usize, Fault> {
        let turns = lock(thread).stoppable(all);
        for turn in &turns {
            let waiting = Waiting::Stop(thread.clone(), turn.clone());
            self.post("turn/interrupt", turn, waiting)?;
        }
        Ok(turns.len())
    }
    /// Stop what an earlier session left behind before another one goes on.
    pub fn clear(&self, thread: &Shared) -> io::Result<()> {
        match self.review(thread, SETUP) {
            // Not loaded, so nothing runs.
            Err(Fault::Refused(_)) if self.home.is_some() => lock(thread).attached = true,
            known => known?,
        }
        lock(thread).begin("");
        self.stop(thread, true)?;
        let quiet = quiet(thread, Duration::from_secs(5));
        quiet.then_some(()).ok_or(ResourceBusy.into())
    }
    /// The daemon goes on without the terminal, so stopping is explicit. What
    /// takes longer goes on in the background, and `record` says so until done.
    pub fn leave(self: Arc<Self>, thread: Shared, record: PathBuf) {
        lock(&thread).closing = true;
        let _ = self.stop(&thread, true);
        if quiet(&thread, PARTING) {
            return self.release(&thread);
        }
        let (id, client) = {
            let state = lock(&thread);
            (state.id.clone(), state.client().to_owned())
        };
        mark(&record, &id, &client, true);
        let work = move || {
            let end = Instant::now() + OUTAGE;
            while Instant::now() < end && !lock(&self.state).denied {
                let _ = self.stop(&thread, true);
                if quiet(&thread, Duration::from_millis(500)) {
                    mark(&record, &id, &client, false);
                    break;
                }
            }
            self.release(&thread);
        };
        let _ = Builder::new().name("codex-stop".into()).spawn(work);
    }

    /// Go through the daemon's own list of this conversation and its subagents.
    pub fn review(&self, thread: &Shared, limit: Duration) -> Result<(), Fault> {
        let wire = lock(&self.state).wire.clone().ok_or(Fault::Unsent)?;
        let id = lock(thread).id.clone();
        let got = match self.call("thread/turns/list", turns(&id), limit) {
            // A remote refusal is not proof that the turn stopped.
            Err(Fault::Refused(_)) if self.home.is_none() => return Err(Fault::Unknown),
            got => got?,
        };
        if !got["data"].is_array() || !belongs(&got, &id) {
            return Err(Fault::Unknown);
        }
        lock(thread).reconcile(&id, &got["data"], Instant::now());
        let kids = lock(thread).conversations();
        for kid in kids.into_iter().filter(|kid| *kid != id) {
            let got = match self.call("thread/turns/list", turns(&kid), limit) {
                // Not loaded, so nothing runs there.
                Err(Fault::Refused(_)) if self.home.is_some() => Value::Null,
                got => got?,
            };
            if !belongs(&got, &kid) {
                return Err(Fault::Unknown);
            }
            let ours = {
                let mut thread = lock(thread);
                thread.reconcile(&kid, &got["data"], Instant::now());
                thread.runs(&kid)
            };
            if ours {
                let params = json!({"threadId":kid,"excludeTurns":true});
                self.call("thread/resume", params, limit)?;
            }
        }
        // If the connection broke meanwhile, the next one starts over.
        let mut thread = lock(thread);
        thread.attached = self.uses(&wire);
        Ok(())
    }
    /// A new connection has no subscriptions. Resuming replays the requests that
    /// are open, and the list tells what else happened in between.
    fn rejoin(&self, thread: &Shared) -> Result<(), Fault> {
        let (resume, terms, closing) = {
            let thread = lock(thread);
            (thread.resume.clone(), thread.terms.clone(), thread.closing)
        };
        if !resume.is_null() && !closing {
            let got = self.call("thread/resume", resume, SETUP)?;
            if got["thread"]["id"] != *lock(thread).id || super::terms(&got) != terms {
                let _ = self.review(thread, SETUP);
                let _ = self.stop(thread, true);
                return Err(Fault::Refused("other options than before".into()));
            }
        }
        self.review(thread, SETUP)
    }
    /// Post what the state asks for. Nobody waits here for an answer.
    pub fn tend(&self, thread: &Shared) {
        let (notes, client, unproven) = {
            let mut thread = lock(thread);
            let unproven = thread.unproven(Instant::now());
            let client = (!thread.notes.is_empty()).then(|| thread.client().to_owned());
            (std::mem::take(&mut thread.notes), client, unproven)
        };
        for (call, params) in notes {
            let client = client.as_deref().unwrap_or_default();
            let waiting = Waiting::Note(thread.clone(), client.into(), call.clone());
            if let Err(Fault::Unsent) = self.post("turn/steer", &params, waiting) {
                let mut thread = lock(thread);
                if thread.client() == client {
                    thread.fed(&call, false);
                }
            }
        }
        if let Some(id) = unproven {
            let params = json!({"threadId":id});
            let waiting = Waiting::Processes(thread.clone(), id);
            let _ = self.post("thread/backgroundTerminals/list", &params, waiting);
        }
    }
    /// Give Codex the answer to a question that it does not wait for: within our
    /// turn while that runs, else as a turn that belongs to it.
    pub fn say(&self, thread: &Shared, client: &str, text: &str) -> Result<Value, Fault> {
        let (id, bound, open, busy) = {
            let t = lock(thread);
            (t.id.clone(), t.turn.clone(), t.open_turn(), t.busy())
        };
        let input = input(text);
        if let Some(turn) = open {
            let params = json!({"threadId":id,"expectedTurnId":turn,"clientUserMessageId":client,"input":input});
            match self.call("turn/steer", params, PROMPT) {
                // It has just ended. The refusal proves that nothing arrived.
                Err(Fault::Refused(_)) => {}
                got => return got,
            }
        } else if busy {
            return Err(Fault::Refused("another client's turn is running".into()));
        }
        let params = json!({"threadId":id,"rootTurnId":bound,"parentTurnId":bound,"clientUserMessageId":client,"input":input});
        let result = self.call("turn/start", params, PROMPT)?;
        let turn = &result["turn"];
        let wrong = |key: &str| {
            turn[key]
                .as_str()
                .is_some_and(|v| Some(v) != bound.as_deref())
        };
        if turn["id"].as_str().is_none_or(str::is_empty)
            || turn["id"].as_str() == bound.as_deref()
            || wrong("rootTurnId")
            || wrong("parentTurnId")
            || turn["threadId"].as_str().is_some_and(|t| t != id)
        {
            return Err(Fault::Unknown);
        }
        Ok(result)
    }
    fn uses(&self, wire: &Arc<Wire>) -> bool {
        let now = &lock(&self.state).wire;
        now.as_ref().is_some_and(|now| Arc::ptr_eq(now, wire))
    }
    fn threads(&self) -> Vec<Shared> {
        lock(&self.state).threads.values().cloned().collect()
    }

    fn receive(&self, message: Value) {
        if message["method"] == "account/rateLimits/updated" {
            // This notification is per daemon. A remote daemon has no proven home.
            if self.home.is_some() && message.get("id").is_none() {
                let limits = &message["params"]["rateLimits"];
                if let Some(rate) = crate::config::accounts::usage::codex_rate(limits).filter(|v| {
                    v["primary_used_pct"].is_number() || v["secondary_used_pct"].is_number()
                }) {
                    for thread in self.threads() {
                        let mut thread = lock(&thread);
                        if thread.tracks_account(&message["params"]) {
                            thread.account_rate = Some(rate.clone());
                        }
                    }
                }
            }
            return;
        }
        if message.get("method").is_some() {
            if message["method"] == "thread/tokenUsage/updated" && message.get("id").is_none() {
                if let Some(id) = message["params"]["threadId"].as_str() {
                    let main = lock(&self.state).threads.get(id).cloned();
                    if let Some(thread) = main {
                        lock(&thread).usage(&message);
                    }
                }
                return;
            }
            let now = Instant::now();
            // Each conversation picks its own events by thread id.
            for thread in self.threads() {
                lock(&thread).apply(&message, now);
                self.tend(&thread);
            }
            return;
        }
        let waiting = message["id"]
            .as_u64()
            .and_then(|id| lock(&self.state).waiting.remove(&id));
        match waiting {
            Some(Waiting::Call(tx)) => drop(tx.send(message)),
            // A refusal (-32600) means that this turn is not the active one.
            Some(Waiting::Stop(thread, turn)) => {
                let error = &message["error"]["code"];
                if error.is_null() || *error == -32600 {
                    let text = |key: &str| turn[key].as_str().unwrap_or_default();
                    lock(&thread).stopped(text("threadId"), text("turnId"));
                }
            }
            Some(Waiting::Note(thread, client, call)) => {
                let mut thread = lock(&thread);
                if thread.client() != client {
                    return;
                }
                if message.get("error").is_some() {
                    thread.fed(&call, false)
                } else if message["result"].is_object() {
                    thread.fed(&call, true)
                }
            }
            Some(Waiting::Processes(thread, id)) => {
                lock(&thread).executing(&id, &message["result"]["data"])
            }
            Some(Waiting::Nothing) | None => {}
        }
    }
    fn offline(&self) {
        let mut state = lock(&self.state);
        state.wire = None;
        // Dropped senders end their calls as unknown.
        state.waiting.clear();
        drop(state);
        for thread in self.threads() {
            lock(&thread).lost();
        }
    }
    fn online(self: &Arc<Self>, wire: Arc<Wire>) {
        lock(&self.state).wire = Some(wire.clone());
        for thread in self.threads() {
            let (link, wire) = (self.clone(), wire.clone());
            // This thread has to read the answers.
            let work = move || {
                if link.rejoin(&thread).is_err() && link.uses(&wire) {
                    lock(&thread).fail("codex_thread_lost");
                }
            };
            let _ = Builder::new().name("codex-rejoin".into()).spawn(work);
        }
    }
}
impl Drop for Link {
    fn drop(&mut self) {
        if let Some(wire) = lock(&self.state).wire.take() {
            wire.shut();
        }
    }
}

fn quiet(thread: &Shared, limit: Duration) -> bool {
    let end = Instant::now() + limit;
    while !lock(thread).quiet() {
        if Instant::now() > end {
            return false;
        }
        sleep(Duration::from_millis(5));
    }
    true
}

/// Note in the record of a session which input may still run, or that none does.
pub fn mark(record: &Path, id: &str, client: &str, pending: bool) {
    if record.as_os_str().is_empty() || client.is_empty() {
        return;
    }
    let read = fs::read(record).ok();
    let read = read.and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok());
    if let Some(mut saved) = read.filter(|s| s["thread"] == id && (pending || s["stop"] == client))
    {
        saved["stop"] = json!(pending.then_some(client));
        let _ = super::save_record(record, &saved);
    }
}

fn belongs(got: &Value, thread: &str) -> bool {
    std::iter::once(got)
        .chain(super::list(&got["data"]))
        .all(|v| v.get("threadId").is_none_or(|id| id == thread))
}

fn turns(thread: &str) -> Value {
    json!({"threadId":thread,"limit":10,"sortDirection":"desc","itemsView":"full"})
}

fn listen(link: Weak<Link>, home: Option<&Path>, place: &Place, first: Arc<Wire>) {
    let mut connection = Some(first);
    let mut pause = Duration::from_millis(250);
    let mut down = Instant::now();
    loop {
        if let Some(wire) = connection.take() {
            while let Ok(bytes) = wire.receive() {
                let Some(link) = link.upgrade() else { return };
                // A message that is no JSON proves nothing about the others.
                if let Ok(message) = serde_json::from_slice(&bytes) {
                    link.receive(message);
                }
            }
            wire.shut();
            let Some(link) = link.upgrade() else { return };
            link.offline();
            down = Instant::now();
        }
        sleep(pause);
        if link.strong_count() == 0 {
            return;
        }
        let next = open(home, place);
        let Some(link) = link.upgrade() else { return };
        match next {
            Ok(next) => {
                link.online(next.clone());
                connection = Some(next);
                pause = Duration::from_millis(250);
            }
            Err(e) if home.is_none() && e.kind() == PermissionDenied => {
                // A credential rejected by the server is never retried by the
                // listener. Only a new launch can obtain another one.
                lock(&link.state).denied = true;
                for thread in link.threads() {
                    lock(&thread).fail("codex_remote_denied");
                }
                return;
            }
            Err(_) => {
                pause = (pause * 2).min(Duration::from_secs(5));
                if down.elapsed() > OUTAGE {
                    for thread in link.threads() {
                        lock(&thread).fail("codex_daemon_lost");
                    }
                }
            }
        }
    }
}

fn open(home: Option<&Path>, place: &Place) -> io::Result<Arc<Wire>> {
    let wire = Wire::open(place)?;
    let hello = json!({"id":0,"method":"initialize","params":{
        "clientInfo":{"name":"mcp-agent-hub","title":null,"version":env!("CARGO_PKG_VERSION")},
        "capabilities":{"experimentalApi":true,"optOutNotificationMethods":QUIET}
    }});
    wire.send(hello.to_string())?;
    let answer = loop {
        let message: Value = serde_json::from_slice(&wire.receive()?).map_err(|_| InvalidData)?;
        if message["id"] == 0 && message.get("method").is_none() {
            break message;
        }
    };
    if !answer["result"].is_object() || answer.get("error").is_some() {
        return Err(fail(PermissionDenied, "Codex initialization refused"));
    }
    // Another home's daemon would run with another account and other rules.
    let theirs = answer["result"]["codexHome"].as_str().unwrap_or_default();
    if home.is_some_and(|home| !same_path(Path::new(theirs), home)) {
        return Err(fail(InvalidInput, "this socket serves another CODEX_HOME"));
    }
    wire.send(r#"{"method":"initialized"}"#.into())?;
    wire.ready()?;
    Ok(wire)
}

/// Break every connection, as a crashed or updated daemon would.
#[cfg(test)]
pub fn cut() {
    let links: Vec<_> = lock(&LINKS).values().filter_map(Weak::upgrade).collect();
    let mut cut = Vec::new();
    for link in links {
        let wire = lock(&link.state).wire.clone();
        if let Some(wire) = wire {
            wire.shut();
            cut.push((link, wire));
        }
    }
    let end = Instant::now() + Duration::from_secs(5);
    while Instant::now() < end && cut.iter().any(|(link, wire)| link.uses(wire)) {
        sleep(Duration::from_millis(5));
    }
    assert!(
        cut.iter().all(|(link, wire)| !link.uses(wire)),
        "daemon wire remained active 5s after cut()"
    );
}

/// Only after local confirmation under the exclusive data lock. No process
/// is stopped unless its socket matches this managed home.
pub(crate) fn retire_account_daemon(
    home: &Path,
    program: &Path,
    env: &HashMap<String, String>,
) -> crate::contract::Result<()> {
    use crate::contract::Error;
    let busy = Error(409, "account_daemon_busy");
    let socket = crate::config::layout::control_socket(home)?;
    if !home.is_absolute()
        || !program.is_absolute()
        || env.get("CODEX_HOME").map(Path::new) != Some(home)
        || env
            .keys()
            .any(|k| k != "CODEX_HOME" && k.eq_ignore_ascii_case("CODEX_HOME"))
    {
        return Err(busy);
    }
    let control = home.join("app-server-control");
    if matches!(control.try_exists(), Ok(false)) {
        return Ok(());
    }
    let status = || match daemon(home, program, env, "version") {
        Ok(Ok(v)) if v["status"] == "running" => Some(Some(v)),
        Ok(Ok(v)) if matches!(v["status"].as_str(), Some("stopped" | "not_running")) => Some(None),
        _ => None,
    };
    let Some(info) = status().ok_or(busy)? else {
        return Ok(());
    };
    if info["socketPath"]
        .as_str()
        .is_none_or(|p| !same_socket(Path::new(p), &socket))
    {
        return Err(busy);
    }
    // A successful stop need not emit JSON. Only a second status call proves it.
    let _ = daemon(home, program, env, "stop").map_err(|_| busy)?;
    matches!(status(), Some(None)).then_some(()).ok_or(busy)
}

#[cfg(test)]
#[test]
fn only_local_active_main_turns_report_rates_alongside_usage() {
    assert!(!QUIET.contains(&"account/rateLimits/updated"));
    for local in [true, false] {
        let key = PathBuf::from(crate::contract::id("test-"));
        let link = Link::of(key.clone(), local.then_some(key.as_path()));
        let state = link.claim(Thread::new("T")).unwrap();
        lock(&state).begin("client");
        let rate = json!({"method":"account/rateLimits/updated","params":{"rateLimits":{"primary":{"usedPercent":37}}}});
        link.receive(rate.clone());
        assert!(lock(&state).account_rate.is_none());
        link.receive(json!({"method":"turn/started","params":{"threadId":"T","turn":{"id":"N"}}}));
        link.receive(json!({"method":"item/started","params":{"threadId":"T","turnId":"N","item":{"type":"userMessage","clientId":"client"}}}));
        let mut stale = rate.clone();
        stale["params"]["turnId"] = json!("old");
        link.receive(stale);
        let mut rpc = rate.clone();
        rpc["id"] = json!(1);
        link.receive(rpc);
        assert!(lock(&state).account_rate.is_none());
        link.receive(rate.clone());
        link.receive(json!({"method":"thread/tokenUsage/updated","params":{"threadId":"T","turnId":"N","tokenUsage":{"last":{"totalTokens":12}}}}));
        let mut out = lock(&state).report(0, Instant::now());
        lock(&state).evidence.append("instance", "client", &mut out);
        assert_eq!(out["insights"]["context_window"]["used_tokens"], 12);
        assert_eq!(out.contains_key("account_rate"), local);
        if local {
            assert_eq!(out["account_rate"]["primary_used_pct"], json!(37.0));
        }
        assert!(lock(&state).account_rate.is_none());
        link.receive(json!({"method":"turn/completed","params":{"threadId":"T","turn":{"id":"N","status":"completed"}}}));
        link.receive(rate);
        assert!(lock(&state).account_rate.is_none());
    }
}

#[cfg(test)]
#[test]
#[ignore = "requires synthetic service login from tools/rust_accounts_test.py"]
fn synthetic_retire() {
    use crate::contract::Error;
    let mock = PathBuf::from(std::env::var_os("HUB_SYNTHETIC_ACCOUNTS").unwrap());
    let data = PathBuf::from(std::env::var_os("HUB_SYNTHETIC_DATA").unwrap());
    let id = std::env::var("HUB_SYNTHETIC_ID").unwrap();
    assert!(
        mock.is_absolute() && mock.ends_with("mock-accounts") && data.parent() == mock.parent()
    );
    assert!(id.len() == 20 && id.bytes().all(|c| c.is_ascii_hexdigit()));
    let home = data.join(format!("c{}", &id[..4]));
    assert_eq!(fs::read_to_string(home.join(".hub-id")).unwrap(), id);
    let exe = mock.join("codex.exe");
    let mut profile = json!({"home":home});
    crate::engines::sign_in("codex", &mut profile, &home);
    assert_eq!(super::codex_home(&profile).unwrap(), home);
    let socket = super::control(&home);
    assert_eq!(
        socket,
        crate::config::layout::control_socket(&home).unwrap()
    );
    fs::create_dir(socket.parent().unwrap()).unwrap();
    let env = crate::engines::environment(&profile, &data).unwrap();
    let retire = || retire_account_daemon(&home, &exe, &env);
    fs::write(home.join("running"), "foreign").unwrap();
    assert_eq!(retire(), Err(Error(409, "account_daemon_busy")));
    assert!(!home.join("stops").exists());
    fs::write(home.join("running"), "local").unwrap();
    retire().unwrap();
    retire().unwrap();
    assert_eq!(fs::read_to_string(home.join("stops")).unwrap(), "x");
}

/// `Ok(Err(_))` is the program's own failure, with the end of its message.
fn daemon(
    home: &Path,
    program: &Path,
    env: &HashMap<String, String>,
    verb: &str,
) -> io::Result<Result<Value, String>> {
    keep_own_streams();
    let mut child = Command::new(program)
        .args(["app-server", "daemon", verb])
        .env_clear()
        .envs(env)
        .current_dir(home)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .creation_flags(CREATE_NO_WINDOW)
        .spawn()?;
    let (out, err) = (drain(child.stdout.take()), drain(child.stderr.take()));
    let end = Instant::now() + START;
    let status = loop {
        if let Some(status) = child.try_wait()? {
            break status;
        }
        if Instant::now() > end {
            let _ = child.kill();
            let _ = child.wait();
            return Err(fail(TimedOut, "the Codex daemon command did not finish"));
        }
        sleep(Duration::from_millis(20));
    };
    let info = collect(out)
        .lines()
        .rev()
        .find_map(|line| serde_json::from_str::<Value>(line).ok())
        .filter(|info| info["status"].is_string());
    if let (true, Some(info)) = (status.success(), info) {
        return Ok(Ok(info));
    }
    let why = collect(err).replace(&*home.to_string_lossy(), "CODEX_HOME");
    let start = why.ceil_char_boundary(why.len().saturating_sub(400));
    Ok(Err(why[start..].trim().into()))
}

/// `Command` hands every inheritable handle on. The daemon outlives the hub, so
/// it would hold the pipes open that whoever started the hub is reading from.
fn keep_own_streams() {
    use std::os::windows::io::AsRawHandle;
    use windows::Win32::Foundation::{
        SetHandleInformation, HANDLE, HANDLE_FLAGS, HANDLE_FLAG_INHERIT,
    };
    for stream in [
        io::stdin().as_raw_handle(),
        io::stdout().as_raw_handle(),
        io::stderr().as_raw_handle(),
    ] {
        // SAFETY: only changes a flag. A missing or closed stream is refused.
        let _ =
            unsafe { SetHandleInformation(HANDLE(stream), HANDLE_FLAG_INHERIT.0, HANDLE_FLAGS(0)) };
    }
}

/// Read in the background: a full pipe would block the program, and the daemon
/// it leaves behind may keep the pipe open.
fn drain(stream: Option<impl Read + Send + 'static>) -> mpsc::Receiver<Vec<u8>> {
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let Some(mut stream) = stream else { return };
        let mut chunk = [0; 4096];
        while let Ok(n @ 1..) = stream.read(&mut chunk) {
            if tx.send(chunk[..n].to_vec()).is_err() {
                return;
            }
        }
    });
    rx
}
fn collect(rx: mpsc::Receiver<Vec<u8>>) -> String {
    let mut all = Vec::new();
    while let Ok(part) = rx.recv_timeout(Duration::from_millis(500)) {
        all.extend(part);
    }
    String::from_utf8_lossy(&all).into_owned()
}

#[cfg(test)]
#[path = "../../insights/checks/codex.rs"]
mod insights_native;
