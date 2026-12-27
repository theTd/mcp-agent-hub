//! Stage 2 HTTP client. Only a configured origin can receive the bearer.
use hub_runtime::contract::{key, parse_object, Error};
use reqwest::{redirect, retry, Client, RequestBuilder, StatusCode};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    env,
    io::{self, Read, Write},
    time::Duration,
};

#[cfg(test)]
mod tests;

const HELP: &str = "\
hub wait <handle|wait_url>
hub wait [handle|wait_url] --respond-session SID --request-id RID
         --decision approve|deny --command-id ID
         [--deny-reason TEXT] [--approval-principle TEXT]
hub command                 Read one JSON command from stdin (max 1 MiB)
hub receipt <command_id>    Query a receipt (alias: status)
hub archive <session_id>

Set HUB_TOKEN and either HUB_API_URL or --hub http://127.0.0.1:PORT.
Without a wait target, the reply receipt must supply one.
If delivery is uncertain, check the receipt. Do not resend.";

type ResultJson<T> = Result<T, Value>;

fn error(code: &'static str, message: &str) -> Value {
    let mut body = Error(400, code).body();
    body["message"] = json!(message);
    body
}

fn usage(message: &str) -> Value {
    error("invalid", message)
}

// Accept just the canonical listener address printed by serve. Never derive an
// authority from a wait URL, even if that URL also points to loopback.
fn origin(url: &str) -> ResultJson<String> {
    let base = url.strip_suffix('/').unwrap_or(url);
    base.strip_prefix("http://127.0.0.1:")
        .and_then(|s| s.parse::<u16>().ok())
        .filter(|p| *p != 0 && base == format!("http://127.0.0.1:{p}"))
        .map(|_| base.to_owned())
        .ok_or_else(|| usage("expected http://127.0.0.1:PORT for Hub"))
}

fn id(raw: &str) -> ResultJson<&str> {
    key(raw)
        .then_some(raw)
        .ok_or_else(|| usage("invalid identifier"))
}

fn handle(base: &str, target: &str) -> ResultJson<String> {
    let key = target
        .strip_prefix(&format!("{base}/api/wait/"))
        .unwrap_or(target);
    id(key)
        .map(str::to_owned)
        .map_err(|_| usage("expected a handle or same-origin Hub wait URL"))
}

enum Action {
    Get(String),
    Command,
    Wait(Option<String>, Option<Value>),
}

fn reply_command(options: &mut HashMap<&str, &str>, sid: &str) -> ResultJson<Value> {
    let rid = options
        .remove("--request-id")
        .ok_or_else(|| usage("missing --request-id"))?;
    let cid = options
        .remove("--command-id")
        .ok_or_else(|| usage("missing --command-id"))?;
    let Some(decision @ ("approve" | "deny")) = options.remove("--decision") else {
        return Err(usage("expected --decision approve|deny"));
    };
    let mut payload = json!({"decision": decision});
    if let Some(reason) = options.remove("--deny-reason") {
        payload["deny_reason"] = json!(reason);
    }
    if let Some(principle) = options.remove("--approval-principle") {
        payload["approval_principle"] = json!(principle);
    }
    Ok(json!({
        "v": 1, "command_id": id(cid)?, "action": "respond_to_subagent",
        "target": {"session_id": id(sid)?, "request_id": id(rid)?}, "payload": payload
    }))
}

fn parse(args: &[String], configured: Option<&str>) -> ResultJson<(String, Action)> {
    let mut options = HashMap::new();
    let mut positional = Vec::new();
    let mut words = args.iter().map(String::as_str);
    while let Some(word) = words.next() {
        if word == "--" {
            positional.extend(words);
            break;
        }
        if word.starts_with("--") {
            let value = words
                .next()
                .filter(|s| !s.trim().is_empty())
                .ok_or_else(|| usage("missing option value"))?;
            if options.insert(word, value).is_some() {
                return Err(usage("duplicate option"));
            }
        } else {
            positional.push(word);
        }
    }
    let hub = options.remove("--hub").map(origin).transpose()?;
    let pinned = configured.map(origin).transpose()?;
    if pinned.is_some() && hub.is_some() && hub != pinned {
        return Err(usage("--hub conflicts with HUB_API_URL"));
    }
    let base = pinned
        .or(hub)
        .ok_or_else(|| usage("set HUB_API_URL or --hub"))?;
    let action = match positional.as_slice() {
        ["command"] | ["command", "-"] => Action::Command,
        ["archive", sid] => Action::Get(format!("archive/{}", id(sid)?)),
        ["receipt" | "status", cid] => Action::Get(format!("commands/{}", id(cid)?)),
        ["wait", targets @ ..] if targets.len() <= 1 => {
            let key = targets.first().map(|s| handle(&base, s)).transpose()?;
            let reply = options
                .remove("--respond-session")
                .map(|sid| reply_command(&mut options, sid))
                .transpose()?;
            if key.is_none() && reply.is_none() {
                return Err(usage("wait needs a handle, wait URL or --respond-session"));
            }
            Action::Wait(key, reply)
        }
        _ => return Err(usage("invalid command or arguments; see hub --help")),
    };
    if !options.is_empty() {
        return Err(usage("unknown or misplaced option; see hub --help"));
    }
    Ok((base, action))
}

struct Hub {
    client: Client,
    base: String,
    token: String,
}

impl Hub {
    fn new(base: String, token: String) -> ResultJson<Self> {
        let client = Client::builder()
            .no_proxy()
            .redirect(redirect::Policy::none())
            .retry(retry::never())
            .connect_timeout(Duration::from_secs(5))
            .timeout(Duration::from_secs(30))
            .build()
            .map_err(|_| error("client_error", "could not initialize Hub client"))?;
        Ok(Self {
            client,
            base,
            token,
        })
    }

    async fn exchange(&self, request: RequestBuilder) -> ResultJson<(StatusCode, Value)> {
        let response = request
            .bearer_auth(&self.token)
            .send()
            .await
            .map_err(|_| error("connection_error", "Hub request failed"))?;
        let status = response.status();
        let body = response.json::<Value>().await.ok().filter(Value::is_object);
        if !status.is_success() {
            let mut failure = body.unwrap_or_else(|| error("http_error", "Hub rejected request"));
            failure["http_status"] = json!(status.as_u16());
            return Ok((status, failure));
        }
        body.map(|v| (status, v))
            .ok_or_else(|| error("invalid_response", "expected a JSON object from Hub"))
    }

    async fn get(&self, path: &str) -> ResultJson<Value> {
        let mut request = self.client.get(format!("{}/api/{path}", self.base));
        if path.starts_with("wait/") {
            request = request.timeout(Duration::from_secs(330));
        }
        let (status, body) = self.exchange(request).await?;
        if status.is_success() {
            Ok(body)
        } else {
            Err(body)
        }
    }

    async fn submit(&self, command: &Value) -> ResultJson<Value> {
        let cid = id(command["command_id"].as_str().unwrap_or_default())?;
        let post = self
            .client
            .post(format!("{}/api/commands", self.base))
            .json(command);
        let cause = match self.exchange(post).await {
            Ok((status, body)) if status.is_client_error() => return Err(body),
            Ok((status, body)) if status.is_success() => match receipt(&body, cid) {
                Receipt::Accepted => return Ok(body),
                Receipt::Stopped => return Err(body),
                Receipt::Invalid => error(
                    "invalid_receipt",
                    "missing outcome or mismatched command_id",
                ),
            },
            Ok((_, body)) | Err(body) => body,
        };
        // A receipt for this ID alone cannot prove the lost POST matched its
        // payload. Include the lookup for reconciliation and never replay.
        let mut failure = error("unconfirmed", "command delivery uncertain; do not resend");
        failure["state"] = json!("unconfirmed");
        failure["command_id"] = json!(cid);
        failure["cause"] = cause;
        match self.get(&format!("commands/{cid}")).await {
            Ok(receipt) => failure["receipt"] = receipt,
            Err(e) => failure["lookup_error"] = e,
        }
        Err(failure)
    }

    async fn wait(&self, mut key: Option<String>, reply: Option<Value>) -> ResultJson<Value> {
        if let Some(command) = reply {
            let receipt = self.submit(&command).await?;
            if key.is_none() {
                key = receipt["wait_handle"]
                    .as_str()
                    .or_else(|| receipt["wait_url"].as_str())
                    .map(|target| handle(&self.base, target))
                    .transpose()?;
            }
        }
        let key = key.ok_or_else(|| {
            error(
                "missing_handle",
                "reply submitted; use wait with the original handle",
            )
        })?;
        let path = format!("wait/{key}");
        loop {
            let body = self.get(&path).await?;
            match body["state"].as_str() {
                Some("waiting") => tokio::time::sleep(Duration::from_millis(100)).await,
                Some("error" | "unconfirmed") => return Err(body),
                Some(_) => return Ok(body),
                None => return Err(error("invalid_response", "missing wait state")),
            }
        }
    }
}

#[derive(Debug, PartialEq)]
enum Receipt {
    Accepted,
    Stopped,
    Invalid,
}

fn unconfirmed(body: &Value) -> bool {
    body["state"] == "unconfirmed" || body["delivery"] == "unconfirmed"
}

fn receipt(body: &Value, cid: &str) -> Receipt {
    if body["command_id"] != cid {
        return Receipt::Invalid;
    }
    // status and error describe the session, even on a successful close.
    if body["accepted"] == false
        || body["ok"] == false
        || unconfirmed(body)
        || body["delivery"] == "failed"
    {
        return Receipt::Stopped;
    }
    match body["state"].as_str() {
        Some("accepted" | "confirmed" | "closed") => Receipt::Accepted,
        Some("failed" | "error" | "rejected") => Receipt::Stopped,
        _ => Receipt::Invalid,
    }
}

const MAX_COMMAND: usize = 1024 * 1024;

fn read_command(input: impl Read) -> ResultJson<Value> {
    let mut raw = Vec::new();
    input
        .take(MAX_COMMAND as u64 + 1)
        .read_to_end(&mut raw)
        .map_err(|_| usage("cannot read stdin"))?;
    if raw.len() > MAX_COMMAND {
        return Err(usage("command exceeds 1 MiB"));
    }
    parse_object(&raw).map_err(|_| usage("expected one JSON object with unique keys"))
}

async fn execute(args: &[String]) -> ResultJson<Value> {
    let configured = env::var("HUB_API_URL").ok();
    let (base, action) = parse(args, configured.as_deref())?;
    let token = env::var("HUB_TOKEN")
        .ok()
        .filter(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_graphic()))
        .ok_or_else(|| error("invalid_token", "set HUB_TOKEN to a valid bearer token"))?;
    let hub = Hub::new(base, token)?;
    match action {
        Action::Get(path) => hub.get(&path).await,
        Action::Command => {
            let command = read_command(io::stdin().lock())?;
            hub.submit(&command).await
        }
        Action::Wait(key, reply) => hub.wait(key, reply).await,
    }
}

fn wants_help(args: &[String]) -> bool {
    let help = |word: &String| matches!(word.as_str(), "--help" | "-h");
    match args {
        [] => true,
        [cmd, flag] if !cmd.starts_with('-') => help(flag),
        [cmd, ..] => help(cmd),
    }
}

fn output(result: ResultJson<Value>, mut out: impl Write) -> Result<(), String> {
    let body = match result {
        Err(e) if !unconfirmed(&e) => return Err(e.to_string()),
        Ok(body) | Err(body) => body,
    };
    writeln!(out, "{body}")
        .map_err(|_| error("output_error", "cannot write stdout").to_string())?;
    if unconfirmed(&body) {
        return Err(error("unconfirmed", "check the receipt; do not resend").to_string());
    }
    Ok(())
}

pub async fn run(args: Vec<String>) -> Result<(), String> {
    if wants_help(&args) {
        println!("{HELP}");
        return Ok(());
    }
    output(execute(&args).await, io::stdout().lock())
}
