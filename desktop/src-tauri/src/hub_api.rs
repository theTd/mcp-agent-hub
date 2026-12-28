//! The hub's v1 HTTP API as the shell uses it, over connections that are proven to end in the hub
//! process this app started. The desktop's Bearer token goes nowhere else.
//!
//! Each request opens its own loopback connection. Before the first byte is written, the system's
//! TCP table must name our hub as the owner of the other end. Its PID cannot be reused meanwhile,
//! because `ProcessRef` holds the process, and an established connection keeps its owner. There is
//! no pool, no proxy and no redirect, so nothing is ever sent over a connection that was not checked.

use std::net::SocketAddr;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;

use crate::hub_profile::Token;
use crate::hub_wire::{self, Summary};
use crate::windows_process::{connection_owner, loopback, ProcessRef};

const TIMEOUT: Duration = Duration::from_secs(5);
const CONNECT_TIMEOUT: Duration = Duration::from_secs(2);
/// How long the hub may hold a summary request that is waiting for a change.
const LONG_POLL_SECS: u64 = 25;
const MAX_HEAD: usize = 64 * 1024;
const MAX_BODY: usize = 64 * 1024 * 1024;

/// The hub that answered, by the process this app started.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HubInfo {
    pub pid: u32,
    pub port: u16,
}

#[derive(Debug, PartialEq, Eq)]
pub enum RestartError {
    SessionCountChanged,
    Refused(String),
    /// The hub may have accepted. Nothing may be done twice, and nothing may be reported as done.
    Unconfirmed,
}

impl std::fmt::Display for RestartError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::SessionCountChanged => f.write_str("活跃会话数量已变化，请重新确认"),
            Self::Refused(reason) => write!(f, "优雅重启已中止（{reason}）"),
            Self::Unconfirmed => f.write_str("无法确认 Hub 已接受优雅重启，操作已中止"),
        }
    }
}

pub const BUSY: &str = "仍有未结束的轮次，请等待完成或先中断";

/// Only an explicit answer from the hub is a refusal. Anything else leaves the outcome open.
fn restart_error(status: u16, body: &[u8]) -> RestartError {
    let body: Value = serde_json::from_slice(body).unwrap_or_default();
    if !(400..500).contains(&status) {
        return RestartError::Unconfirmed;
    }
    RestartError::Refused(match body["code"].as_str() {
        Some("busy") => BUSY.into(),
        Some("restart_unsupervised") => "当前 Hub 不是由桌面应用启动的".into(),
        _ => format!(
            "HTTP {status} {}",
            body["message"].as_str().unwrap_or_default()
        )
        .trim()
        .to_owned(),
    })
}

/// Why a request has no answer.
#[derive(Debug, PartialEq, Eq)]
pub enum LinkError {
    /// Whoever holds the port is not the hub this app started. Nothing was sent.
    Unverified,
    /// No connection. Nothing was sent.
    Unreachable(String),
    /// The connection failed after the request went out.
    Broken(String),
}

impl std::fmt::Display for LinkError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Unverified => f.write_str("端口另一端不是本应用启动的 Hub，未发送任何内容"),
            Self::Unreachable(why) => write!(f, "无法连接 Hub：{why}"),
            Self::Broken(why) => write!(f, "Hub 没有给出完整响应：{why}"),
        }
    }
}

pub struct Answer {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

/// A request to forward. `authorized` adds the desktop's token.
pub struct Outgoing<'a> {
    pub method: &'a str,
    /// Path and query.
    pub target: &'a str,
    pub headers: &'a [(String, String)],
    pub body: &'a [u8],
    pub authorized: bool,
}

#[derive(Clone)]
pub struct HubApi {
    port: u16,
    token: Token,
    process: ProcessRef,
}

impl HubApi {
    pub fn new(port: u16, token: &Token, process: ProcessRef) -> Self {
        HubApi {
            port,
            token: token.clone(),
            process,
        }
    }

    async fn connect(&self) -> Result<TcpStream, LinkError> {
        let server = loopback(self.port);
        let unreachable = |why: String| LinkError::Unreachable(why);
        let stream = tokio::time::timeout(CONNECT_TIMEOUT, TcpStream::connect(server))
            .await
            .map_err(|_| unreachable("连接超时".into()))?
            .map_err(|error| unreachable(error.to_string()))?;
        let Ok(SocketAddr::V4(client)) = stream.local_addr() else {
            return Err(unreachable("连接没有本机地址".into()));
        };
        // The row is there as soon as the handshake is; a few tries cover a table read in between.
        for _ in 0..20 {
            match connection_owner(server, client) {
                Some(pid) if pid == self.process.pid() => return Ok(stream),
                Some(_) => break,
                None => tokio::time::sleep(Duration::from_millis(5)).await,
            }
        }
        Err(LinkError::Unverified)
    }

    /// One request on one verified connection.
    pub async fn send(
        &self,
        request: Outgoing<'_>,
        timeout: Duration,
    ) -> Result<Answer, LinkError> {
        let bytes = self
            .encode(&request)
            .ok_or_else(|| LinkError::Unreachable("请求无效".into()))?;
        let mut stream = self.connect().await?;
        let exchange = async {
            stream.write_all(&bytes).await.map_err(|e| e.to_string())?;
            read_answer(&mut stream, request.method == "HEAD").await
        };
        tokio::time::timeout(timeout, exchange)
            .await
            .unwrap_or_else(|_| Err("超时".into()))
            .map_err(LinkError::Broken)
    }

    /// `None` for anything that could end a line early and smuggle in a second request.
    fn encode(&self, request: &Outgoing<'_>) -> Option<Vec<u8>> {
        let plain = |text: &str| !text.is_empty() && text.bytes().all(|b| b.is_ascii_graphic());
        let value = |text: &str| !text.contains(|c: char| c.is_control());
        if !plain(request.method)
            || !plain(request.target)
            || !request.target.starts_with('/')
            || request.headers.iter().any(|(n, v)| !plain(n) || !value(v))
        {
            return None;
        }
        let mut head = format!(
            "{} {} HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nConnection: close\r\nContent-Length: {}\r\n",
            request.method,
            request.target,
            self.port,
            request.body.len()
        );
        if request.authorized {
            head += &format!("Authorization: Bearer {}\r\n", self.token.as_str());
        }
        for (name, value) in request.headers {
            head += &format!("{name}: {value}\r\n");
        }
        Some([head.as_bytes(), b"\r\n", request.body].concat())
    }

    async fn call(
        &self,
        method: &str,
        target: &str,
        body: Option<&Value>,
        timeout: Duration,
    ) -> Result<Answer, LinkError> {
        let body = body.map(Value::to_string).unwrap_or_default();
        let headers = [("Content-Type".to_owned(), "application/json".to_owned())];
        self.send(
            Outgoing {
                method,
                target,
                headers: if body.is_empty() { &[] } else { &headers },
                body: body.as_bytes(),
                authorized: true,
            },
            timeout,
        )
        .await
    }

    async fn get(&self, target: &str, timeout: Duration) -> Result<Value, String> {
        let answer = self
            .call("GET", target, None, timeout)
            .await
            .map_err(|error| error.to_string())?;
        if answer.status != 200 {
            return Err(format!("HTTP {}", answer.status));
        }
        serde_json::from_slice(&answer.body).map_err(|_| "Hub 返回的不是 JSON".into())
    }

    /// The hub this app started answers and accepts this desktop's token.
    pub async fn health(&self, timeout: Duration) -> Result<HubInfo, String> {
        let body = self.get("/health", timeout).await?;
        if body["ok"] == true && body["v"] == 1 {
            Ok(HubInfo {
                pid: self.process.pid(),
                port: self.port,
            })
        } else {
            Err("/health 返回的内容不是 Hub v1".into())
        }
    }

    /// Counts of every unarchived session, and what the console's own sessions wait for. With
    /// `after`, the hub answers only once something changed after that point or time is up.
    pub async fn summary(&self, after: Option<i64>) -> Result<Summary, String> {
        let path = "/api/desktop/summary";
        let body = match after {
            None => self.get(path, TIMEOUT).await?,
            Some(seq) => {
                self.get(
                    &format!("{path}?after={seq}&timeout={LONG_POLL_SECS}"),
                    Duration::from_secs(LONG_POLL_SECS) + TIMEOUT,
                )
                .await?
            }
        };
        serde_json::from_value(body)
            .ok()
            .filter(|summary: &Summary| summary.v == 1)
            .ok_or_else(|| "会话摘要格式无效".into())
    }

    /// Ask the hub to exit with the supervised-restart code. `id` names the durable receipt.
    pub async fn restart(&self, id: &str) -> Result<(), RestartError> {
        let command = json!({"v": 1, "command_id": id, "action": "restart", "payload": {}});
        let answer = match self
            .call("POST", "/api/commands", Some(&command), TIMEOUT)
            .await
        {
            Ok(answer) => answer,
            Err(LinkError::Broken(_)) => return Err(RestartError::Unconfirmed),
            // Not a byte reached the hub.
            Err(error) => return Err(RestartError::Refused(error.to_string())),
        };
        if !(200..300).contains(&answer.status) {
            return Err(restart_error(answer.status, &answer.body));
        }
        match serde_json::from_slice::<Value>(&answer.body) {
            Ok(receipt) if receipt["state"] == "restarting" => Ok(()),
            _ => Err(RestartError::Unconfirmed),
        }
    }

    pub async fn receipt(&self, id: &str) -> Result<Value, String> {
        if !hub_wire::receipt_id(id) {
            return Err("命令号无效".into());
        }
        self.get(&format!("/api/commands/{id}"), TIMEOUT).await
    }
}

async fn read_answer(stream: &mut TcpStream, head_only: bool) -> Result<Answer, String> {
    let mut buffer = Vec::with_capacity(16 * 1024);
    let head = loop {
        if let Some(end) = find(&buffer, b"\r\n\r\n") {
            break end;
        }
        if buffer.len() > MAX_HEAD {
            return Err("响应头过大".into());
        }
        fill(stream, &mut buffer).await?;
    };
    let mut body = buffer.split_off(head + 4);
    let text = std::str::from_utf8(&buffer[..head]).map_err(|_| "响应头不是文本")?;
    let mut lines = text.split("\r\n");
    let status = lines
        .next()
        .and_then(|line| line.strip_prefix("HTTP/1.1 "))
        .and_then(|line| line.get(..3)?.parse::<u16>().ok())
        .filter(|status| *status >= 200)
        .ok_or("状态行无效")?;
    let headers: Vec<(String, String)> = lines
        .map(|line| {
            let (name, value) = line.split_once(':').ok_or("响应头无效")?;
            Ok((name.to_owned(), value.trim().to_owned()))
        })
        .collect::<Result<_, &str>>()?;
    let header = |wanted: &str| {
        let found = headers.iter().find(|(n, _)| n.eq_ignore_ascii_case(wanted));
        found.map(|(_, value)| value.as_str())
    };
    if head_only || matches!(status, 204 | 304) {
        body.clear();
    } else if header("Transfer-Encoding").is_some_and(|v| v.eq_ignore_ascii_case("chunked")) {
        body = read_chunks(stream, body).await?;
    } else {
        let length = header("Content-Length")
            .and_then(|value| value.parse::<usize>().ok())
            .filter(|length| *length <= MAX_BODY)
            .ok_or("响应长度无效")?;
        while body.len() < length {
            fill(stream, &mut body).await?;
        }
        body.truncate(length);
    }
    Ok(Answer {
        status,
        headers,
        body,
    })
}

async fn read_chunks(stream: &mut TcpStream, mut raw: Vec<u8>) -> Result<Vec<u8>, String> {
    let (mut body, mut at) = (Vec::new(), 0);
    loop {
        let line = loop {
            if let Some(end) = find(&raw[at..], b"\r\n") {
                break at + end;
            }
            fill(stream, &mut raw).await?;
        };
        let size = std::str::from_utf8(&raw[at..line])
            .ok()
            .and_then(|text| usize::from_str_radix(text.split(';').next()?.trim(), 16).ok())
            .filter(|size| body.len() + size <= MAX_BODY)
            .ok_or("分块长度无效")?;
        if size == 0 {
            return Ok(body);
        }
        let (start, end) = (line + 2, line + 2 + size);
        while raw.len() < end + 2 {
            fill(stream, &mut raw).await?;
        }
        body.extend_from_slice(&raw[start..end]);
        // What is decoded is not needed again.
        raw.drain(..end + 2);
        at = 0;
    }
}

async fn fill(stream: &mut TcpStream, buffer: &mut Vec<u8>) -> Result<(), String> {
    match stream.read_buf(buffer).await {
        Ok(0) => Err("连接提前关闭".into()),
        Ok(_) => Ok(()),
        Err(error) => Err(error.to_string()),
    }
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

/// This process stands for the hub: its own listeners are the "hub" of a test.
#[cfg(test)]
pub fn api_for_test(port: u16, token: &str) -> HubApi {
    let own = crate::windows_process::process_identity(std::process::id()).unwrap();
    HubApi::new(
        port,
        &Token::for_test(token),
        ProcessRef::open(own).unwrap(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::process::{Command, Stdio};

    const TOKEN: &str = "synthetic-token-0001";

    fn block_on<F: std::future::Future>(f: F) -> F::Output {
        tauri::async_runtime::block_on(f)
    }

    /// Accept one connection, answer it with `reply` and return everything it sent.
    fn once(reply: Vec<u8>) -> (u16, std::thread::JoinHandle<Vec<u8>>) {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let served = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            stream
                .set_read_timeout(Some(Duration::from_millis(400)))
                .unwrap();
            let mut seen = Vec::new();
            let mut buffer = [0; 4096];
            while let Ok(n @ 1..) = stream.read(&mut buffer) {
                seen.extend_from_slice(&buffer[..n]);
                if find(&seen, b"\r\n\r\n").is_some() {
                    break;
                }
            }
            let _ = stream.write_all(&reply);
            seen
        });
        (port, served)
    }

    #[test]
    fn a_listener_that_is_not_the_hub_never_receives_a_byte() {
        // The "hub" is another live process; the listener on its port reports itself healthy.
        let mut other = Command::new("cmd.exe")
            .args(["/d", "/c", "more >nul"])
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .spawn()
            .unwrap();
        let healthy = b"HTTP/1.1 200 OK\r\nContent-Length: 17\r\n\r\n{\"ok\":true,\"v\":1}";
        let (port, served) = once(healthy.to_vec());
        let api = HubApi::new(
            port,
            &Token::for_test(TOKEN),
            ProcessRef::of_child(&other).unwrap(),
        );
        let error = block_on(api.health(TIMEOUT)).unwrap_err();
        assert_eq!(error, LinkError::Unverified.to_string());
        assert_eq!(served.join().unwrap(), b"", "no request, no Authorization");
        // Nor does a restart that was never delivered count as possibly accepted.
        let (port, served) = once(healthy.to_vec());
        let api = HubApi { port, ..api };
        assert!(matches!(
            block_on(api.restart("r")),
            Err(RestartError::Refused(_))
        ));
        assert_eq!(served.join().unwrap(), b"");
        drop(other.stdin.take());
        other.wait().unwrap();
    }

    #[test]
    fn the_verified_hub_gets_the_token_and_its_answer_is_read_whole() {
        let chunked = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n\
            6;x=1\r\n{\"ok\":\r\nb\r\ntrue,\"v\":1}\r\n0\r\n\r\n";
        let (port, served) = once(chunked.to_vec());
        let info = block_on(api_for_test(port, TOKEN).health(TIMEOUT)).unwrap();
        assert_eq!((info.pid, info.port), (std::process::id(), port));
        let seen = String::from_utf8(served.join().unwrap()).unwrap();
        assert!(seen.starts_with("GET /health HTTP/1.1\r\n"), "{seen}");
        assert!(seen.contains(&format!("\r\nHost: 127.0.0.1:{port}\r\n")));
        assert!(seen.contains(&format!("\r\nAuthorization: Bearer {TOKEN}\r\n")));

        for broken in [
            "HTTP/1.1 200 OK\r\nContent-Length: 40\r\n\r\n{\"ok\":true,\"v\":1}",
            "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n6\r\n{\"ok\"",
            "HTTP/1.1 200 OK\r\n\r\n{\"ok\":true,\"v\":1}",
            "HTTP/1.0 200 OK\r\nContent-Length: 0\r\n\r\n",
            "",
        ] {
            let (port, served) = once(broken.into());
            let error = block_on(api_for_test(port, TOKEN).health(TIMEOUT)).unwrap_err();
            assert!(error.contains("没有给出完整响应"), "{broken:?}: {error}");
            served.join().unwrap();
        }
    }

    #[test]
    fn a_request_cannot_carry_a_second_one() {
        let api = api_for_test(1, TOKEN);
        let encode = |method, target, header: (&str, &str)| {
            api.encode(&Outgoing {
                method,
                target,
                headers: &[(header.0.into(), header.1.into())],
                body: b"",
                authorized: false,
            })
        };
        let plain = encode("GET", "/a?b=%20", ("Accept", "text/html, */*")).unwrap();
        assert!(!String::from_utf8(plain).unwrap().contains("Authorization"));
        assert_eq!(encode("GET", "/a b", ("Accept", "x")), None);
        assert_eq!(encode("GET", "a", ("Accept", "x")), None);
        assert_eq!(encode("GET /x", "/a", ("Accept", "x")), None);
        assert_eq!(encode("GET", "/a", ("Accept", "x\r\nA: b")), None);
        assert_eq!(encode("GET", "/a", ("Acc ept", "x")), None);
        for id in ["", "../sessions", "a?b", "a/b", "a b"] {
            assert_eq!(block_on(api.receipt(id)).unwrap_err(), "命令号无效");
        }
    }

    #[test]
    fn only_an_explicit_refusal_is_a_refusal() {
        let refused = |status, body: &str| match restart_error(status, body.as_bytes()) {
            RestartError::Refused(reason) => reason,
            other => panic!("{other:?}"),
        };
        assert!(refused(409, r#"{"v":1,"code":"busy","message":"x"}"#).contains("未结束"));
        assert!(refused(409, r#"{"v":1,"code":"restart_unsupervised"}"#).contains("桌面应用"));
        assert_eq!(
            refused(403, r#"{"code":"forbidden","message":"owner only"}"#),
            "HTTP 403 owner only"
        );
        assert_eq!(
            restart_error(503, br#"{"code":"busy"}"#),
            RestartError::Unconfirmed
        );
    }
}
