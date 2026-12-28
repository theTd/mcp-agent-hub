//! One live connection to one MCP server: Streamable HTTP, or JSON lines over
//! the pipes of a child process. Only what a tools client needs.
use super::record::NO_WINDOW;
use conpty_session::job::{JobObject, JobPolicy};
use reqwest::{header, redirect, Client, Response, StatusCode};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, HashMap},
    io::{BufRead, BufReader, Read, Write},
    os::windows::{io::AsRawHandle, process::CommandExt},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        mpsc, Arc, Mutex,
    },
    thread,
    time::Duration,
};
use tokio::{
    sync::{oneshot, RwLock},
    time::timeout,
};
use windows::Win32::Foundation::HANDLE;

const PROTOCOL: &str = "2025-06-18";
const MAX_MESSAGE: usize = 32 * 1024 * 1024;
/// The time a server gets to end its session or to leave.
const BYE: Duration = Duration::from_secs(1);

#[derive(Clone, Debug)]
pub enum Spec {
    Http {
        url: String,
        headers: BTreeMap<String, String>,
    },
    Stdio {
        command: String,
        args: Vec<String>,
        env: BTreeMap<String, String>,
    },
}

#[derive(Clone, Debug)]
pub struct Fail {
    pub kind: &'static str,
    pub message: String,
    pub hint: &'static str,
    /// The server certainly did not see the request, so it may be repeated.
    pub unsent: bool,
}
pub fn fail(kind: &'static str, message: impl Into<String>) -> Fail {
    Fail {
        kind,
        message: message.into(),
        hint: "",
        unsent: false,
    }
}
impl Fail {
    pub fn hint(mut self, hint: &'static str) -> Self {
        self.hint = hint;
        self
    }
    fn unsent(mut self) -> Self {
        self.unsent = true;
        self
    }
}
pub type Reply<T> = Result<T, Fail>;

/// The result of our request, or its JSON-RPC error.
fn outcome(mut message: Value) -> Reply<Value> {
    if let Some(e) = message.get("error") {
        let text = e["message"].as_str().unwrap_or("request rejected");
        let kind = match e["code"].as_i64() {
            Some(-32602) => "bad_request",
            _ => "tool_error",
        };
        return Err(fail(kind, text));
    }
    Ok(message["result"].take())
}
/// Servers may ask the client things. We offer no capabilities.
fn answer(request: &Value) -> Option<Value> {
    let id = request.get("id").filter(|id| !id.is_null())?;
    Some(if request["method"] == "ping" {
        json!({"jsonrpc":"2.0","id":id,"result":{}})
    } else {
        json!({"jsonrpc":"2.0","id":id,"error":{"code":-32601,"message":"not supported"}})
    })
}

struct Http {
    client: Client,
    url: String,
    session: Option<String>,
    version: String,
}
impl Http {
    fn post(&self, body: &Value) -> reqwest::RequestBuilder {
        let mut request = self
            .client
            .post(&self.url)
            .header(header::ACCEPT, "application/json, text/event-stream")
            .header("MCP-Protocol-Version", &self.version)
            .json(body);
        if let Some(id) = &self.session {
            request = request.header("Mcp-Session-Id", id);
        }
        request
    }
    async fn send(&self, body: &Value) -> Reply<Response> {
        let response = self.post(body).send().await.map_err(|e| {
            let f = fail("connect", describe(&e));
            if e.is_connect() {
                f.unsent()
            } else {
                f.hint("The call may have run. Check before repeating it.")
            }
        })?;
        match response.status() {
            s if s.is_success() => Ok(response),
            StatusCode::NOT_FOUND if self.session.is_some() => {
                Err(fail("connect", "the MCP session expired").unsent())
            }
            s @ (StatusCode::UNAUTHORIZED | StatusCode::FORBIDDEN) => Err(fail(
                "auth",
                format!("the MCP server answered HTTP {}", s.as_u16()),
            )
            .hint("Its credentials are configured in the Hub, not here.")),
            s => Err(fail(
                "connect",
                format!("the MCP server answered HTTP {}", s.as_u16()),
            )),
        }
    }
    async fn request(&self, id: u64, body: &Value) -> Reply<(Value, Option<String>)> {
        let mut response = self.send(body).await?;
        let session = response
            .headers()
            .get("mcp-session-id")
            .and_then(|v| v.to_str().ok())
            .map(str::to_owned);
        let stream = response
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .is_some_and(|v| v.starts_with("text/event-stream"));
        let mut raw = Vec::new();
        loop {
            let chunk = response.chunk().await;
            let chunk = chunk.map_err(|e| fail("connect", describe(&e)))?;
            let ended = chunk.is_none();
            raw.extend(chunk.unwrap_or_default());
            if raw.len() > MAX_MESSAGE {
                return Err(fail("connect", "the MCP answer exceeds 32 MiB"));
            }
            if stream {
                while let Some(event) = event(&mut raw, ended) {
                    let Ok(message) = serde_json::from_str::<Value>(&event) else {
                        continue;
                    };
                    if message.get("method").is_some() {
                        if let Some(answer) = answer(&message) {
                            let _ = self.send(&answer).await;
                        }
                    } else if message["id"] == id {
                        return Ok((message, session));
                    }
                }
            } else if ended {
                return serde_json::from_slice::<Value>(&raw)
                    .ok()
                    .filter(|m| m["id"] == id)
                    .map(|m| (m, session))
                    .ok_or_else(|| fail("connect", "not an MCP answer"));
            }
            if ended {
                return Err(fail("connect", "the MCP stream ended before the answer")
                    .hint("The call may have run. Check before repeating it."));
            }
        }
    }
}
/// The error chain without the URL, which may hold a secret.
fn describe(e: &reqwest::Error) -> String {
    let mut text = if e.is_connect() {
        "cannot reach the MCP server".to_owned()
    } else {
        "the connection to the MCP server broke".to_owned()
    };
    let mut cause = std::error::Error::source(e);
    while let Some(e) = cause {
        cause = e.source();
        if cause.is_none() {
            text += &format!(": {e}");
        }
    }
    text
}
/// Take the data of the next complete server-sent event off the buffer.
fn event(raw: &mut Vec<u8>, ended: bool) -> Option<String> {
    let mut data: Option<String> = None;
    let mut at = 0;
    while at < raw.len() {
        let end = raw[at..].iter().position(|b| *b == b'\n');
        let (line, next) = match end {
            Some(n) => (&raw[at..at + n], at + n + 1),
            None if ended => (&raw[at..], raw.len()),
            None => return None,
        };
        let line = String::from_utf8_lossy(line.strip_suffix(b"\r").unwrap_or(line));
        at = next;
        if let Some(text) = line.strip_prefix("data:") {
            let text = text.strip_prefix(' ').unwrap_or(text);
            data = Some(data.map_or(text.into(), |d| d + "\n" + text));
        } else if line.is_empty() && data.is_some() {
            raw.drain(..at);
            return data;
        }
    }
    if ended {
        raw.clear();
        return data;
    }
    None
}

type Waiting = Arc<Mutex<Option<HashMap<u64, oneshot::Sender<Value>>>>>;
struct Pipe {
    /// `None` closes the server's input.
    tx: mpsc::Sender<Option<String>>,
    /// `None` once the server closed its output.
    waiting: Waiting,
    child: Mutex<Child>,
    // Ends the server and whatever it started, also when the Hub dies.
    job: JobObject,
    pid: u32,
    errors: Arc<Mutex<Vec<u8>>>,
}
impl Pipe {
    fn open(
        command: &str,
        args: &[String],
        env: &HashMap<String, String>,
        cwd: &Path,
    ) -> Reply<Self> {
        let exe = which(command, env)
            .ok_or_else(|| fail("connect", format!("MCP command not found: {command}")).unsent())?;
        let mut child = Command::new(exe)
            .args(args)
            .env_clear()
            .envs(env)
            .current_dir(cwd)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .creation_flags(NO_WINDOW)
            .spawn()
            .map_err(|e| fail("connect", format!("cannot start {command}: {e}")))?;
        let job = JobObject::new_kill_on_close_with(JobPolicy::KillTree)
            .and_then(|job| job.assign(HANDLE(child.as_raw_handle())).map(|()| job));
        let job = match job {
            Ok(job) => job,
            Err(e) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(fail("internal", format!("cannot contain {command}: {e}")));
            }
        };
        let (tx, rx) = mpsc::channel::<Option<String>>();
        let mut input = child.stdin.take().unwrap();
        let output = child.stdout.take().unwrap();
        let mut noise = child.stderr.take().unwrap();
        let waiting: Waiting = Arc::new(Mutex::new(Some(HashMap::new())));
        let errors = Arc::<Mutex<Vec<u8>>>::default();
        thread::spawn(move || {
            while let Ok(Some(line)) = rx.recv() {
                let sent = input.write_all(line.as_bytes());
                if sent.and_then(|()| input.flush()).is_err() {
                    break;
                }
            }
        });
        let log = errors.clone();
        thread::spawn(move || {
            let mut chunk = [0; 4096];
            while let Ok(n @ 1..) = noise.read(&mut chunk) {
                let mut log = log.lock().unwrap();
                log.extend(&chunk[..n]);
                let extra = log.len().saturating_sub(4096);
                log.drain(..extra);
            }
        });
        let (inbox, back) = (waiting.clone(), tx.clone());
        thread::spawn(move || {
            let mut output = BufReader::new(output);
            loop {
                let mut line = Vec::new();
                let mut limited = (&mut output).take(MAX_MESSAGE as u64);
                match limited.read_until(b'\n', &mut line) {
                    Ok(1..) if line.ends_with(b"\n") => {}
                    _ => break,
                }
                let Ok(message) = serde_json::from_slice::<Value>(&line) else {
                    continue;
                };
                if message.get("method").is_some() {
                    if let Some(answer) = answer(&message) {
                        let _ = back.send(Some(format!("{answer}\n")));
                    }
                } else if let Some(id) = message["id"].as_u64() {
                    let taken = inbox.lock().unwrap().as_mut().and_then(|w| w.remove(&id));
                    if let Some(tx) = taken {
                        let _ = tx.send(message);
                    }
                }
            }
            // Dropping the senders wakes every caller.
            inbox.lock().unwrap().take();
        });
        Ok(Self {
            tx,
            waiting,
            pid: child.id(),
            child: Mutex::new(child),
            job,
            errors,
        })
    }
    fn write(&self, body: &Value) -> bool {
        self.tx.send(Some(format!("{body}\n"))).is_ok()
    }
    fn exited(&self) -> String {
        let log = self.errors.lock().unwrap();
        let log = String::from_utf8_lossy(&log);
        let last = log.trim().lines().last().unwrap_or_default().trim();
        format!("the MCP server process ended. {last}")
    }
    async fn request(&self, id: u64, body: &Value) -> Reply<Value> {
        let (tx, rx) = oneshot::channel();
        let open = match self.waiting.lock().unwrap().as_mut() {
            Some(waiting) => waiting.insert(id, tx).is_none(),
            None => false,
        };
        if !open || !self.write(body) {
            return Err(fail("connect", self.exited()).unsent());
        }
        rx.await.map_err(|_| {
            fail("connect", self.exited()).hint("The call may have run. Check before repeating it.")
        })
    }
}
/// Resolve like a shell would, but only to real programs and npm-style shims.
fn which(command: &str, env: &HashMap<String, String>) -> Option<PathBuf> {
    let known = |p: &Path| {
        let kind = p.extension().map(|e| e.to_ascii_lowercase());
        kind.is_some_and(|e| ["exe", "com", "cmd", "bat"].iter().any(|k| e == *k)) && p.is_file()
    };
    let probe = |base: PathBuf| {
        if known(&base) {
            return Some(base);
        }
        ["exe", "com", "cmd", "bat"].iter().find_map(|ext| {
            let mut name = base.clone().into_os_string();
            name.push(format!(".{ext}"));
            Some(PathBuf::from(name)).filter(|p| known(p))
        })
    };
    if Path::new(command).is_absolute() {
        return probe(command.into());
    }
    if command.contains(['/', '\\', ':']) {
        return None;
    }
    let path = env.iter().find(|(k, _)| k.eq_ignore_ascii_case("PATH"))?.1;
    std::env::split_paths(path)
        .filter(|dir| dir.is_absolute())
        .find_map(|dir| probe(dir.join(command)))
}

enum Wire {
    Http(Http),
    Pipe(Pipe),
}
pub struct Link {
    wire: Wire,
    next: AtomicU64,
    /// Broken or closed. The pool then opens another one.
    dead: AtomicBool,
    /// Held by every request, so that a replaced link ends after the last one.
    users: RwLock<()>,
    /// Whether `close` has run to its end.
    closed: tokio::sync::Mutex<bool>,
}
impl Link {
    pub async fn open(spec: &Spec, env: &HashMap<String, String>, cwd: &Path) -> Reply<Self> {
        let wire = match spec {
            Spec::Http { url, headers } => {
                let mut map = header::HeaderMap::new();
                for (name, value) in headers {
                    let name = header::HeaderName::from_bytes(name.as_bytes());
                    let value = header::HeaderValue::from_str(value);
                    let (Ok(name), Ok(mut value)) = (name, value) else {
                        return Err(fail("bad_request", "invalid header in the MCP config"));
                    };
                    value.set_sensitive(true);
                    map.insert(name, value);
                }
                // A redirect would forward the configured credentials.
                let client = Client::builder()
                    .no_proxy()
                    .redirect(redirect::Policy::none())
                    .default_headers(map)
                    .connect_timeout(Duration::from_secs(10))
                    .build()
                    .map_err(|_| fail("internal", "cannot build an HTTP client"))?;
                Wire::Http(Http {
                    client,
                    url: url.clone(),
                    session: None,
                    version: PROTOCOL.into(),
                })
            }
            Spec::Stdio {
                command,
                args,
                env: own,
            } => {
                let mut env = env.clone();
                env.retain(|k, _| !own.keys().any(|o| o.eq_ignore_ascii_case(k)));
                env.extend(own.clone());
                Wire::Pipe(Pipe::open(command, args, &env, cwd)?)
            }
        };
        let mut link = Self {
            wire,
            next: AtomicU64::new(1),
            dead: AtomicBool::new(false),
            users: RwLock::new(()),
            closed: Default::default(),
        };
        let hello = json!({"protocolVersion":PROTOCOL,"capabilities":{},
            "clientInfo":{"name":"mcp-agent-hub","version":env!("CARGO_PKG_VERSION")}});
        let id = link.id();
        let body = json!({"jsonrpc":"2.0","id":id,"method":"initialize","params":hello});
        let info = match &mut link.wire {
            Wire::Http(http) => {
                let (message, session) = http.request(id, &body).await?;
                let info = outcome(message)?;
                http.session = session;
                if let Some(version) = info["protocolVersion"].as_str() {
                    http.version = version.into();
                }
                info
            }
            Wire::Pipe(pipe) => outcome(pipe.request(id, &body).await?)?,
        };
        let ready = if info["protocolVersion"].is_string() {
            link.notify("notifications/initialized", json!({})).await
        } else {
            Err(fail("connect", "the server does not speak MCP"))
        };
        if ready.is_err() {
            link.close().await;
        }
        ready.map(|()| link)
    }

    fn id(&self) -> u64 {
        self.next.fetch_add(1, Ordering::Relaxed)
    }
    pub fn pid(&self) -> Option<u32> {
        match &self.wire {
            Wire::Pipe(pipe) => Some(pipe.pid),
            Wire::Http(_) => None,
        }
    }
    pub fn alive(&self) -> bool {
        !self.dead.load(Ordering::Acquire)
            && match &self.wire {
                Wire::Pipe(pipe) => pipe.waiting.lock().unwrap().is_some(),
                Wire::Http(_) => true,
            }
    }

    async fn notify(&self, method: &str, params: Value) -> Reply<()> {
        let body = json!({"jsonrpc":"2.0","method":method,"params":params});
        match &self.wire {
            Wire::Http(http) => http.send(&body).await.map(|_| ()),
            Wire::Pipe(pipe) => pipe
                .write(&body)
                .then_some(())
                .ok_or_else(|| fail("connect", pipe.exited())),
        }
    }

    /// One request. When `stop` fires first, the server is told to give up and
    /// the reason becomes the failure.
    pub async fn request(
        &self,
        method: &str,
        params: Value,
        stop: impl std::future::Future<Output = Fail>,
    ) -> Reply<Value> {
        let user = self.users.try_read();
        if user.is_err() || !self.alive() {
            return Err(fail("connect", "the connection was just replaced").unsent());
        }
        let id = self.id();
        let body = json!({"jsonrpc":"2.0","id":id,"method":method,"params":params});
        let work = async {
            match &self.wire {
                Wire::Http(http) => http.request(id, &body).await.map(|(m, _)| m),
                Wire::Pipe(pipe) => pipe.request(id, &body).await,
            }
        };
        let result = tokio::select! {
            result = work => result,
            why = stop => {
                if let Wire::Pipe(pipe) = &self.wire {
                    if let Some(waiting) = pipe.waiting.lock().unwrap().as_mut() {
                        waiting.remove(&id);
                    }
                }
                let note = json!({"requestId":id,"reason":why.kind});
                let note = self.notify("notifications/cancelled", note);
                let _ = timeout(Duration::from_secs(2), note).await;
                return Err(why);
            }
        };
        if result.as_ref().is_err_and(|e| e.kind == "connect") {
            self.dead.store(true, Ordering::Release);
        }
        result.and_then(outcome)
    }

    /// Close a link that was replaced, once nobody waits for an answer on it.
    pub async fn retire(&self) {
        drop(self.users.write().await);
        self.close().await;
    }

    /// End the HTTP session, or let the process leave before it is ended. When
    /// this returns, that has happened or the server had its time.
    pub async fn close(&self) {
        self.dead.store(true, Ordering::Release);
        let mut closed = self.closed.lock().await;
        if *closed {
            return;
        }
        match &self.wire {
            Wire::Http(http) => {
                if let Some(id) = &http.session {
                    let bye = http
                        .client
                        .delete(&http.url)
                        .header("Mcp-Session-Id", id)
                        .header("MCP-Protocol-Version", &http.version)
                        .send();
                    let _ = timeout(BYE, bye).await;
                }
            }
            Wire::Pipe(pipe) => {
                let _ = pipe.tx.send(None);
                for _ in 0..BYE.as_millis() / 30 {
                    if pipe
                        .child
                        .lock()
                        .unwrap()
                        .try_wait()
                        .is_ok_and(|s| s.is_some())
                    {
                        break;
                    }
                    tokio::time::sleep(Duration::from_millis(30)).await;
                }
                let _ = pipe.job.terminate(1);
                let mut child = pipe.child.lock().unwrap();
                let _ = child.kill();
                let _ = child.wait();
            }
        }
        *closed = true;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::{
        io::{AsyncReadExt, AsyncWriteExt},
        net::TcpListener,
    };

    #[tokio::test]
    async fn https_never_becomes_plain_text() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let url = format!("https://{}/hidden", listener.local_addr().unwrap());
        let peer = tokio::spawn(async move {
            let (mut peer, _) = listener.accept().await.unwrap();
            // The record header and handshake type may arrive in separate reads.
            // Keep a short prefix on EOF so the assertion can report the client error.
            let mut seen = Vec::new();
            (&mut peer).take(6).read_to_end(&mut seen).await.unwrap();
            if seen.len() == 6 {
                let plain = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}";
                peer.write_all(plain).await.unwrap();
                let _ = peer.read_to_end(&mut seen).await;
            }
            let again = tokio::time::timeout(Duration::from_millis(300), listener.accept());
            assert!(again.await.is_err(), "a second attempt");
            seen
        });
        let headers = BTreeMap::from([("X-Key".to_owned(), "sesame".to_owned())]);
        let spec = Spec::Http { url, headers };
        let failed = Link::open(&spec, &HashMap::new(), Path::new(".")).await;
        let failed = failed.err().unwrap();
        assert!(failed.kind == "connect" && failed.unsent);
        let seen = peer.await.unwrap();
        // A handshake, and nothing else.
        assert!(
            matches!(seen.as_slice(), [0x16, 3, _, _, _, 1, ..]),
            "expected a TLS ClientHello, received {} bytes: {}",
            seen.len(),
            failed.message
        );
        for secret in ["sesame", "hidden", "X-Key"] {
            let text = String::from_utf8_lossy(&seen).to_lowercase();
            assert!(!text.contains(&secret.to_lowercase()) && !failed.message.contains(secret));
        }
    }

    #[test]
    fn events_survive_any_chunking() {
        let text = ": hi\r\nevent: message\r\ndata: {\"a\":\r\ndata: 1}\r\n\r\ndata: 2\n\ndata: 3";
        for size in 1..text.len() {
            let (mut raw, mut got) = (Vec::new(), Vec::new());
            for chunk in text.as_bytes().chunks(size) {
                raw.extend(chunk);
                while let Some(e) = event(&mut raw, false) {
                    got.push(e);
                }
            }
            while let Some(e) = event(&mut raw, true) {
                got.push(e);
            }
            assert_eq!(got, ["{\"a\":\n1}", "2", "3"], "{size}");
        }
    }

    #[test]
    fn commands_resolve_only_through_the_given_path() {
        let root = std::env::var("SystemRoot").unwrap();
        let env = HashMap::from([("Path".to_owned(), format!(".;{root}\\System32"))]);
        assert!(which("where", &env).is_some());
        for bad in ["..\\where", "sub/where", "C:where", "no-such-tool"] {
            assert!(which(bad, &env).is_none(), "{bad}");
        }
        assert!(which("where", &HashMap::new()).is_none());
    }
}
