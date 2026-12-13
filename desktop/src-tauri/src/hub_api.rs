//! The few hub REST calls the shell needs. Always 127.0.0.1, never through a proxy.

use std::time::Duration;

use serde::Deserialize;
use serde_json::Value;

pub const SERVICE_NAME: &str = "mcp-agent-hub";

#[derive(Debug, Clone, Deserialize)]
pub struct HubInfo {
    pub service: String,
    pub version: Option<String>,
    #[serde(default)]
    pub pid: u32,
    #[serde(default)]
    pub port: u16,
    #[serde(default)]
    pub repo: String,
    #[serde(default)]
    pub started_at: String,
    #[serde(default)]
    pub shutdown_enabled: bool,
}

impl HubInfo {
    pub fn is_agent_hub(&self) -> bool {
        self.service == SERVICE_NAME
    }
}

#[derive(Debug, Clone, Deserialize)]
pub struct SessionSummary {
    #[serde(default)]
    pub status: String,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Deserialize)]
#[serde(from = "LiveCounts")]
pub struct SessionCounts {
    pub live: usize,
    pub waiting: usize,
    pub running: usize,
    pub starting: usize,
}

#[derive(Default, Deserialize)]
struct LiveCounts {
    #[serde(alias = "waiting_parent")]
    waiting: usize,
    running: usize,
    starting: usize,
}

impl From<LiveCounts> for SessionCounts {
    fn from(counts: LiveCounts) -> Self {
        Self {
            live: counts.waiting.saturating_add(counts.running).saturating_add(counts.starting),
            waiting: counts.waiting,
            running: counts.running,
            starting: counts.starting,
        }
    }
}

pub fn count_sessions(sessions: &[SessionSummary]) -> SessionCounts {
    let mut counts = LiveCounts::default();
    for session in sessions {
        match session.status.as_str() {
            "waiting_parent" => counts.waiting += 1,
            "running" => counts.running += 1,
            "starting" => counts.starting += 1,
            _ => {}
        }
    }
    counts.into()
}

#[derive(Debug, Deserialize)]
struct SessionsReply {
    #[serde(default)]
    sessions: Vec<SessionSummary>,
}

#[derive(Debug, Deserialize)]
pub struct RestartPreview {
    pub live_session_count: usize,
}

#[derive(Debug, Clone, serde::Serialize)]
pub struct RestartRequest<'a> {
    pub mode: &'a str,
    pub restart_id: Option<&'a str>,
    pub continue_unfinished_turns: bool,
    pub resume_crashed: bool,
    pub session_ids: Option<&'a [String]>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub expected_live_session_count: Option<usize>,
}

impl<'a> RestartRequest<'a> {
    pub fn new(mode: &'a str, restart_id: Option<&'a str>) -> Self {
        Self {
            mode,
            restart_id,
            continue_unfinished_turns: true,
            resume_crashed: false,
            session_ids: None,
            expected_live_session_count: None,
        }
    }
}

#[derive(Debug, Deserialize)]
pub struct RestartAccepted {
    #[serde(default)]
    pub session_count: usize,
}

#[derive(Debug, PartialEq, Eq)]
pub enum RestartError {
    SessionCountChanged,
    Refused(String),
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

fn restart_error(code: u16, body: &str) -> RestartError {
    if code == 409
        && serde_json::from_str::<Value>(body)
            .is_ok_and(|body| body["code"] == "live_session_count_changed")
    {
        RestartError::SessionCountChanged
    } else if (400..500).contains(&code) {
        RestartError::Refused(http_error_text("graceful-restart", code, body))
    } else {
        RestartError::Unconfirmed
    }
}

#[derive(Debug, Deserialize)]
pub struct TelemetryEvents {
    pub global_seq: u64,
    pub events: Vec<Value>,
    #[serde(default, alias = "session_counts")]
    pub counts: Option<SessionCounts>,
}

#[derive(Debug, Clone, Deserialize, serde::Serialize)]
pub struct RestartConsoleResult {
    pub restart_id: String,
    pub finished_at: String,
    pub target_count: u32,
    pub restored_count: u32,
    pub failed_count: u32,
    pub skipped_count: u32,
    pub failed_sessions: Vec<RestartFailedSession>,
}

#[derive(Debug, Clone, Deserialize, serde::Serialize)]
pub struct RestartFailedSession {
    pub session_id: String,
    pub code: String,
}

/// The hub's restart progress: `idle` → `stopping` → `resuming` → `ready` (or `failed`).
#[derive(Debug, Clone, Default, Deserialize, serde::Serialize)]
pub struct RestartStatus {
    #[serde(default)]
    pub ok: bool,
    #[serde(default)]
    pub phase: String,
    #[serde(default)]
    pub restart_id: Option<String>,
    #[serde(default)]
    pub mode: Option<String>,
    #[serde(default)]
    pub target_count: u32,
    #[serde(default)]
    pub resumed_count: u32,
    #[serde(default)]
    pub skipped_count: u32,
    #[serde(default)]
    pub failed_count: u32,
    #[serde(default)]
    pub console_result: Option<RestartConsoleResult>,
}

impl RestartStatus {
    /// The shell stops polling here: nothing more will change until the next request.
    pub fn is_terminal(&self) -> bool {
        matches!(self.phase.as_str(), "ready" | "failed" | "idle")
    }
}

/// One `HTTP <code> …` line with the hub's own `detail`, so the error view says why the hub refused
/// instead of only naming a status code.
fn http_error_text(what: &str, code: u16, body: &str) -> String {
    let detail = serde_json::from_str::<Value>(body)
        .ok()
        .and_then(|value| {
            value
                .get("detail")
                .or_else(|| value.get("error"))
                .or_else(|| value.get("message"))
                .map(|d| match d {
                    Value::String(s) => s.trim().to_string(),
                    other => other.to_string(),
                })
        })
        .unwrap_or_else(|| body.trim().to_string());
    let hint = match code {
        404 => "（Hub 可能是旧版本，不支持优雅重启）",
        403 => "（Hub 拒绝了关闭令牌）",
        409 => "（Hub 当前状态不允许重启）",
        _ => "",
    };
    if detail.is_empty() {
        format!("HTTP {code} {what}{hint}")
    } else {
        format!("HTTP {code} {what}: {detail}{hint}")
    }
}

#[derive(Clone)]
pub struct HubApi {
    client: reqwest::Client,
    base: String,
}

impl HubApi {
    pub fn new(port: u16) -> Self {
        let client = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_secs(2))
            .build()
            .expect("build direct loopback Hub client");
        HubApi {
            client,
            base: format!("http://127.0.0.1:{port}"),
        }
    }

    async fn get_json<T: serde::de::DeserializeOwned>(
        &self,
        path: &str,
        timeout: Duration,
    ) -> Result<T, String> {
        let resp = self
            .client
            .get(format!("{}{}", self.base, path))
            .timeout(timeout)
            .send()
            .await
            .map_err(|e| e.to_string())?;
        if !resp.status().is_success() {
            return Err(format!("HTTP {}", resp.status()));
        }
        resp.json::<T>().await.map_err(|e| e.to_string())
    }

    pub async fn info(&self, timeout: Duration) -> Result<HubInfo, String> {
        self.get_json("/api/hub/info", timeout).await
    }

    pub async fn sessions(&self) -> Result<Vec<SessionSummary>, String> {
        let reply: SessionsReply = self
            .get_json("/api/sessions", Duration::from_secs(5))
            .await?;
        Ok(reply.sessions)
    }

    /// Ask an owned hub to stop the way Ctrl+C does. The token goes only into the header.
    pub async fn shutdown(&self, token: &str) -> Result<(), String> {
        let resp = self
            .client
            .post(format!("{}/api/hub/shutdown", self.base))
            .header("X-Hub-Shutdown-Token", token)
            .timeout(Duration::from_secs(5))
            .send()
            .await
            .map_err(|e| e.to_string())?;
        if resp.status().is_success() {
            Ok(())
        } else {
            Err(format!("HTTP {}", resp.status()))
        }
    }

    /// Ask an owned hub to stop *and plan a restart*: it archives the live sessions, remembers them
    /// in `resume_on_start.json`, and stops. `202 Accepted` (and a plain `200`) both mean accepted;
    /// a `404` means the running hub predates this endpoint.
    pub async fn graceful_restart(
        &self,
        token: &str,
        request: &RestartRequest<'_>,
    ) -> Result<RestartAccepted, RestartError> {
        let resp = self
            .client
            .post(format!("{}/api/hub/graceful-restart", self.base))
            .header("X-Hub-Shutdown-Token", token)
            .json(request)
            .timeout(Duration::from_secs(5))
            .send()
            .await
            .map_err(|_| RestartError::Unconfirmed)?;
        let code = resp.status().as_u16();
        let text = resp.text().await.unwrap_or_default();
        if (200..300).contains(&code) {
            return Ok(serde_json::from_str(&text).unwrap_or(RestartAccepted { session_count: 0 }));
        }
        Err(restart_error(code, &text))
    }

    pub async fn restart_preview(&self, token: &str) -> Result<RestartPreview, String> {
        self.client
            .get(format!(
                "{}/api/hub/desktop-update/restart-preview",
                self.base
            ))
            .header("X-Hub-Shutdown-Token", token)
            .timeout(Duration::from_secs(5))
            .send()
            .await
            .and_then(reqwest::Response::error_for_status)
            .map_err(|e| e.to_string())?
            .json()
            .await
            .map_err(|e| e.to_string())
    }

    /// `GET /api/hub/restart-status`: how far the hub got with resuming after a planned restart.
    pub async fn restart_status(&self, timeout: Duration) -> Result<RestartStatus, String> {
        let resp = self
            .client
            .get(format!("{}/api/hub/restart-status", self.base))
            .timeout(timeout)
            .send()
            .await
            .map_err(|e| e.to_string())?;
        let code = resp.status().as_u16();
        let text = resp.text().await.unwrap_or_default();
        if !(200..300).contains(&code) {
            return Err(http_error_text("restart-status", code, &text));
        }
        serde_json::from_str(&text).map_err(|e| format!("restart-status 不是 JSON：{e}"))
    }

    /// The desktop projection shares a cursor with legacy telemetry. An older Hub may
    /// ignore the view query and return its legacy events, in which case only counts need a fallback.
    pub async fn desktop_telemetry(&self, after_seq: u64) -> Result<TelemetryEvents, String> {
        let desktop = self.get_json(
            &format!("/api/telemetry/events?after_seq={after_seq}&view=desktop"),
            Duration::from_secs(5),
        ).await;
        let mut reply: TelemetryEvents = match desktop {
            Ok(reply) => reply,
            Err(error) if error.starts_with("HTTP 400")
                || error.starts_with("HTTP 404")
                || error.starts_with("HTTP 422")
                || !error.starts_with("HTTP ") && error.contains("decod") =>
            {
                self.get_json(
                    &format!("/api/telemetry/events?session_id=all&after_seq={after_seq}"),
                    Duration::from_secs(5),
                ).await?
            }
            Err(error) => return Err(error),
        };
        if reply.counts.is_none() {
            reply.counts = self.sessions().await.ok().map(|rows| count_sessions(&rows));
        }
        Ok(reply)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn session(status: &str) -> SessionSummary {
        SessionSummary {
            status: status.into(),
        }
    }

    #[test]
    fn counts_live_and_waiting() {
        let list: Vec<SessionSummary> = [
            "starting",
            "running",
            "waiting_parent",
            "completed",
            "exited",
            "terminated",
        ]
        .iter()
        .map(|s| session(s))
        .collect();
        let c = count_sessions(&list);
        assert_eq!(c.live, 3);
        assert_eq!(c.waiting, 1);
    }

    #[test]
    fn desktop_projection_uses_only_live_statuses() {
        let reply: TelemetryEvents = serde_json::from_str(
            r#"{"global_seq":24,"events":[],"counts":{"live":100,"waiting":2,"running":3,"starting":4,"queued":91}}"#,
        ).unwrap();
        assert_eq!(reply.counts.unwrap(), SessionCounts { live: 9, waiting: 2, running: 3, starting: 4 });
    }

    #[test]
    fn info_parses_the_hub_answer() {
        let info: HubInfo = serde_json::from_str(
            r#"{"service":"mcp-agent-hub","pid":12,"port":4465,"repo":"E:\\r","started_at":"x","shutdown_enabled":true}"#,
        )
        .unwrap();
        assert!(info.is_agent_hub());
        assert_eq!(
            (info.pid, info.port, info.shutdown_enabled),
            (12, 4465, true)
        );
        let other: HubInfo = serde_json::from_str(r#"{"service":"something-else"}"#).unwrap();
        assert!(!other.is_agent_hub());
    }

    #[test]
    fn restart_status_parses_a_full_and_a_sparse_answer() {
        let full: RestartStatus = serde_json::from_str(
            r#"{"ok":true,"phase":"resuming","restart_id":"r-1","mode":"hub","target_count":3,"resumed_count":1,"skipped_count":1,"failed_count":1}"#,
        )
        .unwrap();
        assert_eq!(full.phase, "resuming");
        assert_eq!(full.restart_id.as_deref(), Some("r-1"));
        assert_eq!(
            (
                full.target_count,
                full.resumed_count,
                full.skipped_count,
                full.failed_count
            ),
            (3, 1, 1, 1)
        );
        assert!(!full.is_terminal());

        // A hub that has no restart in mind answers with idle and nulls instead of omitting keys.
        let idle: RestartStatus = serde_json::from_str(
            r#"{"ok":true,"phase":"idle","restart_id":null,"mode":null,"target_count":0,"resumed_count":0,"skipped_count":0,"failed_count":0}"#,
        )
        .unwrap();
        assert!(idle.is_terminal());
        assert_eq!(idle.restart_id, None);
    }

    #[test]
    fn error_text_keeps_the_hub_detail_and_names_the_code() {
        assert_eq!(
            http_error_text("graceful-restart", 404, r#"{"detail":"Not Found"}"#),
            "HTTP 404 graceful-restart: Not Found（Hub 可能是旧版本，不支持优雅重启）"
        );
        assert_eq!(
            http_error_text("graceful-restart", 409, r#"{"detail":"Hub 正在恢复会话"}"#),
            "HTTP 409 graceful-restart: Hub 正在恢复会话（Hub 当前状态不允许重启）"
        );
        assert_eq!(
            http_error_text("restart-status", 500, ""),
            "HTTP 500 restart-status"
        );
    }

    #[test]
    fn restart_count_conflict_is_distinct_and_zero_is_sent() {
        let mut request = RestartRequest::new("replace-exe", Some("example"));
        request.expected_live_session_count = Some(0);
        assert_eq!(
            serde_json::to_value(request).unwrap()["expected_live_session_count"],
            0
        );
        assert_eq!(
            restart_error(
                409,
                r#"{"code":"live_session_count_changed","actual_live_session_count":1}"#
            ),
            RestartError::SessionCountChanged
        );
        assert!(matches!(restart_error(409, "{}"), RestartError::Refused(_)));
        assert_eq!(restart_error(500, "{}"), RestartError::Unconfirmed);
    }
}
