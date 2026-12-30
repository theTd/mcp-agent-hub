//! Managed Codex homes share the protected data root with the database.
//! The short name is only a locator. The full, non-secret ID owns the home.
use super::{accounts, Switches};
use crate::contract::*;
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

pub(crate) fn home(data: Option<&Path>, id: &str) -> Result<PathBuf> {
    // Both callers have a generated or validated 20-character hex ID.
    let data = data.ok_or(Error(409, "account_root_missing"))?;
    Ok(data.join(format!("c{}", &id[..4])))
}

pub(crate) fn control_socket(home: &Path) -> Result<PathBuf> {
    let path = home
        .join("app-server-control")
        .join("app-server-control.sock");
    // Windows AF_UNIX reserves one of 108 bytes for NUL, as in codex/socket.rs.
    let name = path.to_str().ok_or(Error(409, "account_home_unsafe"))?;
    if name.strip_prefix(r"\\?\").unwrap_or(name).len() > 107 {
        return Err(Error(409, "account_home_too_long"));
    }
    Ok(path)
}

pub(super) fn add(
    now: &Switches,
    action: &Value,
    next: &mut Value,
    data: Option<&Path>,
) -> Result<()> {
    for _ in 0..16 {
        let mut candidate = json!({});
        accounts::edit(now, action, &mut candidate)?;
        let (id, record) = candidate["managed_accounts"]
            .as_object()
            .and_then(|rows| rows.iter().next())
            .ok_or(INVALID)?;
        if now.accounts.accounts.contains_key(id) {
            continue;
        }
        let path = if record["engine"] == "codex" {
            let path = home(data, id)?;
            control_socket(&path)?;
            path
        } else {
            data.ok_or(Error(409, "account_root_missing"))?
                .join("accounts")
                .join(id)
        };
        // Pending accounts have no directory yet. Orphaned directories
        // must not be reused even when their marker happens to match.
        if now
            .accounts
            .accounts
            .values()
            .any(|a| a.home.as_ref() == Some(&path))
            || accounts::safe(&path)?
        {
            continue;
        }
        next["managed_accounts"][id] = record.clone();
        return Ok(());
    }
    Err(Error(409, "account_conflict"))
}
