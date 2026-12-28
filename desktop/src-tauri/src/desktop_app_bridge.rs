//! What the console may ask of the desktop shell itself: open the log folder and save the update
//! preferences. `console_desktop_api` receives the request; the result is a receipt in its status.

use std::fs;
use std::path::Path;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::hub_config::{self, UpdaterConfig};
use crate::update_store;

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

/// The variants are structs so that a request with any other field is refused.
#[derive(Debug, PartialEq, Eq, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub enum AppRequest {
    OpenLogs {},
    SaveUpdatePreferences { preferences: UpdatePreferences },
}

impl AppRequest {
    fn name(&self) -> &'static str {
        match self {
            Self::OpenLogs {} => "open_logs",
            Self::SaveUpdatePreferences { .. } => "save_update_preferences",
        }
    }

    /// Touches the disk and the Windows shell: never call it on the window's thread.
    pub fn run(&self, logs: &Path, config: &Path) -> Result<(), String> {
        match self {
            Self::OpenLogs {} => open_logs(logs),
            Self::SaveUpdatePreferences { preferences } => {
                hub_config::save_update_preferences(config, preferences)
            }
        }
    }
}

#[derive(Serialize)]
struct Receipt {
    request_id: String,
    action: &'static str,
    phase: &'static str,
    error_code: Option<String>,
    at: String,
}

pub struct DesktopApp {
    id: String,
    /// The preferences this process started with. A saved change applies from the next start.
    effective: UpdatePreferences,
    receipts: Vec<Receipt>,
}

impl DesktopApp {
    pub fn new(id: String, effective: UpdatePreferences) -> Self {
        Self {
            id,
            effective,
            receipts: Vec::new(),
        }
    }

    pub fn record(&mut self, id: String, request: &AppRequest, result: Result<(), String>) {
        if self.receipts.len() == RECEIPT_LIMIT {
            self.receipts.remove(0);
        }
        self.receipts.push(Receipt {
            request_id: id,
            action: request.name(),
            phase: if result.is_ok() {
                "completed"
            } else {
                "failed"
            },
            error_code: result.err(),
            at: update_store::now_timestamp(),
        });
    }

    pub fn status(&self, saved: UpdatePreferences) -> Value {
        json!({
            "schema_version": 1,
            "bridge_id": self.id,
            "mode": if cfg!(feature = "portable") { "portable" } else { "installed" },
            "shell_version": env!("CARGO_PKG_VERSION"),
            "can_open_logs": true,
            "update_preferences": {
                "effective": self.effective,
                "saved": saved,
                "requires_restart": saved != self.effective,
            },
            "receipts": self.receipts,
        })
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

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(body: Value) -> Result<AppRequest, serde_json::Error> {
        serde_json::from_str(&body.to_string())
    }

    #[test]
    fn only_the_two_known_requests_with_exact_fields_are_accepted() {
        assert_eq!(
            parse(json!({"action":"open_logs"})).unwrap(),
            AppRequest::OpenLogs {}
        );
        let preferences =
            json!({"auto_update":false,"auto_download":false,"auto_apply_on_restart":false});
        let saved = parse(json!({"action":"save_update_preferences","preferences":preferences}));
        assert!(matches!(
            saved,
            Ok(AppRequest::SaveUpdatePreferences { .. })
        ));
        for body in [
            json!({"action":"open_logs","path":"C:/Windows"}),
            json!({"action":"open_logs","preferences":preferences}),
            json!({"action":"save_update_preferences"}),
            json!({"action":"save_update_preferences","preferences":{"auto_update":true}}),
            json!({"action":"save_update_preferences","preferences":{"auto_update":1,"auto_download":false,"auto_apply_on_restart":false}}),
            json!({"action":"run"}),
            json!({}),
        ] {
            assert!(parse(body.clone()).is_err(), "{body}");
        }
    }

    #[test]
    fn saved_preferences_keep_the_other_settings_and_wait_for_the_next_start() {
        let root = tempfile::tempdir().unwrap();
        let config = root.path().join("config.json");
        update_store::write_json(&config, &json!({"port":4444,"unrelated":{"keep":true}})).unwrap();
        let effective = UpdatePreferences::from(&UpdaterConfig::default());
        let saved = UpdatePreferences {
            auto_apply_on_restart: !effective.auto_apply_on_restart,
            ..effective
        };
        let mut app = DesktopApp::new("app".into(), effective);
        for (id, preferences, requires_restart) in [("a", saved, true), ("b", effective, false)] {
            let request = AppRequest::SaveUpdatePreferences { preferences };
            let result = request.run(root.path(), &config);
            app.record(id.into(), &request, result);
            let raw: Value = update_store::read_json(&config, 2048).unwrap().unwrap();
            assert_eq!(raw["port"], 4444);
            assert_eq!(raw["unrelated"], json!({"keep": true}));
            assert_eq!(
                raw["auto_apply_on_restart"],
                preferences.auto_apply_on_restart
            );
            let status = app.status(preferences);
            assert_eq!(status["update_preferences"]["effective"], json!(effective));
            assert_eq!(status["update_preferences"]["saved"], json!(preferences));
            assert_eq!(
                status["update_preferences"]["requires_restart"],
                requires_restart
            );
            let receipt = status["receipts"].as_array().unwrap().last().unwrap();
            assert_eq!(
                (&receipt["request_id"], &receipt["phase"]),
                (&json!(id), &json!("completed"))
            );
        }
    }

    #[test]
    fn a_failed_save_is_reported_and_changes_nothing() {
        let root = tempfile::tempdir().unwrap();
        let config = root.path().join("config.json");
        fs::write(&config, "{ broken").unwrap();
        let effective = UpdatePreferences::from(&UpdaterConfig::default());
        let request = AppRequest::SaveUpdatePreferences {
            preferences: effective,
        };
        let mut app = DesktopApp::new("app".into(), effective);
        app.record("a".into(), &request, request.run(root.path(), &config));
        let receipt = &app.status(effective)["receipts"][0];
        assert_eq!(receipt["phase"], "failed");
        assert_eq!(receipt["error_code"], "invalid_updater_config");
        assert_eq!(fs::read_to_string(&config).unwrap(), "{ broken");
    }
}
