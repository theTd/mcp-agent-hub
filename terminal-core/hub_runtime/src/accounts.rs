//! Owner-only additions to the existing settings overlay. No request ever
//! supplies a program, a directory or evidence that a login succeeded.
use super::{only, Config, Switches};
use crate::{
    contract::*,
    engines,
    routing::{base, Accounts, DEFAULT},
};
use serde_json::{json, Value};
use std::{collections::BTreeMap, path::Path};
#[path = "accounts/agy.rs"]
mod agy;
pub(crate) use agy::{agy_launch, agy_reserved};
#[path = "accounts/login.rs"]
mod local;
#[path = "accounts/usage.rs"]
pub(crate) mod usage;
pub use local::login;
pub(crate) use local::{account_lock, check_owner, plain, ready, safe};
pub(crate) use usage::Usage;
#[cfg(test)]
#[path = "accounts/tests.rs"]
mod tests;

pub(crate) fn managed_id(id: &str) -> bool {
    id.len() == 20
        && id
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

pub fn model(s: &str) -> bool {
    !s.trim().is_empty() && s.chars().count() <= 250 && !s.chars().any(char::is_control)
}

pub fn name(all: &Accounts, engine: &str, name: &str, except: Option<&str>) -> Result<()> {
    if name.trim() != name
        || name.is_empty()
        || name.chars().count() > 48
        || name.chars().any(char::is_control)
        || matches!(name, "系统默认" | "管理账号…" | "读取账号…")
    {
        return Err(Error(400, "invalid_account_name"));
    }
    if all.accounts.iter().any(|(id, a)| {
        Some(id.as_str()) != except
            && a.engine == engine
            && a.name.to_lowercase() == name.to_lowercase()
    }) {
        return Err(Error(409, "account_exists"));
    }
    Ok(())
}

pub(super) fn edit(set: &Switches, change: &Value, next: &mut Value) -> Result<()> {
    let add = change.get("add").is_some();
    let field = if add { "add" } else { "clear_cooldown" };
    if !only(change, &[field]) {
        return Err(INVALID);
    }
    let op = &change[field];
    let engine = op["engine"].as_str().ok_or(INVALID)?;
    if !matches!(engine, "codex" | "agy") {
        return Err(Error(400, "account_engine_unsupported"));
    }
    if add {
        if !only(op, &["engine", "name"]) {
            return Err(INVALID);
        }
        let label = op["name"].as_str().ok_or(INVALID)?.trim();
        name(&set.accounts, engine, label, None)?;
        if !set.profiles.values().any(|p| p.engine == engine) {
            return Err(Error(409, "account_engine_missing"));
        }
        let id = &id("")[..20];
        next["managed_accounts"][id] = json!({"engine":engine,"name":label,"verified":false});
    } else {
        if !only(op, &["engine", "member", "model"]) {
            return Err(INVALID);
        }
        let member = op["member"].as_str().ok_or(INVALID)?;
        if !set.accounts.known(engine, member) {
            return Err(Error(400, "unknown_account"));
        }
        let key = match op.get("model") {
            None => String::new(),
            Some(Value::String(m)) if engine == "agy" && model(m) => base(Some(m)),
            _ => return Err(INVALID),
        };
        let marks = &mut next["cleared"][engine][member];
        if key.is_empty() {
            *marks = json!({});
        }
        marks[key] = json!(now_ms());
    }
    Ok(())
}

pub(super) fn install(
    rows: &mut Value,
    settings: &Value,
    root: Option<&Path>,
) -> Result<BTreeMap<String, bool>> {
    let mut managed = BTreeMap::new();
    if let Some(saved) = settings.get("managed_accounts") {
        for (id, record) in saved.as_object().ok_or(INVALID)? {
            if !managed_id(id)
                || !only(record, &["engine", "name", "verified"])
                || !matches!(record["engine"].as_str(), Some("agy" | "codex"))
                || rows.get(id).is_some()
            {
                return Err(Error(409, "account_conflict"));
            }
            let home = root.ok_or(Error(409, "account_root_missing"))?.join(id);
            rows[id] = json!({"engine":record["engine"],"name":record["name"],"home":home});
            managed.insert(id.clone(), record["verified"].as_bool().ok_or(INVALID)?);
        }
    }
    Ok(managed)
}

/// Do not carry an authentication override, a case alias of the selected
/// home or a remote daemon into an account-bound start.
pub(super) fn isolate(v: &mut Value, engine: &str) -> Option<()> {
    if matches!(engine, "codex" | "agy") {
        let args = v["args"].as_array()?;
        if args.iter().filter_map(Value::as_str).any(|arg| {
            if engine == "agy" {
                return agy_reserved(arg);
            }
            let flag = arg.split('=').next().unwrap_or_default().to_lowercase();
            flag.starts_with("--remote")
                || matches!(
                    flag.as_str(),
                    "login"
                        | "logout"
                        | "server"
                        | "--auth"
                        | "--account"
                        | "--data-dir"
                        | "--home"
                )
        }) {
            return None;
        }
        v["env"].as_object_mut()?.retain(|key, _| {
            let key = key.to_ascii_uppercase();
            ![
                "AGY_",
                "GOOGLE_",
                "GEMINI_",
                "ANTIGRAVITY_",
                "OPENAI_",
                "CODEX_",
            ]
            .iter()
            .any(|s| key.starts_with(s))
                && !key.ends_with("_API_KEY")
                && !key.ends_with("_TOKEN")
        });
    }
    Some(())
}
