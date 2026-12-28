//! Concurrent long polls and blockers. The first to settle ends the command.
use super::{blocker::Blocker, *};
use tokio::{
    task::JoinSet,
    time::{sleep, Instant},
};

const POLL: Duration = Duration::from_secs(25);
const MAX_PAUSE: Duration = Duration::from_secs(5);
// Shorter than the default stall limit, so a stall is seen soon after it.
const SAMPLE: Duration = Duration::from_secs(600);

pub(super) struct Plan {
    pub handles: Vec<String>,
    pub reply: Option<Value>,
    pub blockers: Vec<Blocker>,
    every: Duration,
    window: Option<Duration>,
    stall: Duration,
    cap: Duration,
    retry: Duration,
}

impl Plan {
    pub fn parse(base: Option<&str>, targets: &[&str], args: &mut Args) -> ResultJson<Self> {
        let reply = reply::parse(args)?;
        let mut handles = Vec::new();
        for target in targets {
            let base = base.ok_or_else(|| usage("set HUB_API_URL or --hub"))?;
            let key = handle(base, target)?;
            if !handles.contains(&key) {
                handles.push(key);
            }
        }
        let mut seconds = |name, default| {
            args.seconds(name)
                .map(|v| v.unwrap_or(Duration::from_secs(default)))
        };
        let stall = seconds("--stall-seconds", 1800)?;
        let cap = seconds("--hard-cap-seconds", 10_800)?;
        let retry = seconds("--retry-seconds", 300)?;
        let every = seconds("--watch-poll-seconds", 10)?.max(Duration::from_millis(50));
        let plan = Self {
            window: args.seconds("--max-seconds")?,
            blockers: Blocker::parse(args),
            handles,
            reply,
            every,
            stall,
            cap,
            retry,
        };
        if !plan.needs_hub() && plan.blockers.is_empty() {
            return Err(usage(
                "wait needs a handle, a wait URL, a reply or a --watch-* condition",
            ));
        }
        Ok(plan)
    }

    pub fn needs_hub(&self) -> bool {
        !self.handles.is_empty() || self.reply.is_some()
    }

    pub async fn run(mut self, hub: Option<Hub>) -> ResultJson<(i32, Value)> {
        if let (Some(hub), Some(command)) = (&hub, &self.reply) {
            for key in reply::submit(hub, command).await? {
                if !self.handles.contains(&key) {
                    self.handles.push(key);
                }
            }
        }
        if self.handles.is_empty() && self.blockers.is_empty() {
            return Err(error(
                "missing_handle",
                "reply submitted; use wait with the original handle",
            ));
        }
        let mut tasks = JoinSet::new();
        let mut urls = Vec::new();
        if let Some(hub) = &hub {
            for key in &self.handles {
                urls.push(hub.wait_url(key));
                let (hub, key, retry) = (hub.clone(), key.clone(), self.retry);
                tasks.spawn(async move {
                    let result = poll(&hub, &key, retry).await;
                    (Some(hub.wait_url(&key)), result)
                });
            }
        }
        for blocker in self.blockers {
            let every = self.every;
            tasks.spawn(async move { (None, Ok(blocker.cleared(every).await)) });
        }
        let (limit, code, state) = match self.window.filter(|w| *w <= self.cap) {
            Some(window) => (window, 2, "waiting"),
            None => (self.cap, 5, "hard_cap_reached"),
        };
        let stall = async {
            match &hub {
                Some(hub) if !self.handles.is_empty() && !self.stall.is_zero() => {
                    stalled(hub, &self.handles, self.stall).await
                }
                _ => std::future::pending().await,
            }
        };
        let (code, mut body) = tokio::select! {
            biased;
            Some(done) = tasks.join_next() => {
                let (settled, result) = done.map_err(|_| error("client_error", "wait task failed"))?;
                let others: Vec<_> = urls.iter().filter(|u| Some(*u) != settled.as_ref()).collect();
                let extend = |mut body: Value| {
                    if !others.is_empty() {
                        body["other_wait_urls"] = json!(others);
                    }
                    body
                };
                return result.map(|body| (0, extend(body))).map_err(extend);
            }
            seconds = stall => (4, json!({"state":"stall_detected","stalled_seconds":seconds})),
            _ = sleep(limit) => (code, json!({"state":state,"elapsed_seconds":limit.as_secs_f64()})),
        };
        body["v"] = json!(1);
        body["wait_urls"] = json!(urls);
        Ok((code, body))
    }
}

/// A restarting or busy Hub is not an answer to the wait.
pub(super) fn transient(e: &Value) -> bool {
    match e["http_status"].as_u64() {
        Some(status) => matches!(status, 429 | 502 | 503 | 504),
        None => matches!(
            e["code"].as_str(),
            Some("not_connected" | "connection_error" | "invalid_response")
        ),
    }
}

async fn poll(hub: &Hub, key: &str, retry: Duration) -> ResultJson<Value> {
    let path = format!("wait/{key}?timeout={}", POLL.as_secs());
    let first = Duration::from_millis(250);
    let (mut trouble, mut pause) = (None::<Instant>, first);
    loop {
        let failure = match hub.get(&path).await {
            Ok(body) => match body["state"].as_str() {
                Some("waiting") => {
                    (trouble, pause) = (None, first);
                    sleep(Duration::from_millis(100)).await;
                    continue;
                }
                // The lease moved, the handle is still valid.
                Some("superseded") => body,
                Some("error" | "unconfirmed") => return Err(body),
                Some(_) => return Ok(body),
                None => error("invalid_response", "missing wait state"),
            },
            Err(e) if transient(&e) => e,
            Err(e) => return Err(e),
        };
        let spent = trouble.get_or_insert_with(Instant::now).elapsed();
        if spent >= retry {
            return Err(failure);
        }
        sleep(pause.min(retry - spent)).await;
        pause = (pause * 2).min(MAX_PAUSE);
    }
}

/// What the workers behind these handles last did, or None if that cannot be
/// told: a queued task or a hidden screen is not evidence of a stall.
async fn progress(hub: &Hub, handles: &[String]) -> ResultJson<Option<Vec<Value>>> {
    let mut seen = Vec::new();
    for key in handles {
        let body = hub.get(&format!("wait/{key}?timeout=0&peek=true")).await?;
        // A group lists its members, a session is its own.
        let members = body["members"].as_array().cloned();
        for member in members.unwrap_or_else(|| vec![body]) {
            if member["status"] == "queued" {
                return Ok(None);
            }
            let mut rev = Value::Null;
            if matches!(member["state"].as_str(), Some("waiting")) {
                let sid = id(member["session_id"].as_str().unwrap_or_default())?;
                let screen = hub.get(&format!("sessions/{sid}/screen")).await;
                rev = screen.map_or(Value::Null, |s| s["screen_rev"].clone());
                if rev.is_null() {
                    return Ok(None);
                }
            }
            seen.push(json!([
                member["session_instance"],
                member["revision"],
                member["state"],
                rev
            ]));
        }
    }
    Ok(Some(seen))
}

/// Returns after `limit` without any change in those sessions.
async fn stalled(hub: &Hub, handles: &[String], limit: Duration) -> f64 {
    let (mut seen, mut since) = (None, Instant::now());
    loop {
        if let Ok(now) = progress(hub, handles).await {
            if now.is_none() || now != seen {
                (seen, since) = (now, Instant::now());
            } else if since.elapsed() >= limit {
                return since.elapsed().as_secs_f64();
            }
        }
        sleep(limit.clamp(Duration::from_millis(50), SAMPLE)).await;
    }
}
