//! Read projections. Only a bound adapter may feed a turn; these values never
//! participate in authorization, approval, completion or recovery.
mod checkout;
pub(crate) mod feed;
pub(crate) mod git_identity;
mod native;
#[cfg(test)]
mod tests;

use crate::policy::scan::{hidden, redact};
pub(crate) use checkout::{git,local as pin_local_directory};
use serde_json::{json, Value};
use std::time::Duration;

/// These are rendered rows, never a VT stream. Discard a row containing
/// escapes rather than keeping the payload of an OSC/clipboard sequence.
pub(crate) fn clean(text: &str) -> String {
    let mut text = text
        .lines()
        .map(|line| {
            if line.contains(['\x1b', '\u{9b}', '\u{9d}', '\u{90}']) {
                "[control sequence]"
            } else {
                line
            }
        })
        .collect::<Vec<_>>()
        .join("\n");
    text.retain(|c| !hidden(c) && c != '\r');
    redact(&text)
}

fn preview(v: &Value, limit: usize, cut: &mut bool) -> Value {
    if v.is_null() {
        return Value::Null;
    }
    // Bound work even when an engine embeds an image or a megabyte-long line.
    let mut s = match v {
        Value::String(s) => {
            *cut |= s.len() > limit;
            clean(&s[..s.floor_char_boundary(limit)])
        }
        _ => {
            let mut buf = vec![0; limit];
            let mut rest = buf.as_mut_slice();
            *cut |= serde_json::to_writer(&mut rest, v).is_err();
            let n = limit - rest.len();
            clean(&String::from_utf8_lossy(&buf[..n]))
        }
    };
    *cut |= s.len() > limit;
    s.truncate(s.floor_char_boundary(limit));
    Value::String(s)
}

pub(crate) fn summary(session: &Value, task: &str, evidence: &Value) -> Value {
    let evidence = if ["session_instance", "turn_id"]
        .iter()
        .all(|k| session[*k].is_string() && session[*k] == evidence[*k])
    {
        evidence
    } else {
        &Value::Null
    };
    let mut cut = evidence["truncated"] == true;
    // Doubao can also settle from a screen fallback. Older saved sessions
    // lack its provenance, so an unqualified "done" is insufficient there.
    let native = match session["engine"].as_str() {
        Some("doubao") => matches!(
            evidence["answer_source"].as_str(),
            Some("trajectory" | "export")
        ),
        Some("omp" | "kimi" | "claude" | "agy" | "codex") => true,
        _ => false,
    };
    let answer = native
        && session["status"] == "done"
        && session["error"].is_null()
        && session["final_response"]
            .as_str()
            .is_some_and(|s| !s.trim().is_empty());
    let mut out = json!({
        "task":preview(&json!(&task[..task.floor_char_boundary(2048)]), 2048, &mut cut),
        "latest_conclusion":answer.then(|| preview(&session["final_response"],4096,&mut cut)),
        "error":preview(&session["error"],128,&mut cut),
        "error_detail":preview(&session["error_detail"],512,&mut cut),
        "context_window":evidence["context_window"],
        "unpaired":evidence["unpaired"] == true,
        "recent_actions":evidence["recent_actions"].as_array().map(Vec::as_slice).unwrap_or_default(),
        "truncated":cut || task.len()>2048
    });
    for key in [
        "task_id",
        "session_id",
        "session_instance",
        "turn_id",
        "status",
        "engine",
        "archived",
    ] {
        out[key] = session[key].clone();
    }
    out
}

pub(crate) fn history(core: &conpty_session::Core, instance: &str) -> Value {
    core.scrollback(instance, 1025, Duration::from_millis(50))
        .map(|r| rendered(&r.text, r.rev))
        .unwrap_or_default()
}

fn rendered(rows: &str, rev: u64) -> Value {
    let text = clean(rows);
    let line = text
        .rmatch_indices('\n')
        .nth(1023)
        .map_or(0, |(i, _)| i + 1);
    let start = text
        .ceil_char_boundary(text.len().saturating_sub(64 * 1024))
        .max(line);
    json!({"text":&text[start..],"rev":rev,"truncated":start>0,"source":"scrollback"})
}

fn identifier(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 160
        && !s.contains(char::is_control)
        && !s.contains(hidden)
        && redact(s) == s
}

/// One small rolling snapshot per adapter turn. Pair on exact native IDs
/// only. An approval, missing result or successful exit is not a tool result.
#[derive(Default, Debug)]
pub(crate) struct Evidence {
    context: Value,
    actions: Vec<Value>,
    truncated: bool,
    unpaired: bool,
    dirty: bool,
    feed_delta: Vec<Value>,
    kimi_turn: String,
    kimi_step: u64,
    kimi_think: feed::BoundedText,
    kimi_text: feed::BoundedText,
    claude_msg_id: String,
    claude_think: feed::BoundedText,
    claude_text: feed::BoundedText,
    claude_seen_uuids: std::collections::HashSet<String>,
    row_seq: u64,
    omp_calls: std::collections::HashMap<String, String>,
}

impl Evidence {
    /// A replacement log invalidates even a snapshot that has already been sent.
    pub(crate) fn clear(&mut self) {
        let dirty =
            self.dirty || !self.context.is_null() || !self.actions.is_empty() || self.unpaired;
        *self = Self {
            dirty,
            ..Self::default()
        };
    }

    /// Reset rolling context/actions for an in-turn native continuation (e.g. Kimi background
    /// callback) while preserving already accepted undrained transcript feed deltas (R2-4).
    pub(crate) fn reset_rolling(&mut self) {
        let dirty =
            self.dirty || !self.context.is_null() || !self.actions.is_empty() || self.unpaired;
        self.context = Value::Null;
        self.actions.clear();
        self.truncated = false;
        self.unpaired = false;
        self.dirty = dirty;
        self.kimi_think.clear();
        self.kimi_text.clear();
    }

    /// Called before an adapter seals a possibly empty set of observations.
    pub(crate) fn append(
        &mut self,
        instance: &str,
        turn: &str,
        out: &mut serde_json::Map<String, Value>,
    ) {
        let source = Self::source(out);
        if self.dirty || source.is_some() {
            out.insert("insights".into(), self.snapshot(instance, turn, source));
        }
    }

    fn snapshot(&mut self, instance: &str, turn: &str, source: Option<&str>) -> Value {
        self.dirty = false;
        json!({"session_instance":instance,"turn_id":turn,"answer_source":source,
            "recent_actions":self.actions,"context_window":self.context,
            "truncated":self.truncated,"unpaired":self.unpaired})
    }

    fn source(out: &serde_json::Map<String, Value>) -> Option<&str> {
        out.get("final_response")?.as_str()?;
        out.get("trace")?["source"]
            .as_str()
            .filter(|s| matches!(*s, "trajectory" | "export" | "screen"))
    }

    pub(crate) fn attach(&mut self, facts: &mut Value) {
        let source = facts.as_object().and_then(Self::source);
        if self.dirty || source.is_some() {
            facts["insights"] = self.snapshot(
                facts["session_instance"].as_str().unwrap_or_default(),
                facts["turn_id"].as_str().unwrap_or_default(),
                source,
            );
        }
    }

    /// Drain bounded structured transcript feed deltas for the current turn.
    /// Read projection only: never enters control-plane `observe()` facts.
    pub(crate) fn take_feed(&mut self) -> Vec<Value> {
        std::mem::take(&mut self.feed_delta)
    }

    pub(super) fn push_feed(&mut self, delta: Value) {
        // Coalesce repeated streaming updates for the exact same key+op in one observe batch.
        if let (Some(k), Some(op)) = (delta["key"].as_str(), delta["op"].as_str()) {
            if op == "set" {
                if let Some(prev) = self
                    .feed_delta
                    .iter_mut()
                    .rev()
                    .find(|d| d["key"].as_str() == Some(k) && d["op"].as_str() == Some("set"))
                {
                    *prev = delta;
                    return;
                }
            }
        }
        self.feed_delta.push(delta);
    }

    fn missing_id(&mut self) {
        self.dirty |= !self.unpaired;
        self.unpaired = true;
        self.truncated = true;
    }

    fn action(&mut self, id: &Value, name: &Value, input: &Value) {
        let Some(id) = id.as_str().filter(|s| identifier(s)) else {
            return self.missing_id();
        };
        if self.actions.iter().any(|a| a["call_id"] == id) {
            return;
        }
        if self.actions.len() == 12 {
            self.actions.remove(0);
            self.truncated = true;
        }
        let mut cut = false;
        self.actions
            .push(json!({"call_id":id,"tool":preview(name,96,&mut cut),
            "input":preview(input,384,&mut cut),"status":"pending","output":null,"truncated":cut}));
        self.truncated |= cut;
        self.dirty = true;
    }

    fn result(&mut self, id: &Value, output: &Value, failed: bool) {
        if !id.as_str().is_some_and(identifier) {
            return self.missing_id();
        }
        let Some(a) = self
            .actions
            .iter_mut()
            .find(|a| a["call_id"] == *id && a["status"] == "pending")
        else {
            return;
        };
        let mut cut = a["truncated"] == true;
        a["output"] = preview(output, 512, &mut cut);
        a["status"] = json!(if failed { "failed" } else { "completed" });
        a["truncated"] = json!(cut);
        self.truncated |= cut;
        self.dirty = true;
    }
}
