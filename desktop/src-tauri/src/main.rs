//! MCP Agent Hub desktop shell: a window on the hub's own console, a tray, one instance, toasts for
//! sessions that wait, and a start-at-login switch. The app owns the hub process (see
//! hub_supervisor); all native behaviour lives here, none in the console (`static/`).

// Release builds have no console window.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod desktop_toast;
mod hub_api;
mod hub_config;
mod hub_log;
mod hub_supervisor;
mod owned_hub;
#[cfg(feature = "portable")]
mod portable_runtime;
mod tray_menu;
#[cfg(feature = "portable")]
mod update_controller;
mod update_feed;
mod update_helper;
mod update_store;
mod waiting_notifier;
mod webview_recovery;
mod windows_process;

use std::sync::Arc;

use tauri::{AppHandle, Manager, RunEvent, State, WebviewWindowBuilder, WindowEvent};

use crate::desktop_toast::ToastClick;
use crate::hub_supervisor::{is_splash_url, HubShell, SplashView};

#[derive(serde::Serialize)]
struct SplashState {
    #[serde(flatten)]
    view: SplashView,
    theme_preference: String,
}

/// The splash page's state (starting / error with the hub.log tail). Local splash page only.
#[tauri::command]
fn splash_state(shell: State<'_, Arc<HubShell>>) -> SplashState {
    SplashState {
        view: shell.splash_view(),
        theme_preference: hub_config::ui_theme_preference(),
    }
}

fn splash_theme_script() -> String {
    let preference = match hub_config::ui_theme_preference().as_str() {
        "dark" => "dark",
        "light" => "light",
        _ => "system",
    };
    format!(
        r#"if (window === window.top && (location.protocol === "tauri:" ||
            location.hostname === "tauri.localhost")) {{
            window.__HUB_INITIAL_THEME_PREF__ = "{preference}";
            // Apply explicit preferences before paint on Splash pages that initialize via the setter.
            if (window.__HUB_INITIAL_THEME_PREF__ !== "system") {{
                Object.defineProperty(window, "__hubSetSplashThemePref", {{
                    configurable: true,
                    set(applyTheme) {{
                        Object.defineProperty(window, "__hubSetSplashThemePref", {{
                            configurable: true, enumerable: true, writable: true, value: applyTheme
                        }});
                        queueMicrotask(() => applyTheme(window.__HUB_INITIAL_THEME_PREF__));
                    }}
                }});
            }}
        }}"#
    )
}

/// The error view's 重试 button. Local splash page only.
#[tauri::command]
fn retry_hub(app: AppHandle, shell: State<'_, Arc<HubShell>>) {
    shell.retry(&app);
}

/// The error view's verified stale-process recovery action.
#[tauri::command]
fn recover_hub(app: AppHandle, shell: State<'_, Arc<HubShell>>) {
    shell.recover_stale(&app);
}

fn main() {
    // Portable self-update runs before anything else: `--apply-update` is started by the exiting
    // shell, which may still hold the single-instance lock, and `--print-build-info` must only read
    // the current EXE (no data directory, no single-instance plugin).
    let args: Vec<String> = std::env::args().collect();
    if args.iter().any(|arg| arg == "--print-build-info") {
        std::process::exit(update_helper::print_build_info());
    }
    if let Some(index) = args.iter().position(|arg| arg == "--apply-update") {
        let Some(plan) = args.get(index + 1) else {
            eprintln!("--apply-update 需要一个 restart_plan.json 路径");
            std::process::exit(2);
        };
        std::process::exit(update_helper::apply_update(std::path::Path::new(plan)));
    }
    if let Some(index) = args.iter().position(|arg| arg == "--recover-update") {
        let Some(id) = args.get(index + 1).filter(|id| update_store::is_id(id)) else {
            eprintln!("--recover-update 需要有效的重启 ID");
            std::process::exit(2);
        };
        std::process::exit(update_helper::recover_update(id));
    }
    #[cfg(feature = "portable")]
    if std::env::args().any(|arg| arg == "--portable-prepare-only") {
        // Non-GUI diagnostics can verify bootstrap without touching a live Hub.
        let cancel = std::sync::atomic::AtomicBool::new(false);
        let result = tauri::async_runtime::block_on(portable_runtime::prepare(
            |message, detail| {
                hub_log::desktop_log(&hub_config::log_dir(), &format!("{message} {detail}"))
            },
            &cancel,
        ));
        if let Err(error) = result {
            hub_log::desktop_log(&hub_config::log_dir(), &error);
            std::process::exit(1);
        }
        return;
    }
    #[cfg(feature = "portable")]
    let boot = update_controller::Boot::parse(&args).unwrap_or_else(|error| {
        hub_log::desktop_log(&hub_config::log_dir(), &error);
        std::process::exit(2);
    });
    let initial_click = args
        .iter()
        .skip(1)
        .find_map(|arg| ToastClick::from_launch_arg(arg));
    // Allow a second instance (e.g. launched by a shortcut or toast activation) to transfer
    // foreground activation rights to the running first instance before single-instance exits.
    unsafe {
        let _ = windows_sys::Win32::UI::WindowsAndMessaging::AllowSetForegroundWindow(
            windows_sys::Win32::UI::WindowsAndMessaging::ASFW_ANY,
        );
    }
    let start_hidden = std::env::args().skip(1).any(|a| a == "--hidden");
    let log_dir = hub_config::log_dir();
    hub_log::rotate_desktop_log(&log_dir);
    let shell = HubShell::new(log_dir);
    shell.log(&format!(
        "app start: pid {}, hidden={start_hidden}",
        std::process::id()
    ));

    let setup_shell = shell.clone();
    let window_shell = shell.clone();
    let instance_shell = shell.clone();
    let page_shell = shell.clone();
    let mut context = tauri::generate_context!();
    // Keep the config for recovery, but build the startup window with a document-start script.
    if let Some(window) = context
        .config_mut()
        .app
        .windows
        .iter_mut()
        .find(|w| w.label == "main")
    {
        window.create = false;
    }
    let app = tauri::Builder::default()
        .on_page_load(move |webview, payload| {
            if webview.label() == "main" {
                page_shell.log(&format!("page {:?}: {}", payload.event(), payload.url()));
                page_shell.set_splash_url(payload.url().clone());
                // A back-navigation (or a reload) can land on the splash while the hub answers.
                // Put the window on the console as soon as the splash finishes loading.
                if payload.event() == tauri::webview::PageLoadEvent::Finished
                    && is_splash_url(payload.url())
                {
                    page_shell.reconcile_console_if_ready(webview.app_handle());
                }
            }
        })
        // Must be first: a second launch hands over to this one and exits.
        .plugin(tauri_plugin_single_instance::init(
            move |app, argv, _cwd| {
                instance_shell.log("second launch");
                if let Some(click) = argv
                    .iter()
                    .skip(1)
                    .find_map(|a| ToastClick::from_launch_arg(a))
                {
                    desktop_toast::dispatch_click(app, click, "single_instance");
                } else if !argv
                    .iter()
                    .skip(1)
                    .any(|a| a == "--hidden" || a == "--toast-activated")
                {
                    instance_shell.open_console(app, None);
                }
            },
        ))
        .plugin(
            tauri_plugin_autostart::Builder::new()
                .app_name(desktop_toast::APP_DISPLAY_NAME)
                .args(["--hidden"])
                .build(),
        )
        .plugin(tauri_plugin_dialog::init())
        .manage(shell.clone())
        .invoke_handler(tauri::generate_handler![
            splash_state,
            retry_hub,
            recover_hub
        ])
        .setup(move |app| {
            #[cfg(feature = "portable")]
            assert_eq!(
                app.config().identifier,
                desktop_toast::APP_USER_MODEL_ID,
                "portable build requires tauri.portable.conf.json"
            );
            let handle = app.handle().clone();
            #[cfg(feature = "portable")]
            let updater = {
                if update_controller::handoff_in_progress(&boot) {
                    setup_shell.log(
                        "update handoff in progress; leaving the singleton for the trial boot",
                    );
                    std::process::exit(0);
                }
                let updater = update_controller::UpdateController::new(&setup_shell, &boot)
                    .map_err(std::io::Error::other)?;
                // Runs in the winning instance before payload preparation or Python launch.
                updater.apply_at_cold_launch(&setup_shell, &boot);
                app.manage(updater.clone());
                updater
            };
            desktop_toast::init(&handle);
            if let Some(config) = app.config().app.windows.iter().find(|w| w.label == "main") {
                let window = WebviewWindowBuilder::from_config(app, config)?
                    .initialization_script(splash_theme_script())
                    .build()?;
                if let Ok(url) = window.url() {
                    setup_shell.set_splash_url(url);
                }
                // Same hook every rebuilt window gets (see webview_recovery): one code path for the
                // startup window and the ones the tray / a pending recovery recreate. The startup
                // window is the first instance, so it takes the first generation.
                let generation = webview_recovery::begin_window_generation();
                webview_recovery::attach_process_failed_hook(&handle, &window, generation);
                if !start_hidden {
                    let _ = window.show();
                    let _ = window.set_focus();
                }
            }
            tray_menu::create(&handle)?;
            #[cfg(feature = "portable")]
            updater.start(&handle, &setup_shell);
            // Best effort: a helper copy left behind by an interrupted upgrade is never needed again.
            let _ = std::thread::Builder::new()
                .name("hub-update-cleanup".into())
                .spawn(update_helper::cleanup_stale_helpers);
            let s = setup_shell.clone();
            let h = handle.clone();
            tauri::async_runtime::spawn(async move {
                s.start(&h).await;
                if let Some(click) = initial_click {
                    desktop_toast::dispatch_click(&h, click, "startup");
                }
            });
            tauri::async_runtime::spawn(waiting_notifier::run(handle.clone(), setup_shell.clone()));
            tauri::async_runtime::spawn(setup_shell.clone().watch(handle));
            Ok(())
        })
        .on_window_event(move |window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == "main" {
                    // A rebuild destroys this window on purpose: never swallow that close, or the
                    // label stays registered and the replacement can never be created.
                    if webview_recovery::is_rebuilding() {
                        return;
                    }
                    // Closing the window is not quitting: the hub keeps running (tray 退出 quits).
                    api.prevent_close();
                    let _ = window.hide();
                    if window_shell.first_close_hint() {
                        desktop_toast::show(
                            window.app_handle(),
                            "MCP Agent Hub",
                            "已最小化到托盘，Hub 仍在运行",
                            None,
                            ToastClick::ShowWindow,
                        );
                    }
                }
            }
        })
        .build(context)
        .expect("failed to build the MCP Agent Hub app");

    app.run(move |_app, event| match event {
        RunEvent::ExitRequested {
            code: None, api, ..
        } => api.prevent_exit(),
        RunEvent::Exit => shell.terminate_on_exit(),
        _ => {}
    });
}
