//! What a path is, by role rather than by an ancestor's name, and the file
//! system facts about it. Only `fact` and `folder` touch the disk, and only to
//! read. An unanswered question becomes a `problem`, which is never approved.
use super::scan;
use crate::contract::digest;
use serde_json::{json, Value};
use std::{
    fs,
    io::{ErrorKind, Read},
    os::windows::{
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::{Component, Path, PathBuf},
};
use windows::Win32::{
    Foundation::HANDLE,
    Storage::FileSystem::{GetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION},
};

const REPARSE: u32 = 0x400;
const BACKUP_SEMANTICS: u32 = 0x0200_0000;
const MAX_TREE: usize = 50_000;
const SCRIPT: u64 = 64 * 1024;

const ENGINE_HOMES: &[&str] = &[
    ".gemini",
    ".claude",
    ".claude-code",
    ".codex",
    ".kimi",
    ".kimi-code",
    ".doubao",
    ".qwen",
    ".iflow",
    ".monica",
    ".cursor",
    ".windsurf",
    ".codebuff",
    ".omp",
    ".agents",
    ".agy",
];
const ENGINE_STATE: &[&str] = &[
    "logs",
    "log",
    "queue",
    "queues",
    "cache",
    "tmp",
    "history",
    "telemetry",
];
const ENGINE_CONFIG: &[&str] = &[
    "settings.json",
    "settings.local.json",
    "auth.json",
    "mcp.json",
    "mcp_settings.json",
    "permissions.json",
    "keybindings.json",
    "config.json",
    "config.toml",
    "state.json",
    "jobs.json",
    "trust.json",
];
const CREDENTIALS: &[&str] = &[
    ".env",
    ".npmrc",
    ".netrc",
    "_netrc",
    ".pypirc",
    ".git-credentials",
    "credentials",
    "credentials.json",
    ".credentials.json",
    "secrets.json",
    "known_hosts",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "approval_reviewer_secret.json",
    "routing_critic_secret.json",
];
const CREDENTIAL_SUFFIXES: &[&str] = &[
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    ".kdbx",
    ".ppk",
    ".keystore",
    ".jks",
];
const CREDENTIAL_DIRS: &[&str] = &[".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker"];
const HUB_DATA: &[&str] = &[
    "hub_state.db",
    "wait_inbox.db",
    "account_usage.db",
    "runtime.db",
    "hub.sqlite",
    "hub.db",
    "hub.lock",
    "agent_profiles.json",
    "engine_accounts.json",
    "profiles.json",
    ".runtime_mcp_configs",
];

#[derive(Default)]
pub struct Roots {
    pub cwd: String,
    pub extra: Vec<String>,
    /// Folders an engine owns for its scratch files.
    pub private: Vec<String>,
    /// The Hub's own data.
    pub forbidden: Vec<String>,
}
impl Roots {
    pub fn of(context: &Value) -> Self {
        let list = |name: &str| {
            context[name]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|v| v.as_str())
                .filter(|v| !v.trim().is_empty())
                .map(Into::into)
                .collect()
        };
        Self {
            cwd: context["cwd"].as_str().unwrap_or_default().into(),
            extra: list("extra_roots"),
            private: list("engine_private"),
            forbidden: list("forbidden"),
        }
    }
    fn workspace(&self) -> impl Iterator<Item = &String> {
        std::iter::once(&self.cwd)
            .chain(&self.extra)
            .filter(|r| !r.is_empty())
    }
}

/// A key to compare two spellings of one path, never a path to open.
pub fn key(path: &str) -> String {
    let text = path.trim_matches('"').replace('\\', "/");
    let lead = if text.starts_with("//") { "//" } else { "" };
    let mut out = String::from(lead);
    for c in text[lead.len()..].chars() {
        if c != '/' || !out.ends_with('/') {
            out.push(c);
        }
    }
    let out = out.to_lowercase();
    match out.strip_suffix('/') {
        Some(body) if !body.is_empty() && !body.ends_with('/') => body.into(),
        _ => out,
    }
}
pub fn under(path: &str, root: &str) -> bool {
    let (path, root) = (key(path), key(root));
    !root.is_empty()
        && path
            .strip_prefix(&root)
            .is_some_and(|rest| rest.is_empty() || rest.starts_with('/') || root.ends_with('/'))
}
pub fn absolute(path: &str) -> bool {
    let b = path.as_bytes();
    b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && matches!(b[2], b'/' | b'\\')
}

/// `credential`, `hub_data`, `engine_config`, `engine_state`, `vcs`,
/// `engine_code`, `engine_scratch` or `work`.
pub fn classify(path: &str, roots: &Roots) -> &'static str {
    let key = key(path);
    let parts: Vec<&str> = key.split('/').filter(|s| !s.is_empty()).collect();
    // `name::$DATA` and `name.` open `name`.
    let Some(leaf) = parts.last().map(|leaf| {
        let from = usize::from(leaf.as_bytes().get(1) == Some(&b':')) * 2;
        let end = leaf[from..].find(':').map_or(leaf.len(), |at| from + at);
        leaf[..end].trim_end_matches(['.', ' '])
    }) else {
        return "work";
    };
    let stem = |name: &str| {
        leaf == name
            || leaf
                .strip_prefix(name)
                .is_some_and(|rest| rest.starts_with('.'))
    };
    if CREDENTIALS.contains(&leaf)
        || [
            ".env",
            "approval_reviewer_secret.json",
            "routing_critic_secret.json",
        ]
        .iter()
        .any(|n| stem(n))
        || CREDENTIAL_SUFFIXES.iter().any(|s| leaf.ends_with(s))
        || parts.iter().any(|p| CREDENTIAL_DIRS.contains(p))
    {
        return "credential";
    }
    if HUB_DATA.iter().any(|name| {
        leaf == *name
            || [name.to_string() + "-wal", name.to_string() + "-shm"].contains(&leaf.into())
    }) || parts.contains(&".runtime_mcp_configs")
        || roots.forbidden.iter().any(|root| under(path, root))
    {
        return "hub_data";
    }
    let vcs = leaf == ".gitmodules" || parts.contains(&".git");
    let home = parts.iter().position(|p| ENGINE_HOMES.contains(p));
    let private = roots.private.iter().any(|root| under(path, root));
    if home.is_none() && !private {
        return if vcs { "vcs" } else { "work" };
    }
    let inside = home.map_or(&[][..], |at| &parts[at + 1..]);
    if ENGINE_CONFIG.contains(&leaf) {
        return "engine_config";
    }
    if parts.contains(&".system_generated")
        || inside.first().is_some_and(|p| ENGINE_STATE.contains(p))
    {
        return "engine_state";
    }
    if vcs {
        return "vcs";
    }
    let tail = if home.is_some() { inside } else { &parts[..] };
    if let Some(at) = tail.iter().position(|p| *p == "brain") {
        return if tail.get(at + 2) == Some(&"scratch") {
            "engine_scratch"
        } else {
            "engine_state"
        };
    }
    if !inside.is_empty() {
        "engine_code"
    } else if private {
        "engine_scratch"
    } else {
        "work"
    }
}

/// The stronger protection of a path's drawn and resolved spellings.
pub fn strictest(a: &'static str, b: &'static str) -> &'static str {
    const ORDER: &[&str] = &[
        "work",
        "engine_scratch",
        "engine_code",
        "vcs",
        "engine_state",
        "engine_config",
        "hub_data",
        "credential",
    ];
    let rank = |name| ORDER.iter().position(|o| *o == name);
    if rank(a) >= rank(b) {
        a
    } else {
        b
    }
}

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Cell {
    /// Never reviewed, whatever a principle or a model says.
    Never,
    Model,
    /// Needs a principle of the parent.
    Parent,
    /// An ordinary file: its scope decides.
    Scope,
}
pub fn matrix(asset: &str, direction: &str) -> Cell {
    let changes = !matches!(direction, "read" | "exec" | "network");
    match asset {
        "work" => Cell::Scope,
        "engine_scratch" => Cell::Model,
        "engine_code" if changes => Cell::Parent,
        "vcs" if changes => Cell::Never,
        "engine_code" | "vcs" => Cell::Model,
        _ => Cell::Never,
    }
}
/// Classes that no direction may touch.
pub fn sealed(asset: &str) -> bool {
    matches!(
        asset,
        "credential" | "engine_config" | "engine_state" | "hub_data"
    )
}

fn glob_matches_suffix(pat: &str, suffix: &str) -> bool {
    pat.char_indices()
        .map(|(i, _)| &pat[i..])
        .chain(std::iter::once(""))
        .any(|tail| scan::glob(tail, suffix))
}

/// True if a single path segment (possibly containing `*`/`?`) can match a
/// credential, hub database, VCS folder or engine home/config entry.
pub fn glob_matches_protected(part: &str) -> bool {
    let low = part.to_lowercase();
    if low.starts_with('.') {
        return true;
    }
    const EXTRA: &[&str] = &[
        ".env.local",
        ".env.prod",
        ".env.dev",
        ".env.staging",
        ".env.test",
        "approval_reviewer_secret.json.bak",
        "routing_critic_secret.json.bak",
        ".git",
        ".gitmodules",
    ];
    let exact = CREDENTIALS
        .iter()
        .chain(HUB_DATA)
        .chain(CREDENTIAL_DIRS)
        .chain(ENGINE_HOMES)
        .chain(ENGINE_CONFIG)
        .chain(EXTRA)
        .any(|name| scan::glob(&low, name));
    if exact {
        return true;
    }
    if HUB_DATA.iter().any(|name| {
        scan::glob(&low, &format!("{name}-wal")) || scan::glob(&low, &format!("{name}-shm"))
    }) {
        return true;
    }
    CREDENTIAL_SUFFIXES
        .iter()
        .any(|suffix| glob_matches_suffix(&low, suffix))
}

/// Why this spelling is not a plain path inside a volume.
fn spelling(raw: &str) -> Option<&'static str> {
    let device = |name: &str| {
        let stem = name.split('.').next().unwrap_or_default().to_lowercase();
        matches!(
            stem.as_str(),
            "con" | "prn" | "aux" | "nul" | "conin$" | "conout$"
        ) || ["com", "lpt"].iter().any(|p| {
            stem.strip_prefix(p).is_some_and(|n| {
                n.chars().count() == 1 && n.contains(|c| "0123456789¹²³".contains(c))
            })
        })
    };
    let text = raw.replace('\\', "/");
    let tail = if absolute(raw) { &text[2..] } else { &text };
    if text.is_empty() || text.chars().count() > 4000 || text.contains(char::is_control) {
        return Some("the path is not readable text");
    }
    if text.starts_with("//") {
        return Some("a network or device path");
    }
    if tail.contains(':') {
        return Some("an alternate stream or drive-relative path");
    }
    if text.starts_with('/') || text.starts_with('~') {
        return Some("a path relative to a root or home folder");
    }
    if tail.contains(['<', '>', '"', '|', '?', '*', '[', ']', '{', '}']) {
        return Some("a wildcard or an invalid file name");
    }
    for name in tail.split('/').filter(|n| !n.is_empty() && *n != ".") {
        if name == ".." {
            return Some("a parent traversal");
        }
        if name.ends_with([' ', '.']) || device(name) {
            return Some("a device name or a trailing space or dot");
        }
    }
    None
}

/// A volume root or a folder of the operating system.
pub fn system(path: &str) -> bool {
    let key = key(path);
    let mut parts = key.split('/').filter(|p| !p.is_empty()).skip(1);
    match parts.next() {
        None => true, // the root of a volume
        Some(top) => matches!(
            top,
            "windows"
                | "program files"
                | "program files (x86)"
                | "programdata"
                | "$recycle.bin"
                | "system volume information"
        ),
    }
}

struct Place {
    real: PathBuf,
    /// The deepest drawn prefix that is a link, junction or mount point.
    link: Option<PathBuf>,
    kind: Option<fs::Metadata>,
    /// How many trailing names do not exist yet.
    missing: usize,
}
/// Resolve the existing prefix strictly and keep the missing tail as written.
fn resolve(path: &Path) -> Result<Place, &'static str> {
    let mut missing = vec![];
    let mut real = None;
    let mut link = None;
    let mut kind = None;
    for entry in path.ancestors() {
        match fs::symlink_metadata(entry) {
            Ok(info) => {
                if info.file_attributes() & REPARSE != 0 && link.is_none() {
                    link = Some(entry.to_path_buf());
                }
                if real.is_none() {
                    let found =
                        fs::canonicalize(entry).map_err(|_| "the path cannot be resolved")?;
                    let info = fs::metadata(&found).map_err(|_| "the path cannot be read")?;
                    if !missing.is_empty() && !info.is_dir() {
                        return Err("a parent of the path is not a folder");
                    }
                    if missing.is_empty() {
                        kind = Some(info);
                    }
                    real = Some(found);
                }
            }
            Err(e) if matches!(e.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory) => {
                if real.is_none() {
                    missing.push(entry.file_name().ok_or("the volume does not exist")?);
                }
            }
            Err(_) => return Err("the path cannot be read"),
        }
    }
    let real = real.ok_or("the volume does not exist")?;
    let text = real.to_str().ok_or("the path is not readable text")?;
    let text = text.strip_prefix(r"\\?\").unwrap_or(text);
    if !absolute(text) {
        return Err("a network or device path");
    }
    let mut real = PathBuf::from(text);
    real.extend(missing.iter().rev());
    Ok(Place {
        real,
        link,
        kind,
        missing: missing.len(),
    })
}

fn hard_links(path: &Path) -> Option<u32> {
    let file = fs::OpenOptions::new()
        .access_mode(0)
        .custom_flags(BACKUP_SEMANTICS)
        .open(path)
        .ok()?;
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    // SAFETY: the handle is owned by `file` for the whole call and `info` is a
    // writable structure of the exact type the function fills.
    unsafe { GetFileInformationByHandle(HANDLE(file.as_raw_handle()), &mut info) }.ok()?;
    Some(info.nNumberOfLinks)
}

fn join(base: &str, value: &str) -> PathBuf {
    let whole = if absolute(value) {
        PathBuf::from(value.replace('/', "\\"))
    } else {
        Path::new(&base.replace('/', "\\")).join(value.replace('/', "\\"))
    };
    whole
        .components()
        .filter(|c| !matches!(c, Component::CurDir))
        .collect()
}

/// A root a session may work in: a real folder that is neither a volume, a
/// system folder, the user's home nor anything that holds it.
fn folder(root: &str) -> Option<PathBuf> {
    if !absolute(root) || spelling(root).is_some() {
        return None;
    }
    let place = resolve(&join(root, root)).ok()?;
    let real = place.real.to_str()?;
    let home = std::env::var("USERPROFILE").unwrap_or_default();
    let usable = place.kind?.is_dir()
        && !system(real)
        && !(absolute(&home) && under(&home, real))
        && !sealed(classify(real, &Roots::default()));
    usable.then_some(place.real)
}

pub struct Disk<'a> {
    roots: &'a Roots,
    // The drawn and the real spelling of every usable root.
    workspace: Vec<(String, String)>,
    pub complete: bool,
}
impl<'a> Disk<'a> {
    pub fn new(roots: &'a Roots) -> Self {
        let workspace: Vec<_> = roots
            .workspace()
            .filter_map(|r| Some((r.clone(), folder(r)?.to_str()?.to_owned())))
            .collect();
        let complete = !roots.cwd.is_empty() && workspace.len() == roots.workspace().count();
        Self {
            roots,
            workspace,
            complete,
        }
    }

    /// Everything the gate needs to know about one operand.
    pub fn fact(&self, value: &str, direction: &str, run_dir: &str) -> Value {
        let mut problem = spelling(value);
        let drawn = join(run_dir, value);
        let drawn = drawn.to_str().unwrap_or_default().to_owned();
        let mut asset = classify(&drawn, self.roots);
        let mut fact = json!({"value":value,"direction":direction,"path":drawn,"scope":"unknown"});
        if problem.is_none() && !absolute(&drawn) {
            problem = Some("no absolute working folder");
        }
        if problem.is_none() {
            match resolve(Path::new(&drawn)) {
                Err(why) => problem = Some(why),
                Ok(place) => {
                    let real = place.real.to_str().unwrap_or_default().to_owned();
                    asset = strictest(asset, classify(&real, self.roots));
                    let home = self
                        .workspace
                        .iter()
                        .enumerate()
                        .find(|(_, (_, root))| under(&real, root));
                    let scope = if system(&drawn) || system(&real) {
                        "system"
                    } else if let Some((at, _)) = home {
                        if at == 0 {
                            "workspace"
                        } else {
                            "extra_root"
                        }
                    } else if asset == "engine_scratch" {
                        "engine_private"
                    } else {
                        "outside"
                    };
                    let dir = place.kind.as_ref().is_some_and(|k| k.is_dir());
                    // A link that is, or leads to, the declared root is the root.
                    // Any other link could lead elsewhere between two checks.
                    let linked = place.link.as_ref().is_some_and(|link| {
                        let link = link.to_str().unwrap_or_default();
                        !home.is_some_and(|(_, (root, _))| under(root, link) && under(&drawn, root))
                    });
                    let changes = matches!(direction, "delete" | "stage");
                    if linked {
                        problem = Some("a link or junction on the path");
                    } else if scope == "system" {
                        problem = Some("a system folder");
                    } else if place.kind.is_some()
                        && !dir
                        && !sealed(asset)
                        && hard_links(&place.real) != Some(1)
                    {
                        problem = Some("a hard-linked or unreadable file");
                    } else if direction == "delete"
                        && self.workspace.iter().any(|(_, root)| under(root, &real))
                    {
                        problem = Some("the session's own root");
                    } else if dir && changes {
                        fact["tree"] = json!(self.tree(&place.real));
                    }
                    fact["exists"] = json!(place.kind.is_some());
                    fact["dir"] = json!(dir);
                    fact["parent"] = json!(place.missing < 2);
                    fact["scope"] = json!(scope);
                    fact["real"] = json!(real);
                }
            }
        }
        fact["asset"] = json!(asset);
        fact["problem"] = json!(problem);
        fact
    }

    /// Check entries matching a single-level read glob inside `folder` on disk:
    /// catches sealed/VCS files (such as `.env.<any>` on PowerShell), links,
    /// hard-linked files, unreadable folders, and (when `!pure_read_scripts`)
    /// matching scripts that may flow into an interpreter.
    pub fn glob_scan(
        &self,
        folder: &str,
        pattern: &str,
        run_dir: &str,
        include_scripts: bool,
    ) -> (Option<&'static str>, Option<&'static str>, Vec<Value>) {
        let drawn = join(run_dir, folder);
        let Ok(place) = resolve(&drawn) else {
            return (None, None, vec![]);
        };
        if !place.kind.as_ref().is_some_and(|k| k.is_dir()) {
            return (None, None, vec![]);
        }
        let entries = match fs::read_dir(&place.real) {
            Ok(entries) => entries,
            Err(e) if e.kind() == ErrorKind::NotFound => return (None, None, vec![]),
            Err(_) => return (None, Some("the glob folder could not be read"), vec![]),
        };
        let pat_low = pattern.to_lowercase();
        let mut seen = 0usize;
        let mut scripts = vec![];
        for entry in entries {
            seen += 1;
            if seen > MAX_TREE {
                return (None, Some("the glob folder is too large to check"), vec![]);
            }
            let Ok(entry) = entry else {
                return (None, Some("a glob entry could not be read"), vec![]);
            };
            let name = entry.file_name();
            let Some(name) = name.to_str() else {
                return (None, Some("a glob entry is not readable text"), vec![]);
            };
            if !scan::glob(&pat_low, &name.to_lowercase()) {
                continue;
            }
            let path = entry.path();
            let path_str = path.to_str().unwrap_or_default();
            let asset = classify(path_str, self.roots);
            if sealed(asset) || asset == "vcs" {
                return (Some("protected"), None, vec![]);
            }
            let Ok(info) = fs::symlink_metadata(&path) else {
                return (None, Some("a glob entry could not be read"), vec![]);
            };
            if info.file_attributes() & REPARSE != 0 {
                return (None, Some("a glob matched a link or junction"), vec![]);
            }
            if !info.is_dir() && hard_links(&path) != Some(1) {
                return (None, Some("a glob matched a hard-linked file"), vec![]);
            }
            if include_scripts && !info.is_dir() && super::command::is_script(name) {
                if scripts.len() >= 32 {
                    return (None, Some("too many scripts matched a glob"), vec![]);
                }
                let fact = self.fact(path_str, "read", run_dir);
                if let Some(found) = self.script(&fact) {
                    scripts.push(found);
                }
            }
        }
        (None, None, scripts)
    }

    /// The start of a script, for the reviewer and for the credential scan.
    pub fn script(&self, fact: &Value) -> Option<Value> {
        let real = fact["real"].as_str().filter(|_| {
            fact["problem"].is_null() && fact["exists"] == true && fact["dir"] == false
        })?;
        let mut bytes = vec![];
        fs::File::open(real)
            .ok()?
            .take(SCRIPT + 1)
            .read_to_end(&mut bytes)
            .ok()?;
        let truncated = bytes.len() as u64 > SCRIPT;
        bytes.truncate(SCRIPT as usize);
        let text = String::from_utf8_lossy(&bytes);
        let (calls, credentials) = scan::code(&text);
        Some(
            json!({"path":real,"digest":digest(&bytes),"truncated":truncated,"calls":calls,
            "credentials":credentials,"injection":scan::injection(&text)||text.contains(scan::hidden),
            "preview":scan::cut(&scan::redact(&text), 2000)}),
        )
    }

    /// The strongest reason not to delete or stage this folder, if any.
    fn tree(&self, top: &Path) -> Option<&'static str> {
        let mut pending = vec![top.to_path_buf()];
        let mut seen = 0;
        let mut found = None;
        while let Some(dir) = pending.pop() {
            let Ok(entries) = fs::read_dir(dir) else {
                found = Some("boundary");
                continue;
            };
            for entry in entries {
                seen += 1;
                if seen > MAX_TREE {
                    return Some("boundary");
                }
                let info = entry.and_then(|e| Ok((e.path(), e.metadata()?)));
                let Ok((path, info)) = info else {
                    found = Some("boundary");
                    continue;
                };
                let asset = classify(path.to_str().unwrap_or_default(), self.roots);
                if sealed(asset) || asset == "vcs" {
                    return Some("protected");
                }
                if info.file_attributes() & REPARSE != 0 {
                    found = Some("boundary");
                } else if info.is_dir() {
                    pending.push(path);
                } else if hard_links(&path) != Some(1) {
                    found = Some("boundary");
                } else if asset == "engine_code" {
                    found = found.or(Some("engine_code"));
                }
            }
        }
        found
    }
}
