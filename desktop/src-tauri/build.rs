fn main() {
    // With `+crt-static` the whole C runtime is linked in. Tauri's own switch keeps a dynamic UCRT.
    let static_crt = std::env::var("CARGO_CFG_TARGET_FEATURE")
        .is_ok_and(|features| features.split(',').any(|feature| feature == "crt-static"));
    let mut windows = tauri_build::WindowsAttributes::new();
    if static_crt {
        windows = windows.static_vc_runtime(false);
    }
    if std::env::var_os("CARGO_FEATURE_PORTABLE").is_some() {
        use_portable_config();
        embed_portable_resources();
    }
    // App commands get an ACL manifest, so only windows/origins granted in capabilities/ may call
    // them: the bundled splash page, never the hub console loaded from http://127.0.0.1.
    tauri_build::try_build(
        tauri_build::Attributes::new()
            .windows_attributes(windows)
            .app_manifest(tauri_build::AppManifest::new().commands(&[
                "splash_state",
                "retry_hub",
                "splash_surface_ready",
                "retry_webview",
                "open_logs",
            ])),
    )
    .expect("failed to run tauri-build");
}

/// The portable edition differs from the other one in its identity too: data folder, single instance,
/// toasts and title. `tauri build --config` passes that file in `TAURI_CONFIG`; a plain `cargo build`
/// gets it here, for tauri-build as well as for `generate_context!`.
fn use_portable_config() {
    const FILE: &str = "tauri.portable.conf.json";
    const IDENTIFIER: &str = "local.mcp-agent-hub.rust-portable";
    println!("cargo:rerun-if-changed={FILE}");
    let config = std::env::var("TAURI_CONFIG").unwrap_or_else(|_| {
        // One line, as a build script passes it on. No JSON string holds a line break.
        let text = std::fs::read_to_string(FILE).unwrap();
        text.lines().map(str::trim).collect()
    });
    assert!(config.contains(IDENTIFIER), "a portable build needs {FILE}, not another --config");
    std::env::set_var("TAURI_CONFIG", &config);
    println!("cargo:rustc-env=TAURI_CONFIG={config}");
}

/// The only executable the package may carry. A build that has no real hub must fail here.
const HUB_EXE: &str = "terminal-core/target/release/hub.exe";
const HUB_EXE_ENV: &str = "HUB_DESKTOP_HUB_EXE";

fn embed_portable_resources() {
    use sha2::{Digest, Sha256};
    use std::{collections::BTreeMap, fs, path::Path};
    let repo = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let manifest = repo.join("desktop/portable/payload.txt");
    println!("cargo:rerun-if-changed={}", manifest.display());
    println!("cargo:rerun-if-env-changed={HUB_EXE_ENV}");
    let mut files = BTreeMap::new();
    for name in fs::read_to_string(manifest).unwrap().lines().filter(|s| !s.is_empty()) {
        assert!(!name.contains("..") && !name.contains(':') && !name.contains('\\'), "invalid portable payload path");
        assert!(name == HUB_EXE || !is_runtime_or_binary(name), "portable payload may not carry {name}");
        let (target, path) = if name == HUB_EXE {
            let explicit = std::env::var_os(HUB_EXE_ENV).map(std::path::PathBuf::from);
            assert!(explicit.as_ref().is_none_or(|path| path.is_absolute()), "{HUB_EXE_ENV} must be an absolute path");
            ("hub.exe", explicit.unwrap_or_else(|| repo.join(name)))
        } else {
            (name.strip_prefix("desktop/portable/").unwrap_or(name), repo.join(name))
        };
        assert!(
            !path.is_symlink() && path.is_file(),
            "portable payload input must be a regular file: {}",
            path.display()
        );
        assert!(files.insert(target.to_string(), path).is_none(), "duplicate portable payload");
    }
    assert!(files.contains_key("hub.exe"), "portable payload must list {HUB_EXE}");
    let out = std::path::PathBuf::from(std::env::var_os("OUT_DIR").unwrap());
    let mut digest = Sha256::new();
    let mut hub_sha256 = String::new();
    let mut source = String::from("pub const FILES: &[(&str, &[u8])] = &[\n");
    for (index, (name, path)) in files.into_iter().enumerate() {
        let path = path.canonicalize().expect("missing portable resource");
        println!("cargo:rerun-if-changed={}", path.display());
        let bytes = fs::read(&path).unwrap();
        if name == "hub.exe" {
            assert!(is_x64_pe(&bytes), "hub.exe is not a Windows x64 executable: {}", path.display());
            hub_sha256 = format!("{:x}", Sha256::digest(&bytes));
        }
        digest.update(name.as_bytes());
        digest.update((bytes.len() as u64).to_le_bytes());
        digest.update(&bytes);
        // Embed the bytes hashed here: a source rebuilt before rustc reads it must not slip in.
        let copy = out.join(format!("payload-{index}"));
        fs::write(&copy, &bytes).unwrap();
        source.push_str(&format!("({name:?}, include_bytes!({copy:?})),\n"));
    }
    source.push_str(&format!(
        "];\npub const PAYLOAD_ID: &str = \"{:x}\";\n#[cfg(test)]\npub const HUB_SHA256: &str = \"{hub_sha256}\";\n",
        digest.finalize()
    ));
    fs::write(out.join("portable_resources.rs"), source).unwrap();
}

/// Python, its bootstrap and any second binary are never part of the Rust package.
fn is_runtime_or_binary(name: &str) -> bool {
    let name = name.to_ascii_lowercase();
    [".py", ".pyd", ".pyc", ".whl", ".exe", ".dll", ".ps1", ".cmd", ".bat", ".lock"]
        .iter()
        .any(|suffix| name.ends_with(suffix))
        || name.split('/').any(|part| matches!(part, "venv" | ".venv" | "site-packages" | "runtime.json"))
}

fn is_x64_pe(bytes: &[u8]) -> bool {
    let Some(offset) = bytes.get(0x3c..0x40).map(|b| u32::from_le_bytes(b.try_into().unwrap()) as usize) else {
        return false;
    };
    bytes.starts_with(b"MZ") && bytes.get(offset..offset + 6) == Some(&b"PE\0\0\x64\x86"[..])
}
