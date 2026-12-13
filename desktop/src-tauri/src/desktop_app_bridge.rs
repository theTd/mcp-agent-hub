//! File handoff for commands supported by the owning desktop shell.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Arc;
use std::time::Duration;

use serde::{Deserialize, Serialize};

use crate::hub_config::{self, UpdaterConfig};
use crate::hub_supervisor::HubShell;
use crate::update_store;

const STATUS: &str = "app-status.json";
const REQUEST: &str = "app-request.json";
const CLAIM: &str = "app-request.claimed";
const RECEIPT_LIMIT: usize = 32;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct UpdatePreferences {
    pub auto_update: bool,
    pub auto_download: bool,
    pub auto_apply_on_restart: bool,
}

impl From<&UpdaterConfig> for UpdatePreferences {
    fn from(config: &UpdaterConfig) -> Self {
        Self {
            auto_update: config.auto_update,
            auto_download: config.auto_download,
            auto_apply_on_restart: config.auto_apply_on_restart,
        }
    }
}

#[derive(Copy, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Action {
    OpenLogs,
    SaveUpdatePreferences,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    schema_version: u32,
    bridge_id: String,
    request_id: String,
    action: Action,
    preferences: Option<serde_json::Value>,
    created_at: String,
    expires_at: String,
}

#[derive(Serialize)]
struct Receipt {
    request_id: String,
    action: Action,
    phase: &'static str,
    error_code: Option<String>,
    at: String,
}

#[derive(Serialize)]
struct PreferencesStatus {
    effective: UpdatePreferences,
    saved: UpdatePreferences,
    requires_restart: bool,
}

#[derive(Serialize)]
struct Status {
    schema_version: u32,
    bridge_id: String,
    mode: &'static str,
    shell_version: &'static str,
    can_open_logs: bool,
    update_preferences: PreferencesStatus,
    receipts: Vec<Receipt>,
}

pub struct DesktopAppBridge {
    directory: PathBuf,
    status: Status,
    dirty: bool,
}

/// Resolve the bridge root so an OS-relocated trusted base directory still works.
///
/// `%LOCALAPPDATA%` can be a directory junction onto another local drive (for example
/// `C:\Users\<user>\AppData\Local` -> `E:\AppData\Local`). The whole trusted base is
/// resolved through `update_store::resolve_real_root`, which accepts a relocated local
/// directory and rejects network or otherwise nonlocal volumes. Only that trusted
/// ancestor is resolved: the `app-bridge` leaf is joined onto the resolved base and
/// still goes through `update_store::ensure_dir`, so a reparse point placed at or below
/// `app-bridge` itself keeps being rejected.
fn resolve_bridge_root(raw_root: &Path) -> Result<PathBuf, String> {
    let parent = raw_root.parent().ok_or("invalid_desktop_app_root")?;
    let leaf = raw_root.file_name().ok_or("invalid_desktop_app_root")?;
    let root = update_store::resolve_real_root(parent)?.join(leaf);
    update_store::ensure_dir(&root)?;
    Ok(root)
}

impl DesktopAppBridge {
    pub fn create(effective: UpdatePreferences, saved: UpdatePreferences) -> Result<Self, String> {
        Self::create_at(&hub_config::desktop_app_root(), effective, saved)
    }

    fn create_at(
        raw_root: &Path,
        effective: UpdatePreferences,
        saved: UpdatePreferences,
    ) -> Result<Self, String> {
        let root = resolve_bridge_root(raw_root)?;
        Self::create_in(&root, effective, saved)
    }

    fn create_in(
        root: &Path,
        effective: UpdatePreferences,
        saved: UpdatePreferences,
    ) -> Result<Self, String> {
        let bridge_id = update_store::new_update_id()?;
        let directory = root.join(&bridge_id);
        fs::create_dir(&directory).map_err(|error| error.to_string())?;
        let mut bridge = Self {
            directory,
            status: Status {
                schema_version: 1,
                bridge_id,
                mode: if cfg!(feature = "portable") {
                    "portable"
                } else {
                    "installed"
                },
                shell_version: env!("CARGO_PKG_VERSION"),
                can_open_logs: true,
                update_preferences: PreferencesStatus {
                    effective,
                    saved,
                    requires_restart: saved != effective,
                },
                receipts: Vec::new(),
            },
            dirty: true,
        };
        // The bridge owns the directory immediately. Drop cleans it up even if publishing fails.
        bridge.publish()?;
        Ok(bridge)
    }

    pub fn set_env(&self, command: &mut Command) {
        command
            .env("HUB_DESKTOP_APP_DIR", &self.directory)
            .env("HUB_DESKTOP_APP_BRIDGE_ID", &self.status.bridge_id);
    }

    fn publish(&mut self) -> Result<(), String> {
        if self.dirty {
            update_store::write_json(&self.directory.join(STATUS), &self.status)?;
            self.dirty = false;
        }
        Ok(())
    }

    pub fn poll(&mut self, logs: &Path) -> Result<(), String> {
        self.poll_at(
            &hub_config::config_file_path(),
            crate::tray_menu::now_millis(),
            || open_logs(logs),
        )
    }

    fn poll_at(
        &mut self,
        config: &Path,
        now: i64,
        open: impl FnOnce() -> Result<(), String>,
    ) -> Result<(), String> {
        self.publish()?;
        let slot = self.directory.join(REQUEST);
        let claim = self.directory.join(CLAIM);
        if update_store::safe_metadata(&claim)?.is_none() {
            if !update_store::safe_metadata(&slot)?.is_some_and(|meta| meta.is_file()) {
                return Ok(());
            }
            update_store::move_file(&slot, &claim, false)?;
        }
        let request = update_store::read_json::<Request>(&claim, 2048);
        let cleanup = fs::remove_file(&claim);
        if let Some(request) = request? {
            self.execute(request, config, now, open);
        }
        self.publish()?;
        match cleanup {
            Ok(()) => Ok(()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(error) => Err(format!("could not remove desktop app request claim: {error}")),
        }
    }

    fn execute(
        &mut self,
        request: Request,
        config: &Path,
        now: i64,
        open: impl FnOnce() -> Result<(), String>,
    ) {
        if !update_store::is_id(&request.request_id)
            || self
                .status
                .receipts
                .iter()
                .any(|receipt| receipt.request_id == request.request_id)
        {
            return;
        }
        let timestamps = update_store::timestamp_millis(&request.created_at)
            .zip(update_store::timestamp_millis(&request.expires_at));
        let valid_time = timestamps.is_some_and(|(created, expires)| {
            created <= now && expires > now && expires.saturating_sub(created) == 30_000
        });
        let (phase, error_code) = if request.schema_version != 1 {
            ("rejected", Some("invalid_schema".into()))
        } else if request.bridge_id != self.status.bridge_id {
            ("rejected", Some("stale_bridge".into()))
        } else if !valid_time {
            ("rejected", Some("request_expired".into()))
        } else {
            let result = match (request.action, request.preferences.as_ref()) {
                (Action::OpenLogs, None) => open(),
                (Action::SaveUpdatePreferences, Some(raw)) => {
                    let Ok(saved) = UpdatePreferences::deserialize(raw) else {
                        self.receipt(request, "rejected", Some("invalid_preferences".into()));
                        return;
                    };
                    hub_config::save_update_preferences(config, &saved).map(|()| {
                        let prefs = &mut self.status.update_preferences;
                        prefs.saved = saved;
                        prefs.requires_restart = saved != prefs.effective;
                    })
                }
                _ => {
                    self.receipt(request, "rejected", Some("invalid_preferences".into()));
                    return;
                }
            };
            match result {
                Ok(()) => ("completed", None),
                Err(error) => ("failed", Some(error)),
            }
        };
        self.receipt(request, phase, error_code);
    }

    fn receipt(&mut self, request: Request, phase: &'static str, error_code: Option<String>) {
        if self.status.receipts.len() == RECEIPT_LIMIT {
            self.status.receipts.remove(0);
        }
        self.status.receipts.push(Receipt {
            request_id: request.request_id,
            action: request.action,
            phase,
            error_code,
            at: update_store::now_timestamp(),
        });
        self.dirty = true;
    }
}

impl Drop for DesktopAppBridge {
    fn drop(&mut self) {
        for name in [STATUS, REQUEST, CLAIM] {
            let _ = fs::remove_file(self.directory.join(name));
        }
        let _ = fs::remove_dir(&self.directory);
    }
}

pub fn open_logs(directory: &Path) -> Result<(), String> {
    fs::create_dir_all(directory).map_err(|_| "create_logs_failed")?;
    shell_open(directory.as_os_str()).map_err(|_| "open_logs_failed".into())
}

/// Use the registered Windows shell handler with a literal target and no arguments.
pub fn shell_open(target: &std::ffi::OsStr) -> Result<(), ()> {
    use std::os::windows::ffi::OsStrExt;
    use std::ptr::null;
    use windows_sys::Win32::UI::{Shell::ShellExecuteW, WindowsAndMessaging::SW_SHOWNORMAL};

    let target: Vec<u16> = target.encode_wide().chain([0]).collect();
    let result = unsafe {
        ShellExecuteW(
            std::ptr::null_mut(),
            null(),
            target.as_ptr(),
            null(),
            null(),
            SW_SHOWNORMAL,
        )
    };
    if result as usize > 32 {
        Ok(())
    } else {
        Err(())
    }
}

pub async fn watch(shell: Arc<HubShell>) {
    loop {
        tokio::time::sleep(Duration::from_millis(250)).await;
        if let Err(error) = shell.poll_desktop_app() {
            shell.log(&format!("desktop app bridge: {error}"));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};

    const CREATE: &str = "2026-01-01T00:00:00.123456Z";
    const EXPIRE: &str = "2026-01-01T00:00:30.123456Z";

    fn request(bridge: &DesktopAppBridge, id: &str, action: &str) -> Value {
        json!({"schema_version":1, "bridge_id":bridge.status.bridge_id,
            "request_id":id, "action":action, "created_at":CREATE, "expires_at":EXPIRE})
    }

    fn poll_time() -> i64 {
        update_store::timestamp_millis(CREATE).unwrap() + 1_000
    }

    fn read_status(bridge: &DesktopAppBridge) -> Value {
        update_store::read_json(&bridge.directory.join(STATUS), 65_536)
            .unwrap()
            .unwrap()
    }

    #[test]
    fn open_logs_is_claimed_once_and_has_a_terminal_receipt() {
        let root = tempfile::tempdir().unwrap();
        let prefs = UpdatePreferences::from(&UpdaterConfig::default());
        let mut bridge = DesktopAppBridge::create_in(root.path(), prefs, prefs).unwrap();
        let id = "a".repeat(32);
        let body = request(&bridge, &id, "open_logs");
        let slot = bridge.directory.join(REQUEST);
        update_store::write_json(&slot, &body).unwrap();
        let mut opened = 0;
        bridge
            .poll_at(root.path(), poll_time(), || {
                opened += 1;
                Ok(())
            })
            .unwrap();
        assert_eq!(opened, 1);
        assert!(!slot.exists());
        update_store::write_json(&slot, &body).unwrap();
        bridge
            .poll_at(root.path(), poll_time(), || panic!("claimed twice"))
            .unwrap();
        let status = read_status(&bridge);
        assert_eq!(status["schema_version"], 1);
        assert_eq!(status["can_open_logs"], true);
        assert_eq!(status["receipts"].as_array().unwrap().len(), 1);
        assert_eq!(status["receipts"][0]["request_id"], id);
        assert_eq!(status["receipts"][0]["action"], "open_logs");
        assert_eq!(status["receipts"][0]["phase"], "completed");
        assert!(status["receipts"][0]["error_code"].is_null());
    }

    #[test]
    fn save_preferences_preserves_config_and_updates_requires_restart() {
        let root = tempfile::tempdir().unwrap();
        let config = root.path().join("config.json");
        update_store::write_json(&config, &json!({"port":4444,"unrelated":{"keep":true}})).unwrap();
        let effective = UpdatePreferences::from(&UpdaterConfig::default());
        let saved = UpdatePreferences {
            auto_download: false,
            ..effective
        };
        let mut bridge = DesktopAppBridge::create_in(root.path(), effective, effective).unwrap();
        for (id, preferences, requires_restart) in [("a", saved, true), ("b", effective, false)] {
            let mut body = request(&bridge, &id.repeat(32), "save_update_preferences");
            body["preferences"] = json!(preferences);
            update_store::write_json(&bridge.directory.join(REQUEST), &body).unwrap();
            bridge
                .poll_at(&config, poll_time(), || panic!("opened logs"))
                .unwrap();
            let raw: Value = update_store::read_json(&config, 2048).unwrap().unwrap();
            assert_eq!(raw["port"], 4444);
            assert_eq!(raw["unrelated"], json!({"keep": true}));
            assert_eq!(raw["auto_download"], preferences.auto_download);
            let status = read_status(&bridge);
            assert_eq!(status["update_preferences"]["saved"], json!(preferences));
            assert_eq!(status["update_preferences"]["effective"], json!(effective));
            assert_eq!(
                status["update_preferences"]["requires_restart"],
                requires_restart
            );
            assert_eq!(
                status["receipts"].as_array().unwrap().last().unwrap()["phase"],
                "completed"
            );
        }
    }

    #[test]
    fn stale_and_expired_requests_never_execute() {
        let root = tempfile::tempdir().unwrap();
        let prefs = UpdatePreferences::from(&UpdaterConfig::default());
        let mut bridge = DesktopAppBridge::create_in(root.path(), prefs, prefs).unwrap();
        let mut stale = request(&bridge, &"a".repeat(32), "open_logs");
        stale["bridge_id"] = json!("old");
        update_store::write_json(&bridge.directory.join(REQUEST), &stale).unwrap();
        bridge
            .poll_at(root.path(), poll_time(), || panic!("stale"))
            .unwrap();
        let expired = request(&bridge, &"b".repeat(32), "open_logs");
        update_store::write_json(&bridge.directory.join(REQUEST), &expired).unwrap();
        bridge
            .poll_at(root.path(), poll_time() + 40_000, || panic!("expired"))
            .unwrap();
        let status = read_status(&bridge);
        assert_eq!(status["receipts"][0]["phase"], "rejected");
        assert_eq!(status["receipts"][0]["error_code"], "stale_bridge");
        assert_eq!(status["receipts"][1]["error_code"], "request_expired");
    }

    fn create_junction(junction: &Path, target: &Path) {
        let output = std::process::Command::new("cmd.exe")
            .args(["/D", "/C", "mklink", "/J"])
            .arg(junction)
            .arg(target)
            .output()
            .unwrap();
        assert!(output.status.success(), "{output:?}");
    }

    #[test]
    fn bridge_follows_a_base_directory_relocated_through_a_junction() {
        let dir = tempfile::tempdir().unwrap();
        let target = dir.path().join("relocated");
        fs::create_dir(&target).unwrap();
        let alias = dir.path().join("junction_local");
        create_junction(&alias, &target);
        let raw_root = alias.join("mcp-agent-hub-portable").join("app-bridge");
        let prefs = UpdatePreferences::from(&UpdaterConfig::default());
        let bridge = DesktopAppBridge::create_at(&raw_root, prefs, prefs).unwrap();
        let base = update_store::resolve_real_root(&target)
            .unwrap()
            .join("mcp-agent-hub-portable")
            .join("app-bridge");
        assert_eq!(bridge.directory.parent().unwrap(), base.as_path());
        assert!(!bridge.directory.starts_with(alias.join("mcp-agent-hub-portable")));
        let status = read_status(&bridge);
        assert_eq!(status["bridge_id"], bridge.status.bridge_id);
        assert_eq!(status["schema_version"], 1);
        let directory = bridge.directory.clone();
        drop(bridge);
        assert!(!directory.exists());
        assert!(!directory.join(STATUS).exists());
        assert!(base.is_dir());
        fs::remove_dir(&alias).unwrap();
    }

    #[test]
    fn bridge_rejects_a_junction_at_the_app_bridge_leaf() {
        let dir = tempfile::tempdir().unwrap();
        let target = dir.path().join("hostile");
        fs::create_dir(&target).unwrap();
        let base = dir.path().join("base");
        fs::create_dir(&base).unwrap();
        let leaf = base.join("app-bridge");
        create_junction(&leaf, &target);
        let prefs = UpdatePreferences::from(&UpdaterConfig::default());
        let error = DesktopAppBridge::create_at(&leaf, prefs, prefs)
            .err()
            .expect("a junction at the app-bridge leaf must be rejected");
        assert_eq!(error, "unsafe_update_reparse_point");
        assert!(fs::read_dir(&target).unwrap().next().is_none());
        fs::remove_dir(&leaf).unwrap();
    }
}
