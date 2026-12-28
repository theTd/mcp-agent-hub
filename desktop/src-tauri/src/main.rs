//! MCP Agent Hub desktop shell: a window on the hub's own console, a tray, one instance, toasts for
//! sessions that wait, and a start-at-login switch. The app owns the hub process (see
//! hub_supervisor); all native behaviour lives here, none in the console (`static/`).

// Release builds have no console window.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod console_access;
mod console_desktop_api;
mod desktop_app_bridge;
mod desktop_toast;
mod hub_api;
mod hub_config;
mod hub_log;
mod hub_profile;
mod hub_supervisor;
/// The types both ends of the pipe between this app and its hub agree on. One file, compiled twice.
#[path = "../../../terminal-core/hub_runtime/src/desktop.rs"]
#[allow(dead_code)]
mod hub_wire;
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
#[cfg(all(feature = "portable", target_arch = "x86_64"))]
mod webview_runtime;
mod windows_process;

use std::sync::Arc;

use tauri::{AppHandle, Manager, RunEvent, State, WebviewWindow, WindowEvent};

use crate::desktop_toast::ToastClick;
use crate::hub_supervisor::{HubShell, SplashView};

#[derive(serde::Serialize)]
struct SplashState {
    #[serde(flatten)]
    view: SplashView,
    theme_preference: String,
    can_open_logs: bool,
}

/// The splash page's state (starting / error with the hub.log tail). Local splash page only.
#[tauri::command]
fn splash_state(shell: State<'_, Arc<HubShell>>) -> SplashState {
    SplashState {
        view: shell.splash_view(),
        theme_preference: hub_config::ui_theme_preference(),
        can_open_logs: true,
    }
}

#[tauri::command(rename_all = "snake_case")]
fn splash_surface_ready(
    window: WebviewWindow,
    shell: State<'_, Arc<HubShell>>,
    window_generation: u64,
    recovery_attempt: u64,
) -> Result<(), &'static str> {
    shell.surface_ready(&window, window_generation, recovery_attempt)
}

#[tauri::command]
fn retry_webview(window: WebviewWindow, shell: State<'_, Arc<HubShell>>) {
    if shell.is_local_splash(&window) {
        shell.rebuild_console_window(window.app_handle(), "splash_retry");
    }
}

#[tauri::command]
fn open_logs(window: WebviewWindow, shell: State<'_, Arc<HubShell>>) -> Result<(), String> {
    if !shell.is_local_splash(&window) {
        return Err("invalid_splash_origin".into());
    }
    desktop_app_bridge::open_logs(shell.log_dir())
}

/// The error view's 重试 button. Local splash page only.
#[tauri::command]
fn retry_hub(app: AppHandle, shell: State<'_, Arc<HubShell>>) {
    shell.retry(&app);
}

/// The configuration compiled into this app. It creates no window by itself: the startup window needs
/// a document-start script, and recovery reads the same entry again.
fn app_context() -> tauri::Context {
    let mut context = tauri::generate_context!();
    if let Some(window) = context
        .config_mut()
        .app
        .windows
        .iter_mut()
        .find(|w| w.label == webview_recovery::MAIN_LABEL)
    {
        window.create = false;
    }
    context
}

/// Everything that has to work before the app can show anything. Each step is logged first, so the
/// last line of desktop.log names the one that never came back.
fn set_up(
    app: &tauri::App,
    shell: &Arc<HubShell>,
    #[cfg(feature = "portable")] boot: &update_controller::Boot,
    start_hidden: bool,
    initial_click: Option<ToastClick>,
) -> Result<(), String> {
    if app.config().identifier != desktop_toast::APP_USER_MODEL_ID {
        return Err("built with the configuration of the other edition".into());
    }
    let handle = app.handle().clone();
    #[cfg(feature = "portable")]
    let updater = {
        if update_controller::handoff_in_progress(boot) {
            shell.log("update handoff in progress; leaving the singleton for the trial boot");
            std::process::exit(0);
        }
        let updater = update_controller::UpdateController::new(shell, boot)?;
        // Runs in the winning instance before the payload is unpacked or a hub is launched.
        updater.apply_at_cold_launch(shell, boot);
        app.manage(updater.clone());
        updater
    };
    desktop_toast::init(&handle);
    shell.log("startup: window");
    let generation = webview_recovery::begin_window_generation();
    shell.begin_surface(generation, false, !start_hidden);
    webview_recovery::build_main_window(&handle, generation)?;
    shell.log("startup: tray");
    tray_menu::create(&handle).map_err(|error| format!("无法创建托盘图标：{error}"))?;
    #[cfg(feature = "portable")]
    updater.start(&handle, shell);
    shell.log("startup: hub");
    let s = shell.clone();
    let h = handle.clone();
    tauri::async_runtime::spawn(async move {
        s.start(&h).await;
        if let Some(click) = initial_click {
            desktop_toast::dispatch_click(&h, click, "startup");
        }
    });
    tauri::async_runtime::spawn(waiting_notifier::run(handle.clone(), shell.clone()));
    tauri::async_runtime::spawn(shell.clone().watch(handle));
    Ok(())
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
        // Non-GUI diagnostics can verify the package without touching a live Hub.
        if let Err(error) = tauri::async_runtime::block_on(portable_runtime::prepare_only()) {
            hub_log::desktop_log(&hub_config::log_dir(), &error.to_string());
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
    hub_log::log_panics(log_dir.clone());
    let shell = HubShell::new(log_dir);
    shell.log(&format!(
        "app start: pid {}, hidden={start_hidden}",
        std::process::id()
    ));

    let setup_shell = shell.clone();
    let window_shell = shell.clone();
    let instance_shell = shell.clone();
    let context = app_context();
    #[cfg(all(feature = "portable", target_arch = "x86_64"))]
    let version_check = webview_runtime::Runtime::for_version_check(&context, |line| shell.log(line));
    let app = tauri::Builder::default()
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
                .app_name(hub_config::AUTOSTART_NAME)
                .args(["--hidden"])
                .build(),
        )
        .plugin(tauri_plugin_dialog::init())
        .manage(shell.clone())
        .invoke_handler(tauri::generate_handler![
            splash_state,
            retry_hub,
            splash_surface_ready,
            retry_webview,
            open_logs,
        ])
        .setup(move |app| {
            let done = set_up(
                app,
                &setup_shell,
                #[cfg(feature = "portable")]
                &boot,
                start_hidden,
                initial_click,
            );
            if let Err(error) = done {
                // Returned to Tauri, it would become a panic inside the event loop, without a reader.
                setup_shell.log(&format!("startup failed: {error}"));
                std::process::exit(1);
            }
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
                    window_shell.hide_surface();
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
        .unwrap_or_else(|error| {
            shell.log(&format!("startup failed: {error}"));
            std::process::exit(1);
        });

    #[cfg(all(feature = "portable", target_arch = "x86_64"))]
    if let Some(guard) = version_check {
        // Restore the process environment before Ready, including updater handoff and all windows.
        app.manage(guard.finish());
    }
    app.run(move |_app, event| match event {
        RunEvent::ExitRequested {
            code: None, api, ..
        } => api.prevent_exit(),
        RunEvent::Exit => shell.terminate_on_exit(),
        _ => {}
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A build with one edition's code and the other's configuration ended right after its start.
    #[test]
    fn the_app_carries_the_configuration_of_its_own_edition() {
        let context = app_context();
        let config = context.config();
        assert_eq!(config.identifier, desktop_toast::APP_USER_MODEL_ID);
        let [window] = config.app.windows.as_slice() else {
            panic!("there is one window");
        };
        assert_eq!(window.label, webview_recovery::MAIN_LABEL);
        assert_eq!(window.title, desktop_toast::APP_DISPLAY_NAME);
        assert!(!window.create && !window.visible);
        #[cfg(all(feature = "portable", target_arch = "x86_64"))]
        {
            // The explicit recovery environment mirrors Wry's default options and data path.
            assert!(window.additional_browser_args.is_none() && window.proxy_url.is_none());
            assert!(window.data_directory.is_none() && !window.browser_extensions_enabled);
            assert!(matches!(window.scroll_bar_style, tauri::utils::config::ScrollBarStyle::Default));
        }
    }
}
