//! Everything the console asks of this machine passes through here. The desktop's own paths (update
//! status and actions, the shell's settings, the theme of the splash screen) are answered inside this
//! process; the rest goes to the hub over a connection that is proven to end in our own process.
//!
//! The page never holds the hub's token. It presents a capability that only this window knows, for
//! one run of the hub, and this module puts the token in its place. A program that takes over the
//! port therefore gets neither. `WebResourceRequested` reports only requests of the page in our own
//! window. No request can name a file: a local EXE is chosen in a dialog this process opens, and
//! every replacement is confirmed in another one.

use std::cell::RefCell;
use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use serde::de::DeserializeOwned;
use serde::Deserialize;
use serde_json::{json, Value};
use tauri::{AppHandle, Manager};
use webview2_com::Microsoft::Web::WebView2::Win32::{
    ICoreWebView2, ICoreWebView2Deferral, ICoreWebView2Environment,
    ICoreWebView2WebResourceRequest, ICoreWebView2WebResourceRequestedEventArgs,
    ICoreWebView2WebResourceResponse, COREWEBVIEW2_WEB_RESOURCE_CONTEXT_ALL,
};
use webview2_com::{take_pwstr, WebResourceRequestedEventHandler};
use windows::core::{Interface, BOOL, HSTRING, PWSTR};
use windows::Win32::System::Com::IStream;

use crate::desktop_app_bridge::{valid_account_id, AppRequest, AppTargets};
use crate::hub_api::{Answer, HubApi, LinkError, Outgoing};
use crate::hub_config;
use crate::hub_profile::Token;
use crate::hub_supervisor::HubShell;
use crate::update_store;

/// Every loopback port: a page that reaches for another one is refused, not let through.
const FILTER: &str = "http://127.0.0.1:*";
const BODY_LIMIT: usize = 2048;
/// The hub's own limit for a request body.
const FORWARD_LIMIT: usize = 1024 * 1024;
/// Longer than the hub holds a long poll.
const FORWARD_TIMEOUT: Duration = Duration::from_secs(90);
/// What the hub may learn about a request besides its token.
const FORWARD_HEADERS: [&str; 5] = [
    "accept",
    "accept-language",
    "content-type",
    "if-none-match",
    "range",
];

struct Call {
    method: String,
    /// Path and query, without the origin and the fragment.
    target: String,
    /// The page shown in the window belongs to the hub.
    from_console: bool,
    headers: Vec<(String, String)>,
    body: Vec<u8>,
}

impl Call {
    fn path(&self) -> &str {
        self.target.split('?').next().unwrap_or_default()
    }

    fn header(&self, name: &str) -> Option<&str> {
        let mut found = self
            .headers
            .iter()
            .filter(|(n, _)| n.eq_ignore_ascii_case(name));
        found.next().map(|(_, value)| value.as_str())
    }
}

/// The hub this window shows right now, and what its page has to present.
pub struct Access {
    pub origin: String,
    pub capability: Token,
    pub api: HubApi,
}

#[derive(Debug, PartialEq)]
enum Admitted {
    /// Answered here.
    Desktop(Route),
    /// Answered by the hub, with the desktop's token if `authorized`.
    Hub { authorized: bool },
}

#[derive(Debug, PartialEq)]
enum Route {
    Status,
    Update(UpdateRequest),
    App(AppRequest),
    Theme,
    SaveTheme(ThemeRequest),
}

/// One update action. Which version or stage it names is compared with the live state later.
#[derive(Debug, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UpdateRequest {
    pub action: String,
    pub stage_id: Option<String>,
    pub version: Option<String>,
}

#[derive(Debug, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
struct ThemeRequest {
    preference: Theme,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, serde::Serialize)]
#[serde(rename_all = "lowercase")]
enum Theme {
    System,
    Dark,
    Light,
}

#[derive(Debug, PartialEq)]
pub struct Reply {
    status: u16,
    body: Value,
    retry_after: Option<u64>,
}

impl Reply {
    fn ok(status: u16, body: Value) -> Self {
        Self {
            status,
            body,
            retry_after: None,
        }
    }

    /// `code` and `message` as the hub's own errors have them; the update surface reads `detail`.
    pub fn error(status: u16, code: &str, message: &str) -> Self {
        Self::ok(
            status,
            json!({"code": code, "message": message, "detail": message, "retryable": false}),
        )
    }

    #[cfg(any(feature = "portable", test))]
    pub fn rate_limited(seconds: u64) -> Self {
        let mut reply = Self::error(429, "rate_limited", "操作过于频繁，请稍后再试");
        reply.body["retryable"] = true.into();
        reply.retry_after = Some(seconds);
        reply
    }
}

fn body<T: DeserializeOwned>(call: &Call) -> Result<T, Reply> {
    let json = call.header("Content-Type").is_some_and(|value| {
        let media = value.split(';').next().unwrap_or_default();
        media.trim().eq_ignore_ascii_case("application/json")
    });
    if !json {
        return Err(Reply::error(
            415,
            "unsupported_media_type",
            "请求必须是 application/json",
        ));
    }
    if call.body.len() > BODY_LIMIT {
        return Err(Reply::error(413, "body_too_large", "请求内容过大"));
    }
    serde_json::from_slice(&call.body)
        .map_err(|_| Reply::error(400, "invalid_request", "请求内容无效"))
}

fn admit(call: &Call, access: &Access) -> Result<Admitted, Reply> {
    // The hub refuses these from anybody; forwarding without them would hide that.
    let proxied = |name: &str| {
        let name = name.to_ascii_lowercase();
        name == "forwarded" || name.starts_with("x-forwarded-")
    };
    if call.headers.iter().any(|(name, _)| proxied(name)) {
        return Err(Reply::error(403, "forbidden", "不接受经过代理的请求"));
    }
    if call
        .header("Origin")
        .is_some_and(|origin| origin != access.origin)
    {
        return Err(foreign_origin());
    }
    let (method, path) = (call.method.as_str(), call.path());
    if matches!(method, "GET" | "HEAD") && (path == "/" || path.starts_with("/static/")) {
        // The page and its files are public, and a page that is still loading has nothing to show.
        return Ok(Admitted::Hub { authorized: false });
    }
    if !call.from_console {
        return Err(foreign_origin());
    }
    let bearer = call
        .header("Authorization")
        .and_then(|value| value.strip_prefix("Bearer "));
    if bearer != Some(access.capability.as_str()) {
        return Err(Reply::error(401, "unauthorized", "访问凭据无效"));
    }
    let own = path.starts_with("/api/hub/desktop-update") || path.starts_with("/api/hub/ui-theme");
    match (method, path) {
        ("GET", "/api/hub/desktop-update/status") => Ok(Route::Status),
        ("POST", "/api/hub/desktop-update/request") => body(call).map(Route::Update),
        ("POST", "/api/hub/desktop-update/app-request") => app_request(call).map(Route::App),
        ("GET", "/api/hub/ui-theme") => Ok(Route::Theme),
        ("POST", "/api/hub/ui-theme") => body(call).map(Route::SaveTheme),
        _ if own => Err(Reply::error(404, "not_found", "桌面没有这个接口")),
        _ if call.body.len() > FORWARD_LIMIT => {
            Err(Reply::error(413, "body_too_large", "请求内容过大"))
        }
        _ => return Ok(Admitted::Hub { authorized: true }),
    }
    .map(Admitted::Desktop)
}

fn foreign_origin() -> Reply {
    Reply::error(403, "foreign_origin", "请求来自其他页面")
}

/// An app request as the page may send it. An account is named only by its 20 digit lowercase hex
/// id; anything else is refused here, before a request exists that could be recorded or run.
fn app_request(call: &Call) -> Result<AppRequest, Reply> {
    let request: AppRequest = body(call)?;
    if let AppRequest::AccountLogin { account_id } = &request {
        if !valid_account_id(account_id) {
            return Err(Reply::error(400, "invalid_request", "请求内容无效"));
        }
    }
    Ok(request)
}

/// Send the request on, over a verified connection.
async fn forward(api: HubApi, call: Call, authorized: bool) -> Result<Answer, Reply> {
    let headers: Vec<_> = call
        .headers
        .into_iter()
        .filter(|(name, _)| FORWARD_HEADERS.contains(&name.to_ascii_lowercase().as_str()))
        .collect();
    let request = Outgoing {
        method: &call.method,
        target: &call.target,
        headers: &headers,
        body: &call.body,
        authorized,
    };
    api.send(request, FORWARD_TIMEOUT).await.map_err(|error| {
        let code = match error {
            LinkError::Unverified => "hub_unverified",
            LinkError::Unreachable(_) | LinkError::Broken(_) => "hub_unreachable",
        };
        let mut reply = Reply::error(502, code, &error.to_string());
        reply.body["retryable"] = (code == "hub_unreachable").into();
        reply
    })
}

/// Runs on the window's thread: it reads memory and one small file, and leaves the work to tasks.
/// It must not wait for a lock that is held while a menu changes, because that needs this thread.
fn answer(route: Route, app: &AppHandle, shell: &Arc<HubShell>) -> Reply {
    match route {
        Route::Status => Reply::ok(200, status(app, shell)),
        Route::Update(request) => update(app, shell, request),
        Route::App(request) => {
            let Ok(id) = update_store::new_update_id() else {
                return Reply::error(503, "unavailable", "无法生成请求编号");
            };
            let (shell, receipt) = (shell.clone(), id.clone());
            // The hub's own program, profile, data directory and origin, as this app started it.
            // Account sign-in runs that hub's local command; the page never names a file.
            let hub = shell.hub_paths();
            tauri::async_runtime::spawn_blocking(move || {
                let config = hub_config::config_file_path();
                let result = request.run(&AppTargets {
                    logs: shell.log_dir(),
                    config: &config,
                    hub: hub.as_ref(),
                });
                shell.desktop_app().record(receipt, &request, result);
            });
            Reply::ok(202, json!({"request_id": id}))
        }
        Route::Theme => Reply::ok(
            200,
            json!({"preference": hub_config::ui_theme_preference()}),
        ),
        Route::SaveTheme(theme) => {
            let value = json!({"preference": theme.preference});
            match update_store::write_json(&hub_config::ui_theme_path(), &value) {
                Ok(()) => Reply::ok(200, value),
                Err(code) => Reply::error(503, &code, "无法保存主题"),
            }
        }
    }
}

fn status(app: &AppHandle, shell: &HubShell) -> Value {
    #[cfg(feature = "portable")]
    let update = crate::update_controller::controller(app).map(|updater| updater.console_status());
    #[cfg(not(feature = "portable"))]
    let update: Option<Value> = {
        let _ = app;
        None
    };
    let mut status = update.unwrap_or_else(|| {
        json!({
            "schema_version": 1, "bridge_id": null, "supported": false,
            "current_version": env!("CARGO_PKG_VERSION"), "activity": "unsupported",
            "busy": false, "enabled_actions": [], "skipped_versions": [], "console_results": [],
        })
    });
    status["desktop_app"] = shell
        .desktop_app()
        .status(hub_config::saved_update_preferences());
    status
}

#[cfg(feature = "portable")]
fn update(app: &AppHandle, shell: &Arc<HubShell>, request: UpdateRequest) -> Reply {
    let Some(updater) = crate::update_controller::controller(app) else {
        return Reply::error(404, "unsupported", "桌面更新不可用");
    };
    match updater.console_request(app, shell, request) {
        Ok(id) => Reply::ok(202, json!({"request_id": id})),
        Err(reply) => reply,
    }
}

#[cfg(not(feature = "portable"))]
fn update(_: &AppHandle, _: &Arc<HubShell>, _: UpdateRequest) -> Reply {
    Reply::error(404, "unsupported", "只有便携版支持桌面更新")
}

/// The window generation whose WebView already has the handler. A rebuilt window has none.
static INSTALLED: AtomicU64 = AtomicU64::new(0);

/// Answer the calls of the page in `webview`. Must run on the window's thread, before the console is
/// loaded. Installing twice in the same window does nothing.
pub fn install(
    webview: &ICoreWebView2,
    environment: ICoreWebView2Environment,
    app: AppHandle,
    generation: u64,
) -> windows::core::Result<()> {
    if INSTALLED.load(Ordering::Acquire) == generation {
        return Ok(());
    }
    let shell = app.state::<Arc<HubShell>>().inner().clone();
    let access = {
        let shell = shell.clone();
        move || shell.console_access()
    };
    let on_ui: OnUi = {
        let app = app.clone();
        Arc::new(move |work| drop(app.run_on_main_thread(work)))
    };
    listen(webview, environment, access, on_ui, move |route| {
        answer(route, &app, &shell)
    })?;
    INSTALLED.store(generation, Ordering::Release);
    Ok(())
}

/// Runs work on the window's thread.
type OnUi = Arc<dyn Fn(Box<dyn FnOnce() + Send>) + Send + Sync>;

/// A request that waits for the hub. These objects belong to the window's thread and stay there.
struct Waiting {
    environment: ICoreWebView2Environment,
    args: ICoreWebView2WebResourceRequestedEventArgs,
    deferral: ICoreWebView2Deferral,
}

thread_local! {
    static WAITING: RefCell<HashMap<u64, Waiting>> = RefCell::default();
}
static NEXT_WAIT: AtomicU64 = AtomicU64::new(1);

/// On the window's thread: hand the hub's answer to the page. The window may be gone by now.
fn finish(id: u64, answer: Result<Answer, Reply>) {
    let Some(waiting) = WAITING.with_borrow_mut(|all| all.remove(&id)) else {
        return;
    };
    let answer = answer.unwrap_or_else(|reply| reply.into());
    // SAFETY: WAITING is thread-local, so this is the thread that owns these objects.
    unsafe {
        if let Ok(response) = response(&waiting.environment, &answer) {
            let _ = waiting.args.SetResponse(&response);
        }
        let _ = waiting.deferral.Complete();
    }
}

fn listen(
    webview: &ICoreWebView2,
    environment: ICoreWebView2Environment,
    access: impl Fn() -> Option<Access> + 'static,
    on_ui: OnUi,
    answer: impl Fn(Route) -> Reply + 'static,
) -> windows::core::Result<()> {
    let handler = WebResourceRequestedEventHandler::create(Box::new(move |webview, args| {
        let (Some(webview), Some(args)) = (webview, args) else {
            return Ok(());
        };
        // SAFETY: WebView2 calls back on the thread that owns these objects.
        let request = unsafe { args.Request()? };
        let uri = unsafe { string(|out| request.Uri(out))? };
        // Every handler gets the events of every filter, so Tauri's own pages arrive here too.
        if !uri.starts_with("http://127.0.0.1:") {
            return Ok(());
        }
        let admitted = access()
            .ok_or_else(|| Reply::error(503, "hub_not_ready", "Hub 尚未就绪"))
            .and_then(|access| {
                // SAFETY: as above. A request that cannot be read is refused, never let through.
                let call = unsafe { read_call(&webview, &request, &uri, &access.origin) };
                let call = call.ok().flatten().ok_or_else(foreign_origin)?;
                admit(&call, &access).map(|admitted| (admitted, call, access.api))
            });
        let reply = match admitted {
            Err(reply) => reply,
            Ok((Admitted::Desktop(route), ..)) => answer(route),
            Ok((Admitted::Hub { authorized }, call, api)) => {
                // SAFETY: as above.
                let deferral = unsafe { args.GetDeferral()? };
                let id = NEXT_WAIT.fetch_add(1, Ordering::Relaxed);
                let environment = environment.clone();
                let waiting = Waiting {
                    environment,
                    args,
                    deferral,
                };
                WAITING.with_borrow_mut(|all| all.insert(id, waiting));
                let on_ui = on_ui.clone();
                tauri::async_runtime::spawn(async move {
                    let answer = forward(api, call, authorized).await;
                    on_ui(Box::new(move || finish(id, answer)));
                });
                return Ok(());
            }
        };
        // SAFETY: as above.
        unsafe { args.SetResponse(&response(&environment, &reply.into())?) }
    }));
    // SAFETY: the caller is on the thread that owns `webview`; the strings outlive the calls.
    unsafe {
        webview.AddWebResourceRequestedFilter(
            &HSTRING::from(FILTER),
            COREWEBVIEW2_WEB_RESOURCE_CONTEXT_ALL,
        )?;
        webview.add_WebResourceRequested(&handler, &mut 0)
    }
}

/// Path and query of `url` when it belongs to exactly this origin.
fn target_of<'a>(url: &'a str, origin: &str) -> Option<&'a str> {
    let target = url.strip_prefix(origin)?;
    target
        .starts_with('/')
        .then(|| target.split('#').next().unwrap_or_default())
}

/// `None` unless the address belongs to `origin`.
unsafe fn read_call(
    webview: &ICoreWebView2,
    request: &ICoreWebView2WebResourceRequest,
    uri: &str,
    origin: &str,
) -> windows::core::Result<Option<Call>> {
    let Some(target) = target_of(uri, origin) else {
        return Ok(None);
    };
    let page = string(|out| webview.Source(out))?;
    let mut headers = Vec::new();
    let all = request.Headers()?.GetIterator()?;
    let mut more = BOOL::default();
    all.HasCurrentHeader(&mut more)?;
    while more.as_bool() {
        let (mut name, mut value) = (PWSTR::null(), PWSTR::null());
        all.GetCurrentHeader(&mut name, &mut value)?;
        headers.push((take_pwstr(name), take_pwstr(value)));
        all.MoveNext(&mut more)?;
    }
    let mut body = Vec::new();
    if let Ok(content) = request.Content() {
        // One byte past the limit is enough to know that the body is too large.
        let mut buffer = [0u8; 8192];
        while body.len() <= FORWARD_LIMIT {
            let mut read = 0;
            content
                .Read(
                    buffer.as_mut_ptr().cast(),
                    buffer.len() as u32,
                    Some(&mut read),
                )
                .ok()?;
            if read == 0 {
                break;
            }
            body.extend_from_slice(&buffer[..read as usize]);
        }
    }
    Ok(Some(Call {
        method: string(|out| request.Method(out))?,
        target: target.to_owned(),
        from_console: target_of(&page, origin).is_some(),
        headers,
        body,
    }))
}

unsafe fn string(
    read: impl FnOnce(*mut PWSTR) -> windows::core::Result<()>,
) -> windows::core::Result<String> {
    let mut value = PWSTR::null();
    read(&mut value)?;
    Ok(take_pwstr(value))
}

impl From<Reply> for Answer {
    fn from(reply: Reply) -> Self {
        let mut headers = vec![
            ("Content-Type".to_owned(), "application/json".to_owned()),
            ("Cache-Control".to_owned(), "no-store".to_owned()),
            ("X-Content-Type-Options".to_owned(), "nosniff".to_owned()),
        ];
        if let Some(seconds) = reply.retry_after {
            headers.push(("Retry-After".to_owned(), seconds.to_string()));
        }
        Self {
            status: reply.status,
            headers,
            body: reply.body.to_string().into_bytes(),
        }
    }
}

/// The header lines for WebView2, without those that describe the connection to the hub.
fn header_lines(answer: &Answer) -> String {
    let own = [
        "connection",
        "keep-alive",
        "transfer-encoding",
        "content-length",
    ];
    let lines = answer.headers.iter().filter(|(name, value)| {
        !own.contains(&name.to_ascii_lowercase().as_str())
            && !value.contains(|c: char| c.is_control())
    });
    let lines: Vec<_> = lines.map(|(n, v)| format!("{n}: {v}")).collect();
    lines.join("\r\n")
}

unsafe fn response(
    environment: &ICoreWebView2Environment,
    answer: &Answer,
) -> windows::core::Result<ICoreWebView2WebResourceResponse> {
    let body = &answer.body;
    let stream = if body.is_empty() {
        None
    } else {
        // SAFETY: the stream copies the bytes; a null result becomes an error below.
        let stream =
            windows_sys::Win32::UI::Shell::SHCreateMemStream(body.as_ptr(), body.len() as u32);
        if stream.is_null() {
            return Err(windows::core::Error::from_thread());
        }
        Some(IStream::from_raw(stream))
    };
    environment.CreateWebResourceResponse(
        stream.as_ref(),
        answer.status.into(),
        &HSTRING::from(if answer.status < 400 { "OK" } else { "Error" }),
        &HSTRING::from(header_lines(answer)),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::hub_api::api_for_test;
    use crate::windows_process::ProcessRef;

    const ORIGIN: &str = "http://127.0.0.1:4465";
    /// What the page holds, and what only the hub may ever see.
    const CAPABILITY: &str = "synthetic-capability-0123";
    const OWNER: &str = "synthetic-owner-token-4567";

    fn access() -> Access {
        Access {
            origin: ORIGIN.into(),
            capability: Token::for_test(CAPABILITY),
            api: api_for_test(4465, OWNER),
        }
    }

    fn call(method: &str, target: &str, body: &str) -> Call {
        let headers = [
            ("Origin", ORIGIN.to_owned()),
            ("Authorization", format!("Bearer {CAPABILITY}")),
            ("Content-Type", "application/json".to_owned()),
        ];
        Call {
            method: method.into(),
            target: target.into(),
            from_console: true,
            headers: headers.map(|(n, v)| (n.to_owned(), v)).into(),
            body: body.into(),
        }
    }

    fn with(mut call: Call, name: &str, value: Option<&str>) -> Call {
        call.headers.retain(|(n, _)| !n.eq_ignore_ascii_case(name));
        call.headers
            .extend(value.map(|value| (name.to_owned(), value.to_owned())));
        call
    }

    fn refused(call: &Call) -> u16 {
        admit(call, &access()).expect_err("admitted").status
    }

    #[test]
    fn a_call_needs_the_windows_capability_and_the_hubs_own_origin() {
        // One path answered here and one answered by the hub: the same rules hold for both.
        for target in ["/api/hub/desktop-update/status", "/api/sessions?after=3"] {
            let get = || call("GET", target, "");
            assert!(admit(&get(), &access()).is_ok());
            // A same-origin GET carries no Origin header.
            assert!(admit(&with(get(), "origin", None), &access()).is_ok());
            let owner = format!("Bearer {OWNER}");
            for wrong in [
                None,
                Some("Bearer wrong"),
                Some(CAPABILITY),
                Some("Bearer "),
                Some(&owner),
            ] {
                assert_eq!(refused(&with(get(), "Authorization", wrong)), 401);
            }
            for origin in ["http://127.0.0.1:4466", "http://localhost:4465", "null", ""] {
                assert_eq!(refused(&with(get(), "Origin", Some(origin))), 403);
            }
            // A page of another origin in this window, even with the right words.
            assert_eq!(
                refused(&Call {
                    from_console: false,
                    ..get()
                }),
                403
            );
            for name in [
                "Forwarded",
                "x-forwarded-for",
                "X-FORWARDED-Host",
                "X-Forwarded-Anything",
            ] {
                let error = admit(&with(get(), name, Some("x")), &access()).unwrap_err();
                assert_eq!(
                    (error.status, &error.body["code"]),
                    (403, &json!("forbidden"))
                );
            }
        }
        let sessions = admit(&call("GET", "/api/sessions", ""), &access());
        assert_eq!(sessions, Ok(Admitted::Hub { authorized: true }));
    }

    #[test]
    fn the_public_page_loads_without_a_token_and_nothing_else_does() {
        let bare = |method, target| Call {
            from_console: false,
            headers: Vec::new(),
            ..call(method, target, "")
        };
        for target in ["/", "/?session=a", "/static/js/app.js"] {
            assert_eq!(
                admit(&bare("GET", target), &access()),
                Ok(Admitted::Hub { authorized: false }),
            );
            assert_eq!(
                refused(&with(bare("GET", target), "Forwarded", Some("x"))),
                403
            );
        }
        for (method, target) in [
            ("POST", "/"),
            ("GET", "/static"),
            ("GET", "/api/sessions"),
            ("GET", "//"),
        ] {
            assert_eq!(refused(&bare(method, target)), 403, "{method} {target}");
        }
    }

    #[test]
    fn only_the_exact_origin_yields_a_target() {
        assert_eq!(
            target_of("http://127.0.0.1:4465/api/x?y#z", ORIGIN),
            Some("/api/x?y")
        );
        for url in [
            "http://127.0.0.1:44651/api/x",
            "http://127.0.0.1:4465@evil.example/api/x",
            "https://127.0.0.1:4465/api/x",
            "http://127.0.0.1:4465",
        ] {
            assert_eq!(target_of(url, ORIGIN), None, "{url}");
        }
    }

    #[test]
    fn the_answer_keeps_the_hubs_headers_but_not_its_connection() {
        let headers = [
            ("Content-Security-Policy", "default-src 'self'"),
            ("Transfer-Encoding", "chunked"),
            ("content-length", "3"),
            ("Connection", "close"),
            ("X-Broken", "a\rb"),
            ("ETag", "\"x\""),
        ];
        let answer = Answer {
            status: 200,
            headers: headers.map(|(n, v)| (n.to_owned(), v.to_owned())).into(),
            body: Vec::new(),
        };
        assert_eq!(
            header_lines(&answer),
            "Content-Security-Policy: default-src 'self'\r\nETag: \"x\""
        );
    }

    #[test]
    fn unknown_paths_methods_and_bodies_are_refused() {
        let request = "/api/hub/desktop-update/request";
        for (method, path) in [
            ("POST", "/api/hub/desktop-update/status"),
            ("GET", request),
            ("OPTIONS", request),
            ("POST", "/api/hub/desktop-update/cli"),
            ("GET", "/api/hub/desktop-updates"),
            ("DELETE", "/api/hub/ui-theme"),
        ] {
            assert_eq!(refused(&call(method, path, "{}")), 404, "{method} {path}");
        }
        for body in [
            "",
            "[]",
            "{}",
            r#"{"action":1}"#,
            r#"{"action":"check","action":"apply"}"#,
            // The page can never name a file or a digest.
            r#"{"action":"choose_local","path":"C:/x.exe"}"#,
            r#"{"action":"apply","local_exe":"C:/x.exe"}"#,
            r#"{"action":"apply","sha256":"00"}"#,
        ] {
            assert_eq!(refused(&call("POST", request, body)), 400, "{body}");
        }
        let check = || call("POST", request, r#"{"action":"check"}"#);
        assert!(matches!(
            admit(&check(), &access()),
            Ok(Admitted::Desktop(Route::Update(_)))
        ));
        for content_type in [None, Some("text/plain")] {
            assert_eq!(refused(&with(check(), "Content-Type", content_type)), 415);
        }
        let mut large = check();
        large.body.resize(BODY_LIMIT + 1, b' ');
        assert_eq!(refused(&large), 413);
        // A call for the hub may be larger, up to the hub's own limit.
        let mut large = call("POST", "/api/commands", "{}");
        large.body.resize(FORWARD_LIMIT, b' ');
        assert!(admit(&large, &access()).is_ok());
        large.body.push(b' ');
        assert_eq!(refused(&large), 413);
    }

    #[test]
    fn the_theme_is_one_of_three_words() {
        let theme = |body: &str| admit(&call("POST", "/api/hub/ui-theme", body), &access());
        assert_eq!(
            theme(r#"{"preference":"dark"}"#),
            Ok(Admitted::Desktop(Route::SaveTheme(ThemeRequest {
                preference: Theme::Dark
            })))
        );
        assert!(theme(r#"{"preference":"sepia"}"#).is_err());
        assert!(theme(r#"{"preference":"dark","path":"x"}"#).is_err());
    }

    #[test]
    fn account_login_admits_only_an_exact_twenty_digit_lowercase_hex_account_id() {
        let request = "/api/hub/desktop-update/app-request";
        let id = "0123456789abcdef0123";
        let valid = format!(r#"{{"action":"account_login","account_id":"{id}"}}"#);
        assert_eq!(
            admit(&call("POST", request, &valid), &access()),
            Ok(Admitted::Desktop(Route::App(AppRequest::AccountLogin {
                account_id: id.into()
            })))
        );
        for body in [
            r#"{"action":"account_login","account_id":"0123456789ABCDEF0123"}"#,
            r#"{"action":"account_login","account_id":"0123456789abcdef012"}"#,
            r#"{"action":"account_login","account_id":"0123456789abcdef01234"}"#,
            r#"{"action":"account_login","account_id":"0123456789abcdef012g"}"#,
            r#"{"action":"account_login","account_id":"../0123456789abcdef01"}"#,
            r#"{"action":"account_login","account_id":"0123456789abcdef0123","path":"C:/x"}"#,
            r#"{"action":"account_login","account_id":"0123456789abcdef0123","extra":1}"#,
            r#"{"action":"account_login"}"#,
            r#"{"action":"account_login","account_id":"0123456789abcdef 123"}"#,
            r#"{"action":"account_login","account_id":null}"#,
        ] {
            let error = admit(&call("POST", request, body), &access()).expect_err("admitted");
            assert_eq!(
                (error.status, &error.body["code"]),
                (400, &json!("invalid_request")),
                "{body}"
            );
        }
        // Without the page's capability even a well-formed id is refused before admission.
        assert_eq!(
            refused(&with(call("POST", request, &valid), "Authorization", None)),
            401
        );
    }

    const PAGE: &str = r#"<!doctype html><script src="/static/app.js"></script><script>
const auth = {Authorization: 'Bearer synthetic-capability-0123'}, json = {...auth, 'Content-Type': 'application/json'};
const post = (body, headers = json) => ['/api/hub/desktop-update/request', {method: 'POST', headers, body}];
const calls = {
  status: ['/api/hub/desktop-update/status?x=1', {headers: auth}],
  noToken: ['/api/hub/desktop-update/status'],
  check: post('{"action":"check"}'),
  path: post('{"action":"choose_local","path":"C:/x.exe"}'),
  limited: post('{"action":"apply"}'),
  large: post(' '.repeat(4096) + '{"action":"check"}'),
  text: post('{"action":"check"}', auth),
  theme: ['/api/hub/ui-theme', {headers: auth}],
  hub: ['/api/sessions?after=3', {headers: auth}],
  slow: ['/api/slow', {headers: auth}],
  command: ['/api/commands', {method: 'POST', headers: json, body: '{"名":1}'}],
  hubNoToken: ['/api/sessions'],
  hubWrong: ['/api/sessions', {headers: {Authorization: 'Bearer wrong'}}],
  proxied: ['/api/hub/desktop-update/request', {method: 'POST', headers: {...json, 'x-FORWARDED-for': 'x'}, body: '{"action":"check"}'}],
  hubProxied: ['/api/sessions', {headers: {...auth, Forwarded: 'for=x'}}],
  otherPort: ['http://127.0.0.1:1/api/sessions', {mode: 'no-cors'}],
  tauri: ['http://app.localhost/x'],
};
const run = (calls) => Promise.all(Object.entries(calls).map(async ([name, [url, init]]) => {
  try {
    const res = await fetch(url, init);
    return [name, [res.status, await res.text(), res.headers.get('Retry-After') || res.headers.get('X-Hub'), Math.round(performance.now())]];
  } catch (error) { return [name, [0, String(error), null]]; }
})).then((all) => window.chrome.webview.postMessage(Object.fromEntries(all)));
if (window.fromStatic) run(calls);
</script>"#;

    /// A stand-in hub in this process. It keeps every request it is sent.
    fn page_server() -> (u16, Arc<std::sync::Mutex<Vec<String>>>) {
        use std::io::{BufRead, BufReader, Read, Write};
        let listener = std::net::TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let requests = Arc::new(std::sync::Mutex::new(Vec::new()));
        let seen = requests.clone();
        std::thread::spawn(move || {
            for stream in listener.incoming().flatten() {
                let seen = seen.clone();
                std::thread::spawn(move || {
                    let mut reader = BufReader::new(&stream);
                    let mut request = String::new();
                    while reader.read_line(&mut request).is_ok_and(|n| n > 2) {}
                    if request.is_empty() {
                        // A browser opens connections ahead of time and says nothing on them.
                        return;
                    }
                    let length = request
                        .lines()
                        .find_map(|line| line.strip_prefix("Content-Length: ")?.parse().ok())
                        .unwrap_or(0);
                    let mut body = vec![0; length];
                    if reader.read_exact(&mut body).is_err() {
                        return;
                    }
                    request.push_str(&String::from_utf8_lossy(&body));
                    let path = request
                        .split([' ', '?'])
                        .nth(1)
                        .unwrap_or_default()
                        .to_owned();
                    seen.lock().unwrap().push(request);
                    let (status, body) = match path.as_str() {
                        "/" => ("200 OK", PAGE),
                        "/static/app.js" => ("200 OK", "window.fromStatic = true;"),
                        "/api/slow" => {
                            std::thread::sleep(Duration::from_millis(1500));
                            ("200 OK", "slow")
                        }
                        _ => ("418 Hub", "from the hub"),
                    };
                    let kind = if path.ends_with(".js") {
                        "text/javascript"
                    } else {
                        "text/html; charset=utf-8"
                    };
                    let head = format!(
                        "HTTP/1.1 {status}\r\nContent-Type: {kind}\r\nX-Hub: yes\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        body.len()
                    );
                    let _ = (&stream).write_all(&[head.as_bytes(), body.as_bytes()].concat());
                    let _ = stream.shutdown(std::net::Shutdown::Write);
                    let _ = (&stream).read_to_end(&mut Vec::new());
                });
            }
        });
        (port, requests)
    }

    /// A real WebView2 without a visible window, offline, with its profile in a temporary folder.
    #[test]
    #[ignore = "needs the WebView2 runtime"]
    fn a_real_webview_reaches_the_api_and_nothing_else_changes() {
        use std::cell::Cell;
        use std::rc::Rc;
        use std::sync::mpsc;
        use std::time::Instant;
        use webview2_com::Microsoft::Web::WebView2::Win32::{
            CreateCoreWebView2EnvironmentWithOptions, ICoreWebView2Controller,
        };
        use webview2_com::{
            CreateCoreWebView2ControllerCompletedHandler,
            CreateCoreWebView2EnvironmentCompletedHandler, WebMessageReceivedEventHandler,
        };
        use windows::core::PCWSTR;
        use windows::Win32::Foundation::HWND;
        use windows_sys::Win32::System::Com::{CoInitializeEx, COINIT_APARTMENTTHREADED};
        use windows_sys::Win32::UI::WindowsAndMessaging::{
            DispatchMessageW, PeekMessageW, HWND_MESSAGE, MSG, PM_REMOVE,
        };

        type Work = Box<dyn FnOnce() + Send>;
        fn pump<T>(received: &mpsc::Receiver<T>, work: Option<&mpsc::Receiver<Work>>) -> T {
            let deadline = Instant::now() + Duration::from_secs(40);
            loop {
                if let Ok(value) = received.try_recv() {
                    return value;
                }
                assert!(Instant::now() < deadline, "WebView2 did not answer");
                while let Some(Ok(work)) = work.map(mpsc::Receiver::try_recv) {
                    work();
                }
                // SAFETY: an ordinary message loop on the test's own thread.
                unsafe {
                    let mut message: MSG = std::mem::zeroed();
                    while PeekMessageW(&mut message, std::ptr::null_mut(), 0, 0, PM_REMOVE) != 0 {
                        DispatchMessageW(&message);
                    }
                }
                std::thread::sleep(Duration::from_millis(5));
            }
        }

        let (port, requests) = page_server();
        let origin = format!("http://127.0.0.1:{port}");
        let profile = tempfile::tempdir().unwrap();
        // SAFETY: everything below stays on this thread, which pumps its messages.
        let (controller, environment): (ICoreWebView2Controller, ICoreWebView2Environment) = unsafe {
            CoInitializeEx(std::ptr::null(), COINIT_APARTMENTTHREADED as u32);
            let (send, received) = mpsc::channel();
            CreateCoreWebView2EnvironmentWithOptions(
                PCWSTR::null(),
                &HSTRING::from(profile.path()),
                None,
                &CreateCoreWebView2EnvironmentCompletedHandler::create(Box::new(move |_, made| {
                    let _ = send.send(made);
                    Ok(())
                })),
            )
            .unwrap();
            let environment = pump(&received, None).expect("a WebView2 environment");
            let (send, received) = mpsc::channel();
            environment
                .CreateCoreWebView2Controller(
                    HWND(HWND_MESSAGE),
                    &CreateCoreWebView2ControllerCompletedHandler::create(Box::new(
                        move |_, made| {
                            let _ = send.send(made);
                            Ok(())
                        },
                    )),
                )
                .unwrap();
            (
                pump(&received, None).expect("a WebView2 controller"),
                environment,
            )
        };
        let routes = Rc::new(RefCell::new(Vec::new()));
        // Set once another process stands behind the hub's port.
        let taken = Rc::new(Cell::new(false));
        let mut other = std::process::Command::new("cmd.exe")
            .args(["/d", "/c", "more >nul"])
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::null())
            .spawn()
            .unwrap();
        let stranger = HubApi::new(
            port,
            &Token::for_test(OWNER),
            ProcessRef::of_child(&other).unwrap(),
        );
        let (work, on_ui) = mpsc::channel::<Work>();
        let work = std::sync::Mutex::new(work);
        let (send, received) = mpsc::channel();
        // SAFETY: as above.
        unsafe {
            let webview = controller.CoreWebView2().unwrap();
            // Stands for Tauri's own protocol handler, which is there first with a filter of its own.
            webview
                .AddWebResourceRequestedFilter(
                    &HSTRING::from("http://app.localhost/*"),
                    COREWEBVIEW2_WEB_RESOURCE_CONTEXT_ALL,
                )
                .unwrap();
            let own = environment.clone();
            let tauri = WebResourceRequestedEventHandler::create(Box::new(move |_, args| {
                let args = args.unwrap();
                if string(|out| args.Request()?.Uri(out))?.starts_with("http://app.localhost/") {
                    let headers = HSTRING::from("Access-Control-Allow-Origin: *");
                    args.SetResponse(&own.CreateWebResourceResponse(
                        None,
                        200,
                        &HSTRING::from("OK"),
                        &headers,
                    )?)?;
                }
                Ok(())
            }));
            webview.add_WebResourceRequested(&tauri, &mut 0).unwrap();
            let (console, seen, gone) = (origin.clone(), routes.clone(), taken.clone());
            listen(
                &webview,
                environment.clone(),
                move || {
                    Some(Access {
                        origin: console.clone(),
                        capability: Token::for_test(CAPABILITY),
                        api: if gone.get() {
                            stranger.clone()
                        } else {
                            api_for_test(port, OWNER)
                        },
                    })
                },
                Arc::new(move |job| drop(work.lock().unwrap().send(job))),
                move |route| {
                    let reply = match &route {
                        Route::Status => Reply::ok(200, json!({"活动": "idle"})),
                        Route::Update(request) if request.action == "apply" => {
                            Reply::rate_limited(7)
                        }
                        _ => Reply::ok(202, json!({"request_id": "x"})),
                    };
                    seen.borrow_mut().push(route);
                    reply
                },
            )
            .unwrap();
            let messages = WebMessageReceivedEventHandler::create(Box::new(move |_, args| {
                let args = args.unwrap();
                let _ = send.send(string(|out| args.WebMessageAsJson(out))?);
                Ok(())
            }));
            webview.add_WebMessageReceived(&messages, &mut 0).unwrap();
            webview
                .Navigate(&HSTRING::from(format!("{origin}/")))
                .unwrap();
        }
        let answers: Value = serde_json::from_str(&pump(&received, Some(&on_ui))).unwrap();
        let sent = std::mem::take(&mut *requests.lock().unwrap());
        // The same page, once the port belongs to somebody else.
        taken.set(true);
        let script = "run({hub: calls.hub, page: ['/'], status: calls.status})";
        // SAFETY: as above.
        unsafe {
            let webview = controller.CoreWebView2().unwrap();
            webview.ExecuteScript(&HSTRING::from(script), None).unwrap();
        }
        let after: Value = serde_json::from_str(&pump(&received, Some(&on_ui))).unwrap();
        drop(other.stdin.take());
        other.wait().unwrap();
        // SAFETY: as above.
        unsafe { controller.Close().unwrap() };
        drop((controller, environment));
        // The browser processes let go of their profile a moment later.
        let deadline = Instant::now() + Duration::from_secs(10);
        while std::fs::remove_dir_all(profile.path()).is_err() && profile.path().exists() {
            assert!(Instant::now() < deadline, "WebView2 keeps its profile");
            std::thread::sleep(Duration::from_millis(100));
        }

        let status = |name: &str| answers[name][0].as_u64().unwrap();
        assert_eq!(answers["status"][1], "{\"活动\":\"idle\"}");
        assert_eq!(status("status"), 200);
        assert_eq!(status("noToken"), 401);
        assert_eq!(status("check"), 202);
        assert_eq!(status("path"), 400);
        assert_eq!(
            (status("limited"), &answers["limited"][2]),
            (429, &json!("7"))
        );
        assert_eq!(status("large"), 413);
        assert_eq!(status("text"), 415);
        assert_eq!(status("theme"), 202);
        assert_eq!(status("tauri"), 200, "left to its own handler: {answers}");
        assert_eq!(status("hub"), 418);
        assert_eq!(answers["hub"][1], "from the hub");
        assert_eq!(answers["hub"][2], "yes", "the hub's headers arrive");
        // A slow answer holds up neither the window nor the other calls.
        assert_eq!(answers["slow"][1], "slow");
        let done = |name: &str| answers[name][3].as_u64().unwrap();
        assert!(done("hub") + 700 < done("slow"), "{answers}");
        for (name, expected) in [
            ("hubNoToken", 401),
            ("hubWrong", 401),
            ("proxied", 403),
            ("hubProxied", 403),
        ] {
            assert_eq!(status(name), expected, "{name}");
        }

        // The hub got the owner's token for calls and none for the page; nobody saw the capability.
        let find = |path: &str| -> &String {
            let mut all = sent.iter().filter(|r| r.split(' ').nth(1) == Some(path));
            let one = all.next().unwrap_or_else(|| panic!("{path}: {sent:?}"));
            assert!(all.next().is_none(), "{path} was sent twice");
            one
        };
        let bearer = format!("Authorization: Bearer {OWNER}\r\n");
        assert!(!find("/").contains("Authorization"));
        assert!(!find("/static/app.js").contains("Authorization"));
        assert!(find("/api/sessions?after=3").contains(&bearer));
        assert!(find("/api/slow").contains(&bearer));
        let command = find("/api/commands");
        assert!(command.ends_with("{\"名\":1}"), "{command}");
        assert_eq!(sent.len(), 5, "{sent:?}");
        assert!(sent.iter().all(|request| !request.contains(CAPABILITY)));

        for name in ["hub", "page"] {
            assert_eq!(after[name][0], 502, "{after}");
            assert!(after[name][1].as_str().unwrap().contains("hub_unverified"));
        }
        assert_eq!(
            after["status"][0], 200,
            "the desktop still answers its own paths"
        );
        assert_eq!(
            *requests.lock().unwrap(),
            [""; 0],
            "the stranger got no request"
        );
        assert_eq!(routes.borrow().len(), 5, "{routes:?}");
    }
}
