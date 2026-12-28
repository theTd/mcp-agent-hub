//! HTTP client for parents and operators. Rules live in the server; only a
//! configured origin can receive the bearer.
use hub_runtime::contract::{key, parse_object, Error};
use reqwest::{redirect, retry, Client, RequestBuilder, StatusCode};
use serde_json::{json, Value};
use std::{
    env, fs,
    io::{self, Read, Write},
    time::Duration,
};

mod audit;
mod blocker;
mod mcp;
mod reply;
mod restart;
#[cfg(test)]
mod tests;
mod wait;

const HELP: &str = "\
hub wait <handle|wait_url>... [--watch-absent PATH] [--watch-exists PATH]
         [--watch-cmd CMD] [--max-seconds N] [--stall-seconds 1800]
         [--hard-cap-seconds 10800] [--retry-seconds 300]
hub wait [handle|wait_url...] --respond-session SID --request-id RID --command-id ID
         --decision approve|approve_session|deny | --option-index N | --answer TEXT
         | --deny-reason TEXT [--custom-input TEXT] [--approval-principle TEXT]
         [--principle-one-off] [--principle-group-scope]
hub wait [handle...] --command-id ID --respond-file FILE|- | --respond-json JSON
hub command                 Read one JSON command from stdin (max 1 MiB)
hub receipt <command_id>    Query a receipt (alias: status)
hub archive <session_id>
hub screen <session_id>
hub sessions | hub profiles
hub audit [session_id...] [--replay] [--csv NEW_FILE]
hub restart --command-id ID [--no-auto-upgrade | --staged | --replace EXE [--sha256 HEX]]
         [--dry-run] [--no-wait] [--timeout-seconds 300]
hub mcp list|ping|tools|call|batch|job   (see hub mcp --help)
hub guide                   Instructions for parent agents

Set HUB_TOKEN and either HUB_API_URL or --hub http://127.0.0.1:PORT.
Exit: 0 result, 2 window over, 3 error or partial failure, 4 stalled, 5 hard cap.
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
    Receipt(String),
    Command,
    Wait(wait::Plan),
    Restart(restart::Plan),
    Audit(audit::Plan),
}

const FLAGS: [&str; 8] = [
    "--cancel",
    "--dry-run",
    "--no-auto-upgrade",
    "--no-wait",
    "--principle-one-off",
    "--principle-group-scope",
    "--replay",
    "--staged",
];
const REPEATED: [&str; 5] = [
    "--arg",
    "--arg-json",
    "--watch-absent",
    "--watch-exists",
    "--watch-cmd",
];

struct Args<'a> {
    words: Vec<&'a str>,
    options: Vec<(&'a str, &'a str)>,
}

impl<'a> Args<'a> {
    fn new(args: &'a [String]) -> ResultJson<Self> {
        let (mut found, mut options) = (Vec::new(), Vec::<(&str, &str)>::new());
        let mut words = args.iter().map(String::as_str);
        while let Some(word) = words.next() {
            if word == "--" {
                found.extend(words);
                break;
            }
            if !word.starts_with("--") {
                found.push(word);
                continue;
            }
            if !REPEATED.contains(&word) && options.iter().any(|(name, _)| *name == word) {
                return Err(usage("duplicate option"));
            }
            let value = if FLAGS.contains(&word) {
                ""
            } else {
                words
                    .next()
                    .filter(|s| !s.trim().is_empty())
                    .ok_or_else(|| usage("missing option value"))?
            };
            options.push((word, value));
        }
        Ok(Self {
            words: found,
            options,
        })
    }

    fn all(&mut self, name: &str) -> Vec<&'a str> {
        let found = self.options.iter().filter(|(n, _)| *n == name);
        let values = found.map(|(_, value)| *value).collect();
        self.options.retain(|(n, _)| *n != name);
        values
    }

    fn take(&mut self, name: &str) -> Option<&'a str> {
        self.all(name).pop()
    }

    fn flag(&mut self, name: &str) -> bool {
        self.take(name).is_some()
    }

    fn seconds(&mut self, name: &str) -> ResultJson<Option<Duration>> {
        self.take(name)
            .map(|raw| {
                raw.parse()
                    .ok()
                    .filter(|n| (0.0..=604_800.0).contains(n))
                    .map(Duration::from_secs_f64)
                    .ok_or_else(|| usage(&format!("{name} expects seconds, at most 604800")))
            })
            .transpose()
    }

    fn finish(self) -> ResultJson<()> {
        match self.options.first() {
            None => Ok(()),
            Some((name, _)) => Err(usage(&format!(
                "unknown or misplaced option {name}; see hub --help"
            ))),
        }
    }
}

fn parse(args: &[String], configured: Option<&str>) -> ResultJson<(Option<String>, Action)> {
    let mut args = Args::new(args)?;
    let hub = args.take("--hub").map(origin).transpose()?;
    let pinned = configured.map(origin).transpose()?;
    if pinned.is_some() && hub.is_some() && hub != pinned {
        return Err(usage("--hub conflicts with HUB_API_URL"));
    }
    let base = pinned.or(hub);
    let words = args.words.clone();
    let action = match words.as_slice() {
        ["command"] | ["command", "-"] => Action::Command,
        ["archive", sid] => Action::Get(format!("archive/{}", id(sid)?)),
        ["receipt" | "status", cid] => Action::Receipt(format!("commands/{}", id(cid)?)),
        ["screen", sid] => Action::Get(format!("sessions/{}/screen", id(sid)?)),
        [list @ ("sessions" | "profiles")] => Action::Get((*list).into()),
        ["wait", targets @ ..] => {
            Action::Wait(wait::Plan::parse(base.as_deref(), targets, &mut args)?)
        }
        ["restart"] => Action::Restart(restart::Plan::parse(&mut args)?),
        ["audit", sids @ ..] => Action::Audit(audit::Plan::parse(sids, &mut args)?),
        _ => return Err(usage("invalid command or arguments; see hub --help")),
    };
    args.finish()?;
    Ok((base, action))
}

#[derive(Clone)]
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
        let response = request.bearer_auth(&self.token).send().await.map_err(|e| {
            if e.is_connect() {
                error("not_connected", "Hub is not listening; nothing was sent")
            } else {
                error("connection_error", "Hub request failed")
            }
        })?;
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
        self.fetch(&format!("api/{path}")).await
    }

    async fn health(&self) -> ResultJson<Value> {
        self.fetch("health").await
    }

    async fn fetch(&self, path: &str) -> ResultJson<Value> {
        let mut request = self.client.get(format!("{}/{path}", self.base));
        if path.starts_with("api/wait/") {
            request = request.timeout(Duration::from_secs(60));
        }
        let (status, body) = self.exchange(request).await?;
        if status.is_success() {
            Ok(body)
        } else {
            Err(body)
        }
    }

    fn wait_url(&self, handle: &str) -> String {
        format!("{}/api/wait/{handle}", self.base)
    }

    async fn submit(&self, command: &Value) -> ResultJson<Value> {
        let cid = id(command["command_id"].as_str().unwrap_or_default())?;
        let post = self
            .client
            .post(format!("{}/api/commands", self.base))
            .json(command);
        let cause = match self.exchange(post).await {
            Ok((status, body))
                if status.is_client_error()
                    || (status == StatusCode::SERVICE_UNAVAILABLE
                        && body["code"] == "review_pending") =>
            {
                return Err(body)
            }
            Err(body) if body["code"] == "not_connected" => return Err(body),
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
        // Cancelling a queued start is a success, a cancelled replacement is not.
        Some("cancelled") if body["op"].is_string() => Receipt::Stopped,
        Some(
            "accepted" | "confirmed" | "cleared" | "deleted" | "closing" | "closed" | "queued"
            | "starting" | "cancelled" | "restarting" | "restarted" | "confirming" | "working"
            | "previewed" | "replaced",
        ) => Receipt::Accepted,
        Some("failed" | "error" | "rejected" | "refused" | "rolled_back") => Receipt::Stopped,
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

/// Any JSON value, with the same unique-key rule as commands.
fn parse_json(raw: &[u8]) -> ResultJson<Value> {
    let raw = raw.strip_prefix(b"\xef\xbb\xbf").unwrap_or(raw);
    let wrapped = [b"{\"value\":".as_slice(), raw, b"}"].concat();
    parse_object(&wrapped)
        .ok()
        .filter(|v| v.as_object().is_some_and(|o| o.len() == 1))
        .map(|mut v| v["value"].take())
        .ok_or_else(|| usage("expected one JSON value with unique keys"))
}

/// A UTF-8 JSON file, or stdin for "-", up to 1 MiB.
fn read_json(path: &str) -> ResultJson<Value> {
    let mut raw = Vec::new();
    let limit = MAX_COMMAND as u64 + 1;
    let read = if path == "-" {
        io::stdin().lock().take(limit).read_to_end(&mut raw)
    } else {
        fs::File::open(path).and_then(|f| f.take(limit).read_to_end(&mut raw))
    };
    read.map_err(|e| usage(&format!("cannot read {path}: {e}")))?;
    if raw.len() > MAX_COMMAND {
        return Err(usage("JSON input exceeds 1 MiB"));
    }
    parse_json(&raw)
}

fn token(name: &str) -> ResultJson<String> {
    env::var(name)
        .ok()
        .filter(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_graphic()))
        .ok_or_else(|| {
            error(
                "invalid_token",
                &format!("set {name} to a valid bearer token"),
            )
        })
}

fn connect(base: Option<String>) -> ResultJson<Hub> {
    let base = base.ok_or_else(|| usage("set HUB_API_URL or --hub"))?;
    Hub::new(base, token("HUB_TOKEN")?)
}

/// The exit code and the JSON for stdout. Errors exit 3 through `output`.
async fn execute(args: &[String]) -> ResultJson<(i32, Value)> {
    let configured = env::var("HUB_API_URL").ok();
    let (base, action) = parse(args, configured.as_deref())?;
    let body = match action {
        Action::Wait(plan) if !plan.needs_hub() => return plan.run(None).await,
        Action::Wait(plan) => return plan.run(Some(connect(base)?)).await,
        Action::Restart(plan) => return plan.run(connect(base)?).await,
        Action::Audit(plan) => plan.run(connect(base)?).await?,
        Action::Get(path) => connect(base)?.get(&path).await?,
        Action::Receipt(path) => {
            let body = connect(base)?.get(&path).await?;
            let restart = body["op"].is_string() || body["sessions"].is_array();
            // The query worked, but what it found is no success.
            let code = if restart && restart::failure(&body).is_some() {
                3
            } else {
                0
            };
            return Ok((code, body));
        }
        Action::Command => {
            let hub = connect(base)?;
            hub.submit(&read_command(io::stdin().lock())?).await?
        }
    };
    Ok((0, body))
}

fn wants_help(args: &[String]) -> bool {
    let help = |word: &String| matches!(word.as_str(), "--help" | "-h");
    match args {
        [] => true,
        [cmd, flag] if !cmd.starts_with('-') => help(flag),
        [cmd, ..] => help(cmd),
    }
}

fn print(body: &Value, mut out: impl Write) -> Result<(), String> {
    writeln!(out, "{body}")
        .and_then(|()| out.flush())
        .map_err(|_| error("output_error", "cannot write stdout").to_string())
}

// Failures the caller must reconcile keep their full body on stdout.
fn output(result: ResultJson<Value>, out: impl Write) -> Result<(), String> {
    let rejected = |body: &Value| body["state"] == "respond_error";
    let body = match result {
        Err(e) if !unconfirmed(&e) && !rejected(&e) => return Err(e.to_string()),
        Ok(body) | Err(body) => body,
    };
    print(&body, out)?;
    if unconfirmed(&body) {
        return Err(error("unconfirmed", "check the receipt; do not resend").to_string());
    }
    if rejected(&body) {
        let hint = "a reply failed; read responses on stdout before answering again";
        return Err(error("respond_error", hint).to_string());
    }
    Ok(())
}

// main() maps errors to 3. Other codes leave here, after stdout is flushed.
fn finish(code: i32, body: &Value) -> Result<(), String> {
    print(body, io::stdout().lock())?;
    if code != 0 {
        std::process::exit(code);
    }
    Ok(())
}

pub async fn run(args: Vec<String>) -> Result<(), String> {
    if args.first().is_some_and(|cmd| cmd == "claude-hook") {
        // The hook owns its input, output and blocking I/O.
        return tokio::task::spawn_blocking(move || hub_runtime::engines::claude::hook(&args[1..]))
            .await
            .map_err(|_| "claude-hook failed".to_owned())?;
    }
    if wants_help(&args) {
        let mcp = args.first().is_some_and(|cmd| cmd == "mcp");
        println!("{}", if mcp { mcp::HELP } else { HELP });
        return Ok(());
    }
    match args[0].as_str() {
        "guide" if args.len() == 1 => {
            print!("{}", include_str!("parent_guide.md"));
            Ok(())
        }
        "mcp" => {
            let (code, body) = mcp::run(&args[1..]).await;
            finish(code, &body)
        }
        _ => match execute(&args).await {
            Ok((code, body)) if code != 0 => finish(code, &body),
            result => output(result.map(|(_, body)| body), io::stdout().lock()),
        },
    }
}
