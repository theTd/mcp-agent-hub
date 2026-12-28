//! The loopback door of one session's MCP pool, for `hub mcp`. Its token opens
//! this pool and nothing else, and dies with the session.
use super::pool::{self, Pool};
use axum::{
    body::Bytes,
    extract::{DefaultBodyLimit, State},
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::post,
    Json, Router,
};
use serde_json::{json, Value};
use std::{
    io,
    net::TcpListener,
    sync::{mpsc, Arc},
    thread,
    time::Duration,
};
use subtle::ConstantTimeEq;
use tokio::sync::oneshot;

/// How long `close` waits: the pool's own limit and a margin. Servers that
/// answer need a few milliseconds of it. The runtime's only writer waits, too.
const LEAVE: Duration = pool::CLOSE.saturating_add(Duration::from_millis(500));

pub struct Bridge {
    pub url: String,
    pub token: String,
    stop: Option<oneshot::Sender<()>>,
    /// Disconnects once all links are closed.
    left: mpsc::Receiver<()>,
}
struct Door {
    host: String,
    token: String,
    pool: Arc<Pool>,
}

fn refuse(status: StatusCode, kind: &str, message: &str) -> Response {
    let body = json!({"ok":false,"error":{"kind":kind,"message":message}});
    (status, Json(body)).into_response()
}
fn one(headers: &HeaderMap, name: header::HeaderName) -> Option<&str> {
    let mut all = headers.get_all(name).iter();
    all.next()
        .filter(|_| all.next().is_none())
        .and_then(|v| v.to_str().ok())
}
async fn act(State(door): State<Arc<Door>>, headers: HeaderMap, raw: Bytes) -> Response {
    // A browser page always sends an Origin, `hub mcp` never does.
    if one(&headers, header::HOST) != Some(&door.host) || headers.contains_key(header::ORIGIN) {
        return refuse(StatusCode::FORBIDDEN, "auth", "wrong host or origin");
    }
    let bearer = one(&headers, header::AUTHORIZATION).and_then(|v| v.strip_prefix("Bearer "));
    let known = bearer.is_some_and(|b| b.as_bytes().ct_eq(door.token.as_bytes()).into());
    if !known {
        return refuse(
            StatusCode::UNAUTHORIZED,
            "auth",
            "this token does not belong to the session",
        );
    }
    let Some(body) = pool::body(&raw) else {
        return refuse(
            StatusCode::BAD_REQUEST,
            "bad_request",
            "expected one JSON object with v 1",
        );
    };
    let body = door.pool.handle(body).await;
    ([(header::CACHE_CONTROL, "no-store")], Json(body)).into_response()
}

impl Bridge {
    pub fn start(pool: Arc<Pool>) -> io::Result<Self> {
        let listener = TcpListener::bind("127.0.0.1:0")?;
        listener.set_nonblocking(true)?;
        let host = listener.local_addr()?.to_string();
        let token = crate::contract::id("") + &crate::contract::id("");
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        let door = Arc::new(Door {
            host: host.clone(),
            token: token.clone(),
            pool: pool.clone(),
        });
        let app = Router::new()
            .route("/api/bridge", post(act))
            .layer(DefaultBodyLimit::max(1024 * 1024))
            .with_state(door);
        let (stop, stopped) = oneshot::channel();
        let (leaving, left) = mpsc::channel();
        thread::Builder::new()
            .name("doubao-mcp".into())
            .spawn(move || {
                runtime.block_on(async {
                    let serve = async {
                        let listener = tokio::net::TcpListener::from_std(listener)?;
                        axum::serve(listener, app).await
                    };
                    tokio::select! {
                        _ = serve => {}
                        _ = stopped => {}
                        _ = pool.tend() => {}
                    }
                    // Open requests still get their `session_closed`.
                    pool.close().await;
                    drop(leaving);
                });
                runtime.shutdown_timeout(Duration::from_millis(500));
            })?;
        Ok(Self {
            url: format!("http://{host}"),
            token,
            stop: Some(stop),
            left,
        })
    }

    /// The file format of `hub mcp --bridge`.
    pub fn credentials(&self) -> Value {
        json!({"hub_url":self.url,"token":self.token})
    }

    /// Stop serving and end the links. The Hub may exit right after this, so
    /// it returns once they are closed.
    pub fn close(&mut self) {
        if self.stop.take().is_some() {
            let _ = self.left.recv_timeout(LEAVE);
        }
    }
}
impl Drop for Bridge {
    fn drop(&mut self) {
        self.close();
    }
}

#[cfg(test)]
mod tests {
    use super::super::record::tests::Scratch;
    use super::*;
    use axum::{extract::Request, routing::any};
    use std::{
        collections::HashMap,
        io::{BufRead, Write},
        sync::{
            atomic::{AtomicU64, AtomicUsize, Ordering},
            Mutex,
        },
        time::Instant,
    };

    /// What both simulated servers answer. `slow` never does.
    fn reply(message: &Value) -> Option<Value> {
        let params = &message["params"];
        let result = match message["method"].as_str()? {
            "initialize" => json!({"protocolVersion":params["protocolVersion"],
                "capabilities":{"tools":{}},"serverInfo":{"name":"sim","version":"0"}}),
            "tools/list" if params["cursor"].is_null() => {
                json!({"tools":[{"name":"echo","inputSchema":{}},{"name":"slow"}],"nextCursor":"2"})
            }
            "tools/list" => json!({"tools":[{"name":"exit"},{"name":"big"},{"name":"cut"}]}),
            "tools/call" => {
                let text = match params["name"].as_str()? {
                    "echo" => params["arguments"]["text"].to_string(),
                    "big" => "x".repeat(30_000),
                    _ => return None,
                };
                json!({"content":[{"type":"text","text":text}]})
            }
            _ => return None,
        };
        Some(json!({"jsonrpc":"2.0","id":message["id"],"result":result}))
    }

    /// Not a test: the stdio server that `mcp_over_pipes` starts. Its harness
    /// output is noise on the pipe, as real servers produce it, too.
    #[test]
    #[ignore = "helper process of mcp_over_pipes"]
    fn stdio_server() {
        for line in io::stdin().lock().lines() {
            let message: Value = serde_json::from_str(&line.unwrap()).unwrap();
            if message["method"] == "notifications/cancelled" {
                eprintln!("cancelled");
            }
            if message["params"]["name"] == "exit" {
                eprintln!("token sesame-2 rejected");
                std::process::exit(3);
            }
            if let Some(reply) = reply(&message) {
                println!("{reply}");
                io::stdout().flush().unwrap();
            }
        }
        // It has something to do before it leaves.
        if let Ok(path) = std::env::var("BYE") {
            thread::sleep(Duration::from_millis(250));
            std::fs::write(path, "bye").unwrap();
        }
    }

    #[derive(Default)]
    struct Sim {
        opened: AtomicUsize,
        closed: Mutex<Vec<String>>,
        cancelled: AtomicUsize,
        called: AtomicUsize,
        refuse_key: AtomicUsize,
        /// How long the end of a session takes.
        slow_ms: AtomicU64,
    }
    impl Sim {
        fn closed(&self) -> Vec<String> {
            let mut all = self.closed.lock().unwrap().clone();
            all.sort();
            all
        }
    }
    /// A Streamable HTTP server with sessions. `expire` forgets the current one.
    async fn sim(State(sim): State<Arc<Sim>>, request: Request) -> Response {
        let headers = request.headers().clone();
        let current = format!("s{}", sim.opened.load(Ordering::SeqCst));
        if request.method() == "DELETE" {
            tokio::time::sleep(Duration::from_millis(sim.slow_ms.load(Ordering::SeqCst))).await;
            let id = headers["mcp-session-id"].to_str().unwrap().to_owned();
            sim.closed.lock().unwrap().push(id);
            return StatusCode::OK.into_response();
        }
        if headers["x-key"] != "sesame-1" {
            return StatusCode::UNAUTHORIZED.into_response();
        }
        let raw = axum::body::to_bytes(request.into_body(), 1 << 20)
            .await
            .unwrap();
        let message: Value = serde_json::from_slice(&raw).unwrap();
        if message["method"] == "initialize" {
            let id = sim.opened.fetch_add(1, Ordering::SeqCst) + 1;
            return (
                [("mcp-session-id", format!("s{id}"))],
                Json(reply(&message)),
            )
                .into_response();
        }
        if headers.get("mcp-session-id").is_none_or(|v| v != &current)
            || sim.refuse_key.swap(0, Ordering::SeqCst) == 1
        {
            return StatusCode::NOT_FOUND.into_response();
        }
        if message["method"] == "notifications/cancelled" {
            sim.cancelled.fetch_add(1, Ordering::SeqCst);
        }
        if message["method"] == "tools/call" {
            sim.called.fetch_add(1, Ordering::SeqCst);
        }
        if message["params"]["name"] == "cut" {
            // The stream ends before the answer.
            return ([(header::CONTENT_TYPE, "text/event-stream")], ": \n\n").into_response();
        }
        match reply(&message) {
            Some(reply) => {
                // Progress first, as an event stream with CRLF.
                let note = json!({"jsonrpc":"2.0","method":"notifications/progress"});
                let text = format!("data: {note}\r\n\r\nevent: message\r\ndata: {reply}\r\n\r\n");
                ([(header::CONTENT_TYPE, "text/event-stream")], text).into_response()
            }
            None if message.get("id").is_some() => std::future::pending().await,
            None => StatusCode::ACCEPTED.into_response(),
        }
    }

    struct Setup {
        dir: Scratch,
        sim: Arc<Sim>,
        client: reqwest::Client,
        pool: Arc<Pool>,
        bridge: Bridge,
    }
    async fn setup(profile: Value) -> Setup {
        let state = Arc::new(Sim::default());
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}/mcp", listener.local_addr().unwrap());
        let app = Router::new()
            .route("/mcp", any(sim))
            .with_state(state.clone());
        tokio::spawn(async move { axum::serve(listener, app).await });
        let spawn = json!({"mcp_servers":{"web":{"url":url,"headers":{"x-key":"sesame-1"}}}});
        let dir = Scratch::new();
        let env = ["SystemRoot", "PATH", "TEMP", "TMP"]
            .iter()
            .filter_map(|k| Some((k.to_string(), std::env::var(k).ok()?)))
            .collect::<HashMap<_, _>>();
        let pool = Pool::new(
            pool::specs(&profile, &spawn).unwrap(),
            env,
            dir.0.clone(),
            dir.0.join("mcp"),
        );
        Setup {
            dir,
            sim: state,
            client: reqwest::Client::builder().no_proxy().build().unwrap(),
            bridge: Bridge::start(pool.clone()).unwrap(),
            pool,
        }
    }
    impl Setup {
        fn post(&self, token: &str, body: &Value) -> reqwest::RequestBuilder {
            self.client
                .post(format!("{}/api/bridge", self.bridge.url))
                .bearer_auth(token)
                .json(body)
        }
        async fn ask(&self, mut body: Value) -> Value {
            body["v"] = json!(1);
            let sent = self.post(&self.bridge.token, &body).send().await.unwrap();
            assert_eq!(sent.status(), 200);
            assert_eq!(sent.headers()["cache-control"], "no-store");
            sent.json().await.unwrap()
        }
        async fn echo(&self, server: &str, text: &str) -> Value {
            self.ask(json!({"action":"call","server":server,"tool":"echo",
                "arguments":{"text":text}}))
                .await
        }
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn a_token_opens_only_its_own_session() {
        let (a, b) = (setup(json!({})).await, setup(json!({})).await);
        let list = json!({"v":1,"action":"list"});
        let code = |r: reqwest::RequestBuilder| async { r.send().await.unwrap().status().as_u16() };
        assert_eq!(code(a.post(&a.bridge.token, &list)).await, 200);
        for bad in [b.bridge.token.as_str(), "", "x"] {
            assert_eq!(code(a.post(bad, &list)).await, 401);
        }
        let good = || a.post(&a.bridge.token, &list);
        assert_eq!(code(good().header("origin", "http://127.0.0.1")).await, 403);
        assert_eq!(code(good().header("host", "evil.test")).await, 403);
        assert_eq!(code(good().body("{\"v\":1,\"v\":1}")).await, 400);
        assert_eq!(code(good().body("[]")).await, 400);
        // One byte over the limit. A much larger upload can still be in
        // flight when the server rejects it and closes the connection.
        assert_eq!(code(good().body(vec![b' '; (1 << 20) + 1])).await, 413);
        let (url, token) = (a.bridge.url.clone(), a.bridge.token.clone());
        drop(a.bridge);
        let gone = a.client.post(url).bearer_auth(token).send().await;
        assert!(gone.unwrap_err().is_connect());
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn mcp_over_http() {
        let s = setup(json!({})).await;
        let out = s.ask(json!({"action":"tools","server":"web"})).await;
        assert_eq!(out["tools"].as_array().unwrap().len(), 5, "{out}");
        assert_eq!(s.echo("web", "hi").await["content"][0]["text"], "\"hi\"");
        let rows = s.ask(json!({"action":"list"})).await;
        assert_eq!(rows["servers"][0]["status"], "connected");
        assert!(!rows.to_string().contains("sesame"), "{rows}");

        // The server forgot the session: one new session, one call.
        s.sim.refuse_key.store(1, Ordering::SeqCst);
        assert_eq!(s.echo("web", "again").await["ok"], true);
        assert_eq!(s.sim.opened.load(Ordering::SeqCst), 2);
        assert_eq!(s.sim.called.load(Ordering::SeqCst), 2);

        for (tool, server, kind) in [
            ("nope", "web", "unknown_tool"),
            ("echo", "db", "unknown_server"),
        ] {
            let body = json!({"action":"call","server":server,"tool":tool});
            assert_eq!(s.ask(body).await["error"]["kind"], kind);
        }

        // Longer than the wait: a job. Then a cancel that reaches the server.
        let slow = json!({"action":"call","server":"web","tool":"slow","waitMs":50});
        let out = s.ask(slow.clone()).await;
        assert_eq!(out["status"], "running", "{out}");
        let job = json!({"action":"job","job":out["job"],"waitMs":10});
        assert_eq!(s.ask(job.clone()).await["status"], "running");
        let out = s.ask(json!({"action":"cancel","job":out["job"]})).await;
        assert_eq!(out["status"], "cancelled", "{out}");
        assert_eq!(s.ask(job).await["status"], "cancelled");
        assert_eq!(s.sim.cancelled.load(Ordering::SeqCst), 1);
        // A timeout is an error that stays readable, and is never repeated.
        let calls = s.sim.called.load(Ordering::SeqCst);
        let mut slow = slow;
        slow["waitMs"] = json!(5000);
        slow["timeoutMs"] = json!(60);
        assert_eq!(s.ask(slow).await["error"]["kind"], "timeout");
        assert_eq!(s.sim.called.load(Ordering::SeqCst), calls + 1);

        let out = s
            .ask(json!({"action":"batch","calls":[
                {"server":"web","tool":"echo","arguments":{"text":"1"}},
                {"server":"web"},
                {"server":"web","tool":"big"}]}))
            .await;
        assert_eq!(
            (&out["okCount"], &out["errorCount"]),
            (&json!(2), &json!(1))
        );
        let saved = out["results"][2]["savedTo"].as_str().unwrap();
        assert!(std::path::Path::new(saved).starts_with(&s.dir.0));

        // Closing answers what is still open and ends the MCP session.
        let pending = s.post(
            &s.bridge.token,
            &json!({"v":1,"action":"call","server":"web","tool":"slow"}),
        );
        let pending = tokio::spawn(pending.send());
        tokio::time::sleep(Duration::from_millis(200)).await;
        drop(s.bridge);
        let out: Value = pending.await.unwrap().unwrap().json().await.unwrap();
        assert_eq!(out["error"]["kind"], "session_closed");
        // The one that the server forgot as well.
        assert_eq!(s.sim.closed(), ["s1", "s2"]);
    }

    /// Nobody knows whether the call ran, so it is not repeated. The session
    /// that broke ends as well, but not under a caller who still waits on it.
    #[tokio::test(flavor = "multi_thread")]
    async fn a_replaced_session_is_closed_after_its_last_caller() {
        let s = setup(json!({})).await;
        let slow = json!({"action":"call","server":"web","tool":"slow","waitMs":50});
        let job = s.ask(slow).await["job"].clone();
        let out = s
            .ask(json!({"action":"call","server":"web","tool":"cut"}))
            .await;
        assert_eq!(out["error"]["kind"], "connect", "{out}");
        assert_eq!(s.sim.called.load(Ordering::SeqCst), 2);
        assert_eq!(s.echo("web", "1").await["ok"], true);
        assert_eq!(s.sim.opened.load(Ordering::SeqCst), 2);
        assert!(s.sim.closed().is_empty());
        s.ask(json!({"action":"cancel","job":job})).await;
        tokio::time::sleep(Duration::from_millis(200)).await;
        assert_eq!(s.sim.closed(), ["s1"]);
        drop(s.bridge);
        assert_eq!(s.sim.closed(), ["s1", "s2"]);
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn a_request_is_one_call_or_one_batch() {
        let s = setup(json!({})).await;
        let echo = json!({"server":"web","tool":"echo","arguments":{"text":"1"}});
        let mut call = echo.clone();
        call["action"] = json!("call");
        call["calls"] = json!([echo, echo]);
        let mut batch = call.clone();
        batch["action"] = json!("batch");
        for both in [call, batch] {
            let out = s.ask(both).await;
            assert_eq!(out["error"]["kind"], "bad_request", "{out}");
        }
        assert_eq!(s.sim.called.load(Ordering::SeqCst), 0);
    }

    /// `stdio_server` as an entry of the profile.
    fn server(env: Value) -> Value {
        let name = format!(
            "{}::stdio_server",
            module_path!().split_once("::").unwrap().1
        );
        let args = ["--exact", &name, "--ignored", "--nocapture"];
        json!({"command":std::env::current_exe().unwrap(),"args":args,"env":env})
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn mcp_over_pipes() {
        let s = setup(json!({"mcp_servers":{
            "fs":server(json!({"KEY":"sesame-2"})),
            "gone":{"command":"no-such-mcp-server"}}}))
        .await;
        assert_eq!(s.echo("fs", "数").await["content"][0]["text"], "\"数\"");
        let pid = |rows: &Value| rows["servers"][0]["pid"].as_u64();
        let first = pid(&s.ask(json!({"action":"list"})).await).unwrap();

        let slow = json!({"action":"call","server":"fs","tool":"slow","waitMs":50});
        let job = s.ask(slow).await["job"].clone();
        let out = s.ask(json!({"action":"cancel","job":job})).await;
        assert_eq!(out["status"], "cancelled");

        // The server dies during a call: reported, not repeated, then replaced.
        let out = s
            .ask(json!({"action":"call","server":"fs","tool":"exit"}))
            .await;
        assert_eq!(out["error"]["kind"], "connect", "{out}");
        assert!(!out.to_string().contains("sesame"), "{out}");
        assert_eq!(s.echo("fs", "back").await["ok"], true);
        let second = pid(&s.ask(json!({"action":"list"})).await).unwrap();
        assert_ne!(first, second);

        let out = s.ask(json!({"action":"ping","server":"gone"})).await;
        assert_eq!(out["error"]["kind"], "connect", "{out}");
        drop(s.bridge);
        assert!(!running(second as u32));
    }

    fn running(pid: u32) -> bool {
        use windows::Win32::{Foundation::*, System::Threading::*};
        unsafe {
            let Ok(process) = OpenProcess(PROCESS_SYNCHRONIZE, false, pid) else {
                return false;
            };
            let state = WaitForSingleObject(process, 0);
            let _ = CloseHandle(process);
            state == WAIT_TIMEOUT
        }
    }

    /// The Hub may exit right after `close`. The server must know by then.
    #[tokio::test(flavor = "multi_thread")]
    async fn close_ends_the_mcp_session_before_it_returns() {
        for slow in [0, 400] {
            let mut s = setup(json!({})).await;
            assert_eq!(s.echo("web", "1").await["ok"], true);
            s.sim.slow_ms.store(slow, Ordering::SeqCst);
            s.bridge.close();
            assert_eq!(s.sim.closed(), ["s1"], "{slow}");
        }
        // A server that does not answer holds nobody up for long.
        let mut s = setup(json!({})).await;
        assert_eq!(s.echo("web", "1").await["ok"], true);
        s.sim.slow_ms.store(60_000, Ordering::SeqCst);
        let at = Instant::now();
        s.bridge.close();
        assert!(at.elapsed() < LEAVE, "{:?}", at.elapsed());
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn close_lets_a_process_leave_before_it_returns() {
        let dir = Scratch::new();
        let bye = dir.0.join("bye");
        let mut s = setup(json!({"mcp_servers":{"fs":server(json!({"BYE":bye}))}})).await;
        assert_eq!(s.echo("fs", "1").await["ok"], true);
        let rows = s.ask(json!({"action":"list"})).await;
        let pid = rows["servers"][0]["pid"].as_u64().unwrap() as u32;
        assert!(running(pid));
        s.bridge.close();
        assert!(!running(pid) && bye.exists());
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn idle_links_close_and_reopen() {
        let s = setup(json!({})).await;
        assert_eq!(s.echo("web", "1").await["ok"], true);
        s.pool.sweep(Duration::from_secs(60)).await;
        assert!(s.sim.closed().is_empty());
        s.pool.sweep(Duration::ZERO).await;
        assert_eq!(s.sim.closed(), ["s1"]);
        let rows = s.ask(json!({"action":"list"})).await;
        assert_eq!(rows["servers"][0]["status"], "idle");
        assert_eq!(s.echo("web", "2").await["ok"], true);
        assert_eq!(s.sim.opened.load(Ordering::SeqCst), 2);
    }
}
