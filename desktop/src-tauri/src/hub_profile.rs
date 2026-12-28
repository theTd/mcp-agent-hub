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
    let private = config.profile.parent().ok_or("服务配置路径无效")?;
    let root = private.parent().ok_or("服务配置路径无效")?;
    for dir in [private, &config.data_dir] {
        update_store::ensure_dir(dir)?;
        restrict(dir)?;
    }
    if update_store::safe_metadata(&config.profile)?.is_none() {
        let (owner, client) = (Token::random()?, Token::random()?);
        // Written inside the restricted directory, so the file is private from its first byte.
        update_store::write_json(&config.profile, &default_profile(root, &owner, &client)?)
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

fn default_profile(root: &Path, owner: &Token, client: &Token) -> Result<Value, String> {
    let (cwd, home) = (
        root.join("workspace"),
        root.join("engine-home").join("pwsh"),
    );
    update_store::ensure_dir(&cwd)?;
    update_store::ensure_dir(&home)?;
    Ok(json!({
        "v": 1,
        "actor": DESKTOP_ACTOR,
        "token": owner.as_str(),
        "clients": [{"actor": CLIENT_ACTOR, "token": client.as_str()}],
        "profiles": {"pwsh": {
            "engine": "pwsh", "enabled": true, "executable": windows_powershell()?, "cwd": cwd, "home": home,
        }},
        "concurrency": {"default": 4, "max_queue": 100},
    }))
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
            json!({"default": 4, "max_queue": 100})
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
}
