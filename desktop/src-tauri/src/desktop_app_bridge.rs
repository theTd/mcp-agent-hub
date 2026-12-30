//! What the console may ask of the desktop shell itself: open the log folder, save the update
//! preferences, and sign in a managed account through the hub this app supervises.
//! `console_desktop_api` receives the request; the result is a receipt in its status.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::hub_config::{self, UpdaterConfig};
use crate::update_store;

const RECEIPT_LIMIT: usize = 32;
/// Windows process creation flag: the child gets a console window of its own instead of sharing
/// this GUI process's (absent) console, so `hub account login` finds real terminals for its prompt.
const CREATE_NEW_CONSOLE: u32 = 0x0000_0010;
const ACCOUNT_ID_LEN: usize = 20;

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
    AccountLogin { account_id: String },
}

/// The exact program, profile and data directory of the hub this app supervises, and the origin it
/// serves on. The local account sign-in runs that hub against those same files and asks that origin
/// to verify the login; the console never names any of them, and no token is ever passed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HubPaths {
    pub hub_exe: PathBuf,
    pub profile: PathBuf,
    pub data_dir: PathBuf,
    /// The supervised hub's origin, `http://127.0.0.1:<port>` — an address only, never a credential.
    pub hub_url: String,
}

/// What a request may touch: this app's log folder and settings file, and — while it supervises a
/// hub — that hub's exact paths and origin.
pub struct AppTargets<'a> {
    pub logs: &'a Path,
    pub config: &'a Path,
    pub hub: Option<&'a HubPaths>,
}

impl AppRequest {
    fn name(&self) -> &'static str {
        match self {
            Self::OpenLogs {} => "open_logs",
            Self::SaveUpdatePreferences { .. } => "save_update_preferences",
            Self::AccountLogin { .. } => "account_login",
        }
    }

    /// Touches the disk, the Windows shell and possibly a console window: never call it on the
    /// window's thread.
    pub fn run(&self, targets: &AppTargets<'_>) -> Result<(), String> {
        match self {
            Self::OpenLogs {} => open_logs(targets.logs),
            Self::SaveUpdatePreferences { preferences } => {
                hub_config::save_update_preferences(targets.config, preferences)
            }
            Self::AccountLogin { account_id } => login_account(targets.hub, account_id),
        }
    }
}

/// A managed account id as the hub mints it: exactly 20 lowercase hexadecimal digits. The id becomes
/// a directory name under the data directory and a command line argument, so nothing else passes.
pub fn valid_account_id(id: &str) -> bool {
    id.len() == ACCOUNT_ID_LEN
        && id
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

/// Runs the hub's local account sign-in for `account_id` and waits for it to finish. Only the hub's
/// own program is started, with exactly the arguments its CLI documents.
pub fn login_account(hub: Option<&HubPaths>, account_id: &str) -> Result<(), String> {
    if !valid_account_id(account_id) {
        return Err("invalid_account_id".into());
    }
    let hub = hub
        .filter(|hub| hub.hub_exe.is_file())
        .ok_or("hub_unavailable")?;
    run_account_login(hub, account_id)
}

/// `<hub_exe> account login --online --hub-url … --profile … --data-dir … --account …` in a console
/// window of its own. `--online` names the running hub (at `--hub-url`) that verifies the login and
/// flips the account to ready without a restart; the CLI reads the owner token from the profile file
/// itself, so no token is ever put on the command line. The CLI refuses to run without real
/// terminals and lets the engine open the browser for OAuth on the user's desktop. No stdio is
/// configured: an app launched from Explorer has no standard handles, so `STARTF_USESTDHANDLES`
/// stays unset and Windows attaches the child's standard handles to its new console. Blocks until
/// the user finishes or closes the window.
fn run_account_login(hub: &HubPaths, account_id: &str) -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    let status = Command::new(&hub.hub_exe)
        .args(["account", "login", "--online", "--hub-url"])
        .arg(&hub.hub_url)
        .arg("--profile")
        .arg(&hub.profile)
        .arg("--data-dir")
        .arg(&hub.data_dir)
        .arg("--account")
        .arg(account_id)
        .creation_flags(CREATE_NEW_CONSOLE)
        .status()
        .map_err(|_| "hub_unavailable".to_string())?;
    if status.success() {
        Ok(())
    } else {
        Err("account_login_failed".into())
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
            "can_login_accounts": true,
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

    fn targets<'a>(logs: &'a Path, config: &'a Path, hub: Option<&'a HubPaths>) -> AppTargets<'a> {
        AppTargets { logs, config, hub }
    }

    const ACCOUNT: &str = "0123456789abcdef0123";
    const HUB_URL: &str = "http://127.0.0.1:4444";
    /// Written into the profile file only: it must never show up in the spawned command line.
    const OWNER_TOKEN: &str = "owner-secret-token-0123456789";

    #[test]
    fn only_the_known_requests_with_exact_fields_are_accepted() {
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
        assert_eq!(
            parse(json!({"action":"account_login","account_id":ACCOUNT})).unwrap(),
            AppRequest::AccountLogin {
                account_id: ACCOUNT.into()
            }
        );
        for body in [
            json!({"action":"open_logs","path":"C:/Windows"}),
            json!({"action":"open_logs","preferences":preferences}),
            json!({"action":"save_update_preferences"}),
            json!({"action":"save_update_preferences","preferences":{"auto_update":true}}),
            json!({"action":"save_update_preferences","preferences":{"auto_update":1,"auto_download":false,"auto_apply_on_restart":false}}),
            json!({"action":"account_login"}),
            json!({"action":"account_login","account_id":123}),
            json!({"action":"account_login","account_id":null}),
            json!({"action":"account_login","account_id":ACCOUNT,"path":"C:/Windows"}),
            json!({"action":"account_login","account_id":ACCOUNT,"profile":"C:/p.json"}),
            json!({"action":"account_login","account_id":ACCOUNT,"extra":true}),
            json!({"action":"run"}),
            json!({}),
        ] {
            assert!(parse(body.clone()).is_err(), "{body}");
        }
    }

    #[test]
    fn account_login_accepts_only_a_twenty_digit_lowercase_hex_id() {
        assert!(valid_account_id(ACCOUNT));
        assert!(valid_account_id("00000000000000000000"));
        assert!(valid_account_id("ffffffffffffffffffff"));
        let invalid = [
            "0123456789ABCDEF0123".to_owned(),      // uppercase
            "0123456789abcdef012".to_owned(),       // 19 characters
            "0123456789abcdef01234".to_owned(),     // 21 characters
            "0123456789abcdef012g".to_owned(),      // not hex
            "0123456789abcdef012:".to_owned(),      // just past 'f'
            "../0123456789abcdef01".to_owned(),     // path traversal
            "0123456789abcdef/123".to_owned(),      // separator
            "0123456789abcdef 123".to_owned(),      // space
            "0123456789abcdef0123\n".to_owned(),    // control character
            String::new(),
        ];
        for account_id in invalid {
            assert!(!valid_account_id(&account_id), "{account_id:?}");
            let request = AppRequest::AccountLogin {
                account_id: account_id.clone(),
            };
            // Refused before any hub program is even looked for.
            assert_eq!(
                request.run(&targets(Path::new("logs"), Path::new("config.json"), None)),
                Err("invalid_account_id".into()),
                "{account_id:?}"
            );
        }
    }

    #[test]
    fn account_login_runs_the_supervised_hub_and_records_its_receipt() {
        let root = tempfile::tempdir().unwrap();
        let config = root.path().join("config.json");
        let effective = UpdatePreferences::from(&UpdaterConfig::default());
        let mut app = DesktopApp::new("app".into(), effective);
        assert_eq!(app.status(effective)["can_login_accounts"], json!(true));

        let request = AppRequest::AccountLogin {
            account_id: ACCOUNT.into(),
        };
        // No supervised hub, or a hub program that is not there: nothing runs and the receipt says so.
        let missing = HubPaths {
            hub_exe: root.path().join("missing-hub.exe"),
            profile: root.path().join("private").join("hub-profile.json"),
            data_dir: root.path().join("data"),
            hub_url: HUB_URL.into(),
        };
        for hub in [None, Some(&missing)] {
            let result = request.run(&targets(root.path(), &config, hub));
            assert_eq!(result, Err("hub_unavailable".into()));
            app.record("no-hub".into(), &request, result);
        }

        // A stand-in hub as a batch file: it records the arguments it was given and exits with a
        // chosen code, like the real `hub.exe account login` would.
        let hub_dir = root.path().join("hub");
        fs::create_dir_all(&hub_dir).unwrap();
        let hub_ok = hub_dir.join("hub-ok.cmd");
        let hub_fail = hub_dir.join("hub-fail.cmd");
        fs::write(
            &hub_ok,
            "@echo off\r\necho %* > \"%~dp0seen.txt\"\r\nexit /b 0\r\n",
        )
        .unwrap();
        fs::write(&hub_fail, "@echo off\r\nexit /b 3\r\n").unwrap();
        let (profile, data_dir) = (
            root.path().join("private").join("hub-profile.json"),
            root.path().join("data"),
        );
        // The real CLI reads the owner token from this file; it is never an argument.
        fs::create_dir_all(profile.parent().unwrap()).unwrap();
        fs::write(
            &profile,
            format!(r#"{{"v":1,"actor":"operator","token":"{OWNER_TOKEN}","clients":[]}}"#),
        )
        .unwrap();
        let hub = HubPaths {
            hub_exe: hub_ok,
            profile: profile.clone(),
            data_dir: data_dir.clone(),
            hub_url: HUB_URL.into(),
        };

        let result = request.run(&targets(root.path(), &config, Some(&hub)));
        assert_eq!(result, Ok(()));
        app.record("ok".into(), &request, result);
        let seen = fs::read_to_string(hub_dir.join("seen.txt")).unwrap();
        let argv = seen.replace('"', "");
        let expected = format!(
            "account login --online --hub-url {HUB_URL} --profile {} --data-dir {} --account {ACCOUNT}",
            profile.display(),
            data_dir.display()
        );
        assert_eq!(argv.trim(), expected.as_str(), "{seen:?}");
        assert!(
            !seen.contains(OWNER_TOKEN),
            "the owner token must never be a command line argument: {seen:?}"
        );

        let failing = HubPaths {
            hub_exe: hub_fail,
            ..hub
        };
        let result = request.run(&targets(root.path(), &config, Some(&failing)));
        assert_eq!(result, Err("account_login_failed".into()));
        app.record("failed".into(), &request, result);

        let status = app.status(effective);
        let receipts = status["receipts"].as_array().unwrap();
        assert_eq!(receipts.len(), 4);
        for receipt in receipts {
            assert_eq!(receipt["action"], "account_login");
        }
        for (index, id, phase, error_code) in [
            (0, "no-hub", "failed", Some("hub_unavailable")),
            (1, "no-hub", "failed", Some("hub_unavailable")),
            (2, "ok", "completed", None),
            (3, "failed", "failed", Some("account_login_failed")),
        ] {
            let receipt = &receipts[index];
            assert_eq!(receipt["request_id"], id);
            assert_eq!(receipt["phase"], phase);
            assert_eq!(receipt["error_code"], json!(error_code), "{id}");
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
            let result = request.run(&targets(root.path(), &config, None));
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
        app.record(
            "a".into(),
            &request,
            request.run(&targets(root.path(), &config, None)),
        );
        let receipt = &app.status(effective)["receipts"][0];
        assert_eq!(receipt["phase"], "failed");
        assert_eq!(receipt["error_code"], "invalid_updater_config");
        assert_eq!(fs::read_to_string(&config).unwrap(), "{ broken");
    }
}
