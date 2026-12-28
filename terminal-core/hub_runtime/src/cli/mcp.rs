//! MCP from a shell. A worker's bridge credentials reach only the MCP servers
//! of its own session; without them this is a client of the parent /mcp.
use super::*;
use tokio::time::{sleep, Instant};

pub(super) const HELP: &str = "\
hub mcp list
hub mcp ping|tools <server> [--timeout-ms N]
hub mcp call <server> <tool> [--arg KEY=TEXT]... [--arg-json KEY=JSON]...
        [--file ARGS.json|-] [--timeout-ms N] [--wait 30] [--out FILE]
hub mcp batch --file CALLS.json|- [--timeout-ms N] [--wait 30] [--out FILE]
hub mcp job <job_id> [--wait 25 | --cancel] [--out FILE]

Session servers: HUB_BRIDGE_URL and HUB_BRIDGE_TOKEN, or --bridge FILE.
Parent tools: HUB_API_URL (or --hub URL) and HUB_TOKEN, with the server name agent-hub.
One JSON object on stdout. Exit: 0 answered (check isError), 1 failed,
2 usage error or still running (fetch it with job).";

const PARENT: &str = "agent-hub";
const MARGIN: Duration = Duration::from_secs(20);
const MAX_POLL: Duration = Duration::from_secs(60);

fn failure(e: Value) -> Value {
    if e["ok"] == false {
        return e;
    }
    json!({"ok":false,"error":{"kind":e["code"],"message":e["message"],
        "http_status":e["http_status"]}})
}

#[derive(Debug)]
struct Call {
    body: Value,
    wait: Duration,
    timeout: Duration,
    out: Option<String>,
}

fn pair(raw: &str) -> ResultJson<(&str, &str)> {
    raw.split_once('=')
        .filter(|(name, _)| !name.is_empty())
        .ok_or_else(|| usage("expected KEY=VALUE"))
}

/// The bridge body. Field names follow the session pool, hence camel case.
fn parse(args: &mut Args) -> ResultJson<Call> {
    let timeout = args
        .take("--timeout-ms")
        .map(|raw| {
            raw.parse::<u64>()
                .ok()
                .filter(|n| (1..=3_600_000).contains(n))
                .ok_or_else(|| usage("--timeout-ms expects 1 to 3600000"))
        })
        .transpose()?;
    let words = args.words.clone();
    let (mut body, default) = match words.as_slice() {
        ["list"] => (json!({"action":"list"}), 0),
        [action @ ("ping" | "tools"), server] => (json!({"action":action,"server":server}), 0),
        ["call", server, tool] => {
            let mut arguments = args.take("--file").map_or(Ok(json!({})), read_json)?;
            let fields = arguments
                .as_object_mut()
                .ok_or_else(|| usage("--file must hold one JSON object"))?;
            for raw in args.all("--arg") {
                let (name, value) = pair(raw)?;
                fields.insert(name.into(), json!(value));
            }
            for raw in args.all("--arg-json") {
                let (name, value) = pair(raw)?;
                fields.insert(name.into(), parse_json(value.as_bytes())?);
            }
            (
                json!({"action":"call","server":server,"tool":tool,"arguments":arguments}),
                30,
            )
        }
        ["batch"] => {
            let mut calls = read_json(
                args.take("--file")
                    .ok_or_else(|| usage("batch needs --file"))?,
            )?;
            if calls.is_object() {
                calls = calls["calls"].take();
            }
            let list = calls
                .as_array_mut()
                .filter(|list| !list.is_empty() && list.iter().all(Value::is_object))
                .ok_or_else(|| usage("batch expects a list of calls or {\"calls\": [...]}"))?;
            for call in list {
                if let (Some(ms), true) = (timeout, call["timeoutMs"].is_null()) {
                    call["timeoutMs"] = json!(ms);
                }
            }
            (json!({"action":"batch","calls":calls}), 30)
        }
        ["job", job] if args.flag("--cancel") => (json!({"action":"cancel","job":job}), 0),
        ["job", job] => (json!({"action":"job","job":job}), 25),
        _ => return Err(usage("invalid mcp command; see hub mcp --help")),
    };
    let mut wait = Duration::ZERO;
    if default > 0 {
        wait = args
            .seconds("--wait")?
            .unwrap_or(Duration::from_secs(default));
        body["waitMs"] = json!(wait.as_millis() as u64);
    }
    if let (Some(ms), true) = (timeout, body.get("server").is_some()) {
        body["timeoutMs"] = json!(ms);
    }
    body["v"] = json!(1);
    Ok(Call {
        body,
        wait,
        timeout: Duration::from_millis(timeout.unwrap_or(0)),
        out: args.take("--out").map(str::to_owned),
    })
}

/// Bridge credentials, if any. A partial set fails: it must never fall back
/// to the parent's bearer.
fn bridge(args: &mut Args) -> ResultJson<Option<Hub>> {
    let (url, secret) = if let Some(path) = args.take("--bridge") {
        let file = read_json(path)?;
        let text = |name: &str| file[name].as_str().unwrap_or_default().to_owned();
        (text("hub_url"), text("token"))
    } else if env::var_os("HUB_BRIDGE_URL").is_some() || env::var_os("HUB_BRIDGE_TOKEN").is_some() {
        let url = env::var("HUB_BRIDGE_URL").unwrap_or_default();
        (url, token("HUB_BRIDGE_TOKEN")?)
    } else {
        return Ok(None);
    };
    if secret.is_empty() || !secret.bytes().all(|b| b.is_ascii_graphic()) {
        return Err(error("invalid_token", "invalid bridge token"));
    }
    let base = url.strip_suffix("/api/bridge").unwrap_or(&url);
    Hub::new(origin(base)?, secret).map(Some)
}

impl Hub {
    async fn post(&self, path: &str, body: &Value, limit: Duration) -> ResultJson<Value> {
        let request = self
            .client
            .post(format!("{}{path}", self.base))
            .header("accept", "application/json, text/event-stream")
            .timeout(limit.max(Duration::from_secs(10)) + MARGIN)
            .json(body);
        let (status, body) = self.exchange(request).await?;
        if status.is_success() {
            Ok(body)
        } else {
            Err(body)
        }
    }

    /// Long job waits are split so no single request outlives the server's poll.
    async fn forward(&self, call: &mut Call) -> ResultJson<Value> {
        let end = Instant::now() + call.wait;
        let job = call.body["action"] == "job";
        loop {
            let mut slice = call.wait.max(call.timeout);
            if job {
                slice = end.duration_since(Instant::now()).min(MAX_POLL);
                call.body["waitMs"] = json!(slice.as_millis() as u64);
            }
            let body = self.post("/api/bridge", &call.body, slice).await?;
            if !job || body["status"] != "running" || Instant::now() >= end {
                return Ok(body);
            }
            sleep(Duration::from_millis(200)).await;
        }
    }

    async fn rpc(&self, method: &str, params: Value, limit: Duration) -> ResultJson<Value> {
        let packet = json!({"jsonrpc":"2.0","id":1,"method":method,"params":params});
        let mut body = self.post("/mcp", &packet, limit).await?;
        if let Some(e) = body.get("error") {
            let message = e["message"].as_str().unwrap_or("MCP request rejected");
            return Err(error("mcp_error", message));
        }
        if body["id"] != 1 || !body["result"].is_object() {
            return Err(error("invalid_response", "expected an MCP result"));
        }
        Ok(body["result"].take())
    }

    async fn parent_call(&self, call: &Value, limit: Duration) -> ResultJson<Value> {
        if call["server"] != PARENT {
            return Err(usage("the parent endpoint has one server: agent-hub"));
        }
        let arguments = call.get("arguments").cloned().unwrap_or(json!({}));
        let params = json!({"name":call["tool"],"arguments":arguments});
        let mut result = self.rpc("tools/call", params, limit).await?;
        result["ok"] = json!(true);
        result["status"] = json!("done");
        Ok(result)
    }

    async fn parent(&self, call: &Call) -> ResultJson<Value> {
        let (body, limit) = (&call.body, call.wait.max(call.timeout));
        let action = body["action"].as_str().unwrap();
        if matches!(action, "ping" | "tools") && body["server"] != PARENT {
            return Err(usage("the parent endpoint has one server: agent-hub"));
        }
        match action {
            "list" => {
                let params = json!({"protocolVersion":"2025-11-25","capabilities":{},
                    "clientInfo":{"name":"hub-cli","version":env!("CARGO_PKG_VERSION")}});
                let info = self.rpc("initialize", params, limit).await?;
                Ok(json!({"ok":true,"servers":[{"name":PARENT,"info":info["serverInfo"]}]}))
            }
            "ping" => self
                .rpc("ping", json!({}), limit)
                .await
                .map(|_| json!({"ok":true})),
            "tools" => {
                let list = self.rpc("tools/list", json!({}), limit).await?;
                Ok(json!({"ok":true,"tools":list["tools"]}))
            }
            "call" => self.parent_call(body, limit).await,
            "batch" => {
                let mut results = Vec::new();
                for item in body["calls"].as_array().unwrap() {
                    let result = self.parent_call(item, limit).await;
                    results.push(result.unwrap_or_else(failure));
                }
                let ok = results.iter().all(|r| r["ok"] == true);
                Ok(json!({"ok":ok,"results":results}))
            }
            _ => Err(usage(
                "jobs belong to session servers; use hub wait for workers",
            )),
        }
    }
}

fn save(path: &str, body: &Value) -> ResultJson<Value> {
    let text = format!("{body:#}");
    fs::write(path, &text)
        .map_err(|e| error("output_error", &format!("cannot write {path}: {e}")))?;
    Ok(
        json!({"ok":body["ok"],"status":body["status"],"job":body["job"],
        "isError":body["isError"],"writtenTo":path,"bytes":text.len()}),
    )
}

fn prepare(raw: &[String]) -> ResultJson<(Hub, bool, Call)> {
    let mut args = Args::new(raw)?;
    let hub_flag = args.take("--hub").map(origin).transpose()?;
    let session = bridge(&mut args)?;
    let scoped = session.is_some();
    let hub = match session {
        Some(hub) => {
            // Bridge credentials choose both the origin and its token. A parent
            // flag beside them is ambiguous and must never redirect that token.
            if hub_flag.is_some() {
                return Err(usage("use --bridge (or bridge env) or --hub, not both"));
            }
            hub
        }
        None => {
            let pinned = env::var("HUB_API_URL")
                .ok()
                .as_deref()
                .map(origin)
                .transpose()?;
            if pinned.is_some() && hub_flag.is_some() && hub_flag != pinned {
                return Err(usage("--hub conflicts with HUB_API_URL"));
            }
            connect(pinned.or(hub_flag))?
        }
    };
    let call = parse(&mut args)?;
    args.finish()?;
    Ok((hub, scoped, call))
}

fn code(body: &Value) -> i32 {
    match body {
        b if b["ok"] == false => 1,
        b if b["status"] == "running" => 2,
        _ => 0,
    }
}

pub(super) async fn run(raw: &[String]) -> (i32, Value) {
    let (hub, scoped, mut call) = match prepare(raw) {
        Ok(ready) => ready,
        Err(e) => return (2, failure(e)),
    };
    let result = if scoped {
        hub.forward(&mut call).await
    } else {
        hub.parent(&call).await
    };
    let body = result.unwrap_or_else(failure);
    let code = code(&body);
    match call.out {
        Some(path) => match save(&path, &body) {
            Ok(summary) => (code, summary),
            // The call itself ran: keep its answer.
            Err(e) => {
                let mut e = failure(e);
                e["result"] = body;
                (1, e)
            }
        },
        None => (code, body),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn call(words: &[&str]) -> ResultJson<Call> {
        let words: Vec<_> = words.iter().map(|w| w.to_string()).collect();
        let mut args = Args::new(&words)?;
        let call = parse(&mut args)?;
        args.finish()?;
        Ok(call)
    }

    #[test]
    fn arguments_keep_their_types() {
        let words = "call fs read --arg id=00123 --arg eq=a=b --arg-json n=3 --timeout-ms 9";
        let body = call(&words.split(' ').collect::<Vec<_>>()).unwrap().body;
        assert_eq!(
            body,
            json!({"v":1,"action":"call","server":"fs","tool":"read","waitMs":30000,
                "timeoutMs":9,"arguments":{"id":"00123","eq":"a=b","n":3}})
        );
        let body = call(&["job", "j/1", "--cancel"]).unwrap().body;
        assert_eq!(body, json!({"v":1,"action":"cancel","job":"j/1"}));
        for bad in [
            &["call", "fs"][..],
            &["call", "fs", "x", "--arg", "novalue"],
            &["call", "fs", "x", "--arg-json", "n={\"a\":1,\"a\":2}"],
            &["call", "fs", "x", "--arg-json", "n=1,\"m\":2"],
            &["list", "--wait", "3"],
            &["ping", "fs", "--timeout-ms", "0"],
            &["batch"],
            &["job"],
        ] {
            assert_eq!(call(bad).unwrap_err()["code"], "invalid", "{bad:?}");
        }
    }

    #[test]
    fn tool_errors_are_answers_and_bridge_errors_are_not() {
        assert_eq!(code(&json!({"ok":true,"isError":true})), 0);
        assert_eq!(code(&json!({"ok":true,"status":"running"})), 2);
        assert_eq!(code(&failure(usage("x"))), 1);
        let native = json!({"ok":false,"error":{"kind":"server_down"}});
        assert_eq!(failure(native.clone()), native);
    }

    static ENV: std::sync::Mutex<()> = std::sync::Mutex::new(());

    /// Restores every HUB_* variable a test touches, even when it fails.
    struct Vars(Vec<(&'static str, Option<std::ffi::OsString>)>);
    impl Vars {
        fn set(pairs: &[(&'static str, Option<&str>)]) -> Self {
            let old = pairs
                .iter()
                .map(|(name, value)| {
                    let old = std::env::var_os(name);
                    match value {
                        Some(value) => std::env::set_var(name, value),
                        None => std::env::remove_var(name),
                    }
                    (*name, old)
                })
                .collect();
            Self(old)
        }
    }
    impl Drop for Vars {
        fn drop(&mut self) {
            for (name, value) in self.0.drain(..) {
                match value {
                    Some(value) => std::env::set_var(name, value),
                    None => std::env::remove_var(name),
                }
            }
        }
    }

    fn probe(words: &[&str]) -> ResultJson<(String, bool)> {
        let raw: Vec<String> = words.iter().map(|word| word.to_string()).collect();
        prepare(&raw).map(|(hub, scoped, _)| (hub.base, scoped))
    }

    #[test]
    fn mcp_takes_the_same_parent_origin_and_token_rules_as_other_commands() {
        let _lock = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let _clean = Vars::set(&[
            ("HUB_TOKEN", Some("synthetic")),
            ("HUB_API_URL", None),
            ("HUB_BRIDGE_URL", None),
            ("HUB_BRIDGE_TOKEN", None),
        ]);
        assert_eq!(
            probe(&["--hub", "http://127.0.0.1:9999", "list"]).unwrap(),
            ("http://127.0.0.1:9999".into(), false)
        );
        // A second parent address is a conflict, an identical one is not.
        let _api = Vars::set(&[("HUB_API_URL", Some("http://127.0.0.1:9998"))]);
        assert_eq!(probe(&["list"]).unwrap().0, "http://127.0.0.1:9998");
        assert_eq!(
            probe(&["--hub", "http://127.0.0.1:9999", "list"]).unwrap_err()["code"],
            "invalid"
        );
        drop(_api);
        let _same = Vars::set(&[("HUB_API_URL", Some("http://127.0.0.1:9999"))]);
        assert_eq!(
            probe(&["--hub", "http://127.0.0.1:9999", "list"]).unwrap(),
            ("http://127.0.0.1:9999".into(), false)
        );
        drop(_same);
        // Only the canonical loopback origin is accepted, stamped before any token.
        for bad in [
            "http://localhost:9999",
            "http://127.0.0.1:9999/api",
            "http://127.0.0.1:9999@other",
            "https://127.0.0.1:9999",
            "http://127.0.0.1:0",
        ] {
            assert_eq!(
                probe(&["--hub", bad, "list"]).unwrap_err()["code"],
                "invalid",
                "{bad}"
            );
        }
    }

    #[test]
    fn bridge_credentials_never_yield_to_a_parent_origin() {
        let _lock = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let _clean = Vars::set(&[
            ("HUB_TOKEN", Some("parent-secret")),
            ("HUB_API_URL", Some("http://localhost:not-a-hub")),
            ("HUB_BRIDGE_URL", Some("http://127.0.0.1:7777/api/bridge")),
            ("HUB_BRIDGE_TOKEN", Some("bridge-secret")),
        ]);
        // The session bridge wins and the unusable parent URL is never read.
        assert_eq!(
            probe(&["list"]).unwrap(),
            ("http://127.0.0.1:7777".into(), true)
        );
        // A parent flag beside bridge credentials is refused, never combined.
        let conflict = probe(&["--hub", "http://127.0.0.1:9999", "list"]).unwrap_err();
        assert_eq!(conflict["code"], "invalid");
        // Half a bridge never falls back to the parent's token, with or without --hub.
        let _half = Vars::set(&[
            ("HUB_BRIDGE_TOKEN", None),
            ("HUB_API_URL", Some("http://127.0.0.1:9999")),
        ]);
        assert_eq!(probe(&["list"]).unwrap_err()["code"], "invalid_token");
        assert_eq!(
            probe(&["--hub", "http://127.0.0.1:9999", "list"]).unwrap_err()["code"],
            "invalid_token"
        );
    }

    #[test]
    fn a_bridge_file_is_never_redirected_by_hub_flag() {
        let _lock = ENV.lock().unwrap_or_else(|e| e.into_inner());
        let _clean = Vars::set(&[
            ("HUB_TOKEN", Some("parent-secret")),
            ("HUB_API_URL", Some("http://localhost:not-a-hub")),
            ("HUB_BRIDGE_URL", None),
            ("HUB_BRIDGE_TOKEN", None),
        ]);
        let path = std::env::temp_dir().join(format!("hub-cli-bridge-{}.json", std::process::id()));
        std::fs::write(
            &path,
            r#"{"hub_url":"http://127.0.0.1:7778/api/bridge","token":"file-secret"}"#,
        )
        .unwrap();
        let file = path.to_str().unwrap();
        let scoped = probe(&["--bridge", file, "list"]).unwrap();
        assert_eq!(scoped, ("http://127.0.0.1:7778".into(), true));
        let conflict =
            probe(&["--bridge", file, "--hub", "http://127.0.0.1:9999", "list"]).unwrap_err();
        assert_eq!(conflict["code"], "invalid");
        let _ = std::fs::remove_file(&path);
    }
}
