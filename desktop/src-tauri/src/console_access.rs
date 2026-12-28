//! Open the hub console with the capability of this window. It reaches the page only through a
//! document-start script that checks for our exact loopback origin in the top frame; it is never
//! part of a URL, the page's storage or a log line. The hub's own token never reaches the page:
//! `console_desktop_api` puts it in when it forwards a request.

use std::sync::Mutex;

use serde_json::json;
use tauri::{Manager, Url, WebviewWindow};
use webview2_com::AddScriptToExecuteOnDocumentCreatedCompletedHandler;
use windows::core::{HSTRING, PCWSTR};

use crate::console_desktop_api;
use crate::hub_config::HubConfig;
use crate::hub_profile::Token;
use crate::webview_recovery;

/// The script registered in the current WebView, by window generation. A rebuilt window starts
/// without scripts, so an ID of an older generation is simply forgotten.
static REGISTERED: Mutex<Option<(u64, String)>> = Mutex::new(None);

fn runtime_script(config: &HubConfig, capability: &Token) -> String {
    let origin = config.origin();
    let runtime = json!({"v": 1, "base_url": origin, "token": capability.as_str()});
    // Removable, so the page can drop it after reading. Not writable: no other script replaces it.
    format!(
        "(()=>{{'use strict';if(window!==window.top||location.origin!=={})return;\
         Object.defineProperty(window,'__HUB_RUNTIME__',{{value:Object.freeze({runtime}),configurable:true}});}})();",
        json!(origin)
    )
}

/// Register the capability for the hub's origin, then load `target`. Navigation waits for WebView2
/// to confirm the script, so the console never starts without it. `still_ready` is asked right
/// before navigating, because the hub may have stopped meanwhile. `done` runs exactly once.
pub fn open(
    window: &WebviewWindow,
    config: &HubConfig,
    capability: &Token,
    target: Url,
    still_ready: impl Fn() -> bool + Send + 'static,
    done: impl FnOnce(Result<(), String>) + Send + 'static,
) {
    let generation = webview_recovery::current_window_generation();
    let script = HSTRING::from(runtime_script(config, capability));
    let done = std::sync::Arc::new(Mutex::new(Some(done)));
    let report = {
        let done = done.clone();
        move |result: Result<(), String>| {
            if let Some(done) = done.lock().unwrap_or_else(|e| e.into_inner()).take() {
                done(result);
            }
        }
    };
    let app = window.app_handle().clone();
    let dispatched = window.with_webview(move |platform| {
        let failed = report.clone();
        // SAFETY: with_webview runs on the thread that owns this WebView2; the handler below is
        // called back on the same thread.
        let result = unsafe {
            platform.controller().CoreWebView2().and_then(|webview| {
                console_desktop_api::install(&webview, platform.environment(), app, generation)?;
                let navigating = webview.clone();
                let handler = AddScriptToExecuteOnDocumentCreatedCompletedHandler::create(
                    Box::new(move |result, id| {
                        report(result.map_err(|e| e.to_string()).and_then(|()| {
                            replace_registration(generation, id, |old| {
                                let _ = navigating
                                    .RemoveScriptToExecuteOnDocumentCreated(&HSTRING::from(old));
                            });
                            if !webview_recovery::generation_is_current(generation)
                                || !still_ready()
                            {
                                return Err(
                                    "the hub or the window changed before navigation".into()
                                );
                            }
                            navigating
                                .Navigate(&HSTRING::from(target.as_str()))
                                .map_err(|e| e.to_string())
                        }));
                        Ok(())
                    }),
                );
                webview.AddScriptToExecuteOnDocumentCreated(PCWSTR(script.as_ptr()), &handler)
            })
        };
        if let Err(error) = result {
            failed(Err(error.to_string()));
        }
    });
    if let Err(error) = dispatched {
        if let Some(done) = done.lock().unwrap_or_else(|e| e.into_inner()).take() {
            done(Err(error.to_string()));
        }
    }
}

/// Remember the newest script and hand the one it replaces in the same WebView to `remove`.
fn replace_registration(generation: u64, id: String, remove: impl FnOnce(String)) {
    let old = REGISTERED
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .replace((generation, id));
    if let Some((old_generation, old)) = old {
        if old_generation == generation {
            remove(old);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[test]
    fn the_script_is_bound_to_the_exact_origin_and_quotes_its_values() {
        let config = HubConfig {
            hub_exe: PathBuf::new(),
            assets: PathBuf::new(),
            profile: PathBuf::new(),
            data_dir: PathBuf::new(),
            port: 4465,
        };
        let script = runtime_script(&config, &Token::for_test("synthetic\"';</script>"));
        assert!(
            script.contains(r#"location.origin!=="http://127.0.0.1:4465")return;"#),
            "{script}"
        );
        assert!(script.contains("window!==window.top"));
        assert!(
            script.contains(r#""token":"synthetic\"';</script>""#),
            "{script}"
        );
        assert!(!script.contains("Storage"));
    }

    #[test]
    fn only_a_script_of_the_same_webview_is_removed() {
        let mut removed = Vec::new();
        replace_registration(90_001, "a".into(), |_| {});
        replace_registration(90_001, "b".into(), |id| removed.push(id));
        replace_registration(90_002, "c".into(), |id| removed.push(id));
        assert_eq!(removed, ["a"]);
    }
}
