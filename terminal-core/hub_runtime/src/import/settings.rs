//! Old settings in the shape of the new trusted configuration, plus the list of everything that
//! was left out. Secrets are never copied, only named in that list. A value that the new Hub
//! would refuse is left out too, because one bad field would keep it from starting.
use super::{
    source::{each, engine, text, Source},
    Object, Res,
};
use crate::{
    config::level,
    contract::now_ms,
    policy::review::limits,
    routing::{Accounts, Engine, Routing},
};
use rusqlite::Connection;
use serde_json::{json, Value};
use std::path::Path;

pub const ENGINES: [&str; 7] = ["omp", "kimi", "agy", "codex", "claude", "doubao", "pwsh"];

const TYPING: &str = "the engine adapter decides how to start and type, set args again if needed";
const SECRET: &str = "not copied because it may be a secret, set it again";
const INVALID: &str = "not a valid value";

struct Notes(Vec<Value>);

impl Notes {
    fn skip(&mut self, path: impl Into<String>, reason: &str) {
        let path = path.into();
        if !self.0.iter().any(|note| note["path"] == path.as_str()) {
            self.0.push(json!({"path":path,"reason":reason}));
        }
    }
    /// Drop and report every field that is not valid.
    fn check(&mut self, path: &str, raw: &mut Object, valid: impl Fn(&str, &Value) -> bool) {
        raw.retain(|name, value| {
            let keep = valid(name, value);
            if !keep {
                self.skip(format!("{path}.{name}"), INVALID);
            }
            keep
        });
    }
    /// Keep the named fields and report every other one that was set.
    fn pick(&mut self, path: &str, raw: Value, fields: &[&str], reason: &str) -> Object {
        let Value::Object(mut raw) = raw else {
            if !raw.is_null() {
                self.skip(path, "not an object");
            }
            return Object::new();
        };
        raw.retain(|name, value| {
            let keep = fields.contains(&name.as_str());
            if !keep && !empty(value) {
                self.skip(format!("{path}.{name}"), reason);
            }
            keep && !value.is_null()
        });
        raw
    }
    /// Fields of an object keyed by engine, without engines that no longer exist.
    fn by_engine(&mut self, path: &str, raw: Value) -> Object {
        self.pick(path, raw, &ENGINES, "this engine is no longer supported")
    }
}

fn empty(value: &Value) -> bool {
    match value {
        Value::Null => true,
        Value::String(s) => s.is_empty(),
        Value::Array(a) => a.is_empty(),
        Value::Object(o) => o.is_empty(),
        _ => false,
    }
}

fn strings(value: &Value) -> bool {
    let all = value.as_array();
    all.is_some_and(|all| all.iter().all(Value::is_string))
}

fn plain(value: &Value) -> bool {
    let text = value.as_str().filter(|s| !s.is_empty());
    text.is_some_and(|s| !s.chars().any(char::is_control))
}

/// The old Hub did not work with damaged ones either, so they are not guessed at.
fn damaged<T>(what: &str) -> Res<T> {
    Err(format!(
        "{what} is damaged or does not fit the new Hub, repair it in the old one"
    ))
}

pub fn convert(source: &Source) -> Res<(Value, Value)> {
    let mut notes = Notes(vec![]);
    let mut raw = source.profiles.clone();
    let mut take = |name: &str| raw.remove(name).unwrap_or_default();
    let mut out = Object::new();
    out.insert("v".into(), json!(1));

    let (mut profiles, mut info) = (Object::new(), Object::new());
    let all = match take("profiles") {
        Value::Object(all) => all,
        Value::Null => Object::new(),
        _ => return damaged("agent_profiles.json: profiles"),
    };
    for (id, raw) in all {
        if let Some((profile, about)) = profile(&mut notes, &id, raw) {
            profiles.insert(id.clone(), profile);
            info.insert(id, about);
        }
    }
    out.insert("profiles".into(), Value::Object(profiles));
    out.insert("profile_info".into(), Value::Object(info));
    let mut single = |name: &str, to: &str, valid: fn(&Value) -> bool| {
        let mut value = take(name);
        if !value.is_null() && !valid(&value) {
            notes.skip(name, INVALID);
            value = Value::Null;
        }
        out.insert(to.into(), value);
    };
    single("deleted_profiles", "deleted_profiles", strings);
    single(
        "subagent_idle_timeout_minutes",
        "idle_timeout_minutes",
        Value::is_u64,
    );
    out.insert(
        "concurrency".into(),
        concurrency(&mut notes, take("concurrency")),
    );

    let mut policies = notes.by_engine("engine_policies", take("engine_policies"));
    for (engine, policy) in &mut policies {
        let fields = [
            "enabled",
            "disabled_models",
            "enabled_models",
            "disabled_model_groups",
            "model_notes",
        ];
        let path = format!("engine_policies.{engine}");
        let mut fields = notes.pick(&path, policy.take(), &fields, "unknown setting");
        notes.check(&path, &mut fields, |name, value| {
            serde_json::from_value::<Engine>(json!({name:value})).is_ok()
        });
        *policy = Value::Object(fields);
    }
    out.insert("engine_policies".into(), Value::Object(policies));

    let (presets, instructions) = (take("routing_presets"), take("global_routing_instructions"));
    out.insert(
        "routing".into(),
        routing(&mut notes, presets, instructions)?,
    );

    let fields = [
        "enabled",
        "default_enabled",
        "engines",
        "backend",
        "review_timeout_sec",
        "queue_wait_sec",
        "max_inflight_total",
        "max_auto_approvals_per_session",
        "min_confidence",
        "gate_mode",
        "require_parent_principle",
        "max_low_risk_auto_per_session",
    ];
    let path = "approval_reviewer";
    let mut reviewer = notes.pick(path, take(path), &fields, SECRET);
    let on = ["enabled", "default_enabled", "require_parent_principle"];
    let switches = on
        .iter()
        .all(|name| reviewer.get(*name).is_none_or(Value::is_boolean));
    let engines = reviewer.get("engines").and_then(Value::as_object);
    let engines = engines.is_none_or(|all| all.values().all(Value::is_boolean));
    if !switches || !engines || limits(&json!(reviewer)).is_none() {
        notes.skip(
            path,
            "one value is not valid, which switched reviews off in the old Hub too",
        );
        reviewer.clear();
    }
    if let Some(backend) = reviewer.get_mut("backend") {
        let path = "approval_reviewer.backend";
        *backend = Value::Object(service(&mut notes, path, backend.take(), &[]));
    }
    out.insert("approval".into(), json!({ "review": reviewer }));
    let path = "routing_critic";
    let fields = [
        "enabled",
        "timeout_sec",
        "max_concurrency",
        "max_input_chars",
        "max_output_tokens",
    ];
    let critic = service(&mut notes, path, take(path), &fields);
    out.insert(path.into(), Value::Object(critic));

    if let Some(accounts) = &source.accounts {
        let accounts = accounts_index(&mut notes, accounts.clone())?;
        out.insert("accounts".into(), Value::Object(accounts));
    }
    if let Some(db) = &source.usage {
        let usage = usage(&mut notes, db, &out)?;
        out.insert("usage".into(), usage);
    }
    for (name, value) in &raw {
        if !empty(value) {
            notes.skip(name.as_str(), "unknown setting");
        }
    }
    let reason = "wait handles are not carried over, only the proof of each delivery";
    notes.skip("wait_inbox.db", reason);
    source.select("hub_v2_dispatch_pauses", "*", "paused=1", |row| {
        let path = format!(
            "pause.{}.{}",
            text(&row, "scope_kind"),
            text(&row, "scope_id")
        );
        notes.skip(
            path,
            "a dispatch pause is not carried over, see the history",
        );
    })?;
    let filter = "group_shared=1 AND revoked_at IS NULL";
    source.select("approval_principles", "principle_id", filter, |row| {
        let path = format!("approval_principles.{}", text(&row, "principle_id"));
        notes.skip(path, "old approval principles are history, state it again");
    })?;
    Ok((Value::Object(out), Value::Array(notes.0)))
}

/// The guides, in the shape of the new Hub.
fn routing(notes: &mut Notes, presets: Value, instructions: Value) -> Res<Value> {
    let path = "routing_presets";
    if presets.is_null() {
        if !instructions.is_null() && !instructions.is_string() {
            notes.skip("global_routing_instructions", INVALID);
            return Ok(json!({}));
        }
        return Ok(json!({ "instructions": instructions }));
    }
    if !presets.is_object() {
        return damaged("agent_profiles.json: routing_presets");
    }
    if !empty(&instructions) {
        let reason = "a copy of the active routing preset";
        notes.skip("global_routing_instructions", reason);
    }
    let fields = [
        "version", "revision", "active", "previous", "items", "policy",
    ];
    let reason = "a temporary switch that ended with the old Hub";
    let mut out = notes.pick(path, presets, &fields, reason);
    out.remove("version");
    if let Some(policy) = out.get_mut("policy") {
        let path = "routing_presets.policy";
        let fields = ["projects", "fallbacks", "fallback_minutes"];
        let mut fields = notes.pick(path, policy.take(), &fields, "unknown setting");
        if let Some(Value::Object(projects)) = fields.get_mut("projects") {
            projects.retain(|dir, _| {
                let drive = dir.as_bytes().get(1) == Some(&b':');
                if !drive {
                    let reason = "only directories on a drive can have a guide of their own";
                    notes.skip(format!("{path}.projects.{dir}"), reason);
                }
                drive
            });
        }
        *policy = Value::Object(fields);
    }
    let out = Value::Object(out);
    let usable = serde_json::from_value::<Routing>(out.clone());
    match usable.is_ok_and(|r| r.active.is_some() && r.check().is_ok()) {
        true => Ok(out),
        false => damaged("agent_profiles.json: routing_presets"),
    }
}

/// The fields of a new trusted profile, and what only describes it.
fn profile(notes: &mut Notes, id: &str, raw: Value) -> Option<(Value, Value)> {
    let path = format!("profiles.{id}");
    let fields = [
        "id",
        "engine",
        "enabled",
        "bypass_approvals",
        "default_model",
        "command",
        "env",
        "name",
        "description",
        "when_to_use",
        "default_thinking_level",
        "disabled_models",
    ];
    if !raw.is_object() || !crate::contract::key(id) {
        notes.skip(path, "not a usable profile");
        return None;
    }
    let engine = engine(raw.as_object()?, id);
    if !ENGINES.contains(&engine.as_str()) {
        notes.skip(path, "this engine is no longer supported");
        return None;
    }
    let mut raw = notes.pick(&path, raw, &fields, TYPING);
    raw.retain(|name, value| !empty(value) && name != "id" && name != "engine");
    if let Some(Value::Object(env)) = raw.get("env") {
        for name in env.keys() {
            notes.skip(format!("{path}.env.{name}"), SECRET);
        }
        raw.remove("env");
    }
    notes.check(&path, &mut raw, |name, value| match name {
        "enabled" | "bypass_approvals" => value.is_boolean(),
        "default_model" => plain(value),
        "command" => value.is_string(),
        "default_thinking_level" => value.as_str().is_some_and(level),
        "disabled_models" => strings(value),
        "env" => false,
        _ => value.as_str().is_some_and(|text| text.len() <= 4096),
    });
    let mut out = json!({"engine":engine,"enabled":raw.remove("enabled") != Some(json!(false)),
        "bypass_approvals":raw.remove("bypass_approvals") == Some(json!(true))});
    if let Some(model) = raw.remove("default_model") {
        out["model"] = model;
    }
    if let Some(Value::String(command)) = raw.remove("command") {
        if Path::new(&command).is_absolute() && !command.contains([';', '"']) {
            out["executable"] = json!(command);
        } else {
            let reason = "a program name without a path, set executable";
            notes.skip(format!("{path}.command"), reason);
        }
    }
    if let Some(level) = raw.remove("default_thinking_level") {
        raw.insert("thinking_level".into(), level);
    }
    Some((out, Value::Object(raw)))
}

/// Only real limits: an omitted/0/null limit means unlimited, just like the old Hub.
fn concurrency(notes: &mut Notes, raw: Value) -> Value {
    const INVALID: &str = "not a valid positive concurrency limit";
    fn parse(value: &Value) -> Result<Option<u64>, ()> {
        if value.is_null() {
            return Ok(None);
        }
        match value.as_u64() {
            Some(0) => Ok(None),
            Some(n) => Ok(Some(n.min(64))),
            None => Err(()),
        }
    }
    fn limits(notes: &mut Notes, path: &str, raw: Value) -> Value {
        let mut set = Object::new();
        for (name, n) in raw.as_object().into_iter().flatten() {
            match parse(n) {
                Ok(Some(n)) => drop(set.insert(name.trim().into(), json!(n))),
                Ok(None) => {}
                Err(()) => notes.skip(format!("{path}.{name}"), INVALID),
            }
        }
        Value::Object(set)
    }
    let fields = [
        "default",
        "engines",
        "model_groups",
        "max_queue",
        "queue_timeout_sec",
    ];
    let mut raw = notes.pick("concurrency", raw, &fields, "unknown setting");
    let mut take = |name: &str| raw.remove(name).unwrap_or_default();
    let engines = notes.by_engine("concurrency.engines", take("engines"));
    let groups = notes.by_engine("concurrency.model_groups", take("model_groups"));
    let groups = groups.into_iter().map(|(engine, all)| {
        let path = format!("concurrency.model_groups.{engine}");
        let all = limits(notes, &path, all);
        (engine, all)
    });
    let groups: Object = groups.collect();
    let mut out = json!({
        "engines":limits(notes, "concurrency.engines", Value::Object(engines)),"model_groups":groups,
        "max_queue":take("max_queue").as_u64().unwrap_or(200).min(1000),
        "queue_timeout_sec":take("queue_timeout_sec").as_u64().unwrap_or(0).min(86400),
    });
    match parse(&take("default")) {
        Ok(Some(n)) => out["default"] = json!(n),
        Ok(None) => {}
        Err(()) => notes.skip("concurrency.default", INVALID),
    }
    out
}

/// The connection of an external review model. Headers stay only as references to a variable.
fn service(notes: &mut Notes, path: &str, raw: Value, more: &[&str]) -> Object {
    let fields = [
        "protocol",
        "base_url",
        "model",
        "api_key_env",
        "extra_headers",
        "reasoning_effort",
        "use_env_proxy",
    ];
    let mut out = notes.pick(path, raw, &[&fields[..], more].concat(), SECRET);
    // A name of a variable, never a key that was entered in its place.
    let variable = |value: &Value| {
        let name = value
            .as_str()
            .filter(|s| !s.starts_with(|c: char| c.is_ascii_digit()));
        name.is_some_and(|s| {
            !s.is_empty() && s.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
        })
    };
    let address = |value: &Value| {
        let bad = |c: char| c.is_whitespace() || c.is_control() || "@?#\\".contains(c);
        value.as_str().is_some_and(|url| !url.contains(bad))
    };
    out.retain(|name, value| {
        let keep = match name.as_str() {
            "extra_headers" => value.is_object(),
            "api_key_env" => variable(value),
            "base_url" => address(value),
            "protocol" | "model" | "reasoning_effort" => plain(value) || *value == "",
            _ => value.is_number() || value.is_boolean(),
        };
        if !keep {
            notes.skip(format!("{path}.{name}"), SECRET);
        }
        keep
    });
    if let Some(Value::Object(headers)) = out.get_mut("extra_headers") {
        headers.retain(|name, value| {
            let one = value.as_object().filter(|all| all.len() == 1);
            let reference = one.is_some_and(|all| all.get("env").is_some_and(variable));
            if !reference {
                notes.skip(format!("{path}.extra_headers.{name}"), SECRET);
            }
            reference
        });
    }
    if !out.is_empty() {
        notes.skip(
            format!("{path}.api_key"),
            "a saved key is not copied, enter it again",
        );
    }
    out
}

fn accounts_index(notes: &mut Notes, raw: Object) -> Res<Object> {
    let fields = [
        "version", "accounts", "bindings", "pools", "policies", "weights",
    ];
    let reason = "the rotation starts again";
    let mut out = notes.pick("accounts", Value::Object(raw), &fields, reason);
    for name in ["bindings", "pools", "policies", "weights"] {
        if let Some(value) = out.get_mut(name) {
            *value = Value::Object(notes.by_engine(&format!("accounts.{name}"), value.take()));
        }
    }
    if let Some(Value::Object(rows)) = out.get_mut("accounts") {
        for (id, row) in rows {
            let path = format!("accounts.{id}");
            let fields = ["engine", "name", "enabled", "verified"];
            *row = Value::Object(notes.pick(&path, row.take(), &fields, "unknown setting"));
            notes.skip(
                format!("{path}.login"),
                "a login is not copied, sign in again",
            );
        }
    }
    let mut index = out.clone();
    let version = index.remove("version");
    for (_, row) in index
        .get_mut("accounts")
        .and_then(Value::as_object_mut)
        .into_iter()
        .flatten()
    {
        row.as_object_mut().map(|row| row.remove("verified"));
    }
    let usable = serde_json::from_value::<Accounts>(Value::Object(index));
    match version == Some(json!(1)) && usable.is_ok_and(|a| a.valid()) {
        true => Ok(out),
        false => damaged("engine_accounts.json"),
    }
}

/// What still holds of the measured usage: who rests until when, the last known limits, and the
/// totals. It has no texts from an engine, only the ids of logins.
fn usage(notes: &mut Notes, db: &Connection, settings: &Object) -> Res<Value> {
    const MEMBER: &str = "SELECT engine,member AS account";
    const REST: &str = "CAST(round(until_ts*1000) AS INTEGER) AS until_ms,
        CAST(round(created_at*1000) AS INTEGER) AS at_ms";
    let parts = [
        (
            "cooldowns",
            "account_cooldowns",
            format!("{MEMBER},NULL AS model,{REST}"),
            "",
        ),
        (
            "cooldowns",
            "account_model_cooldowns",
            format!("{MEMBER},model,{REST}"),
            "",
        ),
        (
            "rate_limits",
            "account_rate_limits",
            format!(
                "{MEMBER},primary_used_pct,secondary_used_pct,
                CAST(round(primary_resets_at*1000) AS INTEGER) AS primary_resets_at_ms,
                CAST(round(secondary_resets_at*1000) AS INTEGER) AS secondary_resets_at_ms,
                CAST(round(observed_at*1000) AS INTEGER) AS at_ms"
            ),
            "",
        ),
        (
            "totals",
            "usage_events",
            format!(
                "{MEMBER},model,sum(input_tokens) AS input_tokens,
                sum(cache_read_tokens) AS cache_read_tokens,sum(output_tokens) AS output_tokens,
                sum(total_tokens) AS total_tokens,
                CAST(round(min(ts)*1000) AS INTEGER) AS first_ms,
                CAST(round(max(ts)*1000) AS INTEGER) AS last_ms"
            ),
            "GROUP BY engine,member,model",
        ),
    ];
    let now = now_ms();
    let mut out = json!({"v":1,"cooldowns":[],"rate_limits":[],"totals":[]});
    let has = |table: &str| super::io("account_usage.db", db.table_exists(None, table));
    for (part, table, select, group) in parts {
        if !has(table)? {
            continue;
        }
        each(
            db,
            &format!("{select} FROM {table} {group} ORDER BY 1,2,3"),
            |row| {
                let account = text(&row, "account");
                let known = &settings.get("accounts").unwrap_or(&Value::Null)["accounts"][account];
                if account != "default" && known["engine"] != row["engine"] {
                    notes.skip(
                        format!("account_usage.db.{account}"),
                        "this login no longer exists",
                    );
                } else if row
                    .get("until_ms")
                    .is_some_and(|t| t.as_i64().is_none_or(|t| t <= now))
                {
                    notes.skip(
                        "account_usage.db.expired",
                        "cooldowns that are already over",
                    );
                } else if let Some(all) = out[part].as_array_mut() {
                    all.push(Value::Object(row));
                }
                Ok(())
            },
        )?;
    }
    for table in ["session_usage_watermarks", "agy_usage_steps"] {
        let sql = format!("SELECT 1 AS n FROM {table} LIMIT 1");
        if has(table)? {
            each(db, &sql, |_| {
                let reason = "how far old transcripts were counted, nothing reads them again";
                notes.skip(format!("account_usage.db.{table}"), reason);
                Ok(())
            })?;
        }
    }
    let reason = "kept in settings.usage and shown by --show, but the new Hub does not act on it";
    notes.skip("account_usage.db", reason);
    Ok(out)
}
