//! What the hub and the desktop app that started it tell each other: counts for the tray, restart
//! and replacement requests over the pipe between the two, and what became of each session.
//!
//! Wire types and pure rules only. The desktop crate compiles this same file, so both ends agree on
//! every line; neither end's implementation belongs here.
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// One line on the pipe, in either direction.
pub const MAX_LINE: usize = 16 * 1024;
const MAX_ID: usize = 120;
const KIND: &str = "desktop";

// ---- GET /api/desktop/summary ------------------------------------------------------------------

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Counts {
    pub live: usize,
    pub waiting: usize,
    pub running: usize,
    pub starting: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WaitKind {
    Approval,
    PrincipleRequired,
    Question,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Wait {
    pub session_id: String,
    pub request_id: String,
    pub kind: WaitKind,
}

/// Everything the tray and its notifications need, and nothing about what a session is doing.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Summary {
    pub v: u8,
    pub seq: i64,
    pub counts: Counts,
    pub waits: Vec<Wait>,
}

impl Summary {
    pub fn new(seq: i64) -> Self {
        Self {
            v: 1,
            seq,
            counts: Counts::default(),
            waits: Vec::new(),
        }
    }

    /// Count one unarchived session. `wait` is its `Session::wait()`; `own` says that the owner
    /// started it itself, because nobody else answers for an agent's session.
    pub fn add(&mut self, own: bool, wait: &Value) {
        let counted = match wait["status"].as_str() {
            Some("queued" | "starting") => &mut self.counts.starting,
            Some("running") if wait["state"] == "ask" => &mut self.counts.waiting,
            Some("running") => &mut self.counts.running,
            _ => return,
        };
        *counted += 1;
        self.counts.live += 1;
        if !own || wait["state"] != "ask" {
            return;
        }
        let Some(session_id) = wait["session_id"].as_str() else {
            return;
        };
        for request in wait["requests"].as_array().into_iter().flatten() {
            let Some(request_id) = request["request_id"].as_str() else {
                continue;
            };
            let asks = |option: &str| {
                let options = request["options"].as_array();
                options.is_some_and(|all| all.iter().any(|o| o == option))
            };
            self.waits.push(Wait {
                session_id: session_id.into(),
                request_id: request_id.into(),
                kind: if request["principle_required"] == true {
                    WaitKind::PrincipleRequired
                } else if asks("answer") {
                    WaitKind::Question
                } else {
                    WaitKind::Approval
                },
            });
        }
    }
}

// ---- the `desktop` command ---------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Op {
    Restart,
    Preview,
    Replace,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Payload {
    pub op: Op,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub exe: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sha256: Option<String>,
    #[serde(default)]
    pub staged: bool,
    #[serde(default = "enabled")]
    pub auto_upgrade: bool,
}

fn enabled() -> bool {
    true
}

impl Payload {
    /// `None` for anything the contract does not list. The file itself is the desktop's to check.
    pub fn parse(payload: &Value) -> Option<Self> {
        // `null` is not a way to leave a field out.
        if payload.as_object()?.values().any(Value::is_null) {
            return None;
        }
        let this = Self::deserialize(payload).ok()?;
        let named = this.exe.is_some() || this.staged;
        let valid = match this.op {
            Op::Restart => !named,
            Op::Preview => !named || this.auto_upgrade,
            Op::Replace => named && this.auto_upgrade,
        } && !(this.exe.is_some() && this.staged)
            && this.exe.as_deref().is_none_or(local_exe)
            && this.sha256.as_deref().is_none_or(|digest| {
                this.exe.is_some()
                    && digest.len() == 64
                    && digest
                        .bytes()
                        .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
            });
        valid.then_some(this)
    }
}

/// `X:\…`: no share, no device, nothing relative to somebody's working directory.
fn local_exe(path: &str) -> bool {
    let bytes = path.as_bytes();
    bytes.len() > 3
        && path.len() <= 1024
        && bytes[0].is_ascii_alphabetic()
        && bytes[1] == b':'
        && matches!(bytes[2], b'\\' | b'/')
        && !path.contains(|c: char| c.is_control() || "<>\"|?*".contains(c))
        && !path[2..].contains(':')
        && !path
            .split(['\\', '/'])
            .any(|part| matches!(part, "." | ".."))
}

/// Any command ID the hub accepts.
pub fn receipt_id(id: &str) -> bool {
    (1..=128).contains(&id.len())
        && !matches!(id, "." | "..")
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._:-".contains(&b))
}

/// A command ID that still leaves room for the desktop's own `<id>.restart`.
pub fn request_id(id: &str) -> bool {
    receipt_id(id) && id.len() <= MAX_ID
}

/// The command under which the desktop restarts the hub for request `id`.
pub fn restart_id(id: &str) -> String {
    format!("{id}.restart")
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Request {
    pub id: String,
    pub payload: Payload,
}

impl Request {
    pub fn line(&self) -> String {
        format!(
            "{}\n",
            json!({"v":1,"type":KIND,"id":self.id,"payload":self.payload})
        )
    }

    /// `None` for every other line, which is then ordinary output.
    pub fn read(line: &[u8]) -> Option<Self> {
        let mut line = envelope(line, &["id", "payload"])?;
        Some(Self {
            id: line["id"].as_str().filter(|id| request_id(id))?.into(),
            payload: Payload::parse(&line["payload"].take())?,
        })
    }
}

/// One JSON object of ours with no field beyond `allowed`.
fn envelope(line: &[u8], allowed: &[&str]) -> Option<Value> {
    if line.len() > MAX_LINE {
        return None;
    }
    let value: Value = serde_json::from_slice(line).ok()?;
    let known = value
        .as_object()?
        .keys()
        .all(|key| matches!(key.as_str(), "v" | "type") || allowed.contains(&key.as_str()));
    (known && value["v"] == 1 && value["type"] == KIND).then_some(value)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum State {
    Accepted,
    Confirming,
    Working,
    Previewed,
    Restarted,
    Replaced,
    RolledBack,
    Cancelled,
    Refused,
    Failed,
    Unconfirmed,
}

impl State {
    /// Nothing more will happen for this request.
    pub fn is_final(self) -> bool {
        !matches!(self, Self::Accepted | Self::Confirming | Self::Working)
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Report {
    pub id: String,
    pub state: State,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub code: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub message: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub result: Option<Value>,
}

impl Report {
    pub fn new(id: &str, state: State) -> Self {
        Self {
            id: id.into(),
            state,
            code: None,
            message: None,
            result: None,
        }
    }

    pub fn line(&self) -> String {
        let mut line = json!(self);
        line["v"] = json!(1);
        line["type"] = json!(KIND);
        format!("{line}\n")
    }

    pub fn read(line: &[u8]) -> Option<Self> {
        let line = envelope(line, &["id", "state", "code", "message", "result"])?;
        Self::deserialize(line).ok().filter(|r| request_id(&r.id))
    }

    /// Put this report on the receipt of the command it names. `true` if that changed it: a final
    /// state stays, except that a later exact result replaces `unconfirmed`.
    pub fn apply(&self, receipt: &mut Value) -> bool {
        let Ok(current) = State::deserialize(&receipt["state"]) else {
            return false;
        };
        let settled = current.is_final() && current != State::Unconfirmed;
        // Late progress says nothing new about a command that was already given up.
        let stale = current == State::Unconfirmed && !self.state.is_final();
        if receipt["command_id"] != self.id.as_str() || settled || stale {
            return false;
        }
        let before = receipt.clone();
        receipt["state"] = json!(self.state);
        for (field, value) in [
            ("code", self.code.as_ref().map(|v| json!(v))),
            ("message", self.message.as_ref().map(|v| json!(v))),
            ("result", self.result.clone()),
        ] {
            match (value, receipt.as_object_mut()) {
                (Some(value), Some(receipt)) => drop(receipt.insert(field.into(), value)),
                (None, Some(receipt)) => drop(receipt.remove(field)),
                _ => {}
            }
        }
        *receipt != before
    }
}

// ---- what a restart did to each session --------------------------------------------------------

/// The `sessions` of an accepted restart: every unarchived session with its status.
pub fn remember(sessions: &[(String, String)]) -> Value {
    sessions
        .iter()
        .map(|(id, status)| json!({"session_id":id,"status":status}))
        .collect()
}

/// In the new process, once it has recovered: what became of each remembered session. `status` is
/// what it is now.
pub fn settle(receipt: &mut Value, status: impl Fn(&str) -> Option<String>) {
    for session in receipt["sessions"].as_array_mut().into_iter().flatten() {
        let Some(before) = session["status"].as_str() else {
            continue;
        };
        let id = session["session_id"].as_str().unwrap_or_default();
        let kept = status(id).as_deref() == Some(before);
        *session = json!({"session_id":id,"state":if kept { "kept" } else { "lost" }});
    }
}

/// How many sessions a settled restart kept, and which it lost. `None` when the receipt does not
/// say so for every session: an unknown outcome is not a good one.
pub fn lost(receipt: &Value) -> Option<(usize, Vec<String>)> {
    let sessions = receipt["sessions"].as_array()?;
    let (mut kept, mut lost) = (0, Vec::new());
    for session in sessions {
        match (session["session_id"].as_str(), session["state"].as_str()) {
            (Some(_), Some("kept")) => kept += 1,
            (Some(id), Some("lost")) => lost.push(id.to_owned()),
            _ => return None,
        }
    }
    Some((kept, lost))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_summary_counts_every_session_but_lists_only_the_owners_waits() {
        let ask = |id: &str, request: Value| {
            json!({"session_id":id,"status":"running","state":"ask","title":"private title",
                "cwd":"C:/private","requests":[request]})
        };
        let mut summary = Summary::new(42);
        summary.add(
            true,
            &ask(
                "own",
                json!({"request_id":"r1","options":["approve","deny"],"text":"private"}),
            ),
        );
        summary.add(
            true,
            &ask(
                "rule",
                json!({"request_id":"r2","principle_required":true,"options":["answer"]}),
            ),
        );
        summary.add(
            true,
            &ask("question", json!({"request_id":"r3","options":["answer"]})),
        );
        summary.add(false, &ask("agent", json!({"request_id":"r4"})));
        for status in ["queued", "starting", "running", "done", "failed"] {
            summary.add(
                true,
                &json!({"session_id":status,"status":status,"state":"waiting"}),
            );
        }
        let wire = json!(summary);
        assert_eq!(
            wire,
            json!({"v":1,"seq":42,
            "counts":{"live":7,"waiting":4,"running":1,"starting":2},
            "waits":[{"session_id":"own","request_id":"r1","kind":"approval"},
                {"session_id":"rule","request_id":"r2","kind":"principle_required"},
                {"session_id":"question","request_id":"r3","kind":"question"}]})
        );
        assert!(!wire.to_string().contains("private"));
        let mut extra = wire.clone();
        extra["waits"][0]["title"] = json!("x");
        assert!(Summary::deserialize(&wire).is_ok() && Summary::deserialize(extra).is_err());
    }

    #[test]
    fn only_the_listed_payloads_are_accepted() {
        let digest = "0a".repeat(32);
        for good in [
            json!({"op":"restart"}),
            json!({"op":"restart","auto_upgrade":false}),
            json!({"op":"preview"}),
            json!({"op":"preview","auto_upgrade":false}),
            json!({"op":"preview","exe":"D:\\new\\Hub.exe"}),
            json!({"op":"preview","staged":true}),
            json!({"op":"replace","exe":"D:\\new\\Hub.exe","sha256":digest}),
            json!({"op":"replace","staged":true}),
        ] {
            let parsed = Payload::parse(&good).unwrap_or_else(|| panic!("{good}"));
            assert_eq!(Payload::parse(&json!(parsed)), Some(parsed), "{good}");
        }
        for bad in [
            json!(null),
            json!([]),
            json!({}),
            json!({"op":"apply"}),
            json!({"op":"restart","exe":"D:\\new\\Hub.exe"}),
            json!({"op":"restart","staged":true}),
            json!({"op":"restart","exe":null}),
            json!({"op":"restart","force":true}),
            json!({"op":"replace"}),
            json!({"op":"replace","staged":true,"auto_upgrade":false}),
            json!({"op":"replace","staged":true,"exe":"D:\\new\\Hub.exe"}),
            json!({"op":"replace","staged":true,"sha256":digest}),
            json!({"op":"replace","exe":"D:\\new\\Hub.exe","sha256":digest.to_uppercase()}),
            json!({"op":"replace","exe":"D:\\new\\Hub.exe","sha256":"0a"}),
            json!({"op":"replace","exe":"\\\\server\\share\\Hub.exe"}),
            json!({"op":"replace","exe":"\\\\?\\D:\\Hub.exe"}),
            json!({"op":"replace","exe":"Hub.exe"}),
            json!({"op":"replace","exe":"D:Hub.exe"}),
            json!({"op":"replace","exe":"D:\\a\\..\\Hub.exe"}),
            json!({"op":"replace","exe":"D:\\Hub.exe:stream"}),
            json!({"op":"replace","exe":"D:\\a\nb.exe"}),
        ] {
            assert_eq!(Payload::parse(&bad), None, "{bad}");
        }
    }

    #[test]
    fn requests_and_reports_survive_the_pipe_and_other_output_is_not_one() {
        let request = Request {
            id: "R5".into(),
            payload: Payload::parse(&json!({"op":"replace","exe":"D:\\新版\\Hub.exe"})).unwrap(),
        };
        assert_eq!(
            Request::read(request.line().as_bytes()),
            Some(request.clone())
        );
        assert_eq!(request.line().matches('\n').count(), 1);
        let mut report = Report::new("R5", State::Refused);
        (report.code, report.message) = (Some("busy".into()), Some("第一行\n第二行".into()));
        assert_eq!(report.line().matches('\n').count(), 1);
        assert_eq!(Report::read(report.line().as_bytes()), Some(report));

        let long = format!(
            r#"{{"v":1,"type":"desktop","id":"{}","payload":{{"op":"restart"}}}}"#,
            "x".repeat(121)
        );
        for line in [
            "ready",
            r#"{"v":1,"base_url":"http://127.0.0.1:1"}"#,
            r#"{"v":2,"type":"desktop","id":"a","payload":{"op":"restart"}}"#,
            r#"{"v":1,"type":"desktop","id":"a/b","payload":{"op":"restart"}}"#,
            r#"{"v":1,"type":"desktop","id":"a","payload":{"op":"restart"},"as":"owner"}"#,
            &long,
        ] {
            assert_eq!(Request::read(line.as_bytes()), None, "{line}");
        }
        assert_eq!(Report::read(request.line().as_bytes()), None);
        assert_eq!(Report::read(&vec![b' '; MAX_LINE + 1]), None);
        assert!(request_id("a:b._-") && !request_id("") && !request_id(".."));
    }

    #[test]
    fn a_receipt_ends_once_and_only_an_unconfirmed_one_is_corrected() {
        let mut receipt = json!({"v":1,"command_id":"R","op":"restart","state":"accepted"});
        let mut failed = Report::new("R", State::Failed);
        failed.code = Some("restart_failed".into());
        assert!(!Report::new("other", State::Failed).apply(&mut receipt));
        assert!(Report::new("R", State::Working).apply(&mut receipt));
        assert!(
            !Report::new("R", State::Working).apply(&mut receipt),
            "nothing changed"
        );
        assert!(Report::new("R", State::Unconfirmed).apply(&mut receipt));
        assert!(!Report::new("R", State::Confirming).apply(&mut receipt));
        assert!(failed.apply(&mut receipt));
        assert_eq!(receipt["code"], "restart_failed");
        assert!(!Report::new("R", State::Restarted).apply(&mut receipt));
        assert_eq!(
            (&receipt["state"], &receipt["op"]),
            (&json!("failed"), &json!("restart"))
        );
        // A receipt of some other action is not ours to touch.
        let mut other = json!({"v":1,"command_id":"R","state":"restarting"});
        assert!(!failed.apply(&mut other));
    }

    #[test]
    fn a_restart_reports_every_session_or_nothing() {
        let before = [
            ("s1", "done"),
            ("s2", "queued"),
            ("s3", "running"),
            ("gone", "done"),
        ];
        let before = before.map(|(id, status)| (id.to_owned(), status.to_owned()));
        let mut receipt = json!({"state":"restarting","sessions":remember(&before)});
        assert_eq!(lost(&receipt), None, "not settled yet");
        settle(&mut receipt, |id| match id {
            "s1" => Some("done".into()),
            "s2" => Some("queued".into()),
            "s3" => Some("failed".into()),
            _ => None,
        });
        assert_eq!(
            receipt["sessions"][0],
            json!({"session_id":"s1","state":"kept"})
        );
        assert_eq!(lost(&receipt), Some((2, vec!["s3".into(), "gone".into()])));
        assert_eq!(lost(&json!({"state":"restarted"})), None);
        assert_eq!(lost(&json!({"sessions":[]})), Some((0, Vec::new())));
    }
}
