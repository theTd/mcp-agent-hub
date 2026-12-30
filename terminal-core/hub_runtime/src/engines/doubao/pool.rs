//! The MCP servers of one session. Links open on first use and stay open, every
//! call is a job, and closing the pool ends all of it.
use super::link::{fail, Fail, Link, Reply, Spec};
use serde_json::{json, Map, Value};
use std::{
    collections::{BTreeMap, BTreeSet, HashMap, VecDeque},
    fs,
    future::Future,
    io,
    path::PathBuf,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant, SystemTime},
};
use tokio::{
    sync::{watch, Semaphore},
    time::{sleep, timeout},
};

const INIT: Duration = Duration::from_secs(120);
const CALL: Duration = Duration::from_secs(60);
const LONGEST: Duration = Duration::from_secs(900);
/// Below the 30 s after which `hub mcp` gives up on a request without a wait.
const QUERY: Duration = Duration::from_secs(25);
const IDLE: Duration = Duration::from_secs(1800);
/// Above what one server gets to leave. The end of a session waits this long.
pub const CLOSE: Duration = Duration::from_secs(2);
const INLINE: usize = 24_000;
const JOBS: usize = 40;
const FILES: usize = 60;
const BATCH: usize = 50;
const SHELLS: [&str; 7] = ["cmd", "powershell", "pwsh", "bash", "sh", "zsh", "wsl"];

fn refuse(why: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, why.into())
}
fn strings(v: &Value, what: &str) -> io::Result<BTreeMap<String, String>> {
    match v {
        Value::Null => Ok(BTreeMap::new()),
        Value::Object(map) => map
            .iter()
            .map(|(k, v)| Some((k.clone(), v.as_str()?.to_owned())))
            .collect::<Option<_>>()
            .ok_or_else(|| refuse(format!("{what} values must be strings"))),
        _ => Err(refuse(format!("{what} must be an object"))),
    }
}
fn spec(name: &str, raw: &Value, trusted: bool) -> io::Result<Spec> {
    let named = |why: &str| refuse(format!("MCP server {name}: {why}"));
    let fields = raw.as_object().ok_or_else(|| named("expected an object"))?;
    let only = |known: &[&str]| fields.keys().all(|k| known.contains(&k.as_str()));
    if let Some(url) = raw["url"].as_str().filter(|_| only(&["url", "headers"])) {
        let parsed = reqwest::Url::parse(url).map_err(|_| named("invalid url"))?;
        if !["http", "https"].contains(&parsed.scheme()) {
            return Err(named("url must be http:// or https://"));
        }
        if !parsed.username().is_empty() || parsed.password().is_some() {
            return Err(named("put credentials in headers, not in the url"));
        }
        return Ok(Spec::Http {
            url: url.into(),
            headers: strings(&raw["headers"], "headers")?,
        });
    }
    let command = raw["command"]
        .as_str()
        .map(str::trim)
        .filter(|c| !c.is_empty() && only(&["command", "args", "env"]))
        .ok_or_else(|| named("give url (and headers) or command (and args, env)"))?;
    if !trusted {
        return Err(named(
            "a call may only add url servers; commands belong in the Hub profile",
        ));
    }
    // A shell as a server would run whatever text the model sends.
    let bare = |s: &str| {
        let s = s.rsplit(['/', '\\']).next().unwrap_or(s).to_lowercase();
        SHELLS.contains(&s.strip_suffix(".exe").unwrap_or(&s))
    };
    if bare(command) || command.split_whitespace().next().is_some_and(bare) {
        return Err(named("a bare shell cannot be an MCP server"));
    }
    let args = match &raw["args"] {
        Value::Null => Some(Vec::new()),
        Value::Array(list) => list.iter().map(|a| Some(a.as_str()?.into())).collect(),
        _ => None,
    };
    Ok(Spec::Stdio {
        command: command.into(),
        args: args.ok_or_else(|| named("args must be strings"))?,
        env: strings(&raw["env"], "env")?,
    })
}
/// Servers of the trusted profile, plus the url servers of this one call.
pub fn specs(profile: &Value, spawn: &Value) -> io::Result<BTreeMap<String, Spec>> {
    let disabled = &spawn["disabled_mcp_servers"];
    if !disabled.is_null() && disabled.as_array().is_none_or(|d| !d.is_empty()) {
        return Err(refuse(
            "Doubao has no servers of its own to disable; use strict_mcp_config",
        ));
    }
    let strict = spawn["strict_mcp_config"] == true;
    let mut all = BTreeMap::new();
    for (source, trusted) in [(profile, true), (spawn, false)] {
        let map = match &source["mcp_servers"] {
            Value::Null => continue,
            Value::Object(_) if trusted && strict => continue,
            Value::Object(map) => map,
            _ => return Err(refuse("mcp_servers must be an object")),
        };
        for (name, raw) in map {
            let known = |b: u8| b.is_ascii_alphanumeric() || b"_-".contains(&b);
            if name.is_empty() || name.len() > 64 || !name.bytes().all(known) {
                return Err(refuse("MCP server names use A-Z a-z 0-9 _ - only"));
            }
            all.insert(
                name.clone(),
                spec(name, raw, trusted || spawn["owner_stdio"] == true)?,
            );
        }
    }
    Ok(all)
}

/// Credential values of the configuration, longest first.
fn secrets(specs: &BTreeMap<String, Spec>) -> Vec<String> {
    let mut all = BTreeSet::new();
    for spec in specs.values() {
        let (Spec::Http { headers: map, .. } | Spec::Stdio { env: map, .. }) = spec;
        for value in map.values().map(|v| v.trim()) {
            all.insert(value.to_owned());
            if let Some((scheme, body)) = value.split_once(' ') {
                if ["bearer", "basic"].contains(&scheme.to_lowercase().as_str()) {
                    all.insert(body.trim().to_owned());
                }
            }
        }
    }
    let mut all: Vec<_> = all.into_iter().filter(|s| s.len() >= 4).collect();
    all.sort_by_key(|s| std::cmp::Reverse(s.len()));
    all
}

struct Server {
    name: String,
    spec: Spec,
    /// Held while dialing, so callers share one attempt.
    link: tokio::sync::Mutex<Option<Arc<Link>>>,
    /// Replaced links whose sessions are not closed yet.
    old: Mutex<Vec<Arc<Link>>>,
    slots: Semaphore,
    active: AtomicUsize,
    seen: Mutex<Seen>,
}
struct Seen {
    tools: Option<BTreeSet<String>>,
    error: Option<String>,
    used: Instant,
}
/// Keeps the idle sweep away from a server in use.
struct Busy<'a>(&'a Server);
impl<'a> Busy<'a> {
    fn new(server: &'a Server) -> Self {
        server.active.fetch_add(1, Ordering::AcqRel);
        Self(server)
    }
}
impl Drop for Busy<'_> {
    fn drop(&mut self) {
        self.0.seen.lock().unwrap().used = Instant::now();
        self.0.active.fetch_sub(1, Ordering::AcqRel);
    }
}

struct Job {
    id: String,
    server: String,
    tool: String,
    at: Instant,
    cancel: watch::Sender<bool>,
    result: watch::Sender<Option<Value>>,
}
impl Job {
    async fn done(&self, within: Duration) {
        let mut result = self.result.subscribe();
        let _ = timeout(within, result.wait_for(Option::is_some)).await;
    }
    fn view(&self) -> Value {
        self.result.borrow().clone().unwrap_or_else(|| {
            json!({"ok":true,"status":"running","job":self.id,"server":self.server,
                "tool":self.tool,"elapsedMs":millis(self.at)})
        })
    }
}
fn millis(at: Instant) -> u64 {
    at.elapsed().as_millis() as u64
}
async fn raised(flag: &watch::Sender<bool>) {
    let _ = flag.subscribe().wait_for(|f| *f).await;
}

pub struct Pool {
    servers: BTreeMap<String, Arc<Server>>,
    env: HashMap<String, String>,
    cwd: PathBuf,
    /// Private to this session: long results and binary blocks.
    out: PathBuf,
    secrets: Vec<String>,
    jobs: Mutex<VecDeque<Arc<Job>>>,
    slots: Semaphore,
    closed: watch::Sender<bool>,
}

impl Pool {
    pub fn new(
        specs: BTreeMap<String, Spec>,
        env: HashMap<String, String>,
        cwd: PathBuf,
        out: PathBuf,
    ) -> Arc<Self> {
        let secrets = secrets(&specs);
        let servers = specs.into_iter().map(|(name, spec)| {
            let server = Server {
                name: name.clone(),
                spec,
                link: Default::default(),
                old: Default::default(),
                slots: Semaphore::new(4),
                active: AtomicUsize::new(0),
                seen: Mutex::new(Seen {
                    tools: None,
                    error: None,
                    used: Instant::now(),
                }),
            };
            (name, Arc::new(server))
        });
        Arc::new(Self {
            servers: servers.collect(),
            env,
            cwd,
            out,
            secrets,
            jobs: Mutex::default(),
            slots: Semaphore::new(8),
            closed: watch::Sender::new(false),
        })
    }

    fn scrub(&self, text: &str) -> String {
        self.secrets
            .iter()
            .fold(text.to_owned(), |t, s| t.replace(s, "[REDACTED]"))
    }
    /// Every text of a value, keys included.
    fn scrubbed(&self, value: Value) -> Value {
        match value {
            Value::String(text) => self.scrub(&text).into(),
            Value::Array(all) => all.into_iter().map(|v| self.scrubbed(v)).collect(),
            Value::Object(map) => map
                .into_iter()
                .map(|(k, v)| (self.scrub(&k), self.scrubbed(v)))
                .collect(),
            Value::Number(n) if self.secrets.contains(&n.to_string()) => "[REDACTED]".into(),
            other => other,
        }
    }
    fn failure(&self, server: Option<&str>, e: &Fail) -> Value {
        json!({"ok":false,"status":"done","server":server,"error":{"kind":e.kind,
            "message":self.scrub(&e.message),"hint":e.hint,"server":server}})
    }

    /// What ends a request early, besides its own answer.
    async fn stop(&self, job: Option<&Job>, limit: Duration) -> Fail {
        let cancelled = async {
            match job {
                Some(job) => raised(&job.cancel).await,
                None => std::future::pending().await,
            }
        };
        tokio::select! {
            _ = cancelled => fail("cancelled", "the call was cancelled"),
            _ = raised(&self.closed) => fail("session_closed", "the session has ended"),
            _ = sleep(limit) => fail("timeout", format!("no answer within {} ms", limit.as_millis()))
                .hint("The call may have run. Check before repeating it."),
        }
    }

    /// The open link of a server. Dialing continues when this caller gives up,
    /// so a slow first start serves the next caller.
    async fn link(
        self: &Arc<Self>,
        server: &Arc<Server>,
        stop: impl Future<Output = Fail>,
    ) -> Reply<Arc<Link>> {
        let (pool, target) = (self.clone(), server.clone());
        let dial = tokio::spawn(async move { pool.dial(&target).await });
        tokio::select! {
            link = dial => link.unwrap_or_else(|_| Err(fail("internal", "dialing failed"))),
            why = stop => Err(Fail { hint: "The server may still be starting. Try again.", ..why }),
        }
    }
    async fn dial(&self, server: &Arc<Server>) -> Reply<Arc<Link>> {
        let mut slot = server.link.lock().await;
        if *self.closed.borrow() {
            return Err(fail("session_closed", "the session has ended"));
        }
        if let Some(link) = slot.as_ref().filter(|l| l.alive()) {
            return Ok(link.clone());
        }
        if let Some(old) = slot.take() {
            if old.pid().is_some() {
                old.close().await;
            } else {
                // An HTTP session may still serve another caller.
                server.old.lock().unwrap().push(old.clone());
                let server = server.clone();
                tokio::spawn(async move {
                    old.retire().await;
                    let mut all = server.old.lock().unwrap();
                    all.retain(|l| !Arc::ptr_eq(l, &old));
                });
            }
        }
        let attempts = async {
            let mut pause = Duration::from_millis(250);
            loop {
                match Link::open(&server.spec, &self.env, &self.cwd).await {
                    // Only a refused connection can be better a moment later.
                    Err(e) if e.unsent && pause < Duration::from_secs(1) => {
                        sleep(pause).await;
                        pause *= 2;
                    }
                    result => return result,
                }
            }
        };
        let result = tokio::select! {
            result = timeout(INIT, attempts) => result
                .unwrap_or_else(|_| Err(fail("timeout", "the MCP server did not start in time"))),
            _ = raised(&self.closed) => Err(fail("session_closed", "the session has ended")),
        };
        let mut seen = server.seen.lock().unwrap();
        seen.used = Instant::now();
        seen.error = result.as_ref().err().map(|e| self.scrub(&e.message));
        let link = Arc::new(result?);
        *slot = Some(link.clone());
        Ok(link)
    }

    /// One MCP request. It is repeated only if the server never received it.
    async fn request(
        self: &Arc<Self>,
        server: &Arc<Server>,
        job: Option<&Job>,
        limit: Option<Duration>,
        method: &str,
        params: &Value,
    ) -> Reply<Value> {
        let _busy = Busy::new(server);
        let start = limit.unwrap_or(INIT + Duration::from_secs(5));
        let mut again = true;
        loop {
            let link = self.link(server, self.stop(job, start)).await?;
            let stop = self.stop(job, limit.unwrap_or(QUERY));
            match link.request(method, params.clone(), stop).await {
                Err(e) if e.unsent && again => again = false,
                result => {
                    if let Err(e) = &result {
                        server.seen.lock().unwrap().error = Some(self.scrub(&e.message));
                    }
                    return result;
                }
            }
        }
    }

    async fn tools(
        self: &Arc<Self>,
        server: &Arc<Server>,
        job: Option<&Job>,
        limit: Duration,
    ) -> Reply<Vec<Value>> {
        let mut tools = Vec::new();
        let mut params = json!({});
        for _ in 0..50 {
            let page = self
                .request(server, job, Some(limit), "tools/list", &params)
                .await?;
            for tool in page["tools"].as_array().into_iter().flatten() {
                tools.push(json!({"name":tool["name"],"title":tool["title"],
                    "description":tool["description"],"inputSchema":tool["inputSchema"]}));
            }
            match page["nextCursor"].as_str() {
                Some(next) => params = json!({"cursor":next}),
                None => break,
            }
        }
        let names = tools.iter().filter_map(|t| t["name"].as_str());
        let mut seen = server.seen.lock().unwrap();
        seen.tools = Some(names.map(str::to_owned).collect());
        seen.error = None;
        Ok(tools)
    }

    async fn call(self: &Arc<Self>, job: &Job, call: &Value) -> Reply<Value> {
        let name = text(call, "server")?;
        let tool = text(call, "tool")?;
        let server = self.server(name)?;
        let arguments = match &call["arguments"] {
            Value::Null => json!({}),
            v @ Value::Object(_) => v.clone(),
            _ => return Err(fail("bad_request", "arguments must be an object")),
        };
        let limit = number(call, "timeoutMs")?.map_or(CALL, |ms| ms.min(LONGEST));
        let _slot = tokio::select! {
            slot = server.slots.acquire() => slot.map_err(|_| fail("internal", "pool closed"))?,
            why = self.stop(Some(job), LONGEST) => return Err(why),
        };
        self.link(server, self.stop(Some(job), INIT)).await?;
        let known = |s: &Server| {
            let seen = s.seen.lock().unwrap();
            seen.tools.as_ref().is_some_and(|t| t.contains(tool))
        };
        // Ask again before refusing: servers may add tools later.
        if !known(server) && self.tools(server, Some(job), limit).await.is_ok() && !known(server) {
            return Err(fail("unknown_tool", format!("{name} has no tool {tool}"))
                .hint("Run `tools` for this server first."));
        }
        let at = Instant::now();
        let params = json!({"name":tool,"arguments":arguments});
        let raw = self
            .request(server, Some(job), Some(limit), "tools/call", &params)
            .await?;
        let mut result = self.shape(name, tool, raw);
        result["durationMs"] = json!(millis(at));
        Ok(result)
    }
    async fn item(self: &Arc<Self>, job: &Job, call: &Value) -> Value {
        let result = self.call(job, call).await;
        result.unwrap_or_else(|e| {
            let mut v = self.failure(call["server"].as_str(), &e);
            v["tool"] = call["tool"].clone();
            v
        })
    }
    async fn run(self: &Arc<Self>, job: &Job, body: &Value) -> Value {
        let _slot = tokio::select! {
            slot = self.slots.acquire() => slot,
            why = self.stop(Some(job), LONGEST) => return self.failure(None, &why),
        };
        let Some(calls) = body["calls"].as_array().filter(|_| batch(body)) else {
            return self.item(job, body).await;
        };
        let mut results = Vec::new();
        for (index, call) in calls.iter().enumerate() {
            if *job.cancel.borrow() || *self.closed.borrow() {
                break;
            }
            let mut result = self.item(job, call).await;
            result["index"] = json!(index);
            results.push(result);
        }
        let good = |r: &&Value| r["ok"] == true && r["isError"] == false;
        let good = results.iter().filter(good).count();
        json!({"ok":true,"status":"done","okCount":good,"errorCount":results.len() - good,
            "results":results,"durationMs":millis(job.at)})
    }
    async fn submit(self: &Arc<Self>, body: Value) -> Reply<Value> {
        let wait = number(&body, "waitMs")?.unwrap_or(Duration::from_secs(30));
        if *self.closed.borrow() {
            return Err(fail("session_closed", "the session has ended"));
        }
        let named = |k: &str| body[k].as_str().unwrap_or("*").to_owned();
        let job = Arc::new(Job {
            id: crate::contract::id("job_"),
            server: named("server"),
            tool: named("tool"),
            at: Instant::now(),
            cancel: watch::Sender::new(false),
            result: watch::Sender::new(None),
        });
        {
            let mut jobs = self.jobs.lock().unwrap();
            if jobs.len() >= JOBS {
                let old = jobs.iter().position(|j| j.result.borrow().is_some());
                let old = old.ok_or_else(|| fail("bad_request", "too many running calls"))?;
                jobs.remove(old);
            }
            jobs.push_back(job.clone());
        }
        let (pool, task) = (self.clone(), job.clone());
        tokio::spawn(async move {
            let mut result = pool.run(&task, &body).await;
            if *task.cancel.borrow() && (batch(&body) || result["ok"] == false) {
                // Finished parts of a batch did happen, so they stay visible.
                result = json!({"ok":true,"status":"cancelled","server":task.server,
                    "tool":task.tool,"results":result["results"],"durationMs":millis(task.at)});
            }
            task.result.send_replace(Some(result));
        });
        job.done(wait).await;
        Ok(job.view())
    }

    fn server(&self, name: &str) -> Reply<&Arc<Server>> {
        self.servers.get(name).ok_or_else(|| {
            fail("unknown_server", format!("no MCP server named {name}"))
                .hint("Run `list` to see the servers of this session.")
        })
    }
    fn job(&self, body: &Value) -> Reply<Option<Arc<Job>>> {
        let id = text(body, "job")?;
        let jobs = self.jobs.lock().unwrap();
        Ok(jobs.iter().find(|j| j.id == id).cloned())
    }

    async fn list(&self) -> Value {
        let mut rows = Vec::new();
        for server in self.servers.values() {
            let link = server.link.try_lock().map(|slot| slot.clone());
            let link = link.map(|l| l.filter(|l| l.alive()));
            let seen = server.seen.lock().unwrap();
            let status = match &link {
                Err(_) => "connecting",
                Ok(Some(_)) => "connected",
                Ok(None) if seen.error.is_some() => "error",
                Ok(None) => "idle",
            };
            let kind = match server.spec {
                Spec::Http { .. } => "http",
                Spec::Stdio { .. } => "stdio",
            };
            rows.push(json!({"name":server.name,"transport":kind,"status":status,
                "tool_count":seen.tools.as_ref().map(BTreeSet::len),"last_error":seen.error,
                "shared":false,"pid":link.ok().flatten().and_then(|l| l.pid())}));
        }
        json!({"ok":true,"servers":rows})
    }

    async fn act(self: &Arc<Self>, body: Value) -> Reply<Value> {
        let action = text(&body, "action")?;
        // What is checked below has to be what runs.
        let other = match action {
            "call" => ["calls"].iter(),
            _ if batch(&body) => ["server", "tool", "arguments"].iter(),
            _ => [].iter(),
        };
        if let Some(name) = other.into_iter().find(|name| !body[**name].is_null()) {
            return Err(fail("bad_request", format!("{action} takes no {name}")));
        }
        match action {
            "list" => Ok(self.list().await),
            "ping" | "tools" => {
                let at = Instant::now();
                let server = self.server(text(&body, "server")?)?;
                let limit = number(&body, "timeoutMs")?.map_or(QUERY, |ms| ms.min(LONGEST));
                // The limit covers a slow start and the request together.
                let tools = tokio::select! {
                    tools = self.tools(server, None, limit) => tools?,
                    _ = sleep(limit) => return Err(fail("timeout", "the server is not ready yet")
                        .hint("It may still be starting. Try again.")),
                };
                Ok(if action == "ping" {
                    json!({"ok":true,"server":server.name,"toolCount":tools.len(),
                        "durationMs":millis(at)})
                } else {
                    json!({"ok":true,"server":server.name,"tools":tools})
                })
            }
            "call" => {
                // A wrong name is the caller's mistake, not a job.
                self.server(text(&body, "server")?)?;
                text(&body, "tool")?;
                number(&body, "timeoutMs")?;
                self.submit(body).await
            }
            "batch" => match body["calls"].as_array().map(Vec::len) {
                Some(1..=BATCH) => self.submit(body).await,
                _ => Err(fail(
                    "bad_request",
                    format!("calls holds 1 to {BATCH} calls"),
                )),
            },
            "job" => {
                let wait = number(&body, "waitMs")?.unwrap_or_default();
                let job = self.job(&body)?.ok_or_else(|| {
                    fail("bad_request", "unknown job").hint("Only recent jobs are kept.")
                })?;
                job.done(wait.min(Duration::from_secs(60))).await;
                let mut view = job.view();
                view["job"] = json!(job.id);
                Ok(view)
            }
            "cancel" => {
                let Some(job) = self.job(&body)? else {
                    return Ok(json!({"ok":true,"job":body["job"],"status":"not_found"}));
                };
                job.cancel.send_replace(true);
                job.done(Duration::from_secs(5)).await;
                let status = job.view()["status"].take();
                Ok(json!({"ok":true,"job":job.id,"status":status}))
            }
            _ => Err(fail(
                "bad_request",
                "action must be list, ping, tools, call, batch, job or cancel",
            )),
        }
    }
    /// One bridge request. Every outcome is a JSON object.
    pub async fn handle(self: &Arc<Self>, body: Value) -> Value {
        let server = body["server"].as_str().map(str::to_owned);
        let result = self.act(body).await;
        result.unwrap_or_else(|e| self.failure(server.as_deref(), &e))
    }

    /// Close links nobody used for a while. The next call opens them again.
    pub async fn sweep(&self, idle: Duration) {
        for server in self.servers.values() {
            let Ok(mut slot) = server.link.try_lock() else {
                continue;
            };
            let unused = server.seen.lock().unwrap().used.elapsed() >= idle;
            if unused && server.active.load(Ordering::Acquire) == 0 {
                if let Some(link) = slot.take() {
                    link.close().await;
                }
            }
        }
    }
    pub async fn tend(&self) {
        while !*self.closed.borrow() {
            tokio::select! {
                _ = sleep(Duration::from_secs(60)) => self.sweep(IDLE).await,
                _ = raised(&self.closed) => {}
            }
        }
    }

    /// Fail what is running, then end every connection and process. Returns
    /// when that is done, at the latest after `CLOSE`.
    pub async fn close(self: &Arc<Self>) {
        self.closed.send_replace(true);
        let jobs: Vec<_> = self.jobs.lock().unwrap().iter().cloned().collect();
        let end = async {
            // A server should hear that a call was given up on a live session.
            let given_up = async {
                for job in jobs {
                    job.done(CLOSE).await;
                }
            };
            let _ = timeout(CLOSE / 4, given_up).await;
            let mut all = tokio::task::JoinSet::new();
            for server in self.servers.values().cloned() {
                for old in std::mem::take(&mut *server.old.lock().unwrap()) {
                    all.spawn(async move { old.close().await });
                }
                all.spawn(async move {
                    if let Some(link) = server.link.lock().await.take() {
                        link.close().await;
                    }
                });
            }
            all.join_all().await;
        };
        let _ = timeout(CLOSE, end).await;
    }

    fn save(&self, name: String, raw: &[u8]) -> Option<String> {
        fs::create_dir_all(&self.out).ok()?;
        let at = SystemTime::now().duration_since(SystemTime::UNIX_EPOCH);
        let file = format!("{:013}_{name}", at.ok()?.as_millis());
        let path = self.out.join(file);
        fs::write(&path, raw).ok()?;
        // Only this pool writes here, and names sort by time.
        let mut all: Vec<_> = fs::read_dir(&self.out)
            .ok()?
            .flatten()
            .map(|e| e.path())
            .collect();
        all.sort();
        for old in &all[..all.len().saturating_sub(FILES)] {
            let _ = fs::remove_file(old);
        }
        Some(path.to_string_lossy().into_owned())
    }

    /// Make a tool result fit for a terminal: binary blocks and long text go
    /// to files.
    fn shape(&self, server: &str, tool: &str, mut raw: Value) -> Value {
        let error = raw["isError"] == true;
        if error {
            // A failing server likes to echo the credentials it was given.
            raw = self.scrubbed(raw);
        }
        let safe: String = tool
            .chars()
            .map(|c| if c.is_ascii_alphanumeric() { c } else { '-' })
            .take(40)
            .collect();
        let tag = || format!("{server}_{safe}_{}", &crate::contract::id("")[..8]);
        let mut blocks = Vec::new();
        for block in raw["content"].as_array().into_iter().flatten() {
            let mut block = block.clone();
            let inner = if block["type"] == "resource" {
                &mut block["resource"]
            } else {
                &mut block
            };
            let Some(fields) = inner.as_object_mut() else {
                continue;
            };
            let data = fields.remove("data").or(fields.remove("blob"));
            if error && data.is_some() {
                // Nobody can look for credentials in there.
                fields.insert("savedTo".into(), Value::Null);
            } else if let Some(data) = data.as_ref().and_then(Value::as_str) {
                let kind = fields.get("mimeType").and_then(Value::as_str);
                let kind = kind.unwrap_or_default().to_owned();
                let kind = kind.rsplit('/').next().unwrap_or_default();
                let kind: String = kind.chars().filter(char::is_ascii_alphanumeric).collect();
                let kind = if (1..=8).contains(&kind.len()) {
                    &kind
                } else {
                    "bin"
                };
                let bytes = base64(data);
                fields.insert("bytes".into(), json!(bytes.as_ref().map(Vec::len)));
                let saved = bytes.and_then(|b| self.save(format!("{}.{kind}", tag()), &b));
                fields.insert("savedTo".into(), json!(saved));
            }
            blocks.push(block);
        }
        let mut full = json!({"content":blocks,"structuredContent":raw["structuredContent"]});
        let long = full.to_string().chars().count() > INLINE;
        let mut saved = None;
        if long {
            saved = self.save(format!("{}.json", tag()), format!("{full:#}").as_bytes());
            let mut room = INLINE - 1000;
            let mut kept = Vec::new();
            for mut block in blocks {
                let size = block.to_string().chars().count();
                if size <= room {
                    room -= size;
                    kept.push(block);
                    continue;
                }
                if let Some(text) = block["text"].as_str() {
                    let text: String = text.chars().take(room.saturating_sub(200)).collect();
                    block["text"] = json!(text);
                    kept.push(block);
                }
                break;
            }
            let note = match &saved {
                Some(path) => format!("[truncated: the full result is in {path}]"),
                None => "[truncated: the full result could not be saved]".into(),
            };
            kept.push(json!({"type":"text","text":note}));
            full["content"] = json!(kept);
            if full["structuredContent"].to_string().chars().count() > INLINE / 2 {
                full["structuredContent"] = Value::Null;
            }
        }
        json!({"ok":true,"status":"done","isError":error,"content":full["content"],
            "structuredContent":full["structuredContent"],"truncated":long,"savedTo":saved,
            "server":server,"tool":tool})
    }
}

fn batch(body: &Value) -> bool {
    body["action"] == "batch"
}
fn text<'a>(body: &'a Value, name: &str) -> Reply<&'a str> {
    let text = body[name].as_str().filter(|s| !s.trim().is_empty());
    text.ok_or_else(|| fail("bad_request", format!("{name} must be a non-empty string")))
}
fn number(body: &Value, name: &str) -> Reply<Option<Duration>> {
    match &body[name] {
        Value::Null => Ok(None),
        v => v
            .as_u64()
            .map(|ms| Some(Duration::from_millis(ms.min(3_600_000))))
            .ok_or_else(|| fail("bad_request", format!("{name} must be whole milliseconds"))),
    }
}
fn base64(text: &str) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(text.len() / 4 * 3);
    let (mut bits, mut count) = (0u32, 0);
    for b in text.bytes().filter(|b| !b.is_ascii_whitespace()) {
        let v = match b {
            b'A'..=b'Z' => b - b'A',
            b'a'..=b'z' => b - b'a' + 26,
            b'0'..=b'9' => b - b'0' + 52,
            b'+' | b'-' => 62,
            b'/' | b'_' => 63,
            b'=' => break,
            _ => return None,
        };
        bits = bits << 6 | u32::from(v);
        count += 6;
        if count >= 8 {
            count -= 8;
            out.push((bits >> count) as u8);
        }
    }
    Some(out)
}

/// A request body as the bridge accepts it.
pub fn body(raw: &[u8]) -> Option<Value> {
    let body = crate::contract::parse_object(raw).ok()?;
    let map: &Map<String, Value> = body.as_object()?;
    (map.get("v").is_none_or(|v| *v == 1)).then_some(body)
}

#[cfg(test)]
mod tests {
    use super::super::record::tests::Scratch;
    use super::*;

    #[test]
    fn a_call_cannot_bring_its_own_program() {
        let profile = json!({"mcp_servers":{"fs":{"command":"node","args":["fs.js"]}}});
        let url = |url: &str| json!({"mcp_servers":{"web":{"url":url}}});
        let both = specs(&profile, &url("https://h/mcp")).unwrap();
        assert_eq!(both.keys().collect::<Vec<_>>(), ["fs", "web"]);
        let mut strict = url("http://127.0.0.1:9/mcp");
        strict["strict_mcp_config"] = json!(true);
        assert_eq!(specs(&profile, &strict).unwrap().len(), 1);
        for bad in [
            json!({"mcp_servers":{"x":{"command":"node"}}}),
            json!({"mcp_servers":{"x":{"url":"http://h/","command":"node"}}}),
            json!({"mcp_servers":{"../x":{"url":"http://h/"}}}),
            json!({"mcp_servers":[]}),
            json!({"disabled_mcp_servers":["fs"]}),
            url("ws://h/mcp"),
            url("https://user:pass@h/mcp"),
            url("file:///c:/x"),
        ] {
            assert!(specs(&json!({}), &bad).is_err(), "{bad}");
        }
        for shell in ["cmd", "C:\\Windows\\System32\\CMD.EXE", "pwsh -c", "bash"] {
            let bad = json!({"mcp_servers":{"x":{"command":shell}}});
            assert!(specs(&bad, &json!({})).is_err(), "{shell}");
        }
    }

    fn pool(dir: &Scratch, headers: Value) -> Arc<Pool> {
        let spawn = json!({"mcp_servers":{"s":{"url":"http://127.0.0.1:9/","headers":headers}}});
        Pool::new(
            specs(&json!({}), &spawn).unwrap(),
            HashMap::new(),
            dir.0.clone(),
            dir.0.join("mcp"),
        )
    }

    #[test]
    fn long_and_binary_results_go_to_files() {
        let dir = Scratch::new();
        let pool = pool(&dir, json!({"Authorization":"Bearer sesame-1"}));
        let long = "数".repeat(INLINE);
        let raw = json!({"content":[{"type":"image","mimeType":"image/png","data":"aGk="},
            {"type":"text","text":long}]});
        let out = pool.shape("s", "../look", raw);
        assert!(out.to_string().chars().count() < INLINE + 1000);
        assert_eq!(
            (&out["truncated"], &out["isError"]),
            (&json!(true), &json!(false))
        );
        let image = out["content"][0]["savedTo"].as_str().unwrap();
        assert_eq!(fs::read(image).unwrap(), b"hi");
        let full = fs::read_to_string(out["savedTo"].as_str().unwrap()).unwrap();
        assert!(full.contains(&long) && out["content"][0].get("data").is_none());
        for n in 0..FILES + 5 {
            pool.save(format!("{n}.bin"), b"x").unwrap();
        }
        assert_eq!(fs::read_dir(&pool.out).unwrap().count(), FILES);
    }

    #[test]
    fn a_failed_call_hands_on_no_credential() {
        let dir = Scratch::new();
        let headers = json!({"Authorization":"Bearer sesame-1","x-pin":"48151623"});
        let pool = pool(&dir, headers);
        let raw = |error: bool, text: &str| {
            json!({"isError":error,"content":[{"type":"text","text":text},
                {"type":"resource","resource":{"uri":"x://sesame-1","blob":"c2VzYW1lLTE="}}],
                "structuredContent":{"sent":[{"sesame-1":{"pin":48151623}}],"n":7}})
        };
        let long = format!("{} sesame-1", "x".repeat(INLINE));
        for text in ["bad sesame-1", &long] {
            let out = pool.shape("s", "t", raw(true, text));
            let mut all = out.to_string();
            for file in fs::read_dir(&pool.out).into_iter().flatten().flatten() {
                all += &fs::read_to_string(file.path()).unwrap();
            }
            for leak in ["sesame", "48151623", "c2VzYW1l"] {
                assert!(!all.contains(leak), "{leak}");
            }
            assert_eq!(out["isError"], true);
            assert!(all.contains("[REDACTED]") && all.contains("\"n\":"));
        }
        // What a tool returns on success is its result, whatever it is.
        let out = pool.shape("s", "t", raw(false, "sesame-1"));
        assert_eq!(out["content"][0]["text"], "sesame-1");
        assert_eq!(
            out["structuredContent"]["sent"][0]["sesame-1"]["pin"],
            48151623
        );
        let e = pool.failure(None, &fail("auth", "Bearer sesame-1 refused"));
        assert_eq!(e["error"]["message"], "[REDACTED] refused");
    }

    #[test]
    fn base64_variants() {
        assert_eq!(base64("aGVs\nbG8=").unwrap(), b"hello");
        assert_eq!(base64("_-8").unwrap(), base64("/+8=").unwrap());
        assert!(base64("a*b").is_none());
    }
}
