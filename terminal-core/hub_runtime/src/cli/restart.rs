//! Ask for a restart or another program, and follow that one receipt. The
//! desktop replaces programs, the server only passes the request on.
use super::*;
use tokio::time::{sleep, timeout_at, Instant};

/// The desktop appends to this ID for its own restart command.
const DESKTOP_ID: usize = 120;

pub(super) struct Plan {
    cid: String,
    payload: Value,
    /// Only the desktop can do it. Never replaced by a plain restart.
    explicit: bool,
    wanted: &'static [&'static str],
    timeout: Duration,
    detach: bool,
}

impl Plan {
    pub fn parse(args: &mut Args) -> ResultJson<Self> {
        let cid = args
            .take("--command-id")
            .ok_or_else(|| usage("missing --command-id"))?;
        let exe = args.take("--replace").map(program).transpose()?;
        let sha256 = args.take("--sha256").map(digest).transpose()?;
        let staged = args.flag("--staged");
        let plain = args.flag("--no-auto-upgrade");
        let preview = args.flag("--dry-run");
        let candidate = exe.is_some() || staged;
        if exe.is_some() && staged || plain && candidate {
            return Err(usage(
                "use one of --replace, --staged and --no-auto-upgrade",
            ));
        }
        if sha256.is_some() && exe.is_none() {
            return Err(usage("--sha256 needs --replace"));
        }
        let (op, wanted): (_, &[_]) = match (preview, candidate, plain) {
            (true, ..) => ("preview", &["previewed"]),
            (_, true, _) => ("replace", &["replaced"]),
            (.., true) => ("restart", &["restarted"]),
            _ => ("restart", &["restarted", "replaced"]),
        };
        let mut payload = json!({ "op": op });
        for (name, value) in [
            ("exe", exe.map(Value::from)),
            ("sha256", sha256.map(Value::from)),
            ("staged", staged.then_some(json!(true))),
            ("auto_upgrade", plain.then_some(json!(false))),
        ] {
            if let Some(value) = value {
                payload[name] = value;
            }
        }
        let plan = Self {
            cid: id(cid)?.to_owned(),
            payload,
            explicit: preview || candidate || plain,
            wanted,
            timeout: args
                .seconds("--timeout-seconds")?
                .unwrap_or(Duration::from_secs(300)),
            detach: args.flag("--no-wait"),
        };
        if plan.explicit {
            plan.short_id()?;
        }
        Ok(plan)
    }

    fn short_id(&self) -> ResultJson<()> {
        if self.cid.len() > DESKTOP_ID {
            return Err(usage("--command-id is limited to 120 characters here"));
        }
        Ok(())
    }

    /// A Hub without a desktop knows only the plain restart.
    async fn command(&self, hub: &Hub) -> ResultJson<Value> {
        let desktop = self.explicit || hub.health().await?["desktop"] == true;
        let (action, payload) = if desktop {
            self.short_id()?;
            ("desktop", self.payload.clone())
        } else {
            ("restart", json!({}))
        };
        Ok(json!({"v":1,"command_id":self.cid,"action":action,"payload":payload}))
    }

    pub async fn run(self, hub: Hub) -> ResultJson<(i32, Value)> {
        let end = Instant::now() + self.timeout;
        let (mut sent, mut seen) = (false, Value::Null);
        match timeout_at(end, self.follow(&hub, &mut sent, &mut seen)).await {
            Ok(result) => result.map(|receipt| (0, receipt)),
            Err(_) => Ok((
                2,
                json!({"v":1,"state":"restart_unverified","command_id":self.cid,"receipt":seen,
                "message":if sent {
                    "check the receipt, do not resend; the port may have changed"
                } else {
                    "Hub did not answer in time; nothing was sent"
                }}),
            )),
        }
    }

    /// Send once. Whatever happens to the connection then, only the receipt of
    /// the same ID is read, from the old Hub, the new one or one rolled back.
    async fn follow(&self, hub: &Hub, sent: &mut bool, seen: &mut Value) -> ResultJson<Value> {
        let command = self.command(hub).await?;
        *sent = true;
        *seen = match hub.submit(&command).await {
            Ok(body) => body,
            // The reply was lost. Its receipt is the only evidence.
            Err(mut e) if !e["cause"].is_null() && !self.detach => e["receipt"].take(),
            // The same command was sent before and has already ended.
            Err(e)
                if e["command_id"] == self.cid.as_str()
                    && e["cause"].is_null()
                    && e["http_status"].is_null() =>
            {
                e
            }
            Err(e) => return Err(e),
        };
        let path = format!("commands/{}", self.cid);
        loop {
            let foreign = |name: &str, own: &Value| seen[name].is_string() && seen[name] != *own;
            if foreign("op", &self.payload["op"]) {
                return Err(error("key_reuse", "this ID belongs to another command"));
            }
            if let Some(failure) = failure(seen) {
                return Err(failure);
            }
            match seen["state"].as_str() {
                Some(state) if self.wanted.contains(&state) => return Ok(seen.take()),
                Some("restarted" | "replaced" | "previewed") => {
                    return Err(failed(seen, "unexpected_result", "not what was asked for"))
                }
                // A new Hub starts with this until the desktop has reported.
                Some("unconfirmed") if self.detach => return Err(seen.take()),
                Some(_) if self.detach => return Ok(seen.take()),
                _ => {}
            }
            sleep(Duration::from_millis(200)).await;
            match hub.get(&path).await {
                Ok(body) => *seen = body,
                Err(e) if wait::transient(&e) => {}
                Err(e) => {
                    let mut lost = error("unconfirmed", "the outcome is unknown; do not resend");
                    lost["state"] = json!("unconfirmed");
                    lost["command_id"] = json!(self.cid);
                    lost["receipt"] = seen.take();
                    lost["lookup_error"] = e;
                    return Err(lost);
                }
            }
        }
    }
}

/// The desktop runs elsewhere, so it gets a full path on a local drive.
fn program(raw: &str) -> ResultJson<String> {
    let path = std::path::absolute(raw).ok().filter(|p| p.is_file());
    path.and_then(|p| p.into_os_string().into_string().ok())
        .filter(|p| p.as_bytes()[0].is_ascii_alphabetic() && p[1..].starts_with(":\\"))
        .ok_or_else(|| usage("--replace expects an existing program on a local drive"))
}

fn digest(raw: &str) -> ResultJson<String> {
    let hex = raw.len() == 64 && raw.bytes().all(|b| b.is_ascii_hexdigit());
    hex.then(|| raw.to_ascii_lowercase())
        .ok_or_else(|| usage("--sha256 expects 64 hexadecimal digits"))
}

/// Sessions that did not come back, in either shape a receipt reports them.
fn lost(receipt: &Value) -> Vec<Value> {
    let named = receipt["result"]["sessions"]["lost"].as_array();
    let listed = receipt["sessions"].as_array().into_iter().flatten();
    listed
        .filter(|s| s["state"] == "lost")
        .map(|s| s["session_id"].clone())
        .chain(named.into_iter().flatten().cloned())
        .collect()
}

fn failed(receipt: &Value, code: &str, message: &str) -> Value {
    json!({"v":1,"error":code,"code":code,"message":message,"state":receipt["state"],
        "lost":lost(receipt),"receipt":receipt})
}

/// Why a finished restart, preview or replacement is not a success.
pub(super) fn failure(receipt: &Value) -> Option<Value> {
    let state = receipt["state"].as_str()?;
    let ended = matches!(state, "refused" | "failed" | "cancelled" | "rolled_back");
    if !ended && lost(receipt).is_empty() {
        return None;
    }
    let (code, message) = if ended {
        (state, "the restart or replacement did not happen as asked")
    } else {
        ("sessions_lost", "some sessions were not recovered")
    };
    let text = |name: &str| receipt[name].as_str().filter(|_| ended);
    Some(failed(
        receipt,
        text("code").unwrap_or(code),
        text("message").unwrap_or(message),
    ))
}
