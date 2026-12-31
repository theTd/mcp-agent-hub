use crate::{
    config::Config,
    contract::*,
    desktop::{Report, Summary},
    import,
    runtime::{
        link::{self, Pipe},
        Admission, Runtime,
    },
    store::{Filter, Signals, Store},
};
use axum::{
    extract::{DefaultBodyLimit, Path, Query, Request as HttpRequest, State},
    http::{HeaderValue, StatusCode, Uri},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
    Extension, Json, Router,
};
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs,
    future::{pending as never, poll_fn},
    io::Write,
    net::{Ipv4Addr, SocketAddrV4},
    path::{Component, PathBuf},
    pin::Pin,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc, OnceLock,
    },
    task::Poll as Ready,
    time::Duration,
};
use subtle::{ConditionallySelectable, ConstantTimeEq};
use tokio::{
    sync::{mpsc, watch, Mutex, Notify, Semaphore},
    time::{timeout_at, Instant},
};

#[derive(Clone)]
struct Hub {
    runtime: Arc<Mutex<Runtime>>,
    reader: Arc<Mutex<Store>>,
    changes: Signals,
    stopping: watch::Sender<bool>,
    requests: Arc<Semaphore>,
    waiters: Arc<Semaphore>,
    base: String,
    clients: Arc<Vec<(String, [u8; 32])>>,
    /// The desktop. It alone sees the imported history.
    owner: Arc<str>,
    data: Arc<PathBuf>,
    /// How many sessions were imported. That never changes while the Hub runs.
    imported: Arc<OnceLock<usize>>,
    assets: Option<Arc<PathBuf>>,
    restart: Arc<AtomicBool>,
    /// The desktop app started this process and takes requests.
    desktop: bool,
    /// Bytes that slow terminal clients lost. The history keeps its own count.
    dropped: Arc<AtomicU64>,
}
impl IntoResponse for Error {
    fn into_response(self) -> Response {
        let code = StatusCode::from_u16(self.0).unwrap();
        let mut response = (code, Json(self.body())).into_response();
        response.extensions_mut().insert(self);
        response
    }
}
// Queue asynchronously. Only the lock holder can enter the blocking pool.
// A WAL reader stays available while the writer inspects a terminal.
async fn run<S: Send + 'static, T: Send + 'static>(
    state: &Arc<Mutex<S>>,
    f: impl FnOnce(&mut S) -> Result<T> + Send + 'static,
) -> Result<T> {
    let mut guard = state.clone().lock_owned().await;
    tokio::task::spawn_blocking(move || f(&mut guard))
        .await
        .map_err(|_| UNAVAILABLE)?
}
async fn read<T: Send + 'static>(
    reader: &Arc<Mutex<Store>>,
    f: impl FnOnce(&Store) -> Result<T> + Send + 'static,
) -> Result<T> {
    run(reader, move |store| store.snapshot(f)).await
}

async fn pauses(State(h): State<Hub>, Extension(actor): Extension<String>) -> Result<Json<Value>> {
    let mut body = read(&h.reader, move |store| store.pauses(&actor)).await?;
    body["actor"] = json!(&*h.owner);
    body["clients"] = json!(h.clients.iter().map(|(name, _)| name).collect::<Vec<_>>());
    Ok(Json(body))
}

impl Hub {
    async fn stopped(&self) {
        let mut rx = self.stopping.subscribe();
        let stopped = *rx.borrow_and_update();
        if !stopped {
            let _ = rx.changed().await;
        }
    }
    /// Every handle in a reply gets its address.
    fn urls(&self, mut v: Value) -> Value {
        if let Some(handle) = v["wait_handle"].as_str() {
            v["wait_url"] = json!(format!("{}/api/wait/{handle}", self.base));
        }
        for list in ["members", "sessions", "results"] {
            let items = v.get_mut(list).and_then(Value::as_array_mut);
            for item in items.into_iter().flatten() {
                *item = self.urls(item.take());
            }
        }
        v
    }
    async fn command(&self, actor: String, peer: PeerAddr, c: Command) -> Result<Value> {
        match c.action.as_str() {
            "respond_to_subagents" => self.respond_all(actor, c).await,
            _ => self.submit(actor, peer, c).await,
        }
    }
    async fn submit(&self, actor: String, peer: PeerAddr, c: Command) -> Result<Value> {
        let restart = c.action == "restart";
        let port = self
            .base
            .rsplit_once(':')
            .and_then(|(_, s)| s.parse().ok())
            .unwrap_or_default();
        let peer = if matches!(c.action.as_str(), "spawn_subagent" | "spawn_subagents") {
            blocking(move || Ok(peer.and_then(|Extension(p)| crate::caller::resolve(p.0, port))))
                .await?
        } else {
            None
        };
        let cid = c.command_id.clone();
        let owner = actor.clone();
        let stop = self.stopping.clone();
        let next = run(&self.runtime, move |rt| {
            if *stop.borrow() {
                return Err(UNAVAILABLE);
            }
            match c.action.as_str() {
                "spawn_subagent" | "spawn_subagents" => rt.prepare_from(&owner, c, peer),
                _ => rt.command(&owner, c).map(Admission::Done),
            }
        })
        .await?;
        let body = match next {
            Admission::Done(body) => body,
            Admission::Review(plans, batch) => {
                let checked = tokio::select! {
                    _ = self.stopped() => return Err(UNAVAILABLE),
                    v = batch.review() => v,
                };
                let stop = self.stopping.clone();
                run(&self.runtime, move |rt| {
                    if *stop.borrow() {
                        return Err(UNAVAILABLE);
                    }
                    rt.finish(*plans, checked)
                })
                .await?
            }
        };
        if restart && body["state"] == "restarting" {
            // This reply still leaves: the listener finishes open requests.
            self.restart.store(true, Ordering::Relaxed);
            self.stopping.send_replace(true);
        }
        self.await_receipt(actor, cid, body).await
    }
    async fn await_receipt(&self, actor: String, cid: String, mut body: Value) -> Result<Value> {
        if !pending(&body) {
            return Ok(self.urls(body));
        }
        let mut signal = self
            .changes
            .listen(body["wait_handle"].as_str().ok_or(UNAVAILABLE)?);
        let end = Instant::now() + Duration::from_secs(5);
        loop {
            body = self.receipt(actor.clone(), cid.clone()).await?;
            if !pending(&body) {
                return Ok(body);
            }
            let Some(rx) = signal.as_mut() else {
                return Ok(body);
            };
            tokio::select! {
                _=self.stopped()=>return Err(UNAVAILABLE),
                result=timeout_at(end,rx.changed())=>match result{
                    Ok(Ok(()))=>{},
                    Ok(Err(_))=>signal=None,
                    // It is committed and goes on. The caller needs the handle to follow it.
                    Err(_)=>return self.receipt(actor, cid).await,
                }
            }
        }
    }
    /// Each answer is a command of its own, so a bad one stops no other and a
    /// repeated batch finds the receipts of its members.
    async fn respond_all(&self, actor: String, c: Command) -> Result<Value> {
        let members = answers(&c)?;
        let who = actor.clone();
        let mut batch = run(&self.runtime, move |rt| {
            rt.respond_batch(&who, &c, &members)
        })
        .await?;
        let mut waiting = vec![];
        for (i, item) in batch["results"]
            .as_array()
            .ok_or(UNAVAILABLE)?
            .iter()
            .enumerate()
        {
            if pending(item) {
                let id = item["command_id"].as_str().ok_or(UNAVAILABLE)?.to_owned();
                let (hub, actor, item) = (self.clone(), actor.clone(), item.clone());
                waiting.push((
                    i,
                    tokio::spawn(async move { hub.await_receipt(actor, id, item).await }),
                ));
            }
        }
        for (i, job) in waiting {
            batch["results"][i] = job.await.map_err(|_| UNAVAILABLE)??;
        }
        Ok(self.urls(batch))
    }
    /// A busy database gets another chance, but it must not hold up the stop.
    async fn report(&self, report: Report) {
        let report = Arc::new(report);
        for _ in 0..3 {
            let said = report.clone();
            if run(&self.runtime, move |rt| rt.store.report(&said))
                .await
                .is_ok()
            {
                return;
            }
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
    }
    async fn receipt(&self, owner: String, id: String) -> Result<Value> {
        let body = read(&self.reader, move |store| {
            store.receipt(&owner, &id, None)?.ok_or(UNKNOWN)
        })
        .await?;
        Ok(self.urls(body))
    }
    async fn wait_view(&self, owner: &str, handle: &str) -> Result<Value> {
        let (who, name) = (owner.to_owned(), handle.to_owned());
        let body = read(&self.reader, move |store| store.waiting(&who, &name)).await?;
        if body["state"] != "undelivered" {
            return Ok(body);
        }
        let (who, name) = (owner.to_owned(), handle.to_owned());
        run(&self.runtime, move |rt| rt.store.take_wake(&who, &name)).await
    }
    async fn wait(&self, owner: &str, handle: &str, secs: f64) -> Result<Value> {
        if !key(handle) || !(0.0..=300.0).contains(&secs) {
            return Err(INVALID);
        }
        let _permit = self.waiters.try_acquire().map_err(|_| UNAVAILABLE)?;
        let end = Instant::now() + Duration::from_secs_f64(secs);
        let (who, name) = (owner.to_owned(), handle.to_owned());
        let handles = read(&self.reader, move |store| store.members(&who, &name)).await?;
        loop {
            // Listen before reading, so no commit in between is missed.
            let mut signals = handles
                .iter()
                .filter_map(|handle| self.changes.listen(handle))
                .collect::<Vec<_>>();
            let body = self.wait_view(owner, handle).await?;
            if body["state"] != "waiting" || secs == 0.0 || signals.is_empty() {
                return Ok(self.urls(body));
            }
            tokio::select! {
                _=self.stopped()=>return Err(UNAVAILABLE),
                result=timeout_at(end,any(&mut signals))=>if result.is_err() {
                    let current = self.wait_view(owner,handle).await?;
                    return Ok(self.urls(current));
                }
            }
        }
    }
    /// Hold a reader until there is more than it knows, or its time is up.
    async fn news(&self, page: Page) -> Result<()> {
        let secs = page.timeout.unwrap_or(25.);
        if !(0.0..=300.0).contains(&secs) {
            return Err(INVALID);
        }
        let Some(after) = page.after else {
            return Ok(());
        };
        let _permit = self.waiters.try_acquire().map_err(|_| UNAVAILABLE)?;
        let mut seq = self.changes.seq.subscribe();
        tokio::select! {
            _=self.stopped()=>Err(UNAVAILABLE),
            _=tokio::time::timeout(Duration::from_secs_f64(secs),seq.wait_for(|seq| *seq>after))=>Ok(())
        }
    }
    /// The Hub's own sessions, and for the owner the imported ones after them.
    async fn sessions(&self, actor: String, page: Page, f: Filter) -> Result<Value> {
        let (limit, offset) = f.page()?;
        self.news(page).await?;
        let (who, own) = (actor.clone(), f.clone());
        // Decorate native handles only. Imported rows must match import --show verbatim.
        let native = read(&self.reader, move |store| store.sessions(&who, &own)).await?;
        let mut body = self.urls(native);
        if *actor == *self.owner {
            let (data, all) = (self.data.clone(), self.imported.clone());
            let own = body["total"].as_u64().unwrap_or(0) as usize;
            let rows = body["sessions"].as_array_mut().ok_or(UNAVAILABLE)?;
            let (skip, take) = (offset.saturating_sub(own), limit - rows.len());
            let (old, count) = blocking(move || history(&data, &f, &all, skip, take)).await?;
            rows.extend(old);
            body["total"] = json!(own + count);
        }
        Ok(body)
    }
}
/// The imported sessions that a filter lets through, newest first, and how many
/// there are. A plain list reads its own page only.
fn history(
    data: &std::path::Path,
    f: &Filter,
    all: &OnceLock<usize>,
    skip: usize,
    take: usize,
) -> std::result::Result<(Vec<Value>, usize), String> {
    const PART: usize = 200;
    let plain = Filter {
        limit: f.limit,
        offset: f.offset,
        archived: f.archived,
        ..Default::default()
    } == *f;
    if f.archived == Some(false) {
        return Ok((vec![], 0));
    }
    if let (true, Some(&count)) = (plain, all.get()) {
        let mut rows = vec![];
        let end = skip.saturating_add(take).min(count);
        for at in (skip..end).step_by(PART) {
            rows.extend(import::list(data, at, PART.min(end - at))?);
        }
        return Ok((rows, count));
    }
    let part = f.q.as_deref().map(str::to_lowercase);
    let wanted = |v: &Value| {
        let is = |name: &str, id: &Option<String>| id.as_ref().is_none_or(|id| v[name] == **id);
        let has = |text: &String| {
            let said = |name: &str| {
                v[name]
                    .as_str()
                    .is_some_and(|s| s.to_lowercase().contains(text))
            };
            said("title") || said("task")
        };
        let at = |name: &str| v[name].as_i64().unwrap_or(0);
        is("agent_type", &f.agent_type)
            && is("session_id", &f.session_id)
            && part.as_ref().is_none_or(has)
            && f.since
                .is_none_or(|since| at("ended_at_ms").max(at("created_at_ms")) >= since)
            && f.until.is_none_or(|until| at("created_at_ms") <= until)
    };
    let (mut found, mut count) = (vec![], 0);
    for page in (0..).step_by(PART) {
        let rows = import::list(data, page, PART)?;
        let last = rows.len() < PART;
        for row in rows.into_iter().filter(wanted) {
            if count >= skip && found.len() < take {
                found.push(row);
            }
            count += 1;
        }
        if last {
            break;
        }
    }
    if plain {
        let _ = all.set(count);
    }
    Ok((found, count))
}
/// Resolves once any of them has changed. Without a sender it never does.
async fn any(signals: &mut [watch::Receiver<i64>]) {
    let mut waits = signals
        .iter_mut()
        .map(|rx| {
            Box::pin(rx.changed()) as Pin<Box<dyn std::future::Future<Output = _> + Send + '_>>
        })
        .collect::<Vec<_>>();
    if waits.is_empty() {
        return never().await;
    }
    poll_fn(|cx| {
        match waits
            .iter_mut()
            .any(|wait| wait.as_mut().poll(cx).is_ready())
        {
            true => Ready::Ready(()),
            false => Ready::Pending,
        }
    })
    .await
}
const ANSWERS: usize = 50;
pub(crate) fn answers(c: &Command) -> Result<Vec<Command>> {
    c.validate()?;
    let answers = c.payload["answers"].as_array().ok_or(INVALID)?;
    let last = format!("{}.{ANSWERS}", c.command_id);
    if !c.target.is_null()
        || c.payload.as_object().map(|o| o.len()) != Some(1)
        || !(1..=ANSWERS).contains(&answers.len())
        || !key(&last)
    {
        return Err(INVALID);
    }
    let mut running = vec![];
    for (i, answer) in answers.iter().enumerate() {
        let mut payload = answer.clone();
        let mut take = |name: &str| payload.as_object_mut().and_then(|m| m.remove(name));
        let target = json!({"session_id":take("session_id"),"request_id":take("request_id")});
        let member = Command {
            v: 1,
            command_id: format!("{}.{i}", c.command_id),
            action: "respond_to_subagent".into(),
            target,
            payload,
        };
        running.push(member);
    }
    Ok(running)
}
const GATHER: Duration = Duration::from_millis(15);
/// The import keeps its own read-only database.
async fn blocking<T: Send + 'static>(
    f: impl FnOnce() -> std::result::Result<T, String> + Send + 'static,
) -> Result<T> {
    tokio::task::spawn_blocking(f)
        .await
        .map_err(|_| UNAVAILABLE)?
        .map_err(|_| UNAVAILABLE)
}
fn pending(body: &Value) -> bool {
    body["checking_draft"] == true
        || matches!(body["state"].as_str(), Some("starting" | "closing"))
        || (body["state"] == "unconfirmed"
            && body["archived"] != true
            && body["status"] == "running")
}
async fn guard(State(hub): State<Hub>, mut req: HttpRequest, next: Next) -> Response {
    let Ok(_permit) = hub.requests.try_acquire() else {
        return UNAVAILABLE.into_response();
    };
    if *hub.stopping.borrow() {
        return UNAVAILABLE.into_response();
    }
    let headers = req.headers();
    let forbidden = headers.get_all("host").iter().count() != 1
        || headers.get_all("origin").iter().count() > 1
        || headers["host"].as_bytes() != &hub.base.as_bytes()["http://".len()..]
        || headers
            .get_all("origin")
            .iter()
            .any(|v| v.as_bytes() != hub.base.as_bytes())
        || headers
            .keys()
            .any(|k| k == "forwarded" || k.as_str().starts_with("x-forwarded-"));
    // The page itself is public. Its bearer comes from the desktop.
    let page = req.uri().path();
    let public = hub.assets.is_some() && (page == "/" || page.starts_with("/static/"));
    let token = headers
        .get("authorization")
        .and_then(|h| h.to_str().ok())
        .and_then(|s| s.strip_prefix("Bearer "));
    let presented: [u8; 32] = Sha256::digest(token.unwrap_or_default()).into();
    let mut selected = u64::MAX;
    for (i, (_, expected)) in hub.clients.iter().enumerate() {
        selected.conditional_assign(&(i as u64), expected.ct_eq(&presented));
    }
    let mut response = if forbidden {
        Error(403, "forbidden").into_response()
    } else if public {
        next.run(req).await
    } else if headers.get_all("authorization").iter().count() != 1 || selected == u64::MAX {
        Error(401, "unauthorized").into_response()
    } else {
        req.extensions_mut()
            .insert(hub.clients[selected as usize].0.clone());
        next.run(req).await
    };
    // The extractors refuse a malformed query, path or size in their own words.
    if response.extensions().get::<Error>().is_none() {
        if response.status() == StatusCode::PAYLOAD_TOO_LARGE {
            response = Error(413, "payload_too_large").into_response();
        } else if response.status() == StatusCode::BAD_REQUEST {
            response = INVALID.into_response();
        }
    }
    for (name, value) in [
        ("cache-control", "no-store"),
        ("x-content-type-options", "nosniff"),
    ] {
        response
            .headers_mut()
            .insert(name, HeaderValue::from_static(value));
    }
    response
}
/// The console. Only plain files below the configured directory are served.
async fn asset(State(h): State<Hub>, uri: Uri) -> Response {
    let name = match uri.path() {
        "/" => "index.html",
        path => path.trim_start_matches("/static/"),
    };
    let path = std::path::Path::new(name);
    let plain = path.components().all(|c| matches!(c, Component::Normal(_)))
        && !name.contains(['\\', ':', '%']);
    let kind = match path.extension().and_then(|e| e.to_str()) {
        Some("html") => "text/html; charset=utf-8",
        Some("js" | "mjs") => "text/javascript; charset=utf-8",
        Some("css") => "text/css; charset=utf-8",
        Some("json" | "map") => "application/json",
        Some("svg") => "image/svg+xml",
        Some("png") => "image/png",
        Some("ico") => "image/x-icon",
        Some("woff2") => "font/woff2",
        _ => return UNKNOWN.into_response(),
    };
    let Some(root) = h.assets.filter(|_| plain) else {
        return UNKNOWN.into_response();
    };
    // A link inside the directory must not lead out of it.
    let read = async {
        let real = tokio::fs::canonicalize(root.join(path)).await.ok()?;
        real.starts_with(&*root).then_some(())?;
        tokio::fs::read(real).await.ok()
    };
    match read.await {
        Some(body) => ([("content-type", kind)], body).into_response(),
        None => UNKNOWN.into_response(),
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Poll {
    timeout: Option<f64>,
    #[serde(default)]
    peek: bool,
}
async fn wait(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Path(handle): Path<String>,
    Query(q): Query<Poll>,
) -> Result<Json<Value>> {
    if q.peek {
        if q.timeout != Some(0.) || !key(&handle) {
            return Err(INVALID);
        }
        let state = read(&h.reader, move |store| store.wait(&actor, &handle)).await?;
        return Ok(Json(h.urls(state)));
    }
    h.wait(&actor, &handle, q.timeout.unwrap_or(25.))
        .await
        .map(Json)
}
async fn receipt(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    h.receipt(actor, id).await.map(Json)
}
async fn archive(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    if id.starts_with("legacy_") && *actor == *h.owner {
        let old = blocking(move || import::detail(&h.data, &id)).await?;
        return old.map(Json).ok_or(UNKNOWN);
    }
    read(&h.reader, move |store| store.archive(&actor, &id))
        .await
        .map(Json)
}
/// Split what belongs to the poll from what selects the rows.
#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct Page {
    after: Option<i64>,
    timeout: Option<f64>,
}
async fn sessions(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Query(mut q): Query<BTreeMap<String, String>>,
) -> Result<Json<Value>> {
    let page = Page {
        after: number(q.remove("after"))?,
        timeout: number(q.remove("timeout"))?,
    };
    h.sessions(actor, page, filter(q)?).await.map(Json)
}
async fn summary(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Query(page): Query<Page>,
) -> Result<Json<Summary>> {
    if *actor != *h.owner {
        return Err(Error(403, "owner_only"));
    }
    h.news(page).await?;
    read(&h.reader, |store| store.summary()).await.map(Json)
}
async fn health(State(h): State<Hub>, Extension(actor): Extension<String>) -> Json<Value> {
    let mut body = json!({"ok":true,"v":1});
    if *actor == *h.owner {
        body["socket_dropped_bytes"] = json!(h.dropped.load(Ordering::Relaxed));
        if h.desktop {
            body["desktop"] = json!(true);
        }
    }
    Json(body)
}
fn number<T: std::str::FromStr>(raw: Option<String>) -> Result<Option<T>> {
    raw.map(|raw| raw.parse().map_err(|_| INVALID)).transpose()
}
fn filter(mut q: BTreeMap<String, String>) -> Result<Filter> {
    let f = Filter {
        limit: number(q.remove("limit"))?,
        offset: number(q.remove("offset"))?,
        archived: number(q.remove("archived"))?,
        agent_type: q.remove("agent_type"),
        q: q.remove("q"),
        since: number(q.remove("since"))?,
        until: number(q.remove("until"))?,
        session_id: q.remove("session_id"),
    };
    if q.is_empty() {
        Ok(f)
    } else {
        Err(INVALID)
    }
}
async fn decisions(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Query(q): Query<BTreeMap<String, String>>,
) -> Result<Json<Value>> {
    let f = filter(q)?;
    if f.archived.is_some() || f.q.is_some() {
        return Err(INVALID);
    }
    read(&h.reader, move |store| store.decisions(&actor, &f))
        .await
        .map(Json)
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Trace {
    after: Option<i64>,
    limit: Option<usize>,
}
async fn events(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Path(id): Path<String>,
    Query(q): Query<Trace>,
) -> Result<Json<Value>> {
    let limit = q.limit.unwrap_or(200);
    if !(1..=1000).contains(&limit) {
        return Err(INVALID);
    }
    let events = read(&h.reader, move |store| {
        store.events(&actor, &id, q.after.unwrap_or(0), limit)
    });
    Ok(Json(json!({"v":1,"events":events.await?})))
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Place {
    cwd: Option<String>,
    refresh: Option<u8>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ProfilesQuery {
    cwd: Option<String>,
    view: Option<String>,
}
async fn profiles(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Query(q): Query<Place>,
) -> Result<Json<Value>> {
    if q.refresh.unwrap_or_default() > 1 {
        return Err(INVALID);
    }
    catalog_view(&h, actor, q.cwd, q.refresh == Some(1))
        .await
        .map(Json)
}
async fn rescan(State(h): State<Hub>, Extension(actor): Extension<String>) -> Result<Json<Value>> {
    catalog_view(&h, actor, None, true).await.map(Json)
}
async fn catalog_view(h: &Hub, actor: String, cwd: Option<String>, refresh: bool) -> Result<Value> {
    if refresh {
        let owner = actor.clone();
        let profiles = run(&h.runtime, move |rt| rt.scan_targets(&owner)).await?;
        blocking(move || {
            crate::discovery::refresh(profiles);
            Ok(())
        })
        .await?;
    }
    run(&h.runtime, move |rt| rt.profiles(&actor, cwd.as_deref())).await
}
async fn settings(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
) -> Result<Json<Value>> {
    run(&h.runtime, move |rt| rt.settings(&actor))
        .await
        .map(Json)
}
async fn screen(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    run(&h.runtime, move |rt| rt.screen(&actor, &id))
        .await
        .map(Json)
}
async fn critic(State(h): State<Hub>, Extension(actor): Extension<String>) -> Result<Json<Value>> {
    run(&h.runtime, move |rt| rt.gate.settings(&actor))
        .await
        .map(Json)
}
async fn enable(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    body: axum::body::Bytes,
) -> Result<Json<Value>> {
    let v = parse_object(&body)?;
    let enabled = v["enabled"].as_bool().ok_or(INVALID)?;
    if v != json!({"enabled":enabled}) {
        return Err(INVALID);
    }
    run(&h.runtime, move |rt| {
        rt.store.enable(&mut rt.gate, &actor, enabled)
    })
    .await
    .map(Json)
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Recent {
    limit: Option<usize>,
    window_hours: Option<i64>,
}
async fn recent(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Query(q): Query<Recent>,
) -> Result<Json<Value>> {
    read(&h.reader, move |s| {
        s.recent_reviews(&actor, q.limit.unwrap_or(50), q.window_hours.unwrap_or(168))
    })
    .await
    .map(Json)
}
async fn ack_restart(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    body: axum::body::Bytes,
) -> Result<StatusCode> {
    let body = parse_object(&body)?;
    let id = body["restart_id"].as_str().ok_or(INVALID)?.to_owned();
    if body != json!({"restart_id":id}) {
        return Err(INVALID);
    }
    run(&h.runtime, move |rt| rt.store.ack_restart(&actor, &id)).await?;
    Ok(StatusCode::NO_CONTENT)
}
async fn reviewer_probe(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    body: axum::body::Bytes,
) -> Result<Json<Value>> {
    if !body.is_empty() && parse_object(&body)? != json!({}) {
        return Err(INVALID);
    }
    let (backend, mut v) = run(&h.runtime, move |rt| rt.reviewer_probe(&actor)).await?;
    if let Some(b) = backend {
        let start = std::time::Instant::now();
        let result = b.probe().await;
        v["latency_ms"] = json!(start.elapsed().as_millis());
        v["ok"] = result["ok"].clone();
        v["error_code"] = result["reason_code"].clone();
        v["detail"] = result["reason_code"].clone();
    }
    Ok(Json(v))
}
async fn probe(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    body: axum::body::Bytes,
) -> Result<Json<Value>> {
    if !body.is_empty() && parse_object(&body)? != json!({}) {
        return Err(INVALID);
    }
    let backend = run(&h.runtime, move |rt| rt.gate.probe(&actor)).await?;
    Ok(Json(backend.probe().await))
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Turn {
    turn_id: String,
}
async fn routing_review(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Path(id): Path<String>,
    Query(turn): Query<Turn>,
) -> Result<Json<Option<Value>>> {
    read(&h.reader, move |store| {
        store.review(&actor, &id, &turn.turn_id)
    })
    .await
    .map(Json)
}

async fn transcript(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    read(&h.reader, move |store| {
        Ok(store.session(&actor, &id)?.transcript())
    })
    .await
    .map(Json)
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct FeedQuery {
    limit: Option<usize>,
    since: Option<String>,
}
async fn feed(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Path(id): Path<String>,
    Query(q): Query<FeedQuery>,
) -> Result<Json<Value>> {
    let limit = q.limit.unwrap_or(crate::insights::feed::FEED_DEFAULT_LIMIT);
    if !(crate::insights::feed::FEED_MIN_LIMIT..=crate::insights::feed::FEED_MAX_LIMIT)
        .contains(&limit)
    {
        return Err(INVALID);
    }
    let since = q.since.filter(|s| !s.is_empty());
    if id.starts_with("legacy_") && *actor == *h.owner {
        let data = h.data.clone();
        let old = blocking(move || import::detail(&data, &id))
            .await?
            .ok_or(UNKNOWN)?;
        return Ok(Json(crate::insights::feed::build_legacy_feed(
            &old,
            limit,
            since.as_deref(),
        )));
    }
    read(&h.reader, move |store| {
        store.feed(&actor, &id, limit, since.as_deref())
    })
    .await
    .map(Json)
}

async fn git(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    let (who, sid) = (actor.clone(), id.clone());
    let (binding, dir) = run(&h.runtime, move |rt| rt.checkout(&who, &sid)).await?;
    let cwd = dir.clone();
    let value = tokio::time::timeout(
        Duration::from_millis(2500),
        tokio::task::spawn_blocking(move || crate::insights::git(&cwd)),
    )
    .await
    .ok()
    .and_then(|r| r.ok())
    .unwrap_or_else(|| json!({"ok":false,"status":"unknown","changed_files":null}));
    if run(&h.runtime, move |rt| rt.checkout(&actor, &id)).await? != (binding, dir) {
        return Err(STALE);
    }
    Ok(Json(value))
}
async fn approvals(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    read(&h.reader, move |store| store.approvals(&actor, &id))
        .await
        .map(Json)
}
async fn ticket(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    let origin = h.base.clone();
    run(&h.runtime, move |rt| rt.terminal(&actor, &id, &origin))
        .await
        .map(Json)
}
type PeerAddr = Option<Extension<axum::extract::ConnectInfo<std::net::SocketAddr>>>;
async fn command(
    State(h): State<Hub>,
    peer: PeerAddr,
    Extension(actor): Extension<String>,
    body: axum::body::Bytes,
) -> Result<Response> {
    let value = h
        .command(
            actor,
            peer,
            serde_json::from_value(parse_object(&body)?).map_err(|_| INVALID)?,
        )
        .await?;
    let status = if value["error"] == "routing_audit_rejected" {
        StatusCode::CONFLICT
    } else {
        StatusCode::OK
    };
    Ok((status, Json(value)).into_response())
}
#[cfg(test)]
#[test]
fn list_schema_accepts_an_exact_session_filter() {
    let schema = catalog();
    let list = schema["tools"]
        .as_array()
        .unwrap()
        .iter()
        .find(|entry| entry["name"] == "list_subagents")
        .unwrap();
    assert_eq!(
        list["inputSchema"]["properties"]["session_id"]["type"],
        "string"
    );
    let profiles = schema["tools"]
        .as_array()
        .unwrap()
        .iter()
        .find(|entry| entry["name"] == "list_agent_profiles")
        .unwrap();
    assert_eq!(
        profiles["inputSchema"]["properties"]["view"]["enum"],
        json!(["compact", "full"])
    );
    assert!(GUIDE.contains("idle timeout") && GUIDE.contains("60m"));
    let spawn = schema["tools"]
        .as_array()
        .unwrap()
        .iter()
        .find(|entry| entry["name"] == "spawn_subagent")
        .unwrap();
    let mode = spawn["inputSchema"]["properties"]["approval_mode"]["description"]
        .as_str()
        .unwrap();
    assert!(
        mode.contains("Kimi")
            && mode.contains("AGY")
            && mode.contains("allow")
            && mode.contains("bypass_not_allowed")
    );
    let spawn_desc = spawn["description"].as_str().unwrap();
    assert!(
        spawn_desc.contains("WARNING")
            && spawn_desc.contains("HIGH_RISK")
            && spawn_desc.contains("review_token")
            && spawn_desc.contains("routing_override_reason")
    );
    let batch = schema["tools"]
        .as_array()
        .unwrap()
        .iter()
        .find(|entry| entry["name"] == "spawn_subagents")
        .unwrap();
    let batch_desc = batch["description"].as_str().unwrap();
    assert!(
        batch_desc.contains("WARNING")
            && batch_desc.contains("HIGH_RISK")
            && batch_desc.contains("review_token")
            && batch_desc.contains("routing_override_reason")
    );
    let token_desc = spawn["inputSchema"]["properties"]["review_token"]["description"]
        .as_str()
        .unwrap();
    let reason_desc = spawn["inputSchema"]["properties"]["routing_override_reason"]["description"]
        .as_str()
        .unwrap();
    assert!(token_desc.contains("WARNING") && token_desc.contains("HIGH_RISK"));
    assert!(reason_desc.contains("WARNING") && reason_desc.contains("HIGH_RISK"));
    assert!(GUIDE.contains("WARNING") && GUIDE.contains("HIGH_RISK"));
}

fn catalog() -> Value {
    let text = json!({"type":"string"});
    let number = json!({"type":"number"});
    let flag = json!({"type":"boolean"});
    let texts = json!({"type":"array","items":text});
    let mode = json!({"type":"string","enum":["all","any"]});
    let sid = json!({"session_id":text});
    let named = json!({"command_id":text,"session_id":text});
    let close = json!({"command_id":text,"session_id":text,"wait_handle":text});
    let say = json!({"command_id":text,"session_id":text,"text":text});
    let task = json!({"agent_type":text,"task":text,"title":text,"leaf_worker":flag,"cwd":text,"model":text,
        "brief_markdown":text,
        "routing_reason":{"type":"string",
            "description":"Optional rationale for choosing this profile/model, evaluated by the pre-launch routing critic."},
        "user_directive":{"type":"string",
            "description":"Optional explicit user instruction about model, profile, or routing (for example a user-specified model or review exemption), evaluated by the pre-launch routing critic."},
        "review_token":{"type":"string",
            "description":"One-use override token from rejected_specs[i].review_token on a routing_audit_rejected response (valid for both WARNING and HIGH_RISK). Pair with routing_override_reason, a new command_id, and the exact same specification."},
        "routing_override_reason":{"type":"string",
            "description":"Concrete single-line justification when overriding a WARNING or HIGH_RISK routing_audit_rejected decision with review_token (placeholder values like 'ok', 'none', 'test' are rejected)."},
        "thinking_level":text,"approval_mode":{"type":"string","enum":["ask","auto","bypass"],
            "description":"Defaults to bypass when profile bypass_approvals is true, otherwise auto (native auto on Claude and Codex; ask on other engines). Bypass requires profile permission (403 bypass_not_allowed). In ask mode, Kimi and AGY user allow rules and routine auto-approved actions can skip Hub cards."},
        "approval_reviewer":{"type":"boolean",
            "description":"Optional. Omit or pass null to inherit approval.review.default_enabled; pass false to explicitly opt out (distinct from omission for command_id replay)."},
        "auto_approve_once_prefixes":texts,"extra_roots":texts,
        "env":{"type":"object","additionalProperties":text},"extra_args":texts,
        "approval_reviewer_notes":text,"approval_reviewer_max_auto_approvals":{"type":"integer","minimum":0,"maximum":1000},
        "mcp_servers":{"type":"object","additionalProperties":{"type":"object","additionalProperties":false,
            "properties":{"url":text,"headers":{"type":"object","additionalProperties":text},"command":text,"args":texts,"env":{"type":"object","additionalProperties":text}},"oneOf":[{"required":["url"]},{"required":["command"]}]}},
        "disabled_mcp_servers":texts,"strict_mcp_config":flag,
        "compaction_threshold":{"type":"object","additionalProperties":false,"required":["unit","value"],
            "properties":{"unit":{"type":"string","enum":["percent","tokens"]},"value":{"type":"integer","minimum":1}}}});
    let answer = json!({"session_id":text,"request_id":text,"decision":text,"option_index":number,
        "answer":text,"custom_input":text,"text":text,"deny_reason":text,"approval_principle":text,
        "principle_one_off":flag,"principle_group_scope":flag});
    let object = |properties: &Value, required: &[&str]| json!({"type":"object","properties":properties,"additionalProperties":false,"required":required});
    let list = |items: Value| json!({"type":"array","minItems":1,"items":items});
    let with = |fields: &Value| {
        let mut fields = fields.clone();
        fields["command_id"] = text.clone();
        fields
    };
    let tool = |name: &str, description: &str, properties: Value, required: &[&str]| json!({"name":name,"description":description,"inputSchema":object(&properties,required)});
    let spawn = ["agent_type", "leaf_worker"];
    let reply = ["session_id", "request_id"];
    json!({"tools":[
        tool("discover_agent_models_and_thinking_levels","Read available model details and thinking levels.",json!({"refresh":flag,"cwd":text}),&[]),
        tool("list_agent_profiles","List active profiles with their models, load and the routing guide for work in cwd (compact by default; pass view=\"full\" for disabled profiles and full concurrency config). Read it before you choose a profile.",json!({"cwd":text,"view":{"type":"string","enum":["compact","full"]}}),&[]),
        tool("list_subagents","List your sessions, open ones first. q finds text in the title or task, since and until take Unix milliseconds.",
            json!({"limit":number,"offset":number,"archived":flag,"agent_type":text,"session_id":text,"q":text,"since":number,"until":number}),&[]),
        tool("spawn_subagent","Start one worker with task or brief_markdown. On routing_audit_rejected (both WARNING and HIGH_RISK can be overridden), either reroute with a new command_id (without review_token), or keep the exact same specification with a new command_id, rejected_specs[0].review_token, and a concrete routing_override_reason. Reuse command_id only for identical retries.",
            with(&task),&["command_id","agent_type","leaf_worker"]),
        tool("spawn_subagents","Start up to 32 workers and get one wait handle for all of them. On routing_audit_rejected (both WARNING and HIGH_RISK can be overridden), resubmit with a new command_id after rerouting flagged tasks or attaching each flagged task's review_token and concrete routing_override_reason without modifying its specification; unchanged passing tasks are cached for 5 minutes.",
            json!({"command_id":text,"tasks":list(object(&task,&spawn)),"mode":mode}),&["command_id","tasks"]),
        tool("create_wait_group","Combine wait handles. An open approval of any member always comes first.",
            json!({"command_id":text,"handles":list(text.clone()),"mode":mode}),&["command_id","handles"]),
        tool("wait_for_hub","Wait on a returned handle",json!({"wait_handle":text,"timeout_seconds":number}),&["wait_handle"]),
        tool("respond_to_subagent","Answer one pending request by decision, option_index (from 1), answer or custom_input. A denial needs deny_reason. The audit records it. Check feedback for delivery and do not resend an answer if feedback is failed or unconfirmed. approve_session only if the request offers it.",
            with(&answer),&["command_id","session_id","request_id"]),
        tool("respond_to_subagents","Answer up to 50 pending requests, each on its own",
            json!({"command_id":text,"answers":list(object(&answer,&reply))}),&["command_id","answers"]),
        tool("configure_approvals","Change what is answered without you in one session: rules, prefixes, the reviewer, or revoke principles",
            json!({"command_id":text,"session_id":text,"approval_reviewer":flag,"gate_mode":text,
                "rules":{"type":"array","items":{"type":"object"}},"auto_approve_once_prefixes":texts,
                "revoke_principles":texts}),&["command_id","session_id"]),
        tool("send_to_subagent","Give a live worker its next message. It runs after the current turn unless intent is interject.",{let mut send=say.clone();send["intent"]=json!({"type":"string","enum":["interject","queue"]});send},&["command_id","session_id","text"]),
        tool("resume_subagent","Continue the conversation of a worker, also after it was closed",say,&["command_id","session_id","text"]),
        tool("interrupt_subagent","Stop the current turn and keep the worker",named.clone(),&["command_id","session_id"]),
        tool("cancel_queue","Cancel a start or messages that have not begun",named,&["command_id","session_id"]),
        tool("summarize_subagent_transcript","Summarize the current turn and its recorded tool calls. Use wait to verify completion.",sid.clone(),&["session_id"]),
        tool("get_subagent_status_and_trace","Read status and current turn evidence.",sid.clone(),&["session_id"]),
        tool("read_subagent_screen","Inspect terminal output",sid.clone(),&["session_id"]),
        tool("get_subagent_final_response","Read a live or historical result",sid,&["session_id"]),
        tool("collect_and_terminate","Collect a settled worker and close it",close.clone(),&["command_id"]),
        tool("terminate_subagent","Terminate and archive a worker",close,&["command_id"])
    ]})
}
async fn call(h: &Hub, actor: String, peer: PeerAddr, params: &Value) -> Result<Value> {
    let name = params["name"].as_str().ok_or(INVALID)?;
    let mut args = params.get("arguments").cloned().unwrap_or(json!({}));
    let schema = catalog();
    let tools = schema["tools"].as_array().unwrap();
    let input = &tools.iter().find(|v| v["name"] == name).ok_or(INVALID)?["inputSchema"];
    let obj = args.as_object_mut().ok_or(INVALID)?;
    if obj.keys().any(|k| input["properties"].get(k).is_none())
        || input["required"]
            .as_array()
            .unwrap()
            .iter()
            .any(|k| !obj.contains_key(k.as_str().unwrap()))
    {
        return Err(INVALID);
    }
    match name {
        "discover_agent_models_and_thinking_levels" => {
            let refresh = args
                .get("refresh")
                .map(|v| v.as_bool().ok_or(INVALID))
                .transpose()?
                .unwrap_or(false);
            let cwd = args
                .get("cwd")
                .map(|v| v.as_str().map(String::from).ok_or(INVALID))
                .transpose()?;
            let mut body = catalog_view(h, actor, cwd, refresh).await?;
            for row in body["profiles"].as_array_mut().into_iter().flatten() {
                row.as_object_mut().ok_or(UNAVAILABLE)?.retain(|k, _| {
                    matches!(
                        k.as_str(),
                        "id" | "enabled"
                            | "engine"
                            | "model_details"
                            | "thinking_levels"
                            | "model"
                            | "models"
                    )
                });
            }
            Ok(body)
        }
        "list_agent_profiles" => {
            let q: ProfilesQuery = serde_json::from_value(args).map_err(|_| INVALID)?;
            let full = match q.view.as_deref() {
                None | Some("compact") => false,
                Some("full") => true,
                Some(_) => return Err(INVALID),
            };
            run(&h.runtime, move |rt| {
                if full {
                    rt.profiles(&actor, q.cwd.as_deref())
                } else {
                    rt.profiles_compact(&actor, q.cwd.as_deref())
                }
            })
            .await
        }
        "list_subagents" => {
            let q = serde_json::from_value(args).map_err(|_| INVALID)?;
            h.sessions(actor, Page::default(), q).await
        }
        "wait_for_hub" => {
            h.wait(
                &actor,
                args["wait_handle"].as_str().ok_or(INVALID)?,
                match args.get("timeout_seconds") {
                    None => 25.,
                    Some(v) => v.as_f64().ok_or(INVALID)?,
                },
            )
            .await
        }
        "summarize_subagent_transcript" | "get_subagent_status_and_trace" => {
            let sid = args["session_id"].as_str().ok_or(INVALID)?.to_owned();
            let summary = name == "summarize_subagent_transcript";
            read(&h.reader, move |store| {
                let s = store.session(&actor, &sid)?;
                if summary {
                    return Ok(s.transcript());
                }
                let mut v = store.show(&s)?;
                v["trace"] = s.transcript();
                Ok(v)
            })
            .await
        }
        "get_subagent_final_response" | "read_subagent_screen" => {
            let sid = args["session_id"].as_str().ok_or(INVALID)?.to_owned();
            let screen = name == "read_subagent_screen";
            if screen {
                run(&h.runtime, move |rt| rt.screen(&actor, &sid)).await
            } else {
                read(&h.reader, move |store| {
                    store.show(&store.session(&actor, &sid)?)
                })
                .await
            }
        }
        _ => {
            let command_id = obj
                .remove("command_id")
                .and_then(|v| v.as_str().map(String::from))
                .ok_or(INVALID)?;
            let mut target = Value::Null;
            for k in ["session_id", "request_id", "wait_handle"] {
                if let Some(v) = obj.remove(k) {
                    target[k] = v;
                }
            }
            h.command(
                actor,
                peer,
                Command {
                    v: 1,
                    command_id,
                    action: name.into(),
                    target,
                    payload: args,
                },
            )
            .await
        }
    }
}
/// What a parent has to know before it hands out work.
const GUIDE: &str = include_str!("cli/parent_guide.md");
// Stateless Streamable HTTP. JSON replies, no unsolicited server-to-client stream.
async fn mcp(
    State(h): State<Hub>,
    peer: PeerAddr,
    Extension(actor): Extension<String>,
    body: axum::body::Bytes,
) -> Response {
    let req: Value =
        match parse_object(&body) {
            Ok(v) => v,
            Err(_) => return Json(
                json!({"jsonrpc":"2.0","id":null,"error":{"code":-32700,"message":"Parse error"}}),
            )
            .into_response(),
        };
    let id = &req["id"];
    let rpc_error = |code: i32, msg: &str| {
        Json(json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":msg}})).into_response()
    };
    let Some(method) = req["method"].as_str() else {
        return rpc_error(-32600, "Invalid Request");
    };
    if req["jsonrpc"] != "2.0" {
        return rpc_error(-32600, "Invalid Request");
    }
    if req.get("id").is_none() {
        return StatusCode::ACCEPTED.into_response();
    }
    let params = &req["params"];
    let result = match method {
        "initialize" => {
            let version = params["protocolVersion"]
                .as_str()
                .filter(|v| matches!(*v, "2025-03-26" | "2025-06-18" | "2025-11-25"))
                .unwrap_or("2025-11-25");
            json!({"protocolVersion":version,"capabilities":{"tools":{}},"instructions":GUIDE,
                "serverInfo":{"name":"agent-hub","version":env!("CARGO_PKG_VERSION")}})
        }
        "ping" => json!({}),
        "tools/list" => catalog(),
        "tools/call" => {
            let value = call(&h, actor, peer, params).await;
            let failed = value
                .as_ref()
                .map_or(true, |data| data["error"] == "routing_audit_rejected");
            let data = value.unwrap_or_else(Error::body);
            json!({"isError":failed,"content":[{"type":"text","text":data.to_string()}],"structuredContent":data})
        }
        _ => return rpc_error(-32601, "Method not found"),
    };
    Json(json!({"jsonrpc":"2.0","id":id,"result":result})).into_response()
}

const USAGE: &str = "hub serve --listen 127.0.0.1:0 --profile FILE --data-dir DIR [--assets DIR] [--supervised] [--shutdown-on-stdin-close] [--desktop]";
struct Options {
    addr: SocketAddrV4,
    profile: PathBuf,
    data: PathBuf,
    assets: Option<PathBuf>,
    supervised: bool,
    /// The supervisor holds stdin open for as long as it lives.
    tied: bool,
    /// That supervisor is the desktop app, and stdin and stdout are its pipe.
    desktop: bool,
}
impl Options {
    fn parse(args: &[String]) -> Option<Self> {
        let (mut supervised, mut tied, mut desktop) = (false, false, false);
        let (mut addr, mut paths) = (None, [None, None, None]);
        let mut args = args.iter();
        while let Some(option) = args.next() {
            let slot = match option.as_str() {
                "--supervised" if !supervised => {
                    supervised = true;
                    continue;
                }
                "--shutdown-on-stdin-close" if !tied => {
                    tied = true;
                    continue;
                }
                "--desktop" if !desktop => {
                    desktop = true;
                    continue;
                }
                "--listen" if addr.is_none() => {
                    addr = Some(args.next()?.parse::<SocketAddrV4>().ok()?);
                    continue;
                }
                "--profile" => 0,
                "--data-dir" => 1,
                "--assets" => 2,
                _ => return None,
            };
            if paths[slot].replace(PathBuf::from(args.next()?)).is_some() {
                return None;
            }
        }
        let [profile, data, assets] = paths;
        let addr = addr.unwrap_or(SocketAddrV4::new(Ipv4Addr::LOCALHOST, 0));
        Some(Self {
            addr,
            profile: profile?,
            data: data.filter(|p| p.is_absolute())?,
            assets,
            supervised,
            tied,
            desktop,
        })
        .filter(|o| *o.addr.ip() == Ipv4Addr::LOCALHOST)
        .filter(|o| !o.desktop || o.supervised && o.tied)
    }
}

/// Refuse a competing SO_REUSEADDR listener before publishing the port.
fn listen(addr: SocketAddrV4) -> std::io::Result<tokio::net::TcpListener> {
    use std::os::windows::io::AsRawSocket;
    #[link(name = "ws2_32")]
    extern "system" {
        fn setsockopt(socket: usize, level: i32, option: i32, value: *const i32, size: i32) -> i32;
        fn WSAGetLastError() -> i32;
    }
    const SOL_SOCKET: i32 = 0xffff;
    const SO_EXCLUSIVEADDRUSE: i32 = !4;
    let socket = tokio::net::TcpSocket::new_v4()?;
    // SAFETY: the live socket and four-byte BOOL outlive this synchronous call.
    unsafe {
        if setsockopt(
            socket.as_raw_socket() as usize,
            SOL_SOCKET,
            SO_EXCLUSIVEADDRUSE,
            &1,
            4,
        ) != 0
        {
            return Err(std::io::Error::from_raw_os_error(WSAGetLastError()));
        }
    }
    socket.bind(addr.into())?;
    socket.listen(1024)
}

/// True asks the supervisor for a fresh process.
pub async fn serve(args: &[String]) -> std::result::Result<bool, String> {
    if args == ["--help"] {
        println!("{USAGE}");
        return Ok(false);
    }
    let options = Options::parse(args).ok_or(USAGE)?;
    let pipe = options.desktop.then(Pipe::take).transpose();
    let pipe = pipe.map_err(|_| "desktop pipe unavailable")?;
    let raw = fs::read(&options.profile).map_err(|_| "profile unavailable")?;
    let mut config = Config::parse(&raw).map_err(|_| "invalid profile")?;
    let assets = match &options.assets {
        Some(dir) => {
            let dir = dir.canonicalize().map_err(|_| "assets unavailable")?;
            if !dir.join("index.html").is_file() {
                return Err("assets unavailable".into());
            }
            Some(Arc::new(dir))
        }
        None => None,
    };
    let (owner, limits) = (config.actor.clone(), config.limits);
    let clients = config
        .credentials()
        .into_iter()
        .map(|(actor, token)| (actor, Sha256::digest(token).into()))
        .collect();
    let listener = listen(options.addr).map_err(|_| "bind failed")?;
    let base = format!(
        "http://{}",
        listener.local_addr().map_err(|_| "listener unavailable")?
    );
    let changes = Signals::default();
    let wake = Arc::new(Notify::new());
    let mut rt =
        Runtime::open(config, &options.data, wake.clone(), changes.clone()).map_err(|e| e.1)?;
    rt.supervised = options.supervised;
    rt.secret = options.profile.canonicalize().ok();
    let (requests, queue) = mpsc::channel(link::WAITING);
    rt.desktop = options.desktop.then_some(requests);
    let reader = rt.store.reader().map_err(|e| e.1)?;
    let h = Hub {
        reader: Arc::new(Mutex::new(reader)),
        stopping: watch::channel(false).0,
        requests: Arc::new(Semaphore::new(limits.requests)),
        waiters: Arc::new(Semaphore::new(limits.waiters)),
        dropped: rt.drops.total.clone(),
        runtime: Arc::new(Mutex::new(rt)),
        changes,
        base: base.clone(),
        clients: Arc::new(clients),
        owner: owner.into(),
        data: Arc::new(options.data),
        imported: Default::default(),
        assets,
        restart: Arc::default(),
        desktop: options.desktop,
    };
    let pump = h.clone();
    let worker = tokio::spawn(async move {
        let mut deadline = None;
        loop {
            let notified = async {
                if let Some(t) = deadline {
                    let _ = tokio::time::timeout(t, wake.notified()).await;
                } else {
                    wake.notified().await
                }
            };
            tokio::select! {
                biased;
                _=pump.stopped()=>break,
                _=notified=>{}
            }
            deadline = run(&pump.runtime, Runtime::pump)
                .await
                .unwrap_or(Some(Duration::from_millis(500)));
            // Edges of many busy terminals arrive together. One pass takes them all.
            tokio::time::sleep(GATHER).await;
        }
    });
    let router = build_router(h.clone());
    let line = format!("{}\n", json!({"v":1,"base_url":base}));
    let (tx, rx) = tokio::sync::oneshot::channel();
    match pipe {
        Some(pipe) => {
            let mut reports = pipe.start(&line, queue).map_err(|_| "stdout closed")?;
            let h = h.clone();
            tokio::spawn(async move {
                while let Some(report) = reports.recv().await {
                    h.report(report).await;
                }
                let _ = tx.send(());
            });
        }
        None => {
            let mut out = std::io::stdout();
            let written = out.write_all(line.as_bytes()).and_then(|()| out.flush());
            written.map_err(|_| "stdout closed")?;
            if options.tied {
                std::thread::Builder::new()
                    .name("hub-supervisor".into())
                    .spawn(move || {
                        let _ = std::io::copy(&mut std::io::stdin().lock(), &mut std::io::sink());
                        let _ = tx.send(());
                    })
                    .map_err(|_| "supervision unavailable")?;
            }
        }
    }
    let server_stop = h.clone();
    let mut server = tokio::spawn(async move {
        axum::serve(
            listener,
            router.into_make_service_with_connect_info::<std::net::SocketAddr>(),
        )
        .with_graceful_shutdown(async move { server_stop.stopped().await })
        .await
    });
    let mut failed = false;
    tokio::select! {
        _=tokio::signal::ctrl_c()=>{},
        _=rx,if options.tied=>{},
        _=h.stopped()=>{},
        _=&mut server=>failed=true
    }
    h.stopping.send_replace(true);
    let _ = worker.await;
    // Open keep-alives or clients that stopped uploading cannot hold shutdown.
    if !failed
        && tokio::time::timeout(Duration::from_secs(1), &mut server)
            .await
            .is_err()
    {
        server.abort();
    }
    let stopped = run(&h.runtime, Runtime::shutdown).await;
    if failed {
        return Err("server failed".into());
    }
    stopped.map_err(|e| e.1.to_owned())?;
    Ok(h.restart.load(Ordering::Relaxed))
}

fn build_router(h: Hub) -> Router {
    Router::new()
        .route("/api/commands", post(command))
        .route("/api/commands/{id}", get(receipt))
        .route("/api/sessions", get(sessions))
        .route("/api/hub/restart-result/ack", post(ack_restart))
        .route("/api/sessions/{id}/screen", get(screen))
        .route("/api/sessions/{id}/approvals", get(approvals))
        .route("/api/sessions/{id}/terminal-ticket", post(ticket))
        .route("/api/sessions/{id}/events", get(events))
        .route("/api/sessions/{id}/git", get(git))
        .route("/api/sessions/{id}/transcript", get(transcript))
        .route("/api/sessions/{id}/feed", get(feed))
        .route("/api/approvals", get(decisions))
        .route("/api/dispatch-pauses", get(pauses))
        .route("/api/routing-critic", get(critic).put(enable))
        .route("/api/routing-critic/probe", post(probe))
        .route("/api/routing-critic/recent", get(recent))
        .route("/api/approval-reviewer/probe", post(reviewer_probe))
        .route("/api/sessions/{id}/routing-review", get(routing_review))
        .route("/api/settings", get(settings))
        .route("/api/profiles", get(profiles))
        .route("/api/profiles/rescan", post(rescan))
        .route("/api/archive/{id}", get(archive))
        .route("/api/wait/{handle}", get(wait))
        .route("/mcp", post(mcp))
        .route("/api/desktop/summary", get(summary))
        .route("/health", get(health))
        .route("/", get(asset))
        .route("/static/{*path}", get(asset))
        .layer(DefaultBodyLimit::max(1024 * 1024))
        .layer(middleware::from_fn_with_state(h.clone(), guard))
        .with_state(h)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn b1_feed_http_route_serves_live_since_updated_archived_and_auth() {
        let dir = std::env::temp_dir().join(crate::contract::id("feed-http-"));
        fs::create_dir_all(&dir).unwrap();
        let manifest = env!("CARGO_MANIFEST_DIR");
        let owner_token = "owner-feed-token-0123456789abcdef";
        let other_token = "other-feed-token-0123456789abcdef";
        let cfg_json = json!({
            "v": 1,
            "actor": "owner",
            "token": owner_token,
            "clients": [{"actor": "other", "token": other_token}],
            "profiles": {
                "shell": {
                    "engine": "omp",
                    "executable": format!("{manifest}/Cargo.toml"),
                    "cwd": manifest,
                    "home": manifest,
                    "model": "a/x"
                }
            }
        });
        let mut config = Config::parse(cfg_json.to_string().as_bytes()).unwrap();
        let (owner, limits) = (config.actor.clone(), config.limits);
        let clients: Vec<(String, [u8; 32])> = config
            .credentials()
            .into_iter()
            .map(|(actor, token)| (actor, Sha256::digest(token).into()))
            .collect();
        let listener = listen(SocketAddrV4::new(std::net::Ipv4Addr::LOCALHOST, 0)).unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let changes = Signals::default();
        let wake = Arc::new(Notify::new());
        let rt = Runtime::open(config, &dir, wake, changes.clone()).unwrap();
        let reader = rt.store.reader().unwrap();
        let h = Hub {
            reader: Arc::new(Mutex::new(reader)),
            stopping: watch::channel(false).0,
            requests: Arc::new(Semaphore::new(limits.requests)),
            waiters: Arc::new(Semaphore::new(limits.waiters)),
            dropped: rt.drops.total.clone(),
            runtime: Arc::new(Mutex::new(rt)),
            changes,
            base: base.clone(),
            clients: Arc::new(clients),
            owner: owner.into(),
            data: Arc::new(dir.clone()),
            imported: Default::default(),
            assets: None,
            restart: Arc::default(),
            desktop: false,
        };

        // Seed a live session with structured thinking + running tool + context_window.
        let mut s = Session::new("owner", "codex", "codex", "inspect repo");
        s.status = Status::Running;
        let sid = s.binding.session_id.clone();
        let inst = s.binding.session_instance.clone();
        let turn = s.binding.turn_id.clone();
        {
            let mut rt = h.runtime.lock().await;
            rt.store
                .save(&mut s, "spawn_accepted", json!({}), None, None)
                .unwrap();
            rt.store
                .save(&mut s, "started", json!({"pid": 1}), None, None)
                .unwrap();
            s.insights = json!({
                "session_instance": inst,
                "turn_id": turn,
                "context_window": {"used_tokens": 9000, "window_tokens": 200000}
            });
            rt.store.save_insights(&s).unwrap();
            let think = crate::insights::feed::delta_thinking("t1", "checking files", 1000).unwrap();
            let call = crate::insights::feed::delta_tool_call(
                "c1",
                "edit_file",
                &json!({"path": "src/lib.rs", "old_string": "a", "new_string": "b"}),
                1100,
                "",
            );
            rt.store
                .save_feed(&sid, &inst, &turn, &[think, call])
                .unwrap();
        }

        let router = build_router(h.clone());
        let stop_srv = h.clone();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, router)
                .with_graceful_shutdown(async move { stop_srv.stopped().await })
                .await;
        });

        let client = reqwest::Client::builder().no_proxy().build().unwrap();
        let url = format!("{base}/api/sessions/{sid}/feed");

        // 1. Missing auth -> 401
        let unauth = client.get(&url).send().await.unwrap();
        assert_eq!(unauth.status(), StatusCode::UNAUTHORIZED);

        // 2. Different actor -> 404 unknown
        let foreign = client
            .get(&url)
            .bearer_auth(other_token)
            .send()
            .await
            .unwrap();
        assert_eq!(foreign.status(), StatusCode::NOT_FOUND);

        // 3. Invalid limit -> 400 invalid
        let bad_limit = client
            .get(format!("{url}?limit=5"))
            .bearer_auth(owner_token)
            .send()
            .await
            .unwrap();
        assert_eq!(bad_limit.status(), StatusCode::BAD_REQUEST);

        // 4. Live authenticated read -> 200 (must NOT 503 with nested tx!)
        let resp = client
            .get(&url)
            .bearer_auth(owner_token)
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let body: Value = resp.json().await.unwrap();
        assert_eq!(body["archived"], false);
        assert_eq!(body["context_window"]["used_tokens"], 9000);
        let kinds: Vec<&str> = body["entries"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|e| e["kind"].as_str())
            .collect();
        assert_eq!(kinds, vec!["task", "thinking", "tool"]);
        assert_eq!(body["entries"][2]["tool"]["status"], "running");
        let v1 = body["version"].as_str().unwrap().to_owned();

        // 5. Same `since` -> 200 unchanged: true
        let resp_same = client
            .get(format!("{url}?since={v1}"))
            .bearer_auth(owner_token)
            .send()
            .await
            .unwrap();
        assert_eq!(resp_same.status(), StatusCode::OK);
        let same_body: Value = resp_same.json().await.unwrap();
        assert_eq!(same_body["unchanged"], true);
        assert_eq!(same_body["version"], v1);

        // 6. Persist tool result -> `since=v1` returns 200 with updated tool & new version
        {
            let mut rt = h.runtime.lock().await;
            let res = crate::insights::feed::delta_tool_result(
                "c1",
                "edit_file",
                &json!("updated"),
                None,
                false,
                1400,
            );
            rt.store.save_feed(&sid, &inst, &turn, &[res]).unwrap();
        }
        let resp_upd = client
            .get(format!("{url}?since={v1}"))
            .bearer_auth(owner_token)
            .send()
            .await
            .unwrap();
        assert_eq!(resp_upd.status(), StatusCode::OK);
        let upd_body: Value = resp_upd.json().await.unwrap();
        assert!(upd_body.get("unchanged").is_none());
        assert_ne!(upd_body["version"], v1);
        assert_eq!(upd_body["entries"][2]["tool"]["status"], "ok");
        assert_eq!(upd_body["entries"][2]["tool"]["output"], "updated");

        // 7. Archived session -> 200 with archived: true and preserved structured entries
        {
            let mut rt = h.runtime.lock().await;
            s.status = Status::Done;
            s.final_response = Some("all done".into());
            rt.store
                .save(
                    &mut s,
                    "turn_ended",
                    json!({"error": null, "final_response": "all done"}),
                    None,
                    None,
                )
                .unwrap();
            s.archive();
            rt.store
                .save(&mut s, "archived", json!({}), None, None)
                .unwrap();
        }
        let resp_arch = client
            .get(&url)
            .bearer_auth(owner_token)
            .send()
            .await
            .unwrap();
        assert_eq!(resp_arch.status(), StatusCode::OK);
        let arch_body: Value = resp_arch.json().await.unwrap();
        assert_eq!(arch_body["archived"], true);
        let arch_kinds: Vec<&str> = arch_body["entries"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|e| e["kind"].as_str())
            .collect();
        assert_eq!(arch_kinds, vec!["task", "thinking", "tool", "final"]);

        h.stopping.send_replace(true);
        let _ = server.await;
        let _ = run(&h.runtime, Runtime::shutdown).await;
        drop(h);
        let _ = fs::remove_dir_all(&dir);
    }
}

#[tokio::test]
async fn parity_http_owner_routes_and_mcp() {
    let dir = std::env::temp_dir().join(crate::contract::id("parity-http-"));
    fs::create_dir_all(&dir).unwrap();
    let manifest = env!("CARGO_MANIFEST_DIR");
    let owner_token = "owner-feed-token-0123456789abcdef";
    let other_token = "other-feed-token-0123456789abcdef";
    let cfg_json = json!({
        "v": 1,
        "actor": "owner",
        "token": owner_token,
        "clients": [{"actor": "other", "token": other_token}],
        "profiles": {
            "shell": {
                "engine": "omp",
                "executable": format!("{manifest}/Cargo.toml"),
                "cwd": manifest,
                "home": manifest,
                "model": "a/x"
            }
        }
    });
    let mut config = Config::parse(cfg_json.to_string().as_bytes()).unwrap();
    let (owner, limits) = (config.actor.clone(), config.limits);
    let clients: Vec<(String, [u8; 32])> = config
        .credentials()
        .into_iter()
        .map(|(actor, token)| (actor, Sha256::digest(token).into()))
        .collect();
    let listener = listen(SocketAddrV4::new(std::net::Ipv4Addr::LOCALHOST, 0)).unwrap();
    let base = format!("http://{}", listener.local_addr().unwrap());
    let changes = Signals::default();
    let wake = Arc::new(Notify::new());
    let rt = Runtime::open(config, &dir, wake, changes.clone()).unwrap();
    let reader = rt.store.reader().unwrap();
    let h = Hub {
        reader: Arc::new(Mutex::new(reader)),
        stopping: watch::channel(false).0,
        requests: Arc::new(Semaphore::new(limits.requests)),
        waiters: Arc::new(Semaphore::new(limits.waiters)),
        dropped: rt.drops.total.clone(),
        runtime: Arc::new(Mutex::new(rt)),
        changes,
        base: base.clone(),
        clients: Arc::new(clients),
        owner: owner.into(),
        data: Arc::new(dir.clone()),
        imported: Default::default(),
        assets: None,
        restart: Arc::default(),
        desktop: false,
    };

    let db = rusqlite::Connection::open(dir.join("runtime.db")).unwrap();
    db.execute(
        "INSERT INTO restart_result VALUES(1,?)",
        [json!({"restart_id":"current"}).to_string()],
    )
    .unwrap();
    drop(db);
    let router = build_router(h.clone());
    let halt = h.clone();
    let server = tokio::spawn(async move {
        axum::serve(
            listener,
            router.into_make_service_with_connect_info::<std::net::SocketAddr>(),
        )
        .with_graceful_shutdown(async move { halt.stopped().await })
        .await
        .unwrap()
    });
    let client = reqwest::Client::builder().no_proxy().build().unwrap();
    for path in [
        "profiles?refresh=1",
        "routing-critic/recent?limit=50&window_hours=168",
        "profiles/rescan",
        "approval-reviewer/probe",
        "hub/restart-result/ack",
    ] {
        let url = format!("{base}/api/{path}");
        let request = || {
            if path.contains('?') {
                client.get(&url)
            } else {
                client.post(&url).json(&if path.ends_with("ack") {
                    json!({"restart_id":"current"})
                } else {
                    json!({})
                })
            }
        };
        let denied = request().bearer_auth(other_token).send().await.unwrap();
        assert_eq!(denied.status(), StatusCode::FORBIDDEN, "{path}");
        let response = request().bearer_auth(owner_token).send().await.unwrap();
        if path.ends_with("ack") {
            assert_eq!(response.status(), StatusCode::NO_CONTENT);
            let stale = request().bearer_auth(owner_token).send().await.unwrap();
            assert_eq!(stale.status(), StatusCode::CONFLICT);
            assert_eq!(
                stale.json::<Value>().await.unwrap()["code"],
                "stale_restart_id"
            );
            continue;
        }
        assert_eq!(response.status(), StatusCode::OK, "{path}");
        let v = response.json::<Value>().await.unwrap();
        if path.starts_with("profiles") {
            assert_eq!(v["profiles"][0]["editable"], true);
            assert!(v["profiles"][0]["model_details"].is_array());
        } else if path.starts_with("routing") {
            assert_eq!(v["summary"]["total"], 0);
        } else {
            assert_eq!(v["error_code"], "not_configured");
        }
    }
    let mcp=client.post(format!("{base}/mcp")).bearer_auth(other_token).json(&json!({"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"discover_agent_models_and_thinking_levels","arguments":{}}})).send().await.unwrap().json::<Value>().await.unwrap();
    assert_eq!(mcp["result"]["isError"], false);
    assert!(mcp["result"]["structuredContent"]["profiles"][0]["thinking_levels"].is_array());
    assert!(!mcp.to_string().contains("executable"));
    h.stopping.send_replace(true);
    server.await.unwrap();
    drop(h);
    fs::remove_dir_all(dir).unwrap();
}
