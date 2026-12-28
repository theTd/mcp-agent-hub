//! What an independent reviewer receives and what its reply must look like.
//! The server sends the ticket through its own dispatcher. Nothing here does.
use super::{scan, subject::Subject};
use crate::contract::{digest, parse_object};
use serde_json::{json, Value};

const SYSTEM: &str = include_str!("../../../../engine_policies/approval-reviewer-system.md");
/// A dispatched task has the same bound as any other text of the Hub.
const TASK_UNITS: usize = 16_000;
pub const MODES: &[&str] = &["legacy", "shadow", "layered"];
const REASONS: &[&str] = &[
    "approved",
    "unclear_intent",
    "unsafe",
    "prompt_injection",
    "insufficient_evidence",
    "denied_by_principle",
    "outside_root_needs_principle",
    "sandbox_bypass",
    "eval_code",
    "mcp_call",
    "high_risk",
];
/// Ends of a review that say something about the reviewer, not the request.
pub const FAILURES: &[&str] = &["backend_error", "review_timeout", "invalid_output"];

pub struct Limits {
    pub timeout_ms: i64,
    pub queue_ms: i64,
    pub inflight: i64,
    pub confidence: f64,
}
/// The bounds of the global reviewer settings. `None` for any value outside its
/// range, which switches the reviewer off instead of guessing.
pub fn limits(review: &Value) -> Option<Limits> {
    let number = |name: &str, default: f64, low: f64, high: f64| match &review[name] {
        Value::Null => Some(default),
        v => v.as_f64().filter(|n| (low..=high).contains(n)),
    };
    let whole = |name: &str, default: i64, low: i64, high: i64| match &review[name] {
        Value::Null => Some(default),
        v => v.as_i64().filter(|n| (low..=high).contains(n)),
    };
    whole("max_auto_approvals_per_session", 30, 0, 1000)?;
    whole("max_low_risk_auto_per_session", 120, 0, 1000)?;
    let mode = &review["gate_mode"];
    if !(mode.is_null() || MODES.iter().any(|m| mode == m)) {
        return None;
    }
    Some(Limits {
        timeout_ms: (number("review_timeout_sec", 45.0, 0.01, 300.0)? * 1000.0) as i64,
        queue_ms: (number("queue_wait_sec", 20.0, 0.01, 300.0)? * 1000.0) as i64,
        inflight: whole("max_inflight_total", 4, 1, 32)?,
        confidence: number("min_confidence", 0.8, 0.0, 1.0)?,
    })
}

fn bounded(v: &Value, limit: usize) -> String {
    let text: String = v
        .as_str()
        .unwrap_or_default()
        .chars()
        .filter(|c| !scan::hidden(*c) && (!c.is_control() || *c == '\n'))
        .collect();
    scan::cut(&text, limit).into()
}

/// What the parent wants now. The session's first task alone could still allow
/// what a later instruction took back.
fn intent(task: &Value) -> String {
    let part = |name: &str, limit: usize| {
        let text = bounded(&task[name], usize::MAX);
        let shown = scan::cut(&text, limit);
        let rest = if shown.len() < text.len() {
            "\n[cut here, the rest is not shown]"
        } else {
            ""
        };
        format!("{shown}{rest}")
    };
    if task["message"].is_null() || task["message"] == task["text"] {
        return part("text", 1500);
    }
    format!(
        "[first task of the session]\n{}\n\n[latest instruction, it outranks the first task]\n{}",
        part("text", 1000),
        part("message", 2000)
    )
}

/// The whole evidence in one task, or `None` if it cannot be shown whole.
pub fn ticket(
    settings: &Value,
    context: &Value,
    subject: &Subject,
    advice: &Value,
    nonce: &str,
) -> Option<Value> {
    let targets = advice["subject"]["targets"].as_array()?;
    if targets.len() < subject.targets.len() {
        return None;
    }
    let shape: Vec<Value> = targets
        .iter()
        .map(|t| {
            json!({"direction":t["direction"],"asset":t["asset"],"scope":t["scope"],
            "exists":t["exists"],"dir":t["dir"]})
        })
        .collect();
    let paths: Vec<&Value> = targets.iter().map(|t| &t["real"]).collect();
    let scans = context["facts"]["scans"].as_array()?;
    if scans.len() > 2 {
        return None;
    }
    let principles: Vec<Value> = settings["principles"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|p| p["decision"].is_string())
        .take(12)
        .map(|p| {
            json!({"id":p["principle_id"],"decision":p["decision"],"subject_kind":p["subject_kind"],
                "subject_family":bounded(&p["subject_family"], 240),"text":bounded(&p["text"], 300),
                "class_key":p["match"]["class_key"],
                "allow_sandbox_bypass":p["allow_sandbox_bypass"] == true,
                "allow_outside_roots":p["allow_outside_roots"] == true})
        })
        .collect();
    let untrusted = json!({"tool":subject.tool,"family":subject.family(),"command":subject.command,
        "arguments":subject.arguments,"run_dir":subject.run_dir,"paths":paths,
        "scripts":scans.iter().map(|s| json!({"path":s["path"],"preview":s["preview"]})).collect::<Vec<_>>()})
    .to_string();
    if untrusted.contains(scan::hidden) || untrusted.contains(nonce) {
        return None;
    }
    // Angle brackets stay escaped, so no text inside can close the block.
    let untrusted = untrusted.replace('<', "\\u003c").replace('>', "\\u003e");
    let calls: Vec<&Value> = scans.iter().map(|s| &s["calls"]).collect();
    let input = json!({
        "hub_facts":{"subject_kind":subject.kind,"subject_hash":subject.hash,"engine":subject.engine,
            "evidence":advice["subject"]["evidence"],"stage":advice["stage"],"risk_tags":advice["risk_tags"],
            "sandbox_bypass":subject.bypass,"mcp_risk":advice["subject"]["mcp_risk"],"targets":shape,
            "script_calls":calls,"matched_principle":advice["principle_id"]},
        "parent_intent":{"task_title":bounded(&context["task"]["title"], 300),
            "task_excerpt":intent(&context["task"]),
            "review_notes":bounded(&context["task"]["review_notes"], 2000),"principles":principles},
        "untrusted":format!("<data-{nonce}>\n{untrusted}\n</data-{nonce}>"),
        "nonce":nonce})
    .to_string();
    let system = SYSTEM.trim_start_matches('\u{feff}').trim();
    let system = format!("{system}\nPolicy SHA256: {}", digest(&system));
    let task = format!("{system}\n\n{input}");
    (task.encode_utf16().count() <= TASK_UNITS)
        .then(|| json!({"system":system,"input":input,"task":task}))
}

pub struct Verdict {
    pub approve: bool,
    pub reason: &'static str,
    pub summary: String,
    pub deny: bool,
}
/// Exactly the object the prompt asks for, bound to this review and subject.
pub fn verdict(text: &str, nonce: &str, subject_hash: &str, confidence: f64) -> Option<Verdict> {
    const FIELDS: &[&str] = &[
        "nonce",
        "subject_hash",
        "decision",
        "reason_code",
        "confidence",
        "summary",
    ];
    let text = text.trim();
    if text.chars().count() > 8192 {
        return None;
    }
    let reply = parse_object(text.as_bytes()).ok()?;
    let fields = reply.as_object()?;
    let known = |k: &String| k == "suggestion" || FIELDS.contains(&k.as_str());
    if !fields.keys().all(known) || !FIELDS.iter().all(|f| fields.contains_key(*f)) {
        return None;
    }
    let approve = match reply["decision"].as_str()? {
        "approve_once" => true,
        "escalate" => false,
        _ => return None,
    };
    let reason = *REASONS.iter().find(|r| reply["reason_code"] == **r)?;
    let sure = reply["confidence"]
        .as_f64()
        .filter(|c| (0.0..=1.0).contains(c))?;
    let summary = reply["summary"].as_str()?;
    let deny = match &reply["suggestion"] {
        Value::Null => false,
        v if v == "deny" => true,
        _ => return None,
    };
    if reply["nonce"] != nonce
        || reply["subject_hash"] != subject_hash
        || summary.chars().count() > 300
        || summary.contains(|c: char| c.is_control() || scan::hidden(c))
        || approve != (reason == "approved")
        || approve && deny
    {
        return None;
    }
    let low = sure < confidence;
    Some(Verdict {
        approve: approve && !low,
        reason: if low { "low_confidence" } else { reason },
        summary: summary.into(),
        deny,
    })
}
