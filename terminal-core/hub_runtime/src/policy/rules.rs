//! Grants written before the request existed: bounded argv rules of a session
//! and absolute-path prefixes for OMP and AGY. Each answers one card once.
use super::{
    assets, command, scan,
    subject::{self, Subject},
};
use crate::contract::{key, Result, INVALID};
use serde_json::{json, Value};

pub const PREFIX_USES: i64 = 20;
const MAX_RULES: usize = 64;
const MAX_USES: i64 = 10_000;
const MAX_TTL_MS: i64 = 7 * 24 * 3600 * 1000;
const FIELDS: &[&str] = &[
    "rule_id",
    "scope",
    "session_id",
    "effect",
    "tool",
    "argv",
    "path_glob",
    "remaining",
    "expires_at_ms",
    "deny_reason",
];
// Anything a shell composes with. `(` also opens a PowerShell subexpression.
const COMPOSED: &[char] = &[';', '|', '&', '>', '<', '`', '(', ')', '$', '\n', '\r'];

fn list(v: &Value) -> Option<Vec<&str>> {
    v.as_array()?.iter().map(Value::as_str).collect()
}
/// One pattern `["echo","OK"]` or several `[["echo","OK"],["pwd"]]`.
fn patterns(v: &Value) -> Option<Vec<Vec<&str>>> {
    let all = match list(v) {
        Some(one) => vec![one],
        None => v.as_array()?.iter().map(list).collect::<Option<_>>()?,
    };
    (!all.is_empty() && all.iter().all(|p| !p.is_empty())).then_some(all)
}

/// Store form of a rule list. Reads the frozen v1 sample and the settings of
/// the Python Hub, and refuses what it cannot represent.
pub fn normalize(raw: &Value, session_id: &str, now_ms: i64) -> Result<Vec<Value>> {
    let raw = match raw {
        Value::Null => return Ok(vec![]),
        Value::Array(all) if all.len() <= MAX_RULES => all,
        _ => return Err(INVALID),
    };
    let mut out: Vec<Value> = vec![];
    for rule in raw {
        let old = &rule["match"];
        let rule_id = rule["rule_id"].as_str().or(rule["id"].as_str());
        let rule_id = rule_id.filter(|id| key(id)).ok_or(INVALID)?;
        let uses = [&rule["remaining"], &rule["max_uses"]]
            .into_iter()
            .find(|v| !v.is_null());
        let uses = uses.map_or(Some(1), Value::as_i64).ok_or(INVALID)?;
        let expires = match (&rule["expires_at_ms"], &rule["expires_in_seconds"]) {
            (Value::Null, Value::Null) => None,
            (Value::Null, ttl) => match ttl.as_i64().ok_or(INVALID)? {
                0 => None,
                ttl => Some(ttl.checked_mul(1000).ok_or(INVALID)?.saturating_add(now_ms)),
            },
            (at, _) => Some(at.as_i64().ok_or(INVALID)?),
        };
        let effect = match rule["effect"].as_str() {
            None if rule["effect"].is_null() => "approve",
            Some("approve" | "approve_once") => "approve",
            Some("deny") => "deny",
            _ => return Err(INVALID),
        };
        let argv = [&rule["argv"], &old["command_argv"]]
            .into_iter()
            .find(|v| !v.is_null())
            .and_then(patterns)
            .ok_or(INVALID)?;
        let tool = [&rule["tool"], &old["tool"]]
            .into_iter()
            .find(|v| !v.is_null());
        let tool = tool.map_or(Some(vec![]), list).ok_or(INVALID)?;
        let glob = rule["path_glob"].as_str().or(old["path_glob"].as_str());
        let widened = rule["constraints"]
            .as_object()
            .is_some_and(|c| c.values().any(|v| v.as_bool() != Some(false)));
        let known = rule.as_object().ok_or(INVALID)?.keys().all(|k| {
            FIELDS.contains(&k.as_str())
                || matches!(
                    k.as_str(),
                    "id" | "match" | "constraints" | "max_uses" | "expires_in_seconds"
                )
        });
        if !known
            || widened
            || !(0..=MAX_USES).contains(&uses)
            || expires.is_some_and(|at| at > now_ms.saturating_add(MAX_TTL_MS))
            || !matches!(rule["scope"].as_str(), None | Some("session"))
            || rule["session_id"].as_str().is_some_and(|s| s != session_id)
            || !matches!(old["cwd_scope"].as_str(), None | Some("workspace"))
            || out.iter().any(|r| r["rule_id"] == rule_id)
        {
            return Err(INVALID);
        }
        out.push(
            json!({"rule_id":rule_id,"scope":"session","session_id":session_id,"effect":effect,
            "tool":tool,"argv":argv,"path_glob":glob.unwrap_or_default(),"remaining":uses,
            "expires_at_ms":expires,"deny_reason":rule["deny_reason"]}),
        );
    }
    Ok(out)
}

/// A prefix must name the program by its absolute path, because a bare name is
/// resolved through PATH and may run something else.
pub fn valid_prefix(prefix: &str) -> bool {
    let share = prefix
        .strip_prefix(r"\\")
        .is_some_and(|rest| rest.split(['\\', '/']).filter(|p| !p.is_empty()).count() >= 2);
    prefix == prefix.trim()
        && !prefix.contains(COMPOSED)
        && !prefix.contains(|c: char| c.is_control() || scan::hidden(c))
        && (assets::absolute(prefix) || prefix.len() > 1 && prefix.starts_with('/') || share)
}

/// Marks with which an engine or the Hub reserves a request for a person.
fn reserved(request: &Value) -> bool {
    [
        "force_manual",
        "requires_manual",
        "hard_deny",
        "elevated",
        "credential_access",
        "write",
        "delete",
        "upload",
        "process_control",
        "outside_workspace",
        "network",
        "opaque",
    ]
    .iter()
    .any(|f| subject::flagged(request, f))
}

fn within(fact: &Value) -> bool {
    fact["problem"].is_null() && fact["scope"] == "workspace"
}
/// Every operand lies in the workspace itself. Rules approve nothing else, not
/// even in the session's extra roots. The gate has checked whose facts these are.
pub fn inside(context: &Value) -> bool {
    let facts = &context["facts"];
    within(&facts["run_dir"])
        && facts["targets"]
            .as_array()
            .is_some_and(|t| t.iter().all(within))
}

/// The single live rule for this request. A denial outranks an approval.
pub fn matching<'a>(
    settings: &'a Value,
    context: &Value,
    request: &Value,
    subject: &Subject,
) -> Option<&'a Value> {
    if subject.kind != "exec" || reserved(request) || subject.bypass {
        return None;
    }
    // A display string proves an argv only when it has a single plain reading.
    let argv = subject::argv(request, subject)?;
    let whole = argv.join(" ");
    let unsafe_text = |text: &str| {
        text.contains([';', '&', '|', '<', '>', '`', '\n', '\r'])
            || text.contains("$(")
            || text.contains(scan::hidden)
            || scan::rule_risk(text)
    };
    if unsafe_text(&whole) || unsafe_text(&subject.command) || command::wraps_code(&argv) {
        return None;
    }
    // Rules never leave the workspace. Without a proof of the folder or file
    // that the request names, there is nothing a rule could match.
    let facts = &context["facts"];
    let cwd = context["cwd"].as_str()?;
    if assets::key(&subject.run_dir) != assets::key(cwd)
        && !(facts["subject_hash"] == subject.hash.as_str() && within(&facts["run_dir"]))
    {
        return None;
    }
    let path = subject::field(request, "path").as_str().unwrap_or_default();
    let real = facts["path"]["real"].as_str().unwrap_or_default();
    if !path.is_empty()
        && !(facts["subject_hash"] == subject.hash.as_str() && within(&facts["path"]))
    {
        return None;
    }
    let now = context["now_ms"].as_i64()?;
    let hit = |rule: &&Value| {
        let known = rule
            .as_object()
            .is_some_and(|r| r.keys().all(|k| FIELDS.contains(&k.as_str())));
        let live = rule["remaining"].as_i64().is_some_and(|n| n > 0)
            && match &rule["expires_at_ms"] {
                Value::Null => true,
                at => at.as_i64().is_some_and(|at| at > now),
            };
        let owned = rule["scope"] == "session" && rule["session_id"] == context["session_id"];
        let tool = match &rule["tool"] {
            Value::Null => true,
            tools => list(tools).is_some_and(|t| {
                t.is_empty() || t.iter().any(|t| t.to_lowercase() == subject.tool)
            }),
        };
        let command = patterns(&rule["argv"]).is_some_and(|all| {
            all.iter().any(|p| {
                p.len() == argv.len() && p.iter().zip(&argv).all(|(p, a)| scan::glob(p, a))
            })
        });
        let place = match rule["path_glob"].as_str().unwrap_or_default() {
            "" => true,
            glob => {
                let relative = assets::key(real)
                    .strip_prefix(&assets::key(cwd))
                    .map(|r| r.trim_start_matches('/').to_owned());
                !path.is_empty()
                    && (scan::glob(glob, path) || relative.is_some_and(|r| scan::glob(glob, &r)))
            }
        };
        known && live && owned && tool && command && place && rule["rule_id"].is_string()
    };
    let rules = || {
        settings["rules"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(hit)
    };
    rules()
        .find(|r| r["effect"] == "deny")
        .or_else(|| rules().find(|r| matches!(r["effect"].as_str(), None | Some("approve"))))
}

/// The spawn-time prefix this complete OMP or AGY command starts with.
pub fn prefix<'a>(settings: &'a Value, request: &Value, subject: &Subject) -> Option<&'a str> {
    let command = subject.command.as_str();
    if subject.kind != "exec"
        || subject.bypass
        || reserved(request)
        || !matches!(subject.engine.as_str(), "omp" | "agy")
        || command.contains(COMPOSED)
        || (!matches!(
            subject.tool.as_str(),
            "powershell" | "pwsh" | "run_command" | "cmd"
        ) && command.contains('\\'))
        || command.contains(|c: char| c.is_control() || scan::hidden(c))
    {
        return None;
    }
    settings["approve_once_prefixes"]
        .as_array()?
        .iter()
        .filter_map(Value::as_str)
        .find(|p| {
            valid_prefix(p)
                && command
                    .strip_prefix(p)
                    .is_some_and(|rest| rest.is_empty() || rest.starts_with(char::is_whitespace))
        })
}
