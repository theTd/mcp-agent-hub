//! Portable Windows startup only. An offline Windows image can contain a newer WebView2
//! patch than its machine registration. Never repair the registry or choose another channel.
mod trust;

use std::fs::{self, File};
use std::path::{Path, PathBuf};
use std::ptr::null_mut;
use webview2_com::Microsoft::Web::WebView2::Win32::ICoreWebView2Environment;
use windows_sys::Win32::{
    Foundation::ERROR_FILE_NOT_FOUND,
    System::{Registry::*, SystemInformation::GetSystemWindowsDirectoryW},
    UI::Shell::{FOLDERID_ProgramFilesX86, SHGetKnownFolderPath},
};

use crate::update_store::{safe_metadata, wide_path};
use crate::webview_recovery::webview2_version;

const FOLDER: &str = "WEBVIEW2_BROWSER_EXECUTABLE_FOLDER";
const CLIENTS: &str =
    r"Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}";
const STATE: &str =
    r"Software\Microsoft\EdgeUpdate\ClientState\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}";

#[derive(PartialEq, Eq)]
enum Key {
    Absent,
    Usage { time_name: String, time_type: u32, dr_type: u32 },
    Blocked,
}

// The guest snapshot identifies a last-use time category, not a specific value spelling.
// Match whole names only, including the optional WebView tag before or after "last".
fn usage_time(name: &str) -> bool {
    const SEPARATORS: [char; 4] = ['_', '.', ' ', '-'];
    if !name.is_ascii() || name.split(SEPARATORS).any(str::is_empty) {
        return false;
    }
    let compact = name.replace(SEPARATORS, "");
    fn untag(text: &str) -> &str {
        let webview = text.strip_prefix("msedge").unwrap_or(text);
        if let Some(rest) = webview.strip_prefix("webview") {
            let rest = rest.strip_prefix('2').unwrap_or(rest);
            return rest.strip_prefix("runtime").unwrap_or(rest);
        }
        text.strip_prefix("wv2").or_else(|| text.strip_prefix("ebwebview")).unwrap_or(text)
    }
    let tail = match compact.strip_prefix("last") {
        Some(rest) => untag(rest),
        None => untag(&compact).strip_prefix("last").unwrap_or_default(),
    };
    ["launch", "run", "start", "active", "usage", "use", "used"]
        .iter()
        .any(|event| matches!(tail.strip_prefix(event), Some("" | "time" | "timestamp" | "date")))
}

fn usage(mut names: [(&str, u32); 2]) -> Key {
    if names[1].0.eq_ignore_ascii_case("dr") {
        names.swap(0, 1);
    }
    let [(dr, dr_type), (time, time_type)] = names;
    let time_name = time.to_ascii_lowercase();
    if dr.eq_ignore_ascii_case("dr")
        && matches!(dr_type, REG_SZ | REG_DWORD | REG_QWORD)
        && matches!(time_type, REG_SZ | REG_DWORD | REG_QWORD)
        && usage_time(&time_name)
    {
        Key::Usage { time_name, time_type, dr_type }
    } else {
        Key::Blocked
    }
}

fn inspect(hive: HKEY, view: u32, key: &str) -> Key {
    let mut opened = null_mut();
    // SAFETY: the nul-terminated key lives through the call. Denied/unknown is never absence.
    unsafe {
        let status = RegOpenKeyExW(
            hive,
            wide_path(Path::new(key)).as_ptr(),
            0,
            KEY_READ | view,
            &mut opened,
        );
        if status == ERROR_FILE_NOT_FOUND {
            return Key::Absent;
        }
        if status != 0 {
            return Key::Blocked;
        }
        let result = if hive == HKEY_CURRENT_USER && key == STATE {
            user_state(opened).unwrap_or(Key::Blocked)
        } else {
            Key::Blocked
        };
        RegCloseKey(opened);
        result
    }
}

fn user_state(key: HKEY) -> Option<Key> {
    let snapshot = || {
        let (mut subkeys, mut values) = (0, 0);
        let mut stamp = windows_sys::Win32::Foundation::FILETIME::default();
        // SAFETY: the caller holds the key open. Only counts and the write time are requested.
        let status = unsafe {
            RegQueryInfoKeyW(
                key,
                null_mut(),
                null_mut(),
                null_mut(),
                &mut subkeys,
                null_mut(),
                null_mut(),
                &mut values,
                null_mut(),
                null_mut(),
                null_mut(),
                &mut stamp,
            )
        };
        let written = (u64::from(stamp.dwHighDateTime) << 32) | u64::from(stamp.dwLowDateTime);
        (status == 0).then_some((subkeys, values, written))
    };
    let name = |index| {
        let mut buf = [0u16; 64];
        let mut len = buf.len() as u32;
        let mut kind = 0;
        // SAFETY: bounded UTF-16 name buffer. Both data pointers are NULL, even for known names.
        let status = unsafe {
            RegEnumValueW(
                key,
                index,
                buf.as_mut_ptr(),
                &mut len,
                null_mut(),
                &mut kind,
                null_mut(),
                null_mut(),
            )
        };
        if status != 0 {
            return None;
        }
        Some((String::from_utf16(buf.get(..len as usize)?).ok()?, kind))
    };
    stable_usage(snapshot, name)
}

fn stable_usage(
    snapshot: impl Fn() -> Option<(u32, u32, u64)>,
    name: impl Fn(u32) -> Option<(String, u32)>,
) -> Option<Key> {
    let before @ (0, 2, _) = snapshot()? else { return None };
    let (a, ta) = name(0)?;
    let (b, tb) = name(1)?;
    (snapshot()? == before).then(|| usage([(&a, ta), (&b, tb)]))
}

fn unmanaged(read: impl Fn(HKEY, u32, &str) -> Key) -> bool {
    let missing = |hive, view, key| read(hive, view, key) == Key::Absent;
    for hive in [HKEY_LOCAL_MACHINE, HKEY_CURRENT_USER] {
        for view in [KEY_WOW64_32KEY, KEY_WOW64_64KEY] {
            // Reject even unfamiliar policies, rather than trying to interpret their precedence.
            if !missing(hive, view, r"Software\Policies\Microsoft\Edge\WebView2")
                || !missing(hive, view, r"Software\Policies\Microsoft\EdgeUpdate")
            {
                return false;
            }
        }
    }
    if !missing(HKEY_LOCAL_MACHINE, KEY_WOW64_64KEY, CLIENTS)
        || !missing(HKEY_LOCAL_MACHINE, KEY_WOW64_64KEY, STATE)
        || !missing(HKEY_CURRENT_USER, KEY_WOW64_32KEY, CLIENTS)
        || !missing(HKEY_CURRENT_USER, KEY_WOW64_64KEY, CLIENTS)
    {
        return false;
    }
    let state = read(HKEY_CURRENT_USER, KEY_WOW64_32KEY, STATE);
    state != Key::Blocked && state == read(HKEY_CURRENT_USER, KEY_WOW64_64KEY, STATE)
}

fn machine_value(key: &str, name: &str) -> Option<String> {
    let mut buf = [0u16; 512];
    let mut bytes = size_of_val(&buf) as u32;
    // SAFETY: RegGetValueW takes the buffer size in bytes, including the terminator.
    let status = unsafe {
        RegGetValueW(
            HKEY_LOCAL_MACHINE,
            wide_path(Path::new(key)).as_ptr(),
            wide_path(Path::new(name)).as_ptr(),
            RRF_SUBKEY_WOW6432KEY | RRF_RT_REG_SZ | RRF_NOEXPAND,
            null_mut(),
            buf.as_mut_ptr().cast(),
            &mut bytes,
        )
    };
    if status != 0 || bytes % 2 != 0 {
        return None;
    }
    String::from_utf16(buf.get(..bytes as usize / 2)?.strip_suffix(&[0])?).ok()
}

fn program_files() -> Option<PathBuf> {
    let mut raw = null_mut();
    // SAFETY: Windows returns a COM-allocated path. Never consult ProgramFiles environment values.
    let hr = unsafe { SHGetKnownFolderPath(&FOLDERID_ProgramFilesX86, 0, null_mut(), &mut raw) };
    let path = webview2_com::take_pwstr(windows::core::PWSTR(raw));
    // A single, absolute local directory. Its entire subtree is pinned one component at a time.
    let mut system = [0u16; 260];
    // SAFETY: the size is in UTF-16 code units. Accept only the system drive.
    let n = unsafe { GetSystemWindowsDirectoryW(system.as_mut_ptr(), system.len() as u32) };
    if hr != 0 || !(3..system.len()).contains(&(n as usize)) {
        return None;
    }
    let drive = String::from_utf16(&system[..3]).ok()?;
    (drive.as_bytes()[0].is_ascii_alphabetic()
        && drive.ends_with(r":\")
        && path.eq_ignore_ascii_case(&format!("{drive}Program Files (x86)")))
    .then(|| path.into())
}

fn version(text: &str) -> Option<[u16; 4]> {
    let mut parts = text.split('.');
    let mut numbers = [0; 4];
    for n in &mut numbers {
        let component = parts.next()?;
        *n = component.parse().ok()?;
        if component != n.to_string() {
            return None;
        }
    }
    (numbers[0] > 0 && parts.next().is_none()).then_some(numbers)
}

fn patch(root: &Path, registered: &str, location: &str) -> Option<String> {
    let old = version(registered)?;
    let expected = root.join(registered);
    if !expected.as_os_str().eq_ignore_ascii_case(location)
        || safe_metadata(&expected).ok()?.is_some()
    {
        return None;
    }
    let mut found = None;
    for entry in fs::read_dir(root).ok()? {
        let entry = entry.ok()?;
        let name = entry.file_name().into_string().ok()?;
        if name == "SetupMetrics" {
            continue;
        }
        let new = version(&name)?;
        if found.is_some()
            || !entry.file_type().ok()?.is_dir()
            || new[..3] != old[..3]
            || new[3] <= old[3]
        {
            return None;
        }
        found = Some(name);
    }
    found
}

fn registered_patch(root: &Path) -> Option<String> {
    patch(root, &machine_value(CLIENTS, "pv")?, &machine_value(STATE, "EBWebView")?)
}

fn may_choose<I: IntoIterator<Item = std::ffi::OsString>>(
    status: windows::core::Result<String>,
    keys: impl FnOnce() -> I,
) -> bool {
    status.is_err_and(|error| error.code().0 as u32 == 0x80070002)
        && !keys()
            .into_iter()
            .any(|k| k.to_string_lossy().to_ascii_uppercase().starts_with("WEBVIEW2_"))
}

pub struct Runtime {
    folder: PathBuf,
    version: String,
    _pins: Vec<File>,
}

fn no_selection() -> bool {
    may_choose(webview2_version(None), || std::env::vars_os().map(|(key, _)| key))
}

impl Runtime {
    /// Only Wry's cached runtime check requires a process override, before the event loop.
    pub fn for_version_check(context: &tauri::Context, log: impl Fn(&str)) -> Option<Override> {
        use tauri::utils::config::WebviewInstallMode;
        if matches!(
            context.config().bundle.windows.webview_install_mode,
            WebviewInstallMode::FixedRuntime { .. }
        ) || !no_selection()
        {
            return None;
        }
        match Self::verify().and_then(Override::install) {
            Ok(guard) => {
                log(&format!("webview2: verified newer system patch {}", guard.0.version));
                Some(guard)
            }
            Err(stage) => {
                log(&format!("webview2: system patch rejected ({stage})"));
                None
            }
        }
    }

    fn verify() -> Result<Self, &'static str> {
        if !unmanaged(inspect) {
            return Err("policy or alternate registration");
        }
        let mut root = program_files().ok_or("known folder")?;
        let mut pins = vec![trust::pin(&root, true)?];
        for name in ["Microsoft", "EdgeWebView", "Application"] {
            root.push(name);
            pins.push(trust::pin(&root, true)?);
        }
        let version = registered_patch(&root).ok_or("registration or patch")?;
        let folder = root.join(&version);
        pins.push(trust::pin(&folder, true)?);
        pins.push(trust::image(&folder.join("msedgewebview2.exe"), &version, false)?);
        let webview = folder.join("EBWebView");
        pins.push(trust::pin(&webview, true)?);
        let arch = webview.join("x64");
        pins.push(trust::pin(&arch, true)?);
        pins.push(trust::image(&arch.join("EmbeddedBrowserWebView.dll"), &version, true)?);
        if webview2_version(Some(&folder)).as_deref() != Ok(&version) {
            return Err("SDK version");
        }
        Ok(Self { folder, version, _pins: pins })
    }

    fn still_selected(&self) -> bool {
        no_selection()
            && unmanaged(inspect)
            && self.folder.parent().and_then(registered_patch).as_ref() == Some(&self.version)
    }
}

pub struct Override(Runtime);

impl Override {
    fn install(runtime: Runtime) -> Result<Self, &'static str> {
        if !runtime.still_selected() || std::env::var_os(FOLDER).is_some() {
            return Err("selection changed");
        }
        let guard = Self(runtime);
        std::env::set_var(FOLDER, &guard.0.folder);
        if std::env::var_os(FOLDER).as_deref() != Some(guard.0.folder.as_os_str())
            || webview2_version(None).as_deref() != Ok(&guard.0.version)
        {
            return Err("SDK selection");
        }
        Ok(guard)
    }

    pub fn finish(self) -> Selection {
        Selection(self.0.folder.clone())
    }
}

impl Drop for Override {
    fn drop(&mut self) {
        if std::env::var_os(FOLDER).as_deref() == Some(self.0.folder.as_os_str()) {
            std::env::remove_var(FOLDER);
        }
    }
}

/// Remember only the verified versioned path. Don't lock system directories between windows.
#[derive(Clone)]
pub struct Selection(PathBuf);

impl Selection {
    fn with_pins<T>(
        &self,
        verify: impl FnOnce() -> Result<Runtime, &'static str>,
        build: impl FnOnce(&Runtime) -> Result<T, String>,
    ) -> Result<T, String> {
        let runtime =
            verify().map_err(|stage| format!("webview2: system patch rejected ({stage})"))?;
        if runtime.folder != self.0 {
            return Err("webview2: system patch changed".into());
        }
        build(&runtime)
    }

    /// Called on Tauri's UI thread. Neither the environment nor its COM references cross threads.
    pub fn with_environment<T>(
        &self,
        data: &Path,
        build: impl FnOnce(ICoreWebView2Environment) -> Result<T, String>,
    ) -> Result<T, String> {
        use windows_sys::Win32::System::Com::{
            CoInitializeEx, CoUninitialize, COINIT_APARTMENTTHREADED,
        };
        struct Apartment;
        impl Drop for Apartment {
            fn drop(&mut self) {
                // SAFETY: balance this thread's successful CoInitializeEx, including S_FALSE.
                unsafe { CoUninitialize() };
            }
        }
        // SAFETY: Wry initializes STA itself only after we have supplied its environment.
        if unsafe { CoInitializeEx(std::ptr::null(), COINIT_APARTMENTTHREADED as u32) } < 0 {
            return Err("webview2: UI apartment unavailable".into());
        }
        let _apartment = Apartment;
        self.with_pins(Runtime::verify, |runtime| {
            if !runtime.still_selected() {
                return Err("webview2: selection changed".into());
            }
            let env = runtime.create_environment(data)?;
            build(env)
        })
    }
}

impl Runtime {
    /// Match Wry 0.57's environment options for our default main window. A fresh environment
    /// also works after the previous browser process died. Never retry with a NULL folder.
    fn create_environment(&self, data: &Path) -> Result<ICoreWebView2Environment, &'static str> {
        use webview2_com::Microsoft::Web::WebView2::Win32::{
            CreateCoreWebView2EnvironmentWithOptions, ICoreWebView2EnvironmentOptions,
        };
        use webview2_com::{
            CoreWebView2EnvironmentOptions, CreateCoreWebView2EnvironmentCompletedHandler,
        };
        use windows::core::{HSTRING, PWSTR};
        use windows_sys::Win32::Globalization::{
            GetUserDefaultUILanguage, LCIDToLocaleName, LOCALE_ALLOW_NEUTRAL_NAMES, MAX_LOCALE_NAME,
        };

        let options = CoreWebView2EnvironmentOptions::default();
        let (send, receive) = std::sync::mpsc::channel();
        // SAFETY: options are private until passed to the SDK. The completion handler runs in
        // this same STA, whose messages are pumped below, exactly as in Wry.
        unsafe {
            options.set_additional_browser_arguments(
                "--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection --autoplay-policy=no-user-gesture-required".into(),
            );
            let mut lang = [0; MAX_LOCALE_NAME as usize];
            LCIDToLocaleName(
                GetUserDefaultUILanguage() as u32,
                lang.as_mut_ptr(),
                lang.len() as i32,
                LOCALE_ALLOW_NEUTRAL_NAMES,
            );
            options.set_language(String::from_utf16_lossy(&lang));
            CreateCoreWebView2EnvironmentWithOptions(
                &HSTRING::from(self.folder.as_path()),
                &HSTRING::from(data),
                &ICoreWebView2EnvironmentOptions::from(options),
                &CreateCoreWebView2EnvironmentCompletedHandler::create(Box::new(
                    move |status, env| {
                        let _ = send.send(status.ok().and(env));
                        Ok(())
                    },
                )),
            )
            .map_err(|_| "webview2: environment request failed")?;
        }
        let env = webview2_com::wait_with_pump(receive)
            .map_err(|_| "webview2: environment interrupted")?
            .ok_or("webview2: environment creation failed")?;
        let mut version = PWSTR::null();
        // SAFETY: the environment is live on its owning thread. Release the COM output on error too.
        let status = unsafe { env.BrowserVersionString(&mut version) };
        let version = webview2_com::CoTaskMemPWSTR::from(version);
        if status.is_err() || version.to_string() != self.version {
            return Err("webview2: environment version mismatch");
        }
        Ok(env)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::core::{Error, HRESULT};

    #[test]
    fn initial_window_replacement_and_retry_each_hold_fresh_pins() {
        use std::os::windows::fs::OpenOptionsExt;
        use windows_sys::Win32::Storage::FileSystem::FILE_SHARE_READ;

        let root = tempfile::tempdir().unwrap();
        let version = "160.0.4443.35";
        let selection = Selection(root.path().join(version));
        fs::create_dir(&selection.0).unwrap();
        let image = selection.0.join("synthetic.bin");
        fs::write(&image, b"fixture").unwrap();
        let verify = || {
            let pin = File::options().read(true).share_mode(FILE_SHARE_READ).open(&image).unwrap();
            Ok(Runtime { folder: selection.0.clone(), version: version.into(), _pins: vec![pin] })
        };
        let writable = || File::options().write(true).open(&image).is_ok();
        for success in [true, false, true] {
            let result = selection.with_pins(verify, |runtime| {
                assert_eq!(runtime.folder, selection.0);
                assert!(!writable());
                success.then_some(()).ok_or_else(|| "simulated controller failure".into())
            });
            assert_eq!(result.is_ok(), success);
            assert!(writable());
        }
        let other = Selection(root.path().join("160.0.4443.36"));
        assert!(other.with_pins::<()>(verify, |_| panic!()).is_err());
        assert!(selection.with_pins::<()>(|| Err("signature"), |_| panic!()).is_err());
    }

    #[test]
    fn only_missing_with_no_existing_selection_allows_discovery() {
        let missing = || Err(Error::from_hresult(HRESULT(0x80070002u32 as i32)));
        assert!(!may_choose(Ok("160.0.4443.35".into()), || -> [std::ffi::OsString; 0] {
            panic!()
        }));
        assert!(!may_choose(Err(Error::from_hresult(HRESULT(0x80070005u32 as i32))), || []));
        assert!(may_choose(missing(), || ["OTHER".into()]));
        for key in [
            FOLDER,
            "webview2_release_channels",
            "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
            "WEBVIEW2_NEW",
        ] {
            assert!(!may_choose(missing(), || [key.into()]));
        }
        assert!(unmanaged(|_, _, _| Key::Absent));
        for hive in [HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE] {
            for view in [KEY_WOW64_32KEY, KEY_WOW64_64KEY] {
                assert!(!unmanaged(
                    |h, v, k| if h == hive && v == view && k.contains("Policies") {
                        Key::Blocked
                    } else {
                        Key::Absent
                    }
                ));
            }
        }
    }

    #[test]
    fn both_user_views_must_agree_on_only_the_observed_usage_pair() {
        // Representative spelling and scalar types, not values obtained from a user registry.
        let used = || usage([("dr", REG_SZ), ("LastUsed", REG_QWORD)]);
        assert!(matches!(used(), Key::Usage { .. }));
        let replay = |second: fn() -> Key| {
            unmanaged(|h, v, k| {
                if h != HKEY_CURRENT_USER || k != STATE {
                    Key::Absent
                } else if v == KEY_WOW64_32KEY {
                    used()
                } else {
                    second()
                }
            })
        };
        assert!(replay(|| usage([("LASTUSED", REG_QWORD), ("DR", REG_SZ)])));
        assert!(!replay(|| Key::Absent));
        assert!(!replay(|| Key::Blocked));
        assert!(!replay(|| usage([("dr", REG_SZ), ("LastActive", REG_QWORD)])));
        assert!(!replay(|| usage([("dr", REG_SZ), ("LastUsed", REG_DWORD)])));
        for hive in [HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE] {
            for view in [KEY_WOW64_32KEY, KEY_WOW64_64KEY] {
                for key in [
                    CLIENTS,
                    STATE,
                    r"Software\Policies\Microsoft\Edge\WebView2",
                    r"Software\Policies\Microsoft\EdgeUpdate",
                ] {
                    if hive == HKEY_LOCAL_MACHINE
                        && view == KEY_WOW64_32KEY
                        && matches!(key, CLIENTS | STATE)
                    {
                        continue; // the required machine registration is checked separately
                    }
                    assert!(!unmanaged(|h, v, k| {
                        if (h, v, k) == (hive, view, key) {
                            Key::Blocked
                        } else if h == HKEY_CURRENT_USER && k == STATE {
                            used()
                        } else {
                            Key::Absent
                        }
                    }));
                }
            }
        }
    }

    #[test]
    fn client_state_is_not_a_general_exception_for_unknown_or_installation_metadata() {
        for time in
            ["LastRunTime", "WebView2LastUsed", "LastWebView2RuntimeUsageTime", "last_active"]
        {
            assert!(matches!(usage([("dr", REG_SZ), (time, REG_QWORD)]), Key::Usage { .. }));
        }
        for name in [
            "",
            "dr",
            "pv",
            "EBWebView",
            "ap",
            "channel",
            "BrowserExecutableFolder",
            "LastRunTimePath",
            "lastVersion",
            "LastUpdateTime",
            "launchCount",
            "LastUse\0",
            "UnknownLastUsed",
            "LastUsedβ",
            "LastLaunchCommand",
            "last",
            "LastRun/Time",
        ] {
            assert!(usage([("dr", REG_SZ), (name, REG_QWORD)]) == Key::Blocked, "{name}");
        }
        for pair in [
            [("pv", REG_SZ), ("LastRun", REG_DWORD)],
            [("dr", REG_EXPAND_SZ), ("LastRun", REG_DWORD)],
            [("dr", REG_SZ), ("LastRun", REG_BINARY)],
            [("dr", REG_SZ), ("LastRun", REG_NONE)],
        ] {
            assert!(usage(pair) == Key::Blocked);
        }
    }

    #[test]
    fn require_a_complete_stable_state_without_subkeys() {
        let pair = |i| match i {
            0 => Some(("dr".to_string(), REG_SZ)),
            1 => Some(("LastUsed".to_string(), REG_QWORD)),
            _ => panic!(),
        };
        let valid = Some((0, 2, 7));
        assert!(matches!(stable_usage(|| valid, pair), Some(Key::Usage { .. })));
        for invalid in [None, Some((0, 0, 7)), Some((0, 1, 7)), Some((0, 3, 7)), Some((1, 2, 7))] {
            assert!(stable_usage(|| invalid, |_| panic!()).is_none());
        }
        assert!(stable_usage(|| valid, |i| if i == 1 { None } else { pair(i) }).is_none());
        for changed in [None, Some((0, 2, 8)), Some((1, 2, 7)), Some((0, 3, 7))] {
            let next = std::cell::Cell::new(valid);
            assert!(stable_usage(|| next.replace(changed), pair).is_none());
        }
    }

    #[test]
    fn only_an_unambiguous_newer_patch_can_replace_the_missing_registered_directory() {
        let reg = "160.0.4443.27";
        let actual = "160.0.4443.35";
        for names in [
            vec![],
            vec![reg],
            vec![actual, reg],
            vec![actual, "160.0.4443.36"],
            vec!["160.0.4443.9"],
            vec!["160.0.4444.35"],
            vec!["160.0.4443.035"],
            vec!["160.0.4443.65536"],
            vec![actual, "unknown"],
            vec!["160.0.4443.35 beta"],
        ] {
            let dir = tempfile::tempdir().unwrap();
            let root = dir.path();
            for name in names {
                fs::create_dir(root.join(name)).unwrap();
            }
            assert!(patch(root, reg, root.join(reg).to_str().unwrap()).is_none());
        }
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        fs::create_dir(root.join(actual)).unwrap();
        fs::create_dir(root.join("SetupMetrics")).unwrap();
        let eb = root.join(reg);
        assert_eq!(patch(root, reg, eb.to_str().unwrap()).as_deref(), Some(actual));
        assert!(patch(root, reg, r"C:\Other\160.0.4443.27").is_none());
        assert!(patch(root, "160.0.4443.26", eb.to_str().unwrap()).is_none());
        assert!(patch(root, "..", "..").is_none());
    }
}
