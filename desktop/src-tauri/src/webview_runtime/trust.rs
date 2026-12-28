//! Only for the narrowly scoped machine WebView2 repair. Never execute a candidate to inspect it.
use std::fs::{File, OpenOptions};
use std::io::{Read, Seek, SeekFrom};
use std::mem::size_of;
use std::os::windows::{fs::MetadataExt, fs::OpenOptionsExt, io::AsRawHandle};
use std::path::Path;
use std::ptr::null_mut;

use windows_sys::Win32::{
    Foundation::{LocalFree, GENERIC_EXECUTE, GENERIC_READ},
    Security::{Authorization::*, Cryptography::*, WinTrust::*, *},
    Storage::FileSystem::*,
    System::SystemServices::{ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE},
};

use crate::update_store::wide_path;

/// Only SYSTEM, Administrators and the Windows Modules Installer can own or mutate these objects.
fn system_principal(sid: PSID) -> bool {
    let mut text = null_mut();
    // SAFETY: SID from the kernel object's security descriptor. LocalFree owns the conversion.
    unsafe {
        if sid.is_null() || ConvertSidToStringSidW(sid, &mut text) == 0 {
            return false;
        }
        let value = windows::core::PWSTR(text).to_string();
        LocalFree(text.cast());
        matches!(
            value.as_deref(),
            Ok("S-1-5-18"
                | "S-1-5-32-544"
                | "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464")
        )
    }
}

fn protected_acl(owner: PSID, acl: *mut ACL) -> bool {
    const READ_ONLY: u32 =
        FILE_GENERIC_READ | FILE_GENERIC_EXECUTE | GENERIC_READ | GENERIC_EXECUTE;
    // SAFETY: these pointers are borrowed from the same live OS descriptor until LocalFree.
    unsafe {
        if !system_principal(owner) || acl.is_null() || IsValidAcl(acl) == 0 {
            return false;
        }
        (0..(*acl).AceCount as u32).all(|i| {
            let mut ptr = null_mut();
            if GetAce(acl, i, &mut ptr) == 0 {
                return false;
            }
            let header = &*ptr.cast::<ACE_HEADER>();
            if u32::from(header.AceFlags) & INHERIT_ONLY_ACE != 0
                || u32::from(header.AceType) == ACCESS_DENIED_ACE_TYPE
            {
                return true;
            }
            if u32::from(header.AceType) != ACCESS_ALLOWED_ACE_TYPE {
                return false;
            }
            let ace = ptr.cast::<ACCESS_ALLOWED_ACE>();
            (*ace).Mask & !READ_ONLY == 0 || system_principal((&raw mut (*ace).SidStart).cast())
        })
    }
}

fn protected(file: &File) -> bool {
    let (mut owner, mut acl, mut descriptor) = (null_mut(), null_mut(), null_mut());
    // SAFETY: GetSecurityInfo allocates one descriptor containing both requested fields.
    unsafe {
        if GetSecurityInfo(
            file.as_raw_handle(),
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
            &mut owner,
            null_mut(),
            &mut acl,
            null_mut(),
            &mut descriptor,
        ) != 0
        {
            return false;
        }
        let ok = protected_acl(owner, acl);
        LocalFree(descriptor);
        ok
    }
}

/// Open parents first, without following links. Deny rename/delete until Wry has a controller.
/// Edge and WebView2 can share hard links; FILE_SHARE_READ pins the underlying binary for all names.
fn open_pinned(path: &Path, directory: bool) -> Result<File, &'static str> {
    let file = OpenOptions::new()
        .read(true)
        .share_mode(FILE_SHARE_READ)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS)
        .open(path)
        .map_err(|_| "open")?;
    let meta = file.metadata().map_err(|_| "metadata")?;
    if meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 || meta.is_dir() != directory {
        return Err("object type");
    }
    Ok(file)
}

pub(super) fn pin(path: &Path, directory: bool) -> Result<File, &'static str> {
    let file = open_pinned(path, directory)?;
    if !protected(&file) {
        return Err("permissions");
    }
    Ok(file)
}

fn x64(mut file: &File, dll: bool) -> std::io::Result<bool> {
    let mut dos = [0; 64];
    file.read_exact(&mut dos)?;
    file.seek(SeekFrom::Start(u32::from_le_bytes(dos[60..].try_into().unwrap()) as u64))?;
    let mut pe = [0; 26];
    file.read_exact(&mut pe)?;
    file.rewind()?;
    Ok(dos.starts_with(b"MZ")
        && pe.starts_with(b"PE\0\0\x64\x86")
        && pe[24..] == [0x0b, 0x02]
        && pe[22] & 2 != 0
        && (pe[23] & 0x20 != 0) == dll)
}

/// Check the actual signer of the verified file, not a countersigner, file property or local
/// certificate with a matching name. Edge uses Microsoft's application signing root.
fn microsoft_signer(data: &WINTRUST_DATA) -> bool {
    let policy = CERT_CHAIN_POLICY_PARA {
        cbSize: size_of::<CERT_CHAIN_POLICY_PARA>() as u32,
        dwFlags: MICROSOFT_ROOT_CERT_CHAIN_POLICY_CHECK_APPLICATION_ROOT_FLAG
            | MICROSOFT_ROOT_CERT_CHAIN_POLICY_DISABLE_FLIGHT_ROOT_FLAG,
        ..Default::default()
    };
    let mut status = CERT_CHAIN_POLICY_STATUS {
        cbSize: size_of::<CERT_CHAIN_POLICY_STATUS>() as u32,
        ..Default::default()
    };
    // SAFETY: provider, signer and chain are borrowed until WTD_STATEACTION_CLOSE below.
    unsafe {
        let provider = WTHelperProvDataFromStateData(data.hWVTStateData);
        if provider.is_null() {
            return false;
        }
        let signer = WTHelperGetProvSignerFromChain(provider, 0, 0, 0);
        if signer.is_null()
            || (*signer).pChainContext.is_null()
            || CertVerifyCertificateChainPolicy(
                CERT_CHAIN_POLICY_MICROSOFT_ROOT,
                (*signer).pChainContext,
                &policy,
                &mut status,
            ) == 0
            || status.dwError != 0
        {
            return false;
        }
        let leaf = WTHelperGetProvCertFromChain(signer, 0);
        if leaf.is_null() || (*leaf).pCert.is_null() {
            return false;
        }
        let mut org = [0; 128];
        let n = CertGetNameStringW(
            (*leaf).pCert,
            CERT_NAME_ATTR_TYPE,
            0,
            szOID_ORGANIZATION_NAME.cast(),
            org.as_mut_ptr(),
            org.len() as u32,
        );
        microsoft_organization(&org, n)
    }
}

fn microsoft_organization(buffer: &[u16], count: u32) -> bool {
    buffer
        .get(..count as usize)
        .and_then(|name| name.strip_suffix(&[0]))
        .is_some_and(|name| name.iter().copied().eq("Microsoft Corporation".encode_utf16()))
}

fn signed(path: &Path, file: &File) -> bool {
    let wide = wide_path(path);
    let mut info = WINTRUST_FILE_INFO {
        cbStruct: size_of::<WINTRUST_FILE_INFO>() as u32,
        pcwszFilePath: wide.as_ptr(),
        hFile: file.as_raw_handle(),
        ..Default::default()
    };
    let mut data = WINTRUST_DATA {
        cbStruct: size_of::<WINTRUST_DATA>() as u32,
        dwUIChoice: WTD_UI_NONE,
        dwUnionChoice: WTD_CHOICE_FILE,
        Anonymous: WINTRUST_DATA_0 { pFile: &mut info },
        dwStateAction: WTD_STATEACTION_VERIFY,
        dwProvFlags: WTD_CACHE_ONLY_URL_RETRIEVAL | WTD_DISABLE_MD2_MD4,
        ..Default::default()
    };
    let mut action = WINTRUST_ACTION_GENERIC_VERIFY_V2;
    // SAFETY: the file, wide path and file info outlive both calls, including failure cleanup.
    unsafe {
        let result = WinVerifyTrustEx(null_mut(), &mut action, &mut data);
        let ok = result == 0 && !data.hWVTStateData.is_null() && microsoft_signer(&data);
        data.dwStateAction = WTD_STATEACTION_CLOSE;
        WinVerifyTrustEx(null_mut(), &mut action, &mut data);
        ok
    }
}

pub(super) fn image(path: &Path, version: &str, dll: bool) -> Result<File, &'static str> {
    let file = pin(path, false)?;
    if !x64(&file, dll).unwrap_or(false) {
        return Err(if dll { "DLL architecture" } else { "EXE architecture" });
    }
    if !signed(path, &file) {
        return Err(if dll { "DLL signature" } else { "EXE signature" });
    }
    if !crate::windows_process::version_info(path).is_some_and(|v| v.file_version == version) {
        return Err(if dll { "DLL version" } else { "EXE version" });
    }
    Ok(file)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn signer_name_must_fit_and_include_the_terminator() {
        let org: Vec<_> = "Microsoft Corporation\0".encode_utf16().collect();
        assert!(microsoft_organization(&org, org.len() as u32));
        for count in [0, 1, 21, 23, 129, u32::MAX] {
            assert!(!microsoft_organization(&org, count));
        }
    }

    fn acl(sddl: &str) -> bool {
        let text = wide_path(Path::new(sddl));
        let (mut descriptor, mut owner, mut dacl) = (null_mut(), null_mut(), null_mut());
        let (mut present, mut defaulted) = (0, 0);
        // SAFETY: synthetic, in-memory Windows security descriptors only.
        unsafe {
            assert_ne!(
                ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    text.as_ptr(),
                    SDDL_REVISION_1,
                    &mut descriptor,
                    null_mut()
                ),
                0
            );
            assert_ne!(GetSecurityDescriptorOwner(descriptor, &mut owner, &mut defaulted), 0);
            assert_ne!(
                GetSecurityDescriptorDacl(descriptor, &mut present, &mut dacl, &mut defaulted),
                0
            );
            let ok = present != 0 && protected_acl(owner, dacl);
            LocalFree(descriptor);
            ok
        }
    }

    #[test]
    fn only_system_owned_read_only_installations_qualify() {
        assert!(acl("O:SYD:(A;;FA;;;BA)(A;;FRFX;;;BU)(A;IO;FA;;;CO)"));
        assert!(!acl("O:BUD:(A;;FA;;;BA)"));
        assert!(!acl("O:BAD:NO_ACCESS_CONTROL"));
        for right in ["FW", "WD", "WO", "DC", "SD", "GA", "GW"] {
            assert!(!acl(&format!("O:BAD:(A;;{right};;;BU)")), "{right}");
        }
    }

    #[test]
    fn verified_images_and_parent_names_stay_pinned_through_use() {
        let dir = tempfile::tempdir().unwrap();
        let folder = dir.path().join("version");
        fs::create_dir(&folder).unwrap();
        let path = folder.join("image.dll");
        let mut bytes = [0; 100];
        bytes[..2].copy_from_slice(b"MZ");
        bytes[60] = 64;
        bytes[64..70].copy_from_slice(b"PE\0\0\x64\x86");
        bytes[86..90].copy_from_slice(&[2, 0x20, 0x0b, 2]);
        fs::write(&path, bytes).unwrap();
        let parent = open_pinned(&folder, true).unwrap();
        assert!(fs::rename(&folder, dir.path().join("other")).is_err());
        let file = open_pinned(&path, false).unwrap();
        assert!(x64(&file, true).unwrap());
        assert!(!x64(&file, false).unwrap());
        assert!(!signed(&path, &file));
        assert!(File::options().write(true).open(&path).is_err());
        assert!(fs::rename(&path, folder.join("other")).is_err());
        drop((file, parent));
        bytes[68..70].copy_from_slice(&[0x4c, 1]);
        fs::write(&path, bytes).unwrap();
        assert!(!x64(&File::open(path).unwrap(), true).unwrap());
    }
}
