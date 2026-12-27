use crate::{
    contract::*,
    omp::Profile,
    runtime::Runtime,
    store::{Signals, Store},
};
use axum::{
    extract::{DefaultBodyLimit, Path, Query, Request as HttpRequest, State},
    http::StatusCode,
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
    Extension, Json, Router,
};
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::Write,
    net::{Ipv4Addr, SocketAddrV4},
    path::PathBuf,
    sync::Arc,
    time::Duration,
};
use subtle::{ConditionallySelectable, ConstantTimeEq};
use tokio::{
    sync::{watch, Mutex, Notify, Semaphore},
    time::{timeout_at, Instant},
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    v: u8,
    actor: String,
    token: String,
    #[serde(default)]
    clients: Vec<Client>,
    omp: Profile,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Client {
    actor: String,
    token: String,
}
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
}
impl IntoResponse for Error {
    fn into_response(self) -> Response {
        (StatusCode::from_u16(self.0).unwrap(), Json(self.body())).into_response()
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
impl Hub {
    async fn stopped(&self) {
        let mut rx = self.stopping.subscribe();
        let stopped = *rx.borrow_and_update();
        if !stopped {
            let _ = rx.changed().await;
        }
    }
    fn urls(&self, mut v: Value) -> Value {
        if let Some(handle) = v["wait_handle"].as_str() {
            v["wait_url"] = json!(format!("{}/api/wait/{handle}", self.base));
        }
        v
    }
    async fn command(&self, actor: String, c: Command) -> Result<Value> {
        let cid = c.command_id.clone();
        let owner = actor.clone();
        let stop = self.stopping.clone();
        let mut body = run(&self.runtime, move |rt| {
            if *stop.borrow() {
                return Err(UNAVAILABLE);
            }
            rt.command(&owner, c)
        })
        .await?;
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
                    Err(_)=>return if body["state"]=="unconfirmed"{Ok(body)}else{Err(UNAVAILABLE)}
                }
            }
        }
    }
    async fn receipt(&self, owner: String, id: String) -> Result<Value> {
        let body = run(&self.reader, move |store| {
            store.receipt(&owner, &id, None)?.ok_or(UNKNOWN)
        })
        .await?;
        Ok(self.urls(body))
    }
    async fn wait(&self, owner: &str, handle: &str, secs: f64) -> Result<Value> {
        if !key(handle) || !(0.0..=300.0).contains(&secs) {
            return Err(INVALID);
        }
        let _permit = self.waiters.try_acquire().map_err(|_| UNAVAILABLE)?;
        let mut signal = self.changes.listen(handle);
        let end = Instant::now() + Duration::from_secs_f64(secs);
        loop {
            let (who, key) = (owner.to_owned(), handle.to_owned());
            let body = run(&self.reader, move |store| store.wait(&who, &key)).await?;
            let Some(rx) = signal.as_mut() else {
                return Ok(self.urls(body));
            };
            if body["state"] != "waiting" || secs == 0.0 {
                return Ok(self.urls(body));
            }
            tokio::select! {
                _=self.stopped()=>return Err(UNAVAILABLE),
                result=timeout_at(end,rx.changed())=>match result {
                    Ok(Ok(()))=>{},
                    Ok(Err(_))=>signal=None,
                    Err(_)=>return Ok(self.urls(body))
                }
            }
        }
    }
}
fn pending(body: &Value) -> bool {
    matches!(body["state"].as_str(), Some("starting" | "closing"))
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
    } else if headers.get_all("authorization").iter().count() != 1 || selected == u64::MAX {
        Error(401, "unauthorized").into_response()
    } else {
        req.extensions_mut()
            .insert(hub.clients[selected as usize].0.clone());
        next.run(req).await
    };
    // Map extractor errors too (malformed query/path and the body cap).
    if response.status() == StatusCode::PAYLOAD_TOO_LARGE {
        response = Error(413, "payload_too_large").into_response();
    } else if response.status() == StatusCode::BAD_REQUEST {
        response = INVALID.into_response();
    }
    response
        .headers_mut()
        .insert("cache-control", "no-store".parse().unwrap());
    response
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Poll {
    timeout: Option<f64>,
}
async fn wait(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    Path(handle): Path<String>,
    Query(q): Query<Poll>,
) -> Result<Json<Value>> {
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
    run(&h.reader, move |store| store.archive(&actor, &id))
        .await
        .map(Json)
}
async fn command(
    State(h): State<Hub>,
    Extension(actor): Extension<String>,
    body: axum::body::Bytes,
) -> Result<Json<Value>> {
    h.command(
        actor,
        serde_json::from_value(parse_object(&body)?).map_err(|_| INVALID)?,
    )
    .await
    .map(Json)
}
fn catalog() -> Value {
    let text = json!({"type":"string"});
    let sid = json!({"session_id":text});
    let tool = |name: &str, description: &str, properties: Value, required: &[&str]| {
        json!({"name":name,"description":description,
        "inputSchema":{"type":"object","properties":properties,"additionalProperties":false,"required":required}})
    };
    json!({"tools":[
        tool("list_agent_profiles","List enabled profiles",json!({"cwd":text}),&[]),
        tool("spawn_subagent","Start OMP. Reuse command_id only for identical retries.",json!({"command_id":text,
            "agent_type":{"type":"string","enum":["omp"]},"task":text,"leaf_worker":{"type":"boolean"},
            "cwd":text,"approval_mode":{"type":"string","enum":["ask","auto"]},"approval_reviewer":{"type":"boolean"}}),
            &["command_id","agent_type","task","leaf_worker"]),
        tool("wait_for_hub","Wait on a returned handle",json!({"wait_handle":text,"timeout_seconds":{"type":"number"}}),&["wait_handle"]),
        tool("respond_to_subagent","Answer one pending request",json!({"command_id":text,"session_id":text,"request_id":text,
            "decision":{"type":"string","enum":["approve","deny"]},"deny_reason":text,"approval_principle":text}),&["command_id","session_id","request_id","decision"]),
        tool("read_subagent_screen","Inspect terminal output",sid.clone(),&["session_id"]),
        tool("get_subagent_final_response","Read a live or historical result",sid,&["session_id"]),
        tool("collect_and_terminate","Collect a settled worker and close it",json!({"command_id":text,"session_id":text,"wait_handle":text}),&["command_id"]),
        tool("terminate_subagent","Terminate and archive a worker",json!({"command_id":text,"session_id":text,"wait_handle":text}),&["command_id"])
    ]})
}
async fn call(h: &Hub, actor: String, params: &Value) -> Result<Value> {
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
        "list_agent_profiles" => {
            Ok(json!({"profiles":[{"id":"omp","engine":"omp","enabled":true}]}))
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
        "get_subagent_final_response" | "read_subagent_screen" => {
            let sid = args["session_id"].as_str().ok_or(INVALID)?.to_owned();
            let screen = name == "read_subagent_screen";
            if screen {
                run(&h.runtime, move |rt| rt.screen(&actor, &sid)).await
            } else {
                run(&h.reader, move |store| {
                    Ok(store.session(&actor, &sid)?.wait())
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
// Stateless Streamable HTTP. JSON replies, no unsolicited server-to-client stream.
async fn mcp(
    State(h): State<Hub>,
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
            json!({"protocolVersion":version,"capabilities":{"tools":{}},"serverInfo":{"name":"agent-hub","version":env!("CARGO_PKG_VERSION")}})
        }
        "ping" => json!({}),
        "tools/list" => catalog(),
        "tools/call" => {
            let value = call(&h, actor, params).await;
            let failed = value.is_err();
            let data = value.unwrap_or_else(Error::body);
            json!({"isError":failed,"content":[{"type":"text","text":data.to_string()}],"structuredContent":data})
        }
        _ => return rpc_error(-32601, "Method not found"),
    };
    Json(json!({"jsonrpc":"2.0","id":id,"result":result})).into_response()
}

pub async fn serve(args: &[String]) -> std::result::Result<(), String> {
    const USAGE: &str =
        "hub serve --listen 127.0.0.1:0 --profile FILE --data-dir DIR [--shutdown-on-stdin-close]";
    if args == ["--help"] {
        println!("{USAGE}");
        return Ok(());
    }
    let mut profile = None;
    let mut data = None;
    let mut addr = SocketAddrV4::new(Ipv4Addr::LOCALHOST, 0);
    let supervised = args
        .last()
        .is_some_and(|s| s == "--shutdown-on-stdin-close");
    for pair in args[..args.len() - usize::from(supervised)].chunks(2) {
        let [opt, value] = pair else {
            return Err(USAGE.into());
        };
        match opt.as_str() {
            "--listen" => addr = value.parse().map_err(|_| USAGE)?,
            "--profile" => profile = Some(value),
            "--data-dir" => data = Some(PathBuf::from(value)),
            _ => return Err(USAGE.into()),
        }
    }
    let data = data.filter(|p| p.is_absolute()).ok_or(USAGE)?;
    if *addr.ip() != Ipv4Addr::LOCALHOST {
        return Err(USAGE.into());
    }
    let raw = fs::read(profile.ok_or(USAGE)?).map_err(|_| "profile unavailable")?;
    let config: Config = serde_json::from_value(parse_object(&raw).map_err(|_| "invalid profile")?)
        .map_err(|_| "invalid profile")?;
    let mut clients = config.clients;
    clients.push(Client {
        actor: config.actor,
        token: config.token,
    });
    if config.v != 1
        || !config.omp.valid()
        || clients.iter().enumerate().any(|(i, c)| {
            !key(&c.actor)
                || c.token.len() < 16
                || !c.token.bytes().all(|b| b.is_ascii_graphic())
                || clients[..i]
                    .iter()
                    .any(|p| p.token == c.token || p.actor == c.actor)
        })
    {
        return Err("invalid profile".into());
    }
    let listener = tokio::net::TcpListener::bind(addr)
        .await
        .map_err(|_| "bind failed")?;
    let base = format!(
        "http://{}",
        listener.local_addr().map_err(|_| "listener unavailable")?
    );
    let changes = Signals::default();
    let wake = Arc::new(Notify::new());
    let rt = Runtime::open(config.omp, &data, wake.clone(), changes.clone()).map_err(|e| e.1)?;
    let reader = rt.store.reader().map_err(|e| e.1)?;
    let h = Hub {
        reader: Arc::new(Mutex::new(reader)),
        stopping: watch::channel(false).0,
        requests: Arc::new(Semaphore::new(128)),
        waiters: Arc::new(Semaphore::new(64)),
        runtime: Arc::new(Mutex::new(rt)),
        changes,
        base: base.clone(),
        clients: Arc::new(
            clients
                .into_iter()
                .map(|c| (c.actor, Sha256::digest(c.token).into()))
                .collect(),
        ),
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
        }
    });
    let router = Router::new()
        .route("/api/commands", post(command))
        .route("/api/commands/{id}", get(receipt))
        .route("/api/archive/{id}", get(archive))
        .route("/api/wait/{handle}", get(wait))
        .route("/mcp", post(mcp))
        .route("/health", get(|| async { Json(json!({"ok":true,"v":1})) }))
        .layer(DefaultBodyLimit::max(1024 * 1024))
        .layer(middleware::from_fn_with_state(h.clone(), guard))
        .with_state(h.clone());
    println!("{}", json!({"v":1,"base_url":base}));
    std::io::stdout().flush().map_err(|_| "stdout closed")?;
    let (tx, rx) = tokio::sync::oneshot::channel();
    if supervised {
        std::thread::Builder::new()
            .name("hub-supervisor".into())
            .spawn(move || {
                let _ = std::io::copy(&mut std::io::stdin().lock(), &mut std::io::sink());
                let _ = tx.send(());
            })
            .map_err(|_| "supervision unavailable")?;
    }
    let server_stop = h.clone();
    let mut server = tokio::spawn(async move {
        axum::serve(listener, router)
            .with_graceful_shutdown(async move { server_stop.stopped().await })
            .await
    });
    tokio::select! {
        _=tokio::signal::ctrl_c()=>{},
        _=rx,if supervised=>{},
        _=&mut server=>{h.stopping.send_replace(true);let _=worker.await;
            let _=run(&h.runtime,Runtime::shutdown).await;return Err("server failed".into())}
    }
    h.stopping.send_replace(true);
    let _ = worker.await;
    // Open keep-alives or clients that stopped uploading cannot hold shutdown.
    if tokio::time::timeout(Duration::from_secs(1), &mut server)
        .await
        .is_err()
    {
        server.abort();
    }
    run(&h.runtime, Runtime::shutdown)
        .await
        .map_err(|e| e.1.to_owned())
}
