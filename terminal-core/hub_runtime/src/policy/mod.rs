//! Approval policy: who may answer one card, and the ledger that proves it.
//!
//! * [`inspect`] reads the file system facts of a request. Run it off the
//!   writer thread and pass the result as `context.facts`.
//! * [`evaluate`] is pure and only advises. Unknown means `ask`.
//! * [`ledger`] and [`review`] work inside a transaction of the server. They
//!   never begin or commit one, start a process, call a model or press a key.
//!
//! See `README.md` in this folder for the wiring.
mod assets;
mod command;
mod gate;
pub mod ledger;
pub mod review;
mod rules;
pub(crate) mod scan;
mod subject;
#[cfg(test)]
mod tests;

use crate::contract::digest;
use gate::Lane;
use serde_json::{json, Value};
use subject::Subject;

/// Preflight an entire batch before the first ledger entry is made.
/// Keep the cardinality bound in sync with ledger::configure.
pub(crate) fn check_prefixes(prefixes: &[String]) -> crate::contract::Result<()> {
    if prefixes.len() > 32 || !prefixes.iter().all(|p| rules::valid_prefix(p)) {
        return Err(crate::contract::INVALID);
    }
    Ok(())
}

/// Older facts prove nothing about the file a key press would touch.
pub const FACTS_MS: i64 = 30_000;
/// Repeats of one subject inside this window count as a loop.
pub const WINDOW_MS: i64 = 600_000;
const REPEATS: usize = 3;
const ENGINES: &[&str] = &["omp", "agy", "doubao", "claude", "codex", "kimi"];

/// The file system facts of one request. Reads metadata, folder entries and
/// the start of a script. May block on a slow volume.
pub fn inspect(context: &Value, request: &Value) -> Value {
    let subject = Subject::of(context, request);
    let roots = assets::Roots::of(context);
    let disk = assets::Disk::new(&roots);
    let dir = subject.run_dir.as_str();
    let mut targets: Vec<Value> = subject
        .targets
        .iter()
        .map(|(value, direction)| disk.fact(value, direction, dir))
        .collect();
    let mut scans: Vec<Value> = targets
        .iter()
        .filter(|f| {
            subject.kind == "exec"
                && f["value"].as_str().is_some_and(command::is_script)
                && (matches!(f["direction"].as_str(), Some("exec" | "unknown"))
                    || (!subject.exec.pure_read_scripts
                        && f["direction"].as_str() == Some("read")))
        })
        .filter_map(|f| disk.script(f))
        .collect();
    if subject.kind == "exec" {
        let include_scripts = !subject.exec.pure_read_scripts;
        for (folder, pattern) in &subject.exec.read_globs {
            let (tree, problem, glob_scripts) =
                disk.glob_scan(folder, pattern, dir, include_scripts);
            if let Some(mark) = tree {
                for f in &mut targets {
                    if f["value"] == folder.as_str() && f["direction"] == "read" {
                        f["tree"] = json!(mark);
                    }
                }
            }
            if let Some(why) = problem {
                for f in &mut targets {
                    if f["value"] == folder.as_str()
                        && f["direction"] == "read"
                        && f["problem"].is_null()
                    {
                        f["problem"] = json!(why);
                    }
                }
            }
            scans.extend(glob_scripts);
        }
    }
    json!({"at_ms":context["now_ms"],"subject_hash":subject.hash,"roots_ok":disk.complete,
        "run_dir":disk.fact(dir, "exec", dir),
        "path":subject::field(request, "path").as_str().map(|p| disk.fact(p, "read", dir)),
        "targets":targets,"scans":scans})
}

/// The advice for one card: `approve`, `deny`, `review` or `ask`. Nothing is
/// reserved here. `ledger::claim` repeats this judgement in the transaction
/// that commits the answer.
pub fn evaluate(settings: &Value, context: &Value, request: &Value) -> Value {
    let subject = Subject::of(context, request);
    let mut out = decide(settings, context, request, &subject);
    if needs_principle(settings, &subject.engine) && out["reason"] != "stale" {
        out["principle_required"] = json!(true);
    }
    let mut facts = context["facts"].clone();
    if let Some(facts) = facts.as_object_mut() {
        facts.remove("at_ms");
    }
    // Two judgements are the same only if the subject, the answer, its grounds,
    // the parent's instruction and the disk are all the same.
    out["digest"] = json!(digest(&json!([
        subject.hash,
        request["request_id"],
        request["option_digest"],
        out["action"],
        out["reason"],
        out["source"],
        out["rule_id"],
        out["prefix"],
        out["principle_id"],
        out["shadow"],
        context["task"],
        facts
    ])));
    out["subject_hash"] = json!(subject.hash);
    out["subject"] = snapshot(&subject, context);
    out
}

/// Record only the first simple workspace commands. No resolved path,
/// private root, policy text, credentials, or per-subject history leaves the
/// judge. Richer decisions need facts we cannot safely put in an archive.
pub(crate) fn replay_basis(
    settings: &Value,
    context: &Value,
    request: &Value,
    decision: &Value,
) -> Option<Value> {
    let facts = &context["facts"];
    let dir = &facts["run_dir"];
    let nonempty = |v: &Value| !v.is_null() && !v.as_array().is_some_and(Vec::is_empty);
    if decision["lane"].is_null()
        || facts["roots_ok"] != true
        || facts["subject_hash"] != decision["subject_hash"]
        || facts["targets"] != json!([])
        || facts["scans"] != json!([])
        || !facts["path"].is_null()
        || dir["scope"] != "workspace"
        || dir["asset"] != "work"
        || !dir["problem"].is_null()
        || dir["real"].as_str()?.is_empty()
        || context["cwd"].as_str()?.is_empty()
        || ["rules", "principles", "approve_once_prefixes"]
            .iter()
            .any(|key| nonempty(&settings[*key]))
        // Rechecking a verdict sees its own in-flight review. A single
        // such row can neither exhaust the repetition cap nor be a claim.
        || !settings["history"]["recent"].as_array().is_some_and(|rows|
            rows.is_empty() || rows.len()==1 && rows[0]["state"]=="reviewing")
    {
        return None;
    }
    let review = &settings["review"];
    let h = &settings["history"];
    let proof = json!({"v":1,"now_ms":context["now_ms"],"at_ms":facts["at_ms"],
        "subject_hash":facts["subject_hash"],"screen_matched":context["screen_matched"],
        "approval_mode":settings["approval_mode"],"gate_mode":settings["gate_mode"],
        "review":{"gate_mode":review["gate_mode"],"max_low_risk_auto_per_session":review["max_low_risk_auto_per_session"],
          "max_auto_approvals_per_session":review["max_auto_approvals_per_session"]},
        "history":{"low_risk":h["low_risk"],"reviewed":h["reviewed"],"degraded_until_ms":h["degraded_until_ms"]},
        "lane":decision["lane"],"stage":decision["stage"],"reason":decision["reason"]});
    replay_recorded(&proof, context, request).map(|_| proof)
}

/// V1 establishes an in-workspace working directory and no path arguments.
/// Only the gate classification is reproduced, never a model verdict.
pub fn replay_recorded(proof: &Value, archive: &Value, request: &Value) -> Option<Value> {
    if proof["v"] != 1
        || !proof["lane"].is_string()
        || !proof["stage"].is_string()
        || !proof["now_ms"].is_number()
        || !proof["at_ms"].is_number()
    {
        return None;
    }
    let mut settings = json!({"approval_mode":proof["approval_mode"],"gate_mode":proof["gate_mode"],
        "approval_reviewer":true,"review":proof["review"],"history":proof["history"]});
    settings["review"]
        .as_object_mut()?
        .insert("enabled".into(), json!(true));
    settings["history"]
        .as_object_mut()?
        .insert("recent".into(), json!([]));
    let context = json!({"engine":archive["engine"],"session_id":archive["session_id"],
        "cwd":archive["cwd"],"now_ms":proof["now_ms"],"screen_matched":proof["screen_matched"],
        "facts":{"at_ms":proof["at_ms"],"subject_hash":proof["subject_hash"],"roots_ok":true,
            "run_dir":{"scope":"workspace","asset":"work","real":archive["cwd"]},"targets":[],"scans":[]}});
    let decision = evaluate(&settings, &context, request);
    ["subject_hash", "lane", "stage", "reason"]
        .iter()
        .all(|key| decision[*key] == proof[*key])
        .then_some(decision)
}

#[cfg(test)]
#[test]
fn replay_is_bound_to_its_card_without_private_paths() {
    let mut context =
        json!({"engine":"omp","session_id":"S","cwd":"W:/work","now_ms":200,"screen_matched":true});
    let settings = json!({"approval_mode":"ask","approval_reviewer":true,"review":{"enabled":true},
        "history":{"low_risk":0,"reviewed":0,"recent":[]}});
    let mut req = json!({"request_id":"R","session_id":"S","tool":"bash","command":"echo hi","call_id":"C",
        "native_session":"N","incomplete_command":false,"options":["approve","deny"]});
    context["facts"] = json!({"at_ms":190,"subject_hash":Subject::of(&context,&req).hash,"roots_ok":true,
        "targets":[],"scans":[],"run_dir":{"real":"W:/private","scope":"workspace","asset":"work"}});
    let said = evaluate(&settings, &context, &req);
    let proof = replay_basis(&settings, &context, &req, &said).unwrap();
    assert!(!proof.to_string().contains("private"));
    assert_eq!(
        replay_recorded(&proof, &context, &req).unwrap()["lane"],
        said["lane"]
    );
    req["command"] = json!("echo changed");
    assert!(replay_recorded(&proof, &context, &req).is_none());
}

fn decide(settings: &Value, context: &Value, request: &Value, subject: &Subject) -> Value {
    let ask = |reason: &str| json!({"action":"ask","reason":reason});
    if !bound(settings, context, request) {
        return ask("stale");
    }
    // In these modes the engine's own reviewer answers, or asks for a person.
    let mode = settings["approval_mode"].as_str();
    let native = matches!(subject.engine.as_str(), "codex" | "claude");
    if native && !matches!(mode, Some("ask" | "bypass")) {
        return ask("native_auto");
    }
    if !matches!(mode, None | Some("ask" | "auto" | "bypass")) {
        return ask("ineligible");
    }
    let ready = complete(request, subject) && approvable(request) && subject.evidence >= 2;
    let rule = rules::matching(settings, context, request, subject).filter(|_| ready);
    if let Some(rule) = rule.filter(|r| r["effect"] == "deny") {
        let why = rule["deny_reason"]
            .as_str()
            .unwrap_or("denied by a session rule");
        return json!({"action":"deny","reason":"rule_denied","source":"rule",
            "rule_id":rule["rule_id"],"deny_reason":why});
    }
    let prefix = rules::prefix(settings, request, subject).filter(|_| ready && rule.is_none());
    let mut gate = gate::check(
        settings,
        context,
        request,
        subject,
        prefix.unwrap_or_default(),
    );
    // A grant stands in for the reviewer, never for a person. So it only counts
    // where the gate leaves nothing for a person to decide.
    let granted = rule.is_some() || prefix.is_some();
    if granted && gate.open() && gate.principle.is_none() {
        let used = settings["history"]["prefix_uses"].as_i64();
        if let Some(reason) = unresolved(settings, subject) {
            gate.escalate(reason);
        } else if let Some(rule) = rule.filter(|_| rules::inside(context)) {
            return json!({"action":"approve","reason":"rule_matched","source":"rule",
                "rule_id":rule["rule_id"]});
        } else if let Some(prefix) = prefix {
            match used {
                Some(used) if (0..rules::PREFIX_USES).contains(&used) => {
                    return json!({"action":"approve","reason":"prefix_matched","source":"prefix",
                        "prefix":prefix});
                }
                Some(_) => gate.escalate("prefix_cap"),
                None => gate.escalate("budget_unknown"),
            }
        }
    }
    if let Err(reason) = reviewer(settings, &subject.engine) {
        return match gate::forbidden(settings, context, subject) {
            Some(p) => json!({"action":"ask","reason":"denied_by_principle","suggestion":"deny",
                "principle_id":p["principle_id"]}),
            None if granted && !gate.open() => gate.advice("ask"),
            None => ask(reason),
        };
    }

    let mode = [&settings["gate_mode"], &settings["review"]["gate_mode"]]
        .into_iter()
        .find(|m| !m.is_null())
        .map_or("layered", |m| m.as_str().unwrap_or_default());
    let admitted = match mode {
        "layered" | "shadow" => true,
        // v1 answered bounded commands and AGY's file prompts, nothing else.
        "legacy" => {
            gate.principle.is_none()
                && match gate.lane {
                    Lane::Auto => subject.engine == "agy" && subject.is_file(),
                    _ => {
                        let work = |f: &Value| f["asset"] == "work";
                        let targets = context["facts"]["targets"].as_array();
                        subject.exec.bounded && targets.is_some_and(|all| all.iter().all(work))
                    }
                }
        }
        _ => false,
    };
    if gate.open() {
        if !admitted {
            gate.escalate("special_prompt");
        } else if let Some(reason) = spent(settings, context, subject, gate.lane) {
            gate.escalate(reason);
        }
    }
    let action = match gate.lane {
        Lane::Auto => "approve",
        Lane::Review => "review",
        Lane::Ask | Lane::Refuse => "ask",
    };
    let shadow = mode == "shadow" && action != "ask";
    let mut out = gate.advice(if shadow { "ask" } else { action });
    if shadow {
        out["shadow"] = json!(action);
        out["reason"] = json!("shadow");
    }
    if out["action"] == "ask" {
        out["principle_required"] = json!(settings["review"]["require_parent_principle"] != false);
    }
    out
}

/// The card belongs to this live turn and nobody has answered it.
fn bound(settings: &Value, context: &Value, request: &Value) -> bool {
    let named = |v: &Value| v.as_str().is_some_and(|s| !s.is_empty());
    let same = |name: &str| request[name].is_null() || request[name] == context[name];
    let now = context["now_ms"].as_i64();
    named(&context["session_id"])
        && named(&request["request_id"])
        && request["session_id"] == context["session_id"]
        && ["task_id", "session_instance", "turn_id"]
            .iter()
            .all(|n| same(n))
        && (settings["session_id"].is_null() || settings["session_id"] == context["session_id"])
        && request["claim"].is_null()
        && now.is_some_and(|now| {
            request["expires_at_ms"].is_null()
                || request["expires_at_ms"].as_i64().is_some_and(|at| at > now)
        })
}

/// The whole text is on record. A missing flag is not a statement of that.
fn complete(request: &Value, subject: &Subject) -> bool {
    request["incomplete_command"].as_bool() == Some(false)
        && subject.evidence > 0
        && !scan::clipped(&subject.command)
        && !subject.command.contains(scan::hidden)
        && !(subject.kind == "exec" && subject.command.contains(['\n', '\r']))
}

/// Exactly one option approves this one time.
fn approvable(request: &Value) -> bool {
    let options = request["options"].as_array();
    options.is_some_and(|all| all.iter().filter(|o| *o == "approve").count() == 1)
}

/// Whether a new session on `engine` inherits approval review when the caller
/// leaves `approval_reviewer` unspecified.
pub(crate) fn default_reviewer(review: &Value, engine: &str) -> bool {
    review["enabled"] == true
        && review["default_enabled"] == true
        && review::limits(review).is_some()
        && ENGINES.contains(&engine)
        && matches!(review["engines"][engine], Value::Null | Value::Bool(true))
}

/// Whether the Hub's reviewer serves this session at all.
pub(crate) fn needs_principle(settings: &Value, engine: &str) -> bool {
    reviewer(settings, engine).is_ok() && settings["review"]["require_parent_principle"] != false
}
pub(crate) fn reviewer(settings: &Value, engine: &str) -> Result<(), &'static str> {
    if settings["approval_reviewer"] != true {
        Err("not_opted_in")
    } else if settings["review"]["enabled"] != true || review::limits(&settings["review"]).is_none()
    {
        Err("disabled")
    } else if settings["approval_mode"] == "bypass" {
        Err("bypass")
    } else if settings["approval_mode"] != "ask" && matches!(engine, "codex" | "claude") {
        Err("native_auto")
    } else if !ENGINES.contains(&engine)
        || !matches!(
            settings["review"]["engines"][engine],
            Value::Null | Value::Bool(true)
        )
    {
        Err("engine_unsupported")
    } else {
        Ok(())
    }
}

/// An answer to this very subject went out, and nothing has shown what became
/// of it. Another one could do the same work twice.
fn unresolved(settings: &Value, subject: &Subject) -> Option<&'static str> {
    let Some(recent) = settings["history"]["recent"].as_array() else {
        return Some("budget_unknown");
    };
    recent
        .iter()
        .any(|r| {
            r["subject_hash"] == subject.hash.as_str()
                && matches!(r["state"].as_str(), Some("claimed" | "unconfirmed"))
        })
        .then_some("unconfirmed_repeat")
}

/// Why the budgets of this session no longer allow an unattended answer.
fn spent(settings: &Value, context: &Value, subject: &Subject, lane: Lane) -> Option<&'static str> {
    let history = &settings["history"];
    let now = context["now_ms"].as_i64()?;
    let (Some(low_risk), Some(reviewed), Some(recent)) = (
        history["low_risk"].as_i64(),
        history["reviewed"].as_i64(),
        history["recent"].as_array(),
    ) else {
        return Some("budget_unknown");
    };
    if let Some(reason) = unresolved(settings, subject) {
        return Some(reason);
    }
    let since = now - WINDOW_MS;
    if recent
        .iter()
        .filter(|r| r["subject_hash"] == subject.hash.as_str())
        .filter(|r| r["at_ms"].as_i64().is_none_or(|at| at >= since))
        .count()
        >= REPEATS
    {
        return Some("loop");
    }
    let limit = |name: &str, default: i64| settings["review"][name].as_i64().unwrap_or(default);
    match lane {
        Lane::Auto if low_risk >= limit("max_low_risk_auto_per_session", 120) => Some("quota"),
        Lane::Review if reviewed >= limit("max_auto_approvals_per_session", 30) => Some("quota"),
        Lane::Review
            if history["degraded_until_ms"]
                .as_i64()
                .is_some_and(|at| at > now) =>
        {
            Some("degraded")
        }
        _ => None,
    }
}

/// The bounded, redacted subject for a card, the audit and a later principle.
fn snapshot(subject: &Subject, context: &Value) -> Value {
    let facts = &context["facts"];
    let known = facts["subject_hash"] == subject.hash.as_str();
    let targets: Vec<&Value> = facts["targets"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|_| known)
        .collect();
    let asset = targets
        .first()
        .map_or("work", |f| f["asset"].as_str().unwrap_or("work"));
    // A permit covers the folders of its targets, never a whole volume.
    let mut dirs: Vec<String> = vec![];
    let run_dir = &facts["run_dir"];
    let ran = (known && run_dir["scope"] == "outside").then(|| run_dir["real"].as_str());
    let parents = targets.iter().filter_map(|f| {
        let real = f["real"].as_str()?;
        real.rfind('\\').map(|at| &real[..at])
    });
    for dir in parents.chain(ran.flatten()) {
        if assets::absolute(&format!("{dir}\\"))
            && !assets::system(dir)
            && !dirs.iter().any(|d| d == dir)
        {
            dirs.push(dir.into());
        }
    }
    dirs.truncate(10);
    let lead = subject
        .exec
        .argv
        .iter()
        .position(|a| !subject.exec.script.is_empty() && *a == subject.exec.script);
    let lead = lead.map_or(&[][..], |at| {
        subject.exec.argv.get(1..=at).unwrap_or_default()
    });
    let shown = match subject.kind {
        "exec" => subject.command.as_str(),
        "mcp_call" => subject.mcp_tool.as_str(),
        "eval" => subject.code.as_str(),
        _ => subject.targets.first().map_or("", |(p, _)| p),
    };
    let targets: Vec<Value> = targets
        .iter()
        .take(10)
        .map(|f| {
            json!({"path":f["path"],"real":f["real"],"direction":f["direction"],"asset":f["asset"],
                "scope":f["scope"],"exists":f["exists"],"dir":f["dir"]})
        })
        .collect();
    json!({"kind":subject.kind,"family":subject.family(),"tool":subject.tool,
        "program":subject.exec.program,"run_dir":subject.run_dir,"evidence":format!("E{}", subject.evidence),
        "sandbox_bypass":subject.bypass,"mcp_risk":(subject.kind == "mcp_call").then_some(subject.risk),
        "summary":scan::cut(&scan::redact(shown), 200),"targets":targets,
        "match":{"class_key":subject.class(asset),"dirs":dirs,"program":subject.exec.program,"argv_prefix":lead}})
}
