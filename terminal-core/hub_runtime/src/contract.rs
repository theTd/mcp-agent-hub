use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

pub(crate) type Result<T> = std::result::Result<T, Error>;

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Error(pub u16, pub &'static str);

impl Error {
    pub fn body(self) -> Value {
        json!({"v":1,"error":self.1,"code":self.1,"message":self.1,"retryable":self.0==503})
    }
}
pub(crate) const INVALID: Error = Error(400, "invalid");
pub(crate) const UNKNOWN: Error = Error(404, "unknown");
pub(crate) const STALE: Error = Error(409, "stale");
pub(crate) const UNAVAILABLE: Error = Error(503, "unavailable");
impl From<rusqlite::Error> for Error {
    fn from(_: rusqlite::Error) -> Self {
        UNAVAILABLE
    }
}

pub(crate) fn id(prefix: &str) -> String {
    format!("{prefix}{}", uuid::Uuid::new_v4().simple())
}
pub(crate) fn digest(v: &impl Serialize) -> String {
    format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(v).expect("wire values serialize"))
    )
}
pub fn key(s: &str) -> bool {
    !matches!(s, "." | "..")
        && (1..=128).contains(&s.len())
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._:-".contains(&b))
}

// JSON object keys must remain unique after escape decoding. In a valid
// document every colon outside a string denotes one field, including arrays.
pub fn parse_object(bytes: &[u8]) -> std::result::Result<Value, Error> {
    fn fields(v: &Value) -> usize {
        match v {
            Value::Object(m) => m.len() + m.values().map(fields).sum::<usize>(),
            Value::Array(a) => a.iter().map(fields).sum(),
            _ => 0,
        }
    }
    let v: Value = serde_json::from_slice(bytes).map_err(|_| INVALID)?;
    let mut chars = bytes.iter();
    let (mut n, mut quoted) = (0, false);
    while let Some(&ch) = chars.next() {
        match ch {
            b'\\' if quoted => {
                chars.next();
            }
            b'"' => quoted = !quoted,
            b':' if !quoted => n += 1,
            _ => {}
        }
    }
    if !v.is_object() || n != fields(&v) {
        return Err(INVALID);
    }
    Ok(v)
}

#[derive(Deserialize, Serialize, Debug)]
#[serde(deny_unknown_fields)]
pub(crate) struct Command {
    pub v: u8,
    pub command_id: String,
    pub action: String,
    #[serde(default)]
    pub target: Value,
    pub payload: Value,
}
impl Command {
    pub fn fingerprint(&self) -> String {
        let mut payload = self.payload.clone();
        if let Some(obj) = payload.as_object_mut() {
            match self.action.as_str() {
                "spawn_subagent" => {
                    obj.retain(|k, v| match k.as_str() {
                        "approval_reviewer" => v.as_bool() != Some(false),
                        "approval_mode" => !v.is_null() && v.as_str() != Some("ask"),
                        "cwd" => !v.is_null(),
                        _ => true,
                    });
                }
                "respond_to_subagent" => obj.retain(|k, v| {
                    !v.is_null() || !matches!(k.as_str(), "deny_reason" | "approval_principle")
                }),
                _ => {}
            }
        }
        digest(
            &json!({"v":self.v,"action":self.action,"command_id":self.command_id,"target":self.target,"payload":payload}),
        )
    }
    pub fn validate(&self) -> Result<()> {
        if self.v != 1 || !key(&self.command_id) || !self.payload.is_object() {
            return Err(INVALID);
        }
        Ok(())
    }
}

#[derive(Deserialize, Debug)]
#[serde(deny_unknown_fields)]
pub(crate) struct Spawn {
    pub agent_type: String,
    pub leaf_worker: bool,
    pub task: String,
    #[serde(default)]
    pub approval_mode: Option<String>,
    #[serde(default)]
    pub approval_reviewer: bool,
    #[serde(default)]
    pub cwd: Option<String>,
}

#[derive(Deserialize, Debug)]
#[serde(deny_unknown_fields)]
pub(crate) struct Answer {
    pub decision: String,
    pub deny_reason: Option<String>,
    pub approval_principle: Option<String>,
}
impl Answer {
    pub fn validate(&self, req: &Request) -> Result<()> {
        let usable = |text: &Option<String>| {
            text.as_deref().is_some_and(|v| {
                let s: String = v
                    .chars()
                    .filter(|c| c.is_alphanumeric())
                    .flat_map(char::to_lowercase)
                    .collect();
                s.chars().count() >= 2
                    && v.chars().count() <= 1024
                    && !v.chars().any(char::is_control)
                    && !matches!(
                        s.as_str(),
                        "no" | "nope"
                            | "deny"
                            | "denied"
                            | "reject"
                            | "rejected"
                            | "decline"
                            | "declined"
                            | "cancel"
                            | "stop"
                            | "拒绝"
                            | "不行"
                            | "不允许"
                            | "不同意"
                            | "不可以"
                            | "不要"
                            | "不批准"
                            | "不通过"
                            | "不放行"
                            | "禁止"
                            | "取消"
                            | "算了"
                            | "ok"
                            | "yes"
                            | "approve"
                            | "可以"
                            | "你看着办"
                            | "na"
                            | "none"
                    )
            })
        };
        if !matches!(self.decision.as_str(), "approve" | "deny")
            || self.decision == "approve" && self.deny_reason.is_some()
        {
            return Err(INVALID);
        }
        if req.incomplete_command && self.decision == "approve" {
            return Err(Error(403, "incomplete_command_cannot_approve"));
        }
        if req.principle_required && !usable(&self.approval_principle) {
            return Err(Error(403, "principle_required"));
        }
        if self.decision == "deny" && !usable(&self.deny_reason) {
            return Err(Error(403, "deny_reason_required"));
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub(crate) struct Binding {
    pub task_id: String,
    pub session_id: String,
    pub session_instance: String,
    pub turn_id: String,
}
impl Binding {
    pub fn new() -> Self {
        Self {
            task_id: id("task-"),
            session_id: id("omp-"),
            session_instance: id("instance-"),
            turn_id: id("turn-"),
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct Request {
    pub request_id: String,
    pub session_id: String,
    pub call_id: String,
    pub native_session: String,
    pub native_pid: u64,
    #[serde(default)]
    pub root_pid: u32,
    pub command: String,
    pub tool: String,
    pub option_digest: String,
    #[serde(default)]
    pub incomplete_command: bool,
    pub principle_required: bool,
    pub options: Vec<String>,
    pub claim: Option<Claim>,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct Claim {
    pub command_id: String,
    pub decision: String,
    pub deny_reason: Option<String>,
    pub approval_principle: Option<String>,
}
#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Status {
    Starting,
    Running,
    Done,
    Failed,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct Session {
    #[serde(flatten)]
    pub binding: Binding,
    pub owner: String,
    pub wait_handle: String,
    pub revision: i64,
    pub task: String,
    pub status: Status,
    #[serde(default)]
    pub pid: Option<u32>,
    // The approval card is cleared before the final message may be committed.
    #[serde(default)]
    pub logger_pid: Option<u64>,
    #[serde(default)]
    pub launching: Option<String>,
    #[serde(default)]
    pub closing: Option<String>,
    #[serde(default)]
    pub input_count: u64,
    pub request: Option<Request>,
    pub final_response: Option<String>,
    pub error: Option<String>,
    pub archived: bool,
}
impl Session {
    pub fn new(owner: &str, task: &str) -> Self {
        Self {
            binding: Binding::new(),
            owner: owner.into(),
            wait_handle: id("wh_"),
            revision: 0,
            task: task.into(),
            status: Status::Starting,
            pid: None,
            logger_pid: None,
            launching: None,
            closing: None,
            input_count: 0,
            request: None,
            final_response: None,
            error: None,
            archived: false,
        }
    }
    pub fn settled(&self) -> bool {
        matches!(self.status, Status::Done | Status::Failed)
    }
    pub fn fail(&mut self, reason: &str) {
        // A claimed card remains queryable as unconfirmed even after exit.
        if self.request.as_ref().is_some_and(|r| r.claim.is_none()) {
            self.request = None;
        }
        self.status = Status::Failed;
        self.error = Some(reason.into());
    }
    pub fn view(&self) -> Value {
        let mut v = json!({"v":1,"agent_type":"omp","status":self.status,"wait_handle":self.wait_handle,
            "revision":self.revision,"input_count":self.input_count,"archived":self.archived,"final_response":self.final_response,"error":self.error});
        v.as_object_mut()
            .unwrap()
            .extend(json!(&self.binding).as_object().unwrap().clone());
        v
    }
    pub fn wait(&self) -> Value {
        let mut v = self.view();
        v["state"] = if self.closing.is_some()
            && !self.archived
            && !self.request.as_ref().is_some_and(|r| r.claim.is_some())
        {
            json!("waiting")
        } else if let Some(req) = &self.request {
            if let Some(claim) = &req.claim {
                v["command_id"] = json!(claim.command_id);
                v["request_id"] = json!(req.request_id);
                json!("unconfirmed")
            } else {
                v["requests"] = json!([req]);
                json!("ask")
            }
        } else {
            match self.status {
                Status::Done => {
                    v["outcome"] = json!("answered");
                    json!("done")
                }
                Status::Failed => {
                    v["outcome"] = json!("error");
                    json!("failed")
                }
                _ => json!("waiting"),
            }
        };
        v
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn command_keys_and_json_are_unambiguous() {
        for bad in ["", ".", "..", "~", "a/b", "a?x", "雪", &"x".repeat(129)] {
            assert!(!key(bad))
        }
        assert!(key("turn:1._-") && key(&"a".repeat(128)));
        assert_eq!(parse_object(br#"{"a":[{"x":1,"\u0078":2}]}"#), Err(INVALID));
        assert_eq!(parse_object(br#"{"x":"a:\"b:c"}"#).unwrap()["x"], "a:\"b:c");
    }
}
