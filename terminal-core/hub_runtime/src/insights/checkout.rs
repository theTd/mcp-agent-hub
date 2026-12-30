//! Owner-initiated only, for an already authorized, trusted local checkout.
//! No PATH lookup, cmd shim, inherited Git options, global config or pager.
use super::{hidden, json, redact, Value};
use std::{
    fs::{File, OpenOptions},
    io::Read,
    os::windows::{
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
        process::CommandExt,
    },
    path::{Component, Path, PathBuf, Prefix},
    process::{Command, Stdio},
    time::{Duration, Instant},
};
use windows::Win32::{
    Foundation::{HANDLE, WAIT_OBJECT_0},
    Storage::FileSystem::{
        GetDriveTypeW, GetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION,
        FILE_ATTRIBUTE_REPARSE_POINT, FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT,
    },
    System::Threading::{WaitForSingleObject, CREATE_NO_WINDOW},
};

fn command() -> Option<Command> {
    let exe = [
        r"C:\Program Files\Git\ucrt64\bin\git.exe",
        r"C:\Program Files\Git\mingw64\bin\git.exe",
    ]
    .into_iter()
    .map(Path::new)
    .find(|p| p.is_file())?;
    let bin = exe.parent()?;
    let mut c = Command::new(exe);
    c.creation_flags(CREATE_NO_WINDOW.0)
        .current_dir(bin)
        .env_clear()
        .env("SystemRoot", r"C:\Windows")
        .env("PATH", bin)
        .env("HOME", bin)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", "NUL")
        .env("GIT_ATTR_NOSYSTEM", "1")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_ALLOW_PROTOCOL", "")
        .env("GIT_NO_LAZY_FETCH", "1")
        .env("GIT_OPTIONAL_LOCKS", "0")
        .args([
            "--no-pager",
            "--no-optional-locks",
            "--no-lazy-fetch",
            "--no-replace-objects",
            "-c",
            "core.fsmonitor=false",
            // Git for Windows' directory cache cannot stat the NUL excludes file.
            "-c",
            "core.fscache=false",
            "-c",
            "core.protectNTFS=true",
            "-c",
            "core.hooksPath=NUL",
            "-c",
            "core.untrackedCache=false",
            "-c",
            "core.attributesFile=NUL",
            "-c",
            "core.excludesFile=NUL",
        ])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .stdout(Stdio::piped());
    Some(c)
}

// One deadline for all probes. Drain concurrently so a full pipe cannot
// deadlock the child, and drop the pipe as soon as its bound is exceeded.
fn run(cmd: &mut Command, until: Instant, cap: u64) -> Option<String> {
    until.checked_duration_since(Instant::now())?;
    let mut child = cmd.spawn().ok()?;
    let pipe = child.stdout.take()?;
    let read = std::thread::Builder::new().spawn(move || {
        let mut out = String::new();
        pipe.take(cap + 1).read_to_string(&mut out).ok()?;
        (out.len() as u64 <= cap).then_some(out)
    });
    let ms = until.saturating_duration_since(Instant::now()).as_millis() as u32;
    // SAFETY: child owns this handle until after the wait.
    if read.is_err()
        || unsafe { WaitForSingleObject(HANDLE(child.as_raw_handle()), ms) } != WAIT_OBJECT_0
    {
        let _ = child.kill();
    }
    let success = child.wait().ok()?.success();
    let text = read.ok()?.join().ok()??;
    (success && Instant::now() < until).then_some(text)
}

// Pin the local config during the query. Never follow includes, reparse
// points or hard-linked control files. Only Git parses the configuration.
fn control(path: &Path) -> Option<File> {
    let f = OpenOptions::new()
        .read(true)
        .share_mode(1)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
        .open(path)
        .ok()?;
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    // SAFETY: f owns the handle for the duration of this call.
    unsafe { GetFileInformationByHandle(HANDLE(f.as_raw_handle()), &mut info) }.ok()?;
    (info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT.0 == 0 && info.nNumberOfLinks == 1)
        .then_some(f)
}

// Pin each directory before descending. A junction must not be followed even
// when its target looks identical after folding case.
fn pin_dir(path: &Path, pins: &mut Vec<File>) -> Option<()> {
    let dir = OpenOptions::new()
        .read(true)
        .share_mode(3) // read/write, no rename or deletion
        .custom_flags((FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT).0)
        .open(path)
        .ok()?;
    let meta = dir.metadata().ok()?;
    if !meta.is_dir() || meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT.0 != 0 {
        return None;
    }
    pins.push(dir);
    Some(())
}

pub(crate) fn local(path: &Path, pins: &mut Vec<File>) -> Option<PathBuf> {
    let mut parts = path.components();
    let Component::Prefix(prefix) = parts.next()? else {
        return None;
    };
    let Prefix::Disk(drive) = prefix.kind() else {
        return None;
    };
    if parts.next()? != Component::RootDir {
        return None;
    }
    let root = [drive as u16, b':' as u16, b'\\' as u16, 0];
    const DRIVE_FIXED: u32 = 3;
    // SAFETY: root is a live, NUL-terminated drive root. Reject mapped drives.
    if unsafe { GetDriveTypeW(windows::core::PCWSTR(root.as_ptr())) } != DRIVE_FIXED {
        return None;
    }
    let mut full = PathBuf::from(format!("{}:\\", drive as char));
    for part in parts {
        let Component::Normal(name) = part else {
            return None;
        };
        let name = name.to_str()?;
        if name.contains(':') || name.ends_with(['.', ' ']) {
            return None;
        }
        full.push(name);
        pin_dir(&full, pins)?;
    }
    let resolved = full.canonicalize().ok()?;
    let real = PathBuf::from(resolved.to_str()?.strip_prefix(r"\\?\")?);
    full.as_os_str()
        .eq_ignore_ascii_case(real.as_os_str())
        .then_some(real)
}

// Support standard Git for Windows linked worktrees, with a reciprocal
// link to this exact checkout. Other layouts must not lead us to a config.
fn common(cwd: &Path, pins: &mut Vec<File>) -> Option<PathBuf> {
    shared(cwd, pins, false)
}
pub(super) fn shared(cwd: &Path, pins: &mut Vec<File>, identity: bool) -> Option<PathBuf> {
    let marker = cwd.join(".git");
    if marker.symlink_metadata().ok()?.is_dir() {
        pin_dir(&marker, pins)?;
        return (!marker.join("commondir").try_exists().ok()?).then_some(marker);
    }
    fn read(p: &Path, pins: &mut Vec<File>) -> Option<String> {
        let mut f = control(p)?;
        let mut s = String::new();
        (&mut f).take(4097).read_to_string(&mut s).ok()?;
        pins.push(f);
        (s.len() <= 4096).then(|| s.trim_end_matches(['\r', '\n']).to_owned())
    }
    let link = read(&marker, pins)?;
    let admin = Path::new(link.strip_prefix("gitdir: ")?);
    // Check the layout before opening anything, then verify the actual names.
    let mut parents = admin.parent()?.iter().rev();
    if !parents.next()?.to_str()?.eq_ignore_ascii_case("worktrees")
        || (!identity && !parents.next()?.to_str()?.eq_ignore_ascii_case(".git"))
    {
        return None;
    }
    let admin = local(admin, pins)?;
    let shared = admin.parent()?.parent()?;
    if (!identity && !admin.parent()?.ends_with(".git/worktrees"))
        || read(&admin.join("commondir"), pins)? != "../.."
    {
        return None;
    }
    let back = PathBuf::from(read(&admin.join("gitdir"), pins)?.replace('/', "\\"));
    // Compare the resolved names exactly. Case-only siblings on a
    // case-sensitive volume must never count as the same checkout.
    if back.as_os_str() != marker.as_os_str() {
        if !back.as_os_str().eq_ignore_ascii_case(marker.as_os_str())
            || local(back.parent()?, pins)? != cwd
        {
            return None;
        }
        let _alias = control(&back)?;
        if back.canonicalize().ok()? != marker.canonicalize().ok()? {
            return None;
        }
    }
    Some(shared.to_owned())
}

fn safe_key(key: &str) -> bool {
    matches!(
        key,
        "core.repositoryformatversion"
            | "core.filemode"
            | "core.bare"
            | "core.logallrefupdates"
            | "core.ignorecase"
            | "core.symlinks"
            | "core.autocrlf"
            | "core.eol"
            | "core.longpaths"
            | "core.precomposeunicode"
            | "core.fscache"
            | "core.quotepath"
            | "core.protectntfs"
            | "push.default"
            | "pull.rebase"
            | "merge.ff"
            | "init.defaultbranch"
            | "user.name"
            | "user.email"
    ) || key.starts_with("branch.") && key.ends_with(".merge")
        || key.starts_with("branch.") && key.ends_with(".remote")
        || key.starts_with("remote.") && (key.ends_with(".url") || key.ends_with(".fetch"))
}

const PRIVATE: &[&str] = &[
    ".ssh",
    ".aws",
    ".codex",
    ".claude",
    ".gnupg",
    ".netrc",
    ".gitconfig",
    ".git-credentials",
];

fn visible(path: &str) -> bool {
    !path.is_empty()
        && !path.contains(char::is_control)
        && !path.contains(hidden)
        && redact(path) == path
        && path.split(['/', '\\']).all(|p| {
            let p = p.to_ascii_lowercase();
            !p.starts_with(".env")
                && !PRIVATE.contains(&p.as_str())
                && !matches!(p.as_str(), "" | ".." | ".git")
        })
}

fn status(raw: &str) -> Option<Value> {
    let mut rows = raw.strip_suffix('\0')?.split('\0');
    rows.next()?.strip_prefix("# branch.oid ")?;
    let head = rows.next()?.strip_prefix("# branch.head ")?;
    let branch = (head != "(detached)").then_some(head);
    if !visible(head) {
        return None;
    }
    let mut files = vec![];
    let mut truncated = false;
    for row in rows {
        let (xy, path) = match row.get(..2)? {
            "# " if row.starts_with("# branch.") => continue,
            "? " => ("??", &row[2..]),
            "1 " => (row.get(2..4)?, row.splitn(9, ' ').nth(8)?),
            "u " => (row.get(2..4)?, row.splitn(11, ' ').nth(10)?),
            _ => return None,
        };
        if files.len() == 60 || path.len() > 1024 || !visible(path) {
            truncated = true;
            continue;
        }
        files.push(json!({"path":path,"status":xy.replace('.'," ")}));
    }
    let state = if !files.is_empty() {
        "changed"
    } else if truncated {
        "unknown"
    } else {
        "no_visible_changes"
    };
    Some(
        json!({"ok":true,"branch":branch,"status":state,"changed_files":files,"truncated":truncated}),
    )
}

fn inspect(cwd: &Path, until: Instant) -> Option<Value> {
    let mut pins = vec![];
    let cwd = local(cwd, &mut pins)?;
    let shared = common(&cwd, &mut pins)?;
    let config = shared.join("config");
    let guard = control(&config)?;
    if guard.metadata().ok()?.len() > 65536
        || shared.join("objects/info/alternates").try_exists().ok()?
    {
        return None;
    }
    let keys = run(
        command()?
            .args([
                "config",
                "--no-includes",
                "--name-only",
                "-z",
                "--list",
                "--file",
            ])
            .arg(config),
        until,
        65536,
    )?;
    if !keys.split_terminator('\0').all(safe_key) {
        return None;
    }
    let repo = || {
        let mut c = command()?;
        c.env("GIT_CEILING_DIRECTORIES", cwd.parent()?)
            .arg("-C")
            .arg(&cwd);
        Some(c)
    };
    // Refuse tracked secrets before Git can refresh them, even in memory.
    // Also fail closed for skipped, assume-unchanged and submodule entries.
    let tracked = run(
        repo()?.args(["ls-files", "--stage", "-v", "-z"]),
        until,
        2 * 1024 * 1024,
    )?;
    for row in tracked.split_terminator('\0') {
        let (mode, path) = row.split_once('\t')?;
        if !(mode.starts_with("H 100") || mode.starts_with("M 100")) || !visible(path) {
            return None;
        }
    }
    let mut query = repo()?;
    query.args([
        "status",
        "--porcelain=v2",
        "--branch",
        "-z",
        "--no-ahead-behind",
        "--no-renames",
        "--ignore-submodules=all",
        "--untracked-files=all",
        "--",
    ]);
    for name in PRIVATE.iter().copied().chain([".env*"]) {
        query
            .arg(format!(":(exclude,icase,glob)**/{name}"))
            .arg(format!(":(exclude,icase,glob)**/{name}/**"));
    }
    let out = run(&mut query, until, 256 * 1024)?;
    status(&out)
}

pub(crate) fn git(cwd: &Path) -> Value {
    inspect(cwd,Instant::now()+Duration::from_secs(2))
        .unwrap_or_else(||json!({"ok":false,"status":"unknown","error":"git_unavailable","branch":null,"changed_files":null}))
}
#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn limits_and_private_inputs_fail_closed() {
        for key in [
            "include.path",
            "includeif.gitdir:x.path",
            "core.fsmonitor",
            "core.hookspath",
            "core.sshcommand",
            "core.pager",
            "pager.status",
            "credential.helper",
            "filter.test.clean",
            "filter.test.smudge",
            "filter.test.process",
            "diff.test.textconv",
            "extensions.worktreeconfig",
            "core.worktree",
        ] {
            assert!(!safe_key(key));
        }
        let head = "# branch.oid (initial)\0# branch.head main\0";
        let hidden = status(&format!("{head}? inner/.env.local\0")).unwrap();
        assert_eq!(hidden["status"], "unknown");
        assert!(!hidden.to_string().contains(".env"));
        let many = status(&format!("{head}{}", "? a\0".repeat(61))).unwrap();
        assert_eq!(many["changed_files"].as_array().unwrap().len(), 60);
        assert_eq!(many["truncated"], true);
        assert!(status(&format!("{head}? incomplete")).is_none());
        assert_eq!(git(Path::new("relative"))["status"], "unknown");
        for path in [r"\\invalid\share", r"\\?\W:\project", r"W:project"] {
            assert!(local(Path::new(path), &mut vec![]).is_none());
        }
    }

    #[test]
    fn trusted_git_reads_only_the_named_checkout() {
        let Some(mut git_init) = command() else {
            assert_eq!(git(Path::new("relative"))["status"], "unknown");
            return;
        };
        let tmp = std::env::temp_dir();
        let root = tmp.join(format!("insights-checkout-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let actual = root.canonicalize().unwrap();
        assert_eq!(actual.parent(), Some(tmp.canonicalize().unwrap().as_path()));
        let repo = root.join("project");
        let linked = root.join("second");
        let until = Instant::now() + Duration::from_secs(30);
        run(
            git_init
                .args(["init", "--template=", "-b", "main"])
                .arg(&repo),
            until,
            4096,
        )
        .unwrap();
        run(
            command()
                .unwrap()
                .arg("-C")
                .arg(&repo)
                .args(["worktree", "add", "--orphan", "-b", "topic"])
                .arg(&linked),
            until,
            4096,
        )
        .unwrap();
        let mut checks = vec![];
        for (path, branch, index) in [
            (&repo, "main", ".git/index"),
            (&linked, "topic", ".git/worktrees/second/index"),
        ] {
            fs::write(path.join("普通 file"), "before").unwrap();
            fs::write(path.join("staged"), "stage").unwrap();
            run(
                command()
                    .unwrap()
                    .arg("-C")
                    .arg(path)
                    .args(["add", "--", "普通 file", "staged"]),
                until,
                4096,
            )
            .unwrap();
            fs::write(path.join("普通 file"), "after").unwrap();
            fs::write(path.join("other"), "x").unwrap();
            fs::write(path.join("git.exe"), "inert").unwrap();
            let index = repo.join(index);
            let saved = fs::read(&index).unwrap();
            let modified = fs::metadata(&index).unwrap().modified().unwrap();
            let view = git(path);
            checks.push((
                branch,
                view,
                saved == fs::read(&index).unwrap()
                    && modified == fs::metadata(&index).unwrap().modified().unwrap(),
            ));
        }
        let timeout = inspect(&repo, Instant::now());
        let limit = run(
            command().unwrap().arg("-C").arg(&repo).arg("ls-files"),
            until,
            1,
        );
        let windows = crate::insights::tests::windows_checkouts(&repo, &linked);
        let config = repo.join(".git/config");
        let pin = control(&config).unwrap();
        let blocked = OpenOptions::new().write(true).open(config).is_err();
        drop(pin);
        assert_eq!(root.canonicalize().unwrap(), actual);
        fs::remove_dir_all(&root).unwrap();
        assert!(timeout.is_none() && limit.is_none());
        assert!(blocked);
        for (case, view, expected) in windows {
            if let Some(expected) = expected {
                assert_eq!(view["branch"], expected, "{case}: {view}");
                assert_eq!(view["ok"], true);
            } else {
                assert_eq!(view["error"], "git_unavailable", "{case}: {view}");
                assert_eq!(view["status"], "unknown");
                assert!(view["changed_files"].is_null());
            }
        }
        for (branch, view, unchanged) in checks {
            assert!(unchanged);
            assert_eq!(view["branch"], branch, "{view}");
            assert_eq!(view["status"], "changed");
            let files = view["changed_files"].as_array().unwrap();
            for (path, xy) in [
                ("普通 file", "AM"),
                ("staged", "A "),
                ("other", "??"),
                ("git.exe", "??"),
            ] {
                assert!(
                    files.iter().any(|f| f["path"] == path && f["status"] == xy),
                    "{view}"
                );
            }
        }
    }
}
