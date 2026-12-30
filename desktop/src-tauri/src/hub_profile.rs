//! The service profile and the desktop's Bearer token. Both live in a directory only this user and
//! SYSTEM can open; the token never goes into an argument, an environment variable, a URL or a log.

use std::io;
use std::path::{Path, PathBuf};

use serde_json::{json, Value};
use windows_sys::Win32::Foundation::CloseHandle;
use windows_sys::Win32::Security::{
    AddAccessAllowedAceEx, CreateWellKnownSid, GetTokenInformation, InitializeAcl,
    InitializeSecurityDescriptor, SetFileSecurityW, SetSecurityDescriptorControl,
    SetSecurityDescriptorDacl, TokenUser, WinLocalSystemSid, ACL, ACL_REVISION,
    CONTAINER_INHERIT_ACE, DACL_SECURITY_INFORMATION, OBJECT_INHERIT_ACE,
    PROTECTED_DACL_SECURITY_INFORMATION, SECURITY_DESCRIPTOR, SE_DACL_PROTECTED, TOKEN_QUERY,
    TOKEN_USER,
};
use windows_sys::Win32::Storage::FileSystem::FILE_ALL_ACCESS;
use windows_sys::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};

use crate::hub_config::HubConfig;
use crate::update_store;
use crate::windows_process::random_token;

/// Who acts through each token of the default profile. The owner's is the desktop's own; agents and
/// the CLI get a client token, which cannot administer the hub.
const DESKTOP_ACTOR: &str = "desktop";
const CLIENT_ACTOR: &str = "parent";
const MAX_PROFILE_BYTES: usize = 1024 * 1024;

#[derive(Clone, PartialEq, Eq)]
pub struct Token(String);

impl Token {
    pub fn as_str(&self) -> &str {
        &self.0
    }

    fn parse(value: &str) -> Option<Self> {
        (value.len() >= 16 && value.bytes().all(|b| b.is_ascii_graphic()))
            .then(|| Self(value.to_owned()))
    }

    pub fn random() -> Result<Self, String> {
        random_token()
            .map(Self)
            .map_err(|e| format!("无法生成凭据：{e}"))
    }

    #[cfg(test)]
    pub fn for_test(value: &str) -> Self {
        Self::parse(value).unwrap()
    }
}

impl std::fmt::Debug for Token {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Token(..)")
    }
}

/// The token of the existing profile, or of the default profile written on the first start. An
/// existing profile is never rewritten: it carries the user's engine settings.
pub fn ensure(config: &HubConfig) -> Result<Token, String> {
    ensure_with(config, &HostDirs::from_environment())
}

/// [`ensure`] with the folders engines are looked for passed in, so tests never depend on what
/// happens to be installed on the machine running them.
fn ensure_with(config: &HubConfig, host: &HostDirs) -> Result<Token, String> {
    let private = config.profile.parent().ok_or("服务配置路径无效")?;
    let root = private.parent().ok_or("服务配置路径无效")?;
    for dir in [private, &config.data_dir] {
        update_store::ensure_dir(dir)?;
        restrict(dir)?;
    }
    if update_store::safe_metadata(&config.profile)?.is_none() {
        let (owner, client) = (Token::random()?, Token::random()?);
        // Written inside the restricted directory, so the file is private from its first byte.
        update_store::write_json(&config.profile, &default_profile(root, &owner, &client, host)?)
            .map_err(|e| format!("无法写入 {}：{e}", config.profile.display()))?;
    }
    // A file from elsewhere may carry permissions of its own, which the directory's do not replace.
    restrict(&config.profile)?;
    read_token(&config.profile)
}

/// Errors name the file and the problem, never the content.
fn read_token(path: &Path) -> Result<Token, String> {
    let invalid = |why: &str| format!("服务配置 {} 无效：{why}", path.display());
    let profile: Value = update_store::read_json(path, MAX_PROFILE_BYTES)
        .map_err(|_| invalid("无法读取或不是 JSON"))?
        .ok_or_else(|| invalid("文件不存在"))?;
    if profile["v"] != 1 {
        return Err(invalid("v 必须是 1"));
    }
    profile["token"]
        .as_str()
        .and_then(Token::parse)
        .ok_or_else(|| invalid("token 必须是至少 16 个可见 ASCII 字符"))
}

fn default_profile(
    root: &Path,
    owner: &Token,
    client: &Token,
    host: &HostDirs,
) -> Result<Value, String> {
    let cwd = root.join("workspace");
    update_store::ensure_dir(&cwd)?;
    let pwsh_home = root.join("engine-home").join("pwsh");
    update_store::ensure_dir(&pwsh_home)?;
    let mut profiles = serde_json::Map::new();
    profiles.insert(
        "pwsh".into(),
        json!({
            "engine": "pwsh", "enabled": true, "executable": windows_powershell()?,
            "cwd": cwd, "home": pwsh_home,
        }),
    );
    for program in &INSTALLED_ENGINES {
        let dirs = search_dirs(program.engine, host);
        let Some(executable) = find_executable(&dirs, program.files) else {
            continue;
        };
        let home = root.join("engine-home").join(program.engine);
        // An engine whose own home cannot be prepared is left out; the other profiles still work.
        if update_store::ensure_dir(&home).is_err() {
            continue;
        }
        profiles.insert(
            program.engine.into(),
            json!({
                "engine": program.engine,
                "enabled": true,
                "executable": executable,
                "cwd": cwd,
                "home": home,
                "name": program.name,
                "description": program.description,
            }),
        );
    }
    Ok(json!({
        "v": 1,
        "actor": DESKTOP_ACTOR,
        "token": owner.as_str(),
        "clients": [{"actor": CLIENT_ACTOR, "token": client.as_str()}],
        "profiles": profiles,
        "concurrency": {"max_queue": 100},
    }))
}

/// An AI CLI a first start offers when its program is already installed: the engine id the hub
/// knows it by, what the console shows for it, and the file names it is installed as on Windows.
struct InstalledEngine {
    engine: &'static str,
    name: &'static str,
    description: &'static str,
    files: &'static [&'static str],
}

/// Engines seeded on a first start when found installed. `pwsh` is not among them: it ships with
/// Windows and is always seeded, whether or not any agent CLI is installed.
const INSTALLED_ENGINES: [InstalledEngine; 6] = [
    InstalledEngine {
        engine: "codex",
        name: "Codex",
        description: "Codex CLI",
        files: &["codex.exe", "codex.cmd"],
    },
    InstalledEngine {
        engine: "claude",
        name: "Claude",
        description: "Claude Code CLI",
        files: &["claude.exe", "claude.cmd"],
    },
    InstalledEngine {
        engine: "omp",
        name: "OMP",
        description: "Oh My Pi CLI",
        files: &["omp.exe", "omp.cmd"],
    },
    InstalledEngine {
        engine: "kimi",
        name: "Kimi",
        description: "Kimi CLI",
        files: &["kimi.exe"],
    },
    InstalledEngine {
        engine: "agy",
        name: "AGY",
        description: "Antigravity CLI",
        files: &["agy.exe", "agy.cmd"],
    },
    InstalledEngine {
        engine: "doubao",
        name: "豆包",
        description: "豆包 CLI",
        files: &["doubao.exe"],
    },
];

/// The folders where this user's engine programs may be installed, read once from the environment:
/// the standard Windows folders and every folder on `PATH`.
struct HostDirs {
    path: Vec<PathBuf>,
    app_data: Option<PathBuf>,
    local_app_data: Option<PathBuf>,
    user_profile: Option<PathBuf>,
}

impl HostDirs {
    fn from_environment() -> Self {
        let non_empty = |name: &str| {
            std::env::var_os(name)
                .map(PathBuf::from)
                .filter(|path| !path.as_os_str().is_empty())
        };
        Self {
            path: std::env::var_os("PATH")
                .map(|value| std::env::split_paths(&value).collect())
                .unwrap_or_default(),
            app_data: non_empty("APPDATA"),
            local_app_data: non_empty("LOCALAPPDATA"),
            user_profile: non_empty("USERPROFILE"),
        }
    }
}

/// Every folder searched for `engine`, in order: the folders its installer uses on Windows and the
/// folders on the user's `PATH`. A folder without the program simply yields nothing.
fn search_dirs(engine: &str, host: &HostDirs) -> Vec<PathBuf> {
    let under = |base: &Option<PathBuf>, parts: &[&str]| -> Option<PathBuf> {
        let mut path = base.clone()?;
        path.extend(parts);
        Some(path)
    };
    let mut dirs = Vec::new();
    match engine {
        "codex" => {
            // Prefer the native Rust binary matching this host architecture shipped inside
            // the npm global package over `codex.cmd` (avoiding a foreign-arch binary
            // shadowing a usable executable on `PATH`).
            let native_vendor: &[&str] = if cfg!(target_arch = "aarch64") {
                &[
                    "npm",
                    "node_modules",
                    "@openai",
                    "codex",
                    "node_modules",
                    "@openai",
                    "codex-win32-arm64",
                    "vendor",
                    "aarch64-pc-windows-msvc",
                    "bin",
                ]
            } else {
                &[
                    "npm",
                    "node_modules",
                    "@openai",
                    "codex",
                    "node_modules",
                    "@openai",
                    "codex-win32-x64",
                    "vendor",
                    "x86_64-pc-windows-msvc",
                    "bin",
                ]
            };
            dirs.extend(under(&host.app_data, native_vendor));
            dirs.extend(host.path.iter().cloned());
            dirs.extend(under(&host.app_data, &["npm"]));
            dirs.extend(under(&host.local_app_data, &["Programs"]));
            dirs.extend(under(&host.user_profile, &[".cargo", "bin"]));
            dirs.extend(under(&host.user_profile, &["scoop", "shims"]));
        }
        "claude" => {
            dirs.extend(under(&host.user_profile, &[".local", "bin"]));
            dirs.extend(under(&host.app_data, &["npm"]));
            dirs.extend(host.path.iter().cloned());
        }
        "omp" => {
            dirs.extend(under(&host.local_app_data, &["omp"]));
            dirs.extend(under(&host.user_profile, &[".local", "bin"]));
            dirs.extend(under(&host.app_data, &["npm"]));
            dirs.extend(host.path.iter().cloned());
        }
        "kimi" => {
            dirs.extend(under(&host.user_profile, &[".kimi-code", "bin"]));
            dirs.extend(under(&host.user_profile, &[".local", "bin"]));
            dirs.extend(under(&host.local_app_data, &["Programs"]));
            dirs.extend(under(&host.user_profile, &["scoop", "shims"]));
            dirs.extend(host.path.iter().cloned());
        }
        "agy" => {
            dirs.extend(under(&host.local_app_data, &["agy", "bin"]));
            dirs.extend(under(&host.local_app_data, &["Programs"]));
            dirs.extend(under(&host.app_data, &["npm"]));
            dirs.extend(host.path.iter().cloned());
        }
        "doubao" => {
            dirs.extend(under(&host.local_app_data, &["doubao_cli", "app", "current"]));
            dirs.extend(under(&host.local_app_data, &["Programs"]));
            dirs.extend(under(&host.user_profile, &[".local", "bin"]));
            dirs.extend(host.path.iter().cloned());
        }
        _ => {}
    }
    dirs
}

/// A path the hub's profile validation accepts: absolute and free of `;` and `"`.
fn usable_in_profile(path: &Path) -> bool {
    path.is_absolute() && path.to_str().is_some_and(|text| !text.contains([';', '"']))
}

/// The first program file found in `dirs` (already in priority order), checking each candidate
/// with `Path::is_file()` only. Nothing is executed and no file's content is read.
fn find_executable(dirs: &[PathBuf], files: &[&str]) -> Option<PathBuf> {
    dirs.iter().filter(|dir| usable_in_profile(dir)).find_map(|dir| {
        files
            .iter()
            .map(|file| dir.join(file))
            .find(|candidate| usable_in_profile(candidate) && candidate.is_file())
    })
}

/// The Windows PowerShell that ships with the system, so a clean machine has one terminal profile.
fn windows_powershell() -> Result<PathBuf, String> {
    use std::os::windows::ffi::OsStringExt;
    let mut buffer = [0u16; 260];
    // SAFETY: the pointer and length describe `buffer`.
    let len = unsafe {
        windows_sys::Win32::System::SystemInformation::GetSystemDirectoryW(
            buffer.as_mut_ptr(),
            buffer.len() as u32,
        )
    } as usize;
    if len == 0 || len >= buffer.len() {
        return Err("无法定位 Windows 系统目录".into());
    }
    let path = PathBuf::from(std::ffi::OsString::from_wide(&buffer[..len]))
        .join(r"WindowsPowerShell\v1.0\powershell.exe");
    if path.is_file() {
        Ok(path)
    } else {
        Err(format!("找不到 {}", path.display()))
    }
}

fn restrict(path: &Path) -> Result<(), String> {
    restrict_to_user(path).map_err(|e| format!("无法限制 {} 的访问权限：{e}", path.display()))
}

/// Replace the DACL of a file or directory with full control for the current user and SYSTEM, and
/// stop inheriting from the parent. What is created inside a directory inherits it.
fn restrict_to_user(target: &Path) -> io::Result<()> {
    let user = current_user()?;
    // SAFETY: `TokenUser` fills a TOKEN_USER whose SID points into the same, still-live buffer.
    let user_sid = unsafe { (*user.as_ptr().cast::<TOKEN_USER>()).User.Sid };
    let mut system_sid = [0u32; 17]; // SECURITY_MAX_SID_SIZE is 68 bytes
    let mut acl = [0u32; 64]; // two ACEs with maximum-size SIDs fit in 184 bytes
    let mut sid_len = size_of_val(&system_sid) as u32;
    let acl_ptr = acl.as_mut_ptr().cast::<ACL>();
    let mut descriptor = SECURITY_DESCRIPTOR::default();
    let descriptor_ptr = (&raw mut descriptor).cast();
    let path = update_store::wide_path(target);
    let inherit = if target.is_dir() {
        CONTAINER_INHERIT_ACE | OBJECT_INHERIT_ACE
    } else {
        0
    };
    // SAFETY: every pointer refers to a live local buffer of the stated size until the last call.
    unsafe {
        check(CreateWellKnownSid(
            WinLocalSystemSid,
            std::ptr::null_mut(),
            system_sid.as_mut_ptr().cast(),
            &mut sid_len,
        ))?;
        check(InitializeAcl(
            acl_ptr,
            size_of_val(&acl) as u32,
            ACL_REVISION,
        ))?;
        for sid in [user_sid, system_sid.as_mut_ptr().cast()] {
            check(AddAccessAllowedAceEx(
                acl_ptr,
                ACL_REVISION,
                inherit,
                FILE_ALL_ACCESS,
                sid,
            ))?;
        }
        check(InitializeSecurityDescriptor(descriptor_ptr, 1))?;
        check(SetSecurityDescriptorDacl(descriptor_ptr, 1, acl_ptr, 0))?;
        check(SetSecurityDescriptorControl(
            descriptor_ptr,
            SE_DACL_PROTECTED,
            SE_DACL_PROTECTED,
        ))?;
        check(SetFileSecurityW(
            path.as_ptr(),
            DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
            descriptor_ptr,
        ))
    }
}

/// The process token's `TOKEN_USER` with its SID, in a buffer aligned for it.
fn current_user() -> io::Result<Vec<u64>> {
    let mut token = std::ptr::null_mut();
    // SAFETY: the pseudo-handle needs no close; `token` is closed below on every path.
    check(unsafe { OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) })?;
    let mut buffer = vec![0u64; 32];
    let mut needed = 0;
    // SAFETY: the pointer and length describe `buffer`; TOKEN_USER with a maximum SID is 84 bytes.
    let result = check(unsafe {
        GetTokenInformation(
            token,
            TokenUser,
            buffer.as_mut_ptr().cast(),
            size_of_val(buffer.as_slice()) as u32,
            &mut needed,
        )
    });
    unsafe { CloseHandle(token) };
    result.map(|()| buffer)
}

fn check(ok: i32) -> io::Result<()> {
    if ok == 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use windows_sys::Win32::Security::{
        AclSizeInformation, GetAce, GetAclInformation, GetFileSecurityW, GetLengthSid,
        GetSecurityDescriptorControl, GetSecurityDescriptorDacl, ACL_SIZE_INFORMATION,
    };

    fn config(root: &Path) -> HubConfig {
        HubConfig {
            hub_exe: root.join("hub.exe"),
            assets: root.join("static"),
            profile: root.join("private").join("hub-profile.json"),
            data_dir: root.join("data"),
            port: 4465,
        }
    }

    /// (DACL is protected from inheritance, the SID of every entry)
    fn dacl(path: &Path) -> (bool, Vec<Vec<u8>>) {
        let path = update_store::wide_path(path);
        let mut buffer = [0u64; 128];
        let (mut needed, mut present, mut defaulted, mut control, mut revision) = (0, 0, 0, 0, 0);
        let mut acl = std::ptr::null_mut();
        let mut info = ACL_SIZE_INFORMATION::default();
        let sd = buffer.as_mut_ptr().cast();
        unsafe {
            check(GetFileSecurityW(
                path.as_ptr(),
                DACL_SECURITY_INFORMATION,
                sd,
                1024,
                &mut needed,
            ))
            .unwrap();
            check(GetSecurityDescriptorControl(
                sd,
                &mut control,
                &mut revision,
            ))
            .unwrap();
            check(GetSecurityDescriptorDacl(
                sd,
                &mut present,
                &mut acl,
                &mut defaulted,
            ))
            .unwrap();
            check(GetAclInformation(
                acl,
                (&raw mut info).cast(),
                size_of_val(&info) as u32,
                AclSizeInformation,
            ))
            .unwrap();
            let sids = (0..info.AceCount).map(|index| {
                let mut ace = std::ptr::null_mut();
                check(GetAce(acl, index, &mut ace)).unwrap();
                // The SID follows the 4-byte header and the 4-byte access mask.
                let sid = ace.cast::<u8>().add(8);
                std::slice::from_raw_parts(sid, GetLengthSid(sid.cast()) as usize).to_vec()
            });
            (control & SE_DACL_PROTECTED != 0, sids.collect())
        }
    }

    #[test]
    fn the_first_start_writes_one_private_profile_and_later_starts_reuse_it() {
        let dir = tempfile::tempdir().unwrap();
        let root = update_store::resolve_real_root(dir.path()).unwrap();
        let cfg = config(&root);
        let token = ensure(&cfg).unwrap();
        assert_eq!(token.as_str().len(), 64);
        assert_eq!(format!("{token:?}"), "Token(..)");
        let (protected, private) = dacl(cfg.profile.parent().unwrap());
        assert!(protected && private.len() == 2);
        assert_eq!(dacl(&cfg.data_dir), (true, private.clone()));
        // A newly claimed Codex home is a direct child of the protected data directory.
        let managed = cfg.data_dir.join("c1234");
        fs::create_dir(&managed).unwrap();
        assert_eq!(dacl(&managed).1, private);
        assert_eq!(
            dacl(&cfg.profile),
            (true, private),
            "only user and SYSTEM may open the file"
        );

        let profile: Value = serde_json::from_slice(&fs::read(&cfg.profile).unwrap()).unwrap();
        assert_eq!(
            (&profile["v"], &profile["actor"]),
            (&json!(1), &json!("desktop"))
        );
        // Agents and the CLI get a credential of their own, never the owner's.
        let client = &profile["clients"][0];
        assert_eq!(profile["clients"].as_array().unwrap().len(), 1);
        assert_eq!(client["actor"], "parent");
        assert_eq!(client["token"].as_str().unwrap().len(), 64);
        assert_ne!(client["token"], profile["token"]);
        assert_eq!(
            profile["concurrency"],
            json!({"max_queue": 100})
        );
        let pwsh = &profile["profiles"]["pwsh"];
        assert_eq!(
            (&pwsh["engine"], &pwsh["enabled"]),
            (&json!("pwsh"), &json!(true))
        );
        for key in ["executable", "cwd", "home"] {
            let path = Path::new(pwsh[key].as_str().unwrap());
            assert!(
                path.is_absolute() && path.exists(),
                "{key}: {}",
                path.display()
            );
        }

        let before = fs::read(&cfg.profile).unwrap();
        assert_eq!(ensure(&cfg).unwrap(), token);
        assert_eq!(fs::read(&cfg.profile).unwrap(), before);
    }

    #[test]
    fn a_profile_that_everyone_may_read_becomes_private_and_keeps_its_content() {
        use windows_sys::Win32::Security::WinWorldSid;
        let dir = tempfile::tempdir().unwrap();
        let cfg = config(&update_store::resolve_real_root(dir.path()).unwrap());
        fs::create_dir(cfg.profile.parent().unwrap()).unwrap();
        let text = r#"{"v":1,"actor":"operator","token":"synthetic-token-0001","clients":[]}"#;
        fs::write(&cfg.profile, text).unwrap();
        // An explicit entry for everyone, as a copied file may carry it.
        let (mut world, mut len) = ([0u32; 17], 68);
        let mut acl = [0u32; 64];
        let mut descriptor = SECURITY_DESCRIPTOR::default();
        let sd = (&raw mut descriptor).cast();
        let path = update_store::wide_path(&cfg.profile);
        unsafe {
            let (sid, acl) = (world.as_mut_ptr().cast(), acl.as_mut_ptr().cast::<ACL>());
            check(CreateWellKnownSid(
                WinWorldSid,
                std::ptr::null_mut(),
                sid,
                &mut len,
            ))
            .unwrap();
            check(InitializeAcl(acl, 256, ACL_REVISION)).unwrap();
            check(AddAccessAllowedAceEx(
                acl,
                ACL_REVISION,
                0,
                FILE_ALL_ACCESS,
                sid,
            ))
            .unwrap();
            check(InitializeSecurityDescriptor(sd, 1)).unwrap();
            check(SetSecurityDescriptorDacl(sd, 1, acl, 0)).unwrap();
            check(SetFileSecurityW(
                path.as_ptr(),
                DACL_SECURITY_INFORMATION,
                sd,
            ))
            .unwrap();
        }
        let everyone = dacl(&cfg.profile).1;
        assert!(everyone.iter().any(|sid| sid.len() == 12), "{everyone:?}");

        assert_eq!(ensure(&cfg).unwrap().as_str(), "synthetic-token-0001");
        let private = dacl(cfg.profile.parent().unwrap()).1;
        assert_eq!(dacl(&cfg.profile), (true, private));
        assert_eq!(fs::read_to_string(&cfg.profile).unwrap(), text);
    }

    #[test]
    fn two_installations_never_share_a_token() {
        let (a, b) = (tempfile::tempdir().unwrap(), tempfile::tempdir().unwrap());
        let ensure_in = |dir: &tempfile::TempDir| {
            ensure(&config(
                &update_store::resolve_real_root(dir.path()).unwrap(),
            ))
            .unwrap()
        };
        assert_ne!(ensure_in(&a), ensure_in(&b));
    }

    #[test]
    fn a_damaged_profile_is_reported_without_its_content_and_left_alone() {
        let dir = tempfile::tempdir().unwrap();
        let cfg = config(&update_store::resolve_real_root(dir.path()).unwrap());
        fs::create_dir(cfg.profile.parent().unwrap()).unwrap();
        for text in [
            r#"{"v":2,"token":"secret-secret-secret"}"#,
            r#"{"v":1,"token":"secret short"}"#,
            r#"{"v":1}"#,
            "secret{",
        ] {
            fs::write(&cfg.profile, text).unwrap();
            let error = ensure(&cfg).unwrap_err();
            assert!(!error.contains("secret"), "{error}");
            assert_eq!(fs::read_to_string(&cfg.profile).unwrap(), text);
        }
    }

    /// A host whose install folders are temporary directories, so no test depends on what is
    /// really installed on the machine running it.
    struct FakeHost {
        _dir: tempfile::TempDir,
        host: HostDirs,
    }

    impl FakeHost {
        fn new() -> Self {
            let dir = tempfile::tempdir().unwrap();
            let base = dir.path();
            let host = HostDirs {
                path: vec![base.join("path")],
                app_data: Some(base.join("roaming")),
                local_app_data: Some(base.join("local")),
                user_profile: Some(base.join("user")),
            };
            Self { _dir: dir, host }
        }

        /// Writes a stand-in program under one of the host's standard folders and returns its path.
        fn place(&self, base: &str, folder: &[&str], file: &str) -> PathBuf {
            let mut dir = match base {
                "PATH" => self.host.path[0].clone(),
                "APPDATA" => self.host.app_data.clone().unwrap(),
                "LOCALAPPDATA" => self.host.local_app_data.clone().unwrap(),
                "USERPROFILE" => self.host.user_profile.clone().unwrap(),
                other => panic!("unknown base folder {other}"),
            };
            dir.extend(folder);
            fs::create_dir_all(&dir).unwrap();
            let path = dir.join(file);
            fs::write(&path, b"stand-in program").unwrap();
            path
        }
    }

    /// The profile a first start writes against `host`, with the state root next to it.
    fn first_run(host: &HostDirs) -> (tempfile::TempDir, PathBuf, Value) {
        let dir = tempfile::tempdir().unwrap();
        let root = update_store::resolve_real_root(dir.path()).unwrap();
        ensure_with(&config(&root), host).unwrap();
        let profile = serde_json::from_slice(&fs::read(root.join("private").join("hub-profile.json")).unwrap()).unwrap();
        (dir, root, profile)
    }

    #[test]
    fn a_first_start_without_installed_engines_seeds_only_pwsh() {
        let fake = FakeHost::new();
        // Unrelated programs in every probed folder must not be taken for an engine.
        for base in ["PATH", "APPDATA", "LOCALAPPDATA", "USERPROFILE"] {
            fake.place(base, &[], "notepad.exe");
            fake.place(base, &["npm"], "other.cmd");
        }
        let (_dir, root, profile) = first_run(&fake.host);
        let profiles = profile["profiles"].as_object().unwrap();
        assert_eq!(profiles.len(), 1, "{:?}", profiles.keys().collect::<Vec<_>>());
        assert!(profiles.contains_key("pwsh"));
        assert!(root.join("workspace").is_dir());
        assert!(root.join("engine-home").join("pwsh").is_dir());
        for engine in ["codex", "claude", "omp", "kimi", "agy", "doubao"] {
            assert!(!root.join("engine-home").join(engine).exists(), "{engine}");
        }
    }

    #[test]
    fn installed_engines_are_seeded_with_isolated_homes_and_a_valid_schema() {
        let fake = FakeHost::new();
        let placed = [
            ("codex", fake.place("APPDATA", &["npm"], "codex.cmd")),
            ("claude", fake.place("USERPROFILE", &[".local", "bin"], "claude.exe")),
            ("omp", fake.place("USERPROFILE", &[".local", "bin"], "omp.cmd")),
            ("kimi", fake.place("USERPROFILE", &["scoop", "shims"], "kimi.exe")),
            ("agy", fake.place("LOCALAPPDATA", &["Programs"], "agy.exe")),
            ("doubao", fake.place("LOCALAPPDATA", &["Programs"], "doubao.exe")),
        ];
        let (_dir, root, profile) = first_run(&fake.host);
        let profiles = profile["profiles"].as_object().unwrap();
        assert_eq!(
            profiles.len(),
            7,
            "pwsh and the six installed engines: {:?}",
            profiles.keys().collect::<Vec<_>>()
        );
        let workspace = root.join("workspace");
        let mut homes = std::collections::BTreeSet::new();
        for (engine, executable) in &placed {
            let entry = profiles.get(*engine).unwrap_or_else(|| panic!("{engine} missing"));
            assert_eq!(entry["engine"], *engine);
            assert_eq!(entry["enabled"], json!(true));
            assert_eq!(
                Path::new(entry["executable"].as_str().unwrap()),
                executable.as_path(),
                "{engine}"
            );
            let cwd = Path::new(entry["cwd"].as_str().unwrap());
            assert!(cwd.is_absolute() && cwd == workspace && cwd.is_dir(), "{engine}");
            let home = Path::new(entry["home"].as_str().unwrap());
            assert_eq!(home, root.join("engine-home").join(engine));
            assert!(home.is_absolute() && home.is_dir(), "{engine}");
            homes.insert(home.to_path_buf());
            assert!(entry["name"].as_str().is_some_and(|name| !name.is_empty()), "{engine}");
            assert!(entry["description"].as_str().is_some_and(|text| !text.is_empty()), "{engine}");
            // Exactly the fields the hub's profile schema knows; any other would fail its parse.
            let mut fields: Vec<&str> =
                entry.as_object().unwrap().keys().map(String::as_str).collect();
            fields.sort_unstable();
            assert_eq!(
                fields,
                ["cwd", "description", "enabled", "engine", "executable", "home", "name"],
                "{engine}"
            );
        }
        homes.insert(root.join("engine-home").join("pwsh"));
        assert_eq!(homes.len(), 7, "every engine gets a home of its own");
        let pwsh = profiles.get("pwsh").unwrap();
        assert!(Path::new(pwsh["executable"].as_str().unwrap()).is_file());
    }

    #[test]
    fn every_listed_install_folder_and_path_is_probed_for_its_engine() {
        // (engine, base, folder parts, program file): each location the first start checks.
        let cases: &[(&str, &str, &[&str], &str)] = &[
            (
                "codex",
                "APPDATA",
                if cfg!(target_arch = "aarch64") {
                    &[
                        "npm",
                        "node_modules",
                        "@openai",
                        "codex",
                        "node_modules",
                        "@openai",
                        "codex-win32-arm64",
                        "vendor",
                        "aarch64-pc-windows-msvc",
                        "bin",
                    ]
                } else {
                    &[
                        "npm",
                        "node_modules",
                        "@openai",
                        "codex",
                        "node_modules",
                        "@openai",
                        "codex-win32-x64",
                        "vendor",
                        "x86_64-pc-windows-msvc",
                        "bin",
                    ]
                },
                "codex.exe",
            ),
            ("codex", "PATH", &[], "codex.exe"),
            ("codex", "PATH", &[], "codex.cmd"),
            ("codex", "APPDATA", &["npm"], "codex.exe"),
            ("codex", "APPDATA", &["npm"], "codex.cmd"),
            ("codex", "LOCALAPPDATA", &["Programs"], "codex.exe"),
            ("codex", "USERPROFILE", &[".cargo", "bin"], "codex.exe"),
            ("codex", "USERPROFILE", &["scoop", "shims"], "codex.exe"),
            ("claude", "USERPROFILE", &[".local", "bin"], "claude.exe"),
            ("claude", "USERPROFILE", &[".local", "bin"], "claude.cmd"),
            ("claude", "APPDATA", &["npm"], "claude.cmd"),
            ("claude", "PATH", &[], "claude.exe"),
            ("omp", "LOCALAPPDATA", &["omp"], "omp.exe"),
            ("omp", "USERPROFILE", &[".local", "bin"], "omp.exe"),
            ("omp", "USERPROFILE", &[".local", "bin"], "omp.cmd"),
            ("omp", "APPDATA", &["npm"], "omp.cmd"),
            ("omp", "PATH", &[], "omp.exe"),
            ("kimi", "USERPROFILE", &[".kimi-code", "bin"], "kimi.exe"),
            ("kimi", "USERPROFILE", &[".local", "bin"], "kimi.exe"),
            ("kimi", "LOCALAPPDATA", &["Programs"], "kimi.exe"),
            ("kimi", "USERPROFILE", &["scoop", "shims"], "kimi.exe"),
            ("kimi", "PATH", &[], "kimi.exe"),
            ("agy", "LOCALAPPDATA", &["agy", "bin"], "agy.exe"),
            ("agy", "LOCALAPPDATA", &["Programs"], "agy.exe"),
            ("agy", "LOCALAPPDATA", &["Programs"], "agy.cmd"),
            ("agy", "APPDATA", &["npm"], "agy.cmd"),
            ("agy", "PATH", &[], "agy.exe"),
            ("doubao", "LOCALAPPDATA", &["doubao_cli", "app", "current"], "doubao.exe"),
            ("doubao", "LOCALAPPDATA", &["Programs"], "doubao.exe"),
            ("doubao", "USERPROFILE", &[".local", "bin"], "doubao.exe"),
            ("doubao", "PATH", &[], "doubao.exe"),
        ];
        for (engine, base, folder, file) in cases {
            let fake = FakeHost::new();
            let executable = fake.place(base, folder, file);
            let dir = tempfile::tempdir().unwrap();
            let root = update_store::resolve_real_root(dir.path()).unwrap();
            let (owner, client) = (Token::random().unwrap(), Token::random().unwrap());
            let profile = default_profile(&root, &owner, &client, &fake.host).unwrap();
            let profiles = profile["profiles"].as_object().unwrap();
            assert_eq!(profiles.len(), 2, "{engine} in {base} {folder:?} {file}");
            let entry = profiles
                .get(*engine)
                .unwrap_or_else(|| panic!("{engine} in {base} {folder:?} {file} was not detected"));
            assert_eq!(
                Path::new(entry["executable"].as_str().unwrap()),
                executable.as_path(),
                "{engine} in {base} {folder:?} {file}"
            );
        }
    }

    #[test]
    fn a_program_outside_its_engines_own_folders_is_not_detected() {
        let cases: &[(&str, &str, &[&str], &str)] = &[
            ("codex", "USERPROFILE", &[".local", "bin"], "codex.exe"),
            ("claude", "LOCALAPPDATA", &["Programs"], "claude.exe"),
            ("omp", "USERPROFILE", &["scoop", "shims"], "omp.exe"),
            ("kimi", "APPDATA", &["npm"], "kimi.exe"),
            ("agy", "USERPROFILE", &[".local", "bin"], "agy.exe"),
            ("doubao", "APPDATA", &["npm"], "doubao.exe"),
        ];
        for (engine, base, folder, file) in cases {
            let fake = FakeHost::new();
            fake.place(base, folder, file);
            let dir = tempfile::tempdir().unwrap();
            let root = update_store::resolve_real_root(dir.path()).unwrap();
            let (owner, client) = (Token::random().unwrap(), Token::random().unwrap());
            let profile = default_profile(&root, &owner, &client, &fake.host).unwrap();
            let profiles = profile["profiles"].as_object().unwrap();
            assert_eq!(profiles.len(), 1, "{engine} in {base} {folder:?} {file}");
            assert!(profiles.contains_key("pwsh"));
        }
    }

    #[test]
    fn discovery_checks_file_metadata_in_priority_order() {
        let dir = tempfile::tempdir().unwrap();
        let (first, second) = (dir.path().join("first"), dir.path().join("second"));
        fs::create_dir_all(&first).unwrap();
        fs::create_dir_all(&second).unwrap();
        let dirs = [first.clone(), second.clone()];
        let files = ["codex.exe", "codex.cmd"];
        assert_eq!(find_executable(&dirs, &files), None);
        // A directory named like the program is not a program.
        fs::create_dir(first.join("codex.exe")).unwrap();
        assert_eq!(find_executable(&dirs, &files), None);
        // The earlier folder wins; within one folder the `.exe` wins over the `.cmd` shim.
        fs::write(second.join("codex.cmd"), b"").unwrap();
        assert_eq!(find_executable(&dirs, &files), Some(second.join("codex.cmd")));
        fs::remove_dir(first.join("codex.exe")).unwrap();
        fs::write(first.join("codex.cmd"), b"").unwrap();
        assert_eq!(find_executable(&dirs, &files), Some(first.join("codex.cmd")));
        fs::write(first.join("codex.exe"), b"").unwrap();
        assert_eq!(find_executable(&dirs, &files), Some(first.join("codex.exe")));
        // Relative folders are never searched.
        assert_eq!(find_executable(&[PathBuf::from("relative")], &files), None);
    }

    #[test]
    fn codex_prefers_npm_vendor_exe_over_cmd_shim_on_path() {
        let mut fake = FakeHost::new();
        let shim = fake.place("APPDATA", &["npm"], "codex.cmd");
        let (native_vendor, foreign_vendor): (&[&str], &[&str]) = if cfg!(target_arch = "aarch64")
        {
            (
                &[
                    "npm",
                    "node_modules",
                    "@openai",
                    "codex",
                    "node_modules",
                    "@openai",
                    "codex-win32-arm64",
                    "vendor",
                    "aarch64-pc-windows-msvc",
                    "bin",
                ],
                &[
                    "npm",
                    "node_modules",
                    "@openai",
                    "codex",
                    "node_modules",
                    "@openai",
                    "codex-win32-x64",
                    "vendor",
                    "x86_64-pc-windows-msvc",
                    "bin",
                ],
            )
        } else {
            (
                &[
                    "npm",
                    "node_modules",
                    "@openai",
                    "codex",
                    "node_modules",
                    "@openai",
                    "codex-win32-x64",
                    "vendor",
                    "x86_64-pc-windows-msvc",
                    "bin",
                ],
                &[
                    "npm",
                    "node_modules",
                    "@openai",
                    "codex",
                    "node_modules",
                    "@openai",
                    "codex-win32-arm64",
                    "vendor",
                    "aarch64-pc-windows-msvc",
                    "bin",
                ],
            )
        };
        // A foreign-architecture vendor binary must NOT shadow `PATH`.
        fake.place("APPDATA", foreign_vendor, "codex.exe");
        fake.host.path.insert(0, shim.parent().unwrap().to_path_buf());
        let (_dir0, _root0, profile0) = first_run(&fake.host);
        assert_eq!(
            Path::new(profile0["profiles"]["codex"]["executable"].as_str().unwrap()),
            shim.as_path()
        );
        // Once the matching host-architecture vendor `.exe` exists, it wins over `codex.cmd`.
        let native = fake.place("APPDATA", native_vendor, "codex.exe");
        let (_dir, _root, profile) = first_run(&fake.host);
        assert_eq!(
            Path::new(profile["profiles"]["codex"]["executable"].as_str().unwrap()),
            native.as_path()
        );
    }

    #[test]
    fn an_existing_profile_is_never_rewritten_even_when_engines_are_installed() {
        let fake = FakeHost::new();
        for file in ["codex.exe", "claude.cmd", "kimi.exe", "doubao.exe"] {
            fake.place("PATH", &[], file);
        }
        let dir = tempfile::tempdir().unwrap();
        let root = update_store::resolve_real_root(dir.path()).unwrap();
        let cfg = config(&root);
        fs::create_dir(cfg.profile.parent().unwrap()).unwrap();
        let text = r#"{"v":1,"actor":"operator","token":"synthetic-token-0001","clients":[{"actor":"parent","token":"synthetic-client-0002"}],"profiles":{"mine":{"engine":"codex","enabled":true,"executable":"C:/tools/codex.exe","cwd":"C:/work","home":"C:/home"}}}"#;
        fs::write(&cfg.profile, text).unwrap();

        assert_eq!(
            ensure_with(&cfg, &fake.host).unwrap().as_str(),
            "synthetic-token-0001"
        );
        assert_eq!(fs::read_to_string(&cfg.profile).unwrap(), text);
        assert!(
            !root.join("engine-home").exists(),
            "no engine home is prepared for an existing profile"
        );
        assert!(
            !root.join("workspace").exists(),
            "the existing profile alone decides the engines"
        );
    }
}
