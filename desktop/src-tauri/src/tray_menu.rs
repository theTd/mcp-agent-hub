//! The tray icon: dynamic badge with the active agent count, tooltip with session counts, left
//! click shows the window, and the menu 打开总控台 · 重启 Hub · 开机启动 · 打开日志目录 · (external only:
//! 接管 Hub) · 退出.

use std::sync::{Arc, Mutex, OnceLock};

use tauri::image::Image;
use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, Wry};
use tauri_plugin_autostart::ManagerExt;
#[cfg(feature = "portable")]
use tauri_plugin_dialog::DialogExt;

use crate::hub_api::SessionCounts;
use crate::hub_supervisor::{reveal_main_window, HubMode, HubShell};

pub const TRAY_ID: &str = "hub-tray";
pub const EXTERNAL_LABEL: &str = "外部 Hub（不随应用退出）";

const BASE_ICON_PNG: &[u8] = include_bytes!("../icons/32x32.png");

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BadgeState {
    None,
    Active { live: usize, waiting: bool },
    Failed,
}

pub fn badge_state(mode: HubMode, counts: &SessionCounts) -> BadgeState {
    match mode {
        HubMode::Owned | HubMode::External => BadgeState::Active {
            live: counts.live,
            waiting: counts.waiting > 0,
        },
        HubMode::Failed => BadgeState::Failed,
        // A restart in flight is progress, not a fault: keep the plain icon.
        HubMode::Starting | HubMode::Stopping | HubMode::Restarting => BadgeState::None,
    }
}

/// 4x7 bitmap glyphs for '0'..='9', '+', and '!'. Each row is 4 bits (MSB on the left).
fn glyph_4x7(ch: char) -> [u8; 7] {
    match ch {
        '0' => [0b0110, 0b1001, 0b1001, 0b1001, 0b1001, 0b1001, 0b0110],
        '1' => [0b0010, 0b0110, 0b0010, 0b0010, 0b0010, 0b0010, 0b0111],
        '2' => [0b0110, 0b1001, 0b0001, 0b0010, 0b0100, 0b1000, 0b1111],
        '3' => [0b1110, 0b0001, 0b0001, 0b0110, 0b0001, 0b0001, 0b1110],
        '4' => [0b1001, 0b1001, 0b1001, 0b1111, 0b0001, 0b0001, 0b0001],
        '5' => [0b1111, 0b1000, 0b1000, 0b1110, 0b0001, 0b0001, 0b1110],
        '6' => [0b0111, 0b1000, 0b1000, 0b1110, 0b1001, 0b1001, 0b0110],
        '7' => [0b1111, 0b0001, 0b0010, 0b0010, 0b0100, 0b0100, 0b0100],
        '8' => [0b0110, 0b1001, 0b1001, 0b0110, 0b1001, 0b1001, 0b0110],
        '9' => [0b0110, 0b1001, 0b1001, 0b0111, 0b0001, 0b0001, 0b1110],
        '+' => [0b0000, 0b0100, 0b0100, 0b1110, 0b0100, 0b0100, 0b0000],
        '!' => [0b0110, 0b0110, 0b0110, 0b0110, 0b0000, 0b0110, 0b0110],
        _ => [0; 7],
    }
}

pub fn badge_label(state: BadgeState) -> Option<String> {
    match state {
        BadgeState::None => None,
        BadgeState::Failed => Some("!".to_string()),
        BadgeState::Active { live, .. } => {
            if live > 99 {
                Some("99".to_string())
            } else {
                Some(live.to_string())
            }
        }
    }
}

fn badge_fill(state: BadgeState) -> [u8; 4] {
    match state {
        BadgeState::None => [0, 0, 0, 0],
        BadgeState::Failed => [220, 38, 38, 255],
        BadgeState::Active { waiting: true, .. } => [217, 119, 6, 255],
        BadgeState::Active {
            live: 0,
            waiting: false,
        } => [51, 65, 85, 255],
        BadgeState::Active { waiting: false, .. } => [5, 150, 105, 255],
    }
}

fn set_px(rgba: &mut [u8], width: u32, x: i32, y: i32, color: [u8; 4]) {
    if x < 0 || y < 0 || x >= width as i32 || y >= width as i32 {
        return;
    }
    let idx = ((y as u32 * width + x as u32) * 4) as usize;
    if idx + 4 <= rgba.len() {
        rgba[idx..idx + 4].copy_from_slice(&color);
    }
}

/// Overlay a high-contrast pill badge on a 32x32 RGBA icon buffer. Each 4x7 glyph is drawn at 2x
/// scale (8x14 px) so digits stay crisp even when Windows scales the tray icon down to 16x16.
pub fn render_badge_rgba(base_rgba: &[u8], width: u32, height: u32, state: BadgeState) -> Vec<u8> {
    let mut out = base_rgba.to_vec();
    let Some(label) = badge_label(state) else {
        return out;
    };
    if width < 32 || height < 32 || out.len() < (width * height * 4) as usize {
        return out;
    }
    let chars: Vec<char> = label.chars().take(2).collect();
    let two_chars = chars.len() == 2;
    let pill_w: i32 = if two_chars { 24 } else { 16 };
    let pill_h: i32 = 18;
    let x0: i32 = width as i32 - pill_w;
    let y0: i32 = height as i32 - pill_h;
    let fill = badge_fill(state);
    let border = [11u8, 14, 20, 255];

    for dy in -1..=pill_h {
        for dx in -1..=pill_w {
            let px = x0 + dx;
            let py = y0 + dy;
            // Cut corners for a rounded pill shape.
            let in_outer = !(dx == -1 && (dy <= 1 || dy >= pill_h - 1)
                || dx == pill_w && (dy <= 1 || dy >= pill_h - 1)
                || dy == -1 && (dx <= 1 || dx >= pill_w - 1)
                || dy == pill_h && (dx <= 1 || dx >= pill_w - 1));
            if !in_outer {
                continue;
            }
            let in_inner = dx >= 0
                && dx < pill_w
                && dy >= 0
                && dy < pill_h
                && !((dx == 0 || dx == pill_w - 1) && (dy == 0 || dy == pill_h - 1));
            set_px(
                &mut out,
                width,
                px,
                py,
                if in_inner { fill } else { border },
            );
        }
    }

    let text_w = chars.len() as i32 * 8 + (chars.len().saturating_sub(1) as i32) * 2;
    let start_x = x0 + (pill_w - text_w) / 2;
    let start_y = y0 + (pill_h - 14) / 2;
    let fg = [255u8, 255, 255, 255];

    for (ci, &ch) in chars.iter().enumerate() {
        let rows = glyph_4x7(ch);
        let gx = start_x + ci as i32 * 10;
        for (ry, bits) in rows.iter().enumerate() {
            for rx in 0..4 {
                if (bits >> (3 - rx)) & 1 != 0 {
                    let px = gx + rx * 2;
                    let py = start_y + (ry as i32) * 2;
                    set_px(&mut out, width, px, py, fg);
                    set_px(&mut out, width, px + 1, py, fg);
                    set_px(&mut out, width, px, py + 1, fg);
                    set_px(&mut out, width, px + 1, py + 1, fg);
                }
            }
        }
    }
    out
}

fn build_tray_image(state: BadgeState) -> Option<Image<'static>> {
    let base = Image::from_bytes(BASE_ICON_PNG).ok()?;
    let rgba = render_badge_rgba(base.rgba(), base.width(), base.height(), state);
    Some(Image::new_owned(rgba, base.width(), base.height()))
}

fn last_badge_cache() -> &'static Mutex<Option<BadgeState>> {
    static CACHE: OnceLock<Mutex<Option<BadgeState>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(None))
}

pub fn tooltip_text(mode: HubMode, counts: &SessionCounts) -> String {
    match mode {
        HubMode::Owned => format!(
            "MCP Agent Hub — {} 个会话，{} 个等待",
            counts.live, counts.waiting
        ),
        HubMode::External => format!(
            "MCP Agent Hub — {} 个会话，{} 个等待\n{EXTERNAL_LABEL}",
            counts.live, counts.waiting
        ),
        HubMode::Starting => "MCP Agent Hub — 正在启动 Hub…".to_string(),
        HubMode::Stopping => "MCP Agent Hub — 正在停止 Hub…".to_string(),
        HubMode::Restarting => "MCP Agent Hub — 正在优雅重启并恢复会话…".to_string(),
        HubMode::Failed => "MCP Agent Hub — Hub 未运行".to_string(),
    }
}

fn shell(app: &AppHandle) -> Option<Arc<HubShell>> {
    app.try_state::<Arc<HubShell>>().map(|s| s.inner().clone())
}

use crate::update_store::{CheckResult, UpdateActivity};

#[derive(serde::Deserialize)]
pub(crate) struct UpdateMenuState {
    pub activity: UpdateActivity,
    pub current_version: String,
    pub staged_version: Option<String>,
    pub stage_id: Option<String>,
    pub available_version: Option<String>,
    pub received_bytes: u64,
    pub total_bytes: u64,
    pub auto_apply_eligible: bool,
    pub busy: bool,
    #[serde(default)]
    pub native_confirmation: bool,
    #[serde(default)]
    pub backoff_blocked: bool,
    pub enabled_actions: Vec<String>,
    pub checked_at: Option<String>,
    pub last_check_result: Option<CheckResult>,
}

impl UpdateMenuState {
    pub(crate) fn up_to_date_expiry(&self, now_ms: i64) -> Option<i64> {
        if self.last_check_result != Some(CheckResult::UpToDate) {
            return None;
        }
        let checked_at = crate::update_store::timestamp_millis(self.checked_at.as_deref()?)?;
        let expires_at = checked_at.checked_add(30_000)?;
        (checked_at..expires_at)
            .contains(&now_ms)
            .then_some(expires_at)
    }
}

pub(crate) fn now_millis() -> i64 {
    (crate::update_helper::now_secs() * 1000.0) as i64
}

#[derive(Clone, Debug, PartialEq, Eq, serde::Deserialize)]
struct MenuRow {
    label: String,
    enabled: bool,
    action: Option<String>,
}

impl MenuRow {
    fn new(label: impl Into<String>, enabled: bool, action: Option<String>) -> Self {
        Self {
            label: label.into(),
            enabled,
            action,
        }
    }

    fn disabled(label: impl Into<String>) -> Self {
        Self::new(label, false, None)
    }
}

fn derive_update_row(status: Option<&UpdateMenuState>, now_ms: i64) -> Option<MenuRow> {
    let status = status?;
    let enabled = |name: &str| status.enabled_actions.iter().any(|action| action == name);
    let check = |label: String| {
        let can_check = enabled("check");
        MenuRow::new(label, can_check, can_check.then(|| "check-update".into()))
    };
    let row = match status.activity {
        UpdateActivity::Applying => MenuRow::disabled("正在重启并升级…"),
        UpdateActivity::RecoveryRequired => MenuRow::disabled("更新需要恢复"),
        UpdateActivity::Verifying => MenuRow::disabled("正在校验…"),
        UpdateActivity::Downloading => {
            if status.total_bytes == 0 {
                MenuRow::disabled("下载中…")
            } else {
                let received = u128::from(status.received_bytes.min(status.total_bytes));
                let bucket = 10 * (received * 10 / u128::from(status.total_bytes));
                MenuRow::disabled(format!("下载中 {bucket}%"))
            }
        }
        UpdateActivity::Checking => MenuRow::disabled("正在检查…"),
        _ if status.busy => MenuRow::disabled(if status.native_confirmation {
            "等待升级确认…"
        } else {
            "更新操作进行中…"
        }),
        _ => {
            if let (Some(id), Some(version)) = (&status.stage_id, &status.staged_version) {
                let can_apply = enabled("apply");
                return Some(MenuRow::new(
                    format!("重启并升级到 v{version}…"),
                    can_apply,
                    can_apply.then(|| format!("restart-update={id}:{version}")),
                ));
            }
            if let Some(version) = &status.available_version {
                let can_download = enabled("download");
                return Some(MenuRow::new(
                    format!("下载 v{version}"),
                    can_download,
                    can_download.then(|| format!("download-update={version}")),
                ));
            }
            if status.up_to_date_expiry(now_ms).is_some() {
                return Some(check(format!("已是最新（v{}）", status.current_version)));
            }
            match status.activity {
                UpdateActivity::Backoff if status.backoff_blocked => {
                    MenuRow::disabled("稍后重试检查更新")
                }
                UpdateActivity::Backoff | UpdateActivity::Failed | UpdateActivity::RolledBack => {
                    check("重试检查更新".into())
                }
                _ => check("检查更新".into()),
            }
        }
    };
    Some(row)
}

#[derive(PartialEq, Eq)]
struct MenuPresentation {
    external: bool,
    autostart_on: bool,
    restart: MenuRow,
    update: Option<MenuRow>,
    upgrade_enabled: Option<bool>,
}

fn menu_presentation(
    mode: HubMode,
    autostart_on: bool,
    status: Option<&UpdateMenuState>,
) -> MenuPresentation {
    let mut presentation = MenuPresentation {
        external: mode == HubMode::External,
        autostart_on,
        restart: MenuRow::new(
            "优雅重启 Hub（保留会话）",
            mode == HubMode::Owned,
            Some("restart".into()),
        ),
        update: None,
        upgrade_enabled: None,
    };
    if matches!(mode, HubMode::Owned | HubMode::Restarting) {
        if let Some(status) = status {
            if mode == HubMode::Owned || status.activity == UpdateActivity::Applying {
                let row = derive_update_row(Some(status), now_millis());
                presentation.restart.enabled &= !status.busy;
                presentation.upgrade_enabled = Some(
                    presentation.restart.enabled
                        && status.activity != UpdateActivity::RecoveryRequired,
                );
                if status.auto_apply_eligible
                    && row
                        .as_ref()
                        .and_then(|row| row.action.as_deref())
                        .is_some_and(|action| action.starts_with("restart-update="))
                {
                    presentation.restart = row.expect("ready restart row");
                } else {
                    presentation.update = row;
                }
            }
        }
    }
    presentation
}

fn menu_cache() -> &'static Mutex<Option<MenuPresentation>> {
    static CACHE: OnceLock<Mutex<Option<MenuPresentation>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(None))
}

fn build_menu(app: &AppHandle, presentation: &MenuPresentation) -> tauri::Result<Menu<Wry>> {
    let menu = Menu::new(app)?;
    if presentation.external {
        menu.append(&MenuItem::with_id(
            app,
            "external",
            EXTERNAL_LABEL,
            false,
            None::<&str>,
        )?)?;
        menu.append(&PredefinedMenuItem::separator(app)?)?;
    }
    menu.append(&MenuItem::with_id(
        app,
        "open",
        "打开总控台",
        true,
        None::<&str>,
    )?)?;
    // Escape hatch for a blank / wedged window (WebView2 GPU or renderer crash): rebuild the window
    // itself, which never touches the hub, its sessions or the owned process. Always enabled: it
    // also works while the hub is still starting or failed (the splash / error view is rebuilt).
    menu.append(&MenuItem::with_id(
        app,
        "rebuild_window",
        "重建控制台窗口",
        true,
        None::<&str>,
    )?)?;
    for (id, row) in [("restart", &presentation.restart)]
        .into_iter()
        .chain(presentation.update.iter().map(|row| ("update-status", row)))
    {
        menu.append(&MenuItem::with_id(
            app,
            row.action.as_deref().unwrap_or(id),
            &row.label,
            row.enabled,
            None::<&str>,
        )?)?;
    }
    if let Some(enabled) = presentation.upgrade_enabled {
        menu.append(&MenuItem::with_id(
            app,
            "upgrade",
            "手动选择 EXE 升级…",
            enabled,
            None::<&str>,
        )?)?;
    }
    menu.append(&CheckMenuItem::with_id(
        app,
        "autostart",
        "开机启动",
        true,
        presentation.autostart_on,
        None::<&str>,
    )?)?;
    menu.append(&MenuItem::with_id(
        app,
        "logs",
        "打开日志目录",
        true,
        None::<&str>,
    )?)?;
    if presentation.external {
        menu.append(&MenuItem::with_id(
            app,
            "takeover",
            "接管 Hub（重启为应用托管）",
            true,
            None::<&str>,
        )?)?;
    }
    menu.append(&PredefinedMenuItem::separator(app)?)?;
    menu.append(&MenuItem::with_id(
        app,
        "quit",
        "退出（停止 Hub 和会话）",
        true,
        None::<&str>,
    )?)?;
    Ok(menu)
}

pub fn create(app: &AppHandle) -> tauri::Result<()> {
    let presentation = menu_presentation(
        HubMode::Starting,
        app.autolaunch().is_enabled().unwrap_or(false),
        None,
    );
    let menu = build_menu(app, &presentation)?;
    let mut builder = TrayIconBuilder::with_id(TRAY_ID)
        .tooltip(tooltip_text(HubMode::Starting, &SessionCounts::default()))
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| on_menu(app, event.id().as_ref()))
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                if let Some(shell) = shell(tray.app_handle()) {
                    shell.open_console(tray.app_handle(), None);
                } else {
                    reveal_main_window(tray.app_handle());
                }
            }
        });
    if let Some(icon) =
        build_tray_image(BadgeState::None).or_else(|| app.default_window_icon().cloned())
    {
        builder = builder.icon(icon);
    }
    builder.build(app)?;
    *menu_cache().lock().unwrap_or_else(|e| e.into_inner()) = Some(presentation);
    Ok(())
}

pub fn refresh_menu(app: &AppHandle) {
    #[cfg(feature = "portable")]
    let status = crate::update_controller::controller(app).map(|updater| updater.menu_state());
    #[cfg(not(feature = "portable"))]
    let status = None;
    queue_menu_refresh(app, status, true);
}

#[cfg(feature = "portable")]
pub(crate) fn refresh_update_menu(app: &AppHandle, status: UpdateMenuState, poll_autostart: bool) {
    queue_menu_refresh(app, Some(status), poll_autostart);
}

/// Compare the visible menu, including action bindings, before rebuilding it.
fn queue_menu_refresh(app: &AppHandle, status: Option<UpdateMenuState>, poll_autostart: bool) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        let (Some(shell), Some(tray)) = (shell(&handle), handle.tray_by_id(TRAY_ID)) else {
            return;
        };
        let cached_autostart = menu_cache()
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .as_ref()
            .map(|menu| menu.autostart_on);
        let autostart_on = cached_autostart
            .filter(|_| !poll_autostart)
            .unwrap_or_else(|| handle.autolaunch().is_enabled().unwrap_or(false));
        let presentation = menu_presentation(shell.mode(), autostart_on, status.as_ref());
        if menu_cache()
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .as_ref()
            == Some(&presentation)
        {
            return;
        }
        if let Ok(menu) = build_menu(&handle, &presentation) {
            if tray.set_menu(Some(menu)).is_ok() {
                *menu_cache().lock().unwrap_or_else(|e| e.into_inner()) = Some(presentation);
            }
        }
    });
}

pub fn refresh(app: &AppHandle) {
    refresh_menu(app);
    refresh_tooltip(app);
}

pub fn refresh_tooltip(app: &AppHandle) {
    let Some(shell) = shell(app) else {
        return;
    };
    let mode = shell.mode();
    let counts = shell.counts();
    if let Some(tray) = app.tray_by_id(TRAY_ID) {
        let _ = tray.set_tooltip(Some(tooltip_text(mode, &counts)));
        let next_badge = badge_state(mode, &counts);
        let changed = {
            let mut cache = last_badge_cache().lock().unwrap_or_else(|e| e.into_inner());
            if *cache != Some(next_badge) {
                *cache = Some(next_badge);
                true
            } else {
                false
            }
        };
        if changed {
            if let Some(icon) = build_tray_image(next_badge) {
                let _ = tray.set_icon(Some(icon));
            }
        }
    }
}

fn on_menu(app: &AppHandle, id: &str) {
    let Some(shell) = shell(app) else {
        return;
    };
    #[cfg(feature = "portable")]
    if let Some(updater) = crate::update_controller::controller(app) {
        use crate::update_controller::StageRef;
        use crate::update_helper::UpdateSource;
        match id {
            "check-update" => {
                updater.check(app, &shell);
                return;
            }
            "upgrade" => {
                pick_new_exe(app, &shell);
                return;
            }
            "restart" if updater.menu_state().busy => return,
            _ => {
                if let Some(version) = id.strip_prefix("download-update=") {
                    updater.download(app, &shell, version.into());
                    return;
                }
                if let Some(stage) = id.strip_prefix("restart-update=").and_then(StageRef::parse) {
                    updater.prompt_stage(app, &shell, stage, UpdateSource::Tray);
                    return;
                }
            }
        }
    }
    match id {
        "open" => shell.open_console(app, None),
        "rebuild_window" => shell.rebuild_console_window(app, "tray_menu"),
        "restart" => {
            let app = app.clone();
            tauri::async_runtime::spawn(async move { shell.restart(&app).await });
        }
        "takeover" => {
            let app = app.clone();
            tauri::async_runtime::spawn(async move { shell.takeover(&app).await });
        }
        "quit" => {
            let app = app.clone();
            tauri::async_runtime::spawn(async move { shell.quit(&app).await });
        }
        "autostart" => toggle_autostart(app, &shell),
        "logs" => {
            let dir = shell.log_dir().to_path_buf();
            let _ = std::fs::create_dir_all(&dir);
            if let Err(e) = std::process::Command::new("explorer.exe").arg(&dir).spawn() {
                shell.log(&format!("open log dir failed: {e}"));
            }
        }
        _ => {}
    }
}

#[cfg(feature = "portable")]
fn pick_new_exe(app: &AppHandle, shell: &Arc<HubShell>) {
    let app = app.clone();
    let shell = shell.clone();
    app.dialog()
        .file()
        .set_title("选择新版本的 MCP Agent Hub 程序")
        .add_filter("可执行文件", &["exe"])
        .pick_file(move |path| {
            if let Some(Ok(path)) = path.map(|path| path.into_path()) {
                if let Some(updater) = crate::update_controller::controller(&app) {
                    updater.prompt_local(&app, &shell, path);
                }
            }
        });
}

fn toggle_autostart(app: &AppHandle, shell: &HubShell) {
    let launcher = app.autolaunch();
    let was_on = launcher.is_enabled().unwrap_or(false);
    let result = if was_on {
        launcher.disable()
    } else {
        launcher.enable()
    };
    match result {
        Ok(()) => shell.log(&format!(
            "autostart {}",
            if was_on { "off" } else { "on (--hidden)" }
        )),
        Err(e) => shell.log(&format!("autostart toggle failed: {e}")),
    }
    refresh(app);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shared_update_ui_states_match_tray_rows() {
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../../update-ui-states.json")).unwrap();
        assert_eq!(fixture["schema_version"], 1);
        let defaults = fixture["defaults"].as_object().unwrap();
        let cases = fixture["cases"].as_array().unwrap();
        assert_eq!(cases.len(), 23);
        for case in cases {
            let mut status = defaults.clone();
            status.extend(case["status"].as_object().unwrap().clone());
            let supported = status["supported"].as_bool().unwrap();
            assert_eq!(supported, case["mode"] == "portable", "{}", case["id"]);
            let status: Option<UpdateMenuState> = supported
                .then(|| serde_json::from_value(serde_json::Value::Object(status)).unwrap());
            let expected: Option<MenuRow> =
                serde_json::from_value(case["expected"]["tray"].clone()).unwrap();
            assert_eq!(
                derive_update_row(status.as_ref(), case["now_ms"].as_i64().unwrap()),
                expected,
                "{}",
                case["id"]
            );
        }
    }

    #[test]
    fn tooltip_shows_counts() {
        let counts = SessionCounts {
            live: 3,
            waiting: 1,
        };
        assert_eq!(
            tooltip_text(HubMode::Owned, &counts),
            "MCP Agent Hub — 3 个会话，1 个等待"
        );
        assert!(tooltip_text(HubMode::External, &counts).ends_with(EXTERNAL_LABEL));
        assert_eq!(
            tooltip_text(HubMode::Restarting, &counts),
            "MCP Agent Hub — 正在优雅重启并恢复会话…"
        );
        assert_eq!(
            tooltip_text(HubMode::Failed, &counts),
            "MCP Agent Hub — Hub 未运行"
        );
    }

    #[test]
    fn a_restart_in_flight_is_not_an_error_badge() {
        let counts = SessionCounts {
            live: 2,
            waiting: 0,
        };
        assert_eq!(badge_state(HubMode::Restarting, &counts), BadgeState::None);
        assert_eq!(badge_state(HubMode::Stopping, &counts), BadgeState::None);
        assert_eq!(badge_state(HubMode::Failed, &counts), BadgeState::Failed);
        assert_eq!(
            badge_state(HubMode::Owned, &counts),
            BadgeState::Active {
                live: 2,
                waiting: false
            }
        );
    }

    #[test]
    fn badge_renders_distinct_icons_for_agent_counts() {
        let base = Image::from_bytes(BASE_ICON_PNG).unwrap();
        assert_eq!((base.width(), base.height()), (32, 32));
        let none = render_badge_rgba(base.rgba(), 32, 32, BadgeState::None);
        let zero = render_badge_rgba(
            base.rgba(),
            32,
            32,
            BadgeState::Active {
                live: 0,
                waiting: false,
            },
        );
        let one = render_badge_rgba(
            base.rgba(),
            32,
            32,
            BadgeState::Active {
                live: 1,
                waiting: false,
            },
        );
        let waiting = render_badge_rgba(
            base.rgba(),
            32,
            32,
            BadgeState::Active {
                live: 1,
                waiting: true,
            },
        );
        let twelve = render_badge_rgba(
            base.rgba(),
            32,
            32,
            BadgeState::Active {
                live: 12,
                waiting: false,
            },
        );
        assert_eq!(none, base.rgba());
        assert_ne!(zero, none);
        assert_ne!(one, zero);
        assert_ne!(waiting, one);
        assert_ne!(twelve, one);
        assert_eq!(
            badge_label(BadgeState::Active {
                live: 120,
                waiting: false
            }),
            Some("99".to_string())
        );
    }
}
