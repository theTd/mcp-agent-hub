//! Process-tree queries and the tree-kill fallback (§12.8): when a session's job object could not be
//! assigned (an outer job refused the nesting), `kill` walks the children with ToolHelp and terminates
//! them, which is what `taskkill /T /F` did for the hub before the core owned the PTY.
//!
//! The walk is not always allowed to take everything it finds: a session that shares this machine's
//! official Codex daemon (`codex.exe app-server --listen unix:// --managed-daemon`) must not end it, nor
//! anything the daemon started (`pid-update-loop`, `codex-code-mode-host.exe`). The daemon and its updater
//! identify themselves in `<codex_home>\app-server-daemon\daemon.pid` / `daemon-updater.pid` by pid **and**
//! creation time, and `terminate_tree_excluding_protected` cuts those instances and their whole subtrees out
//! of the kill. The match is the recorded creation time, never a command-line substring: a pid the OS has
//! since reused is a different process and stays killable.

use std::path::{Path, PathBuf};

use windows::Win32::Foundation::{FILETIME, HANDLE};
use windows::Win32::System::Diagnostics::ToolHelp::{
    CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W, TH32CS_SNAPPROCESS,
};
use windows::Win32::System::Threading::{
    GetCurrentProcess, GetExitCodeProcess, GetProcessHandleCount, GetProcessTimes, OpenProcess,
    TerminateProcess, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_TERMINATE,
};

use crate::handles::OwnedHandle;

/// Live `(pid, parent pid)` pairs from one snapshot; the exit code is not consulted here.
fn process_snapshot() -> Vec<(u32, u32)> {
    // SAFETY: a system-wide process snapshot; the handle is closed by the wrapper.
    let snapshot = match unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) } {
        Ok(handle) => OwnedHandle::new(handle),
        Err(_) => return Vec::new(),
    };
    // SAFETY: PROCESSENTRY32W is a plain-old-data struct; dwSize must be set before the first call.
    let mut entry: PROCESSENTRY32W = unsafe { std::mem::zeroed() };
    entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
    let mut pairs = Vec::new();
    // SAFETY: `entry` is a valid out pointer with dwSize set.
    if unsafe { Process32FirstW(snapshot.get(), &mut entry) }.is_err() {
        return pairs;
    }
    loop {
        pairs.push((entry.th32ProcessID, entry.th32ParentProcessID));
        // SAFETY: same struct, same size, as Process32FirstW requires.
        if unsafe { Process32NextW(snapshot.get(), &mut entry) }.is_err() {
            break;
        }
    }
    pairs
}

/// Direct children of `parent`.
pub fn children_of(parent: u32) -> Vec<u32> {
    process_snapshot()
        .into_iter()
        .filter(|(pid, parent_pid)| *parent_pid == parent && *pid != 0)
        .map(|(pid, _)| pid)
        .collect()
}

/// `parent` plus every descendant, parents before their children.
pub fn tree_of(root: u32) -> Vec<u32> {
    let pairs = process_snapshot();
    let mut tree = vec![root];
    let mut index = 0;
    while index < tree.len() {
        let current = tree[index];
        index += 1;
        for (pid, parent) in &pairs {
            if *parent == current && *pid != current && !tree.contains(pid) {
                tree.push(*pid);
            }
        }
    }
    tree
}

// ---- the official Codex daemon and updater, protected from a session's tree kill -------------------

/// A protected root: the official global Codex daemon or its updater, known by pid **and** creation time,
/// so a pid the OS reused later is never mistaken for the instance a pid file recorded.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ProtectedRoot {
    pub pid: u32,
    pub creation_time: u64,
}

/// The Codex home whose `app-server-daemon` directory holds the pid files: `CODEX_HOME` when it is set and
/// not blank (the official client's own rule), `%USERPROFILE%\.codex` otherwise.
pub fn codex_home() -> Option<PathBuf> {
    let explicit = std::env::var_os("CODEX_HOME")
        .filter(|value| !value.to_string_lossy().trim().is_empty());
    if let Some(value) = explicit {
        return Some(PathBuf::from(value));
    }
    let profile = std::env::var_os("USERPROFILE")
        .filter(|value| !value.to_string_lossy().trim().is_empty())?;
    Some(PathBuf::from(profile).join(".codex"))
}

/// `(pid, process start time)` out of a pid file's JSON:
/// `{"pid": 65532, "processStartTime": "134404353639204337", ...}`. The start time is the 64-bit decimal
/// Windows `FILETIME` `GetProcessTimes` reports for `lpCreationTime`, in either the string the official
/// client writes or the same value as a JSON number. Anything missing, malformed or zero is `None`, which
/// the caller reads as "not a daemon": a broken file must never widen a kill.
pub fn parse_pid_file(text: &str) -> Option<(u32, u64)> {
    let value: serde_json::Value = serde_json::from_str(text).ok()?;
    let pid = value.get("pid").and_then(serde_json::Value::as_u64)?;
    if pid == 0 || pid > u32::MAX as u64 {
        return None;
    }
    let creation_time = match value.get("processStartTime")? {
        serde_json::Value::String(text) => text.trim().parse::<u64>().ok()?,
        serde_json::Value::Number(number) => number.as_u64()?,
        _ => return None,
    };
    (creation_time != 0).then_some((pid as u32, creation_time))
}

/// The verified protected roots under `home`: a pid file counts only while the process it names is alive
/// **and** its creation time is exactly the recorded one. A missing, unreadable or corrupt file simply
/// contributes no root, so the protection can only ever fail towards the process being killable, never
/// towards an unrelated process being spared.
pub fn protected_roots_in(
    home: Option<&Path>,
    created: &dyn Fn(u32) -> Option<u64>,
) -> Vec<ProtectedRoot> {
    let Some(home) = home else {
        return Vec::new();
    };
    let directory = home.join("app-server-daemon");
    let mut roots = Vec::new();
    for name in ["daemon.pid", "daemon-updater.pid"] {
        let Ok(text) = std::fs::read_to_string(directory.join(name)) else {
            continue;
        };
        let Some((pid, expected)) = parse_pid_file(&text) else {
            continue;
        };
        if created(pid) == Some(expected) {
            roots.push(ProtectedRoot {
                pid,
                creation_time: expected,
            });
        }
    }
    roots
}

/// The protected roots of this machine's Codex installation, re-read live for every kill.
pub fn codex_daemon_roots() -> Vec<ProtectedRoot> {
    protected_roots_in(codex_home().as_deref(), &process_creation_time)
}

/// Whether `pid` is one of `protected` *as the same process instance* (pid and creation time both match).
pub fn is_protected(
    pid: u32,
    protected: &[ProtectedRoot],
    created: &dyn Fn(u32) -> Option<u64>,
) -> bool {
    protected
        .iter()
        .any(|root| root.pid == pid && created(pid) == Some(root.creation_time))
}

/// The creation time of `pid` in `FILETIME` ticks, or `None` when it is gone, has exited (an open handle
/// keeps a zombie answering `GetProcessTimes`) or cannot be queried.
pub fn process_creation_time(pid: u32) -> Option<u64> {
    if pid == 0 {
        return None;
    }
    creation_time_of(open_for_query(pid)?.get())
}

/// The creation time behind an already open query handle.
fn creation_time_of(handle: HANDLE) -> Option<u64> {
    let zero = FILETIME {
        dwLowDateTime: 0,
        dwHighDateTime: 0,
    };
    let (mut created, mut exited, mut kernel, mut user) = (zero, zero, zero, zero);
    // SAFETY: the handle carries PROCESS_QUERY_LIMITED_INFORMATION and all four out pointers are valid.
    unsafe { GetProcessTimes(handle, &mut created, &mut exited, &mut kernel, &mut user) }.ok()?;
    if exited.dwLowDateTime != 0 || exited.dwHighDateTime != 0 {
        return None;
    }
    Some(((created.dwHighDateTime as u64) << 32) | created.dwLowDateTime as u64)
}

/// `root` plus its descendants, with each protected root and its whole subtree cut out: the root is neither
/// collected nor expanded, so `pid-update-loop` and `codex-code-mode-host.exe` under the daemon are
/// protected together with it. `root` itself being protected yields nothing at all.
pub fn tree_of_excluding(
    root: u32,
    pairs: &[(u32, u32)],
    protected: &[ProtectedRoot],
    created: &dyn Fn(u32) -> Option<u64>,
) -> Vec<u32> {
    tree_identities_excluding(root, pairs, protected, created)
        .into_iter()
        .map(|(pid, _)| pid)
        .collect()
}

/// [`tree_of_excluding`], keeping the creation time captured for each pid during the walk: the kill then
/// verifies the same instance instead of whatever holds that pid when it gets there.
fn tree_identities_excluding(
    root: u32,
    pairs: &[(u32, u32)],
    protected: &[ProtectedRoot],
    created: &dyn Fn(u32) -> Option<u64>,
) -> Vec<(u32, Option<u64>)> {
    let mut tree: Vec<(u32, Option<u64>)> = Vec::new();
    if root == 0 || is_protected(root, protected, created) {
        return tree;
    }
    tree.push((root, created(root)));
    let mut index = 0;
    while index < tree.len() {
        let current = tree[index].0;
        index += 1;
        for (pid, parent) in pairs {
            if *parent != current || *pid == current || *pid == 0 {
                continue;
            }
            if tree.iter().any(|(seen, _)| *seen == *pid) {
                continue;
            }
            // The cut: nothing under a protected root is collected either, so its descendants survive by
            // construction rather than by a second check.
            if is_protected(*pid, protected, created) {
                continue;
            }
            tree.push((*pid, created(*pid)));
        }
    }
    tree
}

/// Terminates `pid` only while it is still the instance created at `expected`, which closes the PID-reuse
/// window between the walk and the kill.
fn terminate_same_instance(pid: u32, expected: u64) -> bool {
    // SAFETY: no inheritance; the handle carries both rights this call needs and the wrapper closes it.
    let Ok(handle) = (unsafe {
        OpenProcess(
            PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION,
            false,
            pid,
        )
    }) else {
        return false;
    };
    let handle = OwnedHandle::new(handle);
    if creation_time_of(handle.get()) != Some(expected) {
        return false;
    }
    // SAFETY: the handle carries PROCESS_TERMINATE and is closed when the wrapper drops.
    unsafe { TerminateProcess(handle.get(), 1) }.is_ok()
}

/// [`terminate_tree`] with the official Codex daemon/updater and their subtrees left alone: the walk a
/// refused job assignment falls back to must not end a process the whole machine shares. Returns the pids it
/// reached.
pub fn terminate_tree_excluding_protected(root: u32) -> Vec<u32> {
    let pairs = process_snapshot();
    let protected = codex_daemon_roots();
    let tree = tree_identities_excluding(root, &pairs, &protected, &process_creation_time);
    let mut killed = Vec::new();
    for (pid, expected) in tree {
        let Some(expected) = expected else {
            continue;
        };
        if terminate_same_instance(pid, expected) {
            killed.push(pid);
        }
    }
    killed
}

/// Running processes whose executable name matches `name` (case-insensitive). The leak tests count
/// `conhost.exe` with it: a pseudoconsole that is never closed keeps its conhost alive.
pub fn count_processes_named(name: &str) -> usize {
    let wanted = name.to_ascii_lowercase();
    process_snapshot_entries()
        .into_iter()
        .filter(|(_, _, exe)| exe.eq_ignore_ascii_case(&wanted))
        .count()
}

/// Running processes named `name` whose parent is `parent`: `conhost.exe` is created by the process that
/// opened the pseudoconsole, so this counts *our* consoles and ignores another app's (or another
/// session's) console starting at the same moment.
pub fn count_processes_named_by_parent(parent: u32, name: &str) -> usize {
    let wanted = name.to_ascii_lowercase();
    process_snapshot_entries()
        .into_iter()
        .filter(|(pid, parent_pid, exe)| {
            *pid != 0 && *parent_pid == parent && exe.eq_ignore_ascii_case(&wanted)
        })
        .count()
}

/// The executable name of `pid` from a process snapshot: how a test tells the child it expected from any
/// other process that appeared at the same moment.
pub fn process_name(pid: u32) -> Option<String> {
    process_snapshot_entries()
        .into_iter()
        .find(|(entry_pid, _, _)| *entry_pid == pid)
        .map(|(_, _, exe)| exe)
}

/// `(pid, parent pid, executable name)` for every process in one snapshot.
fn process_snapshot_entries() -> Vec<(u32, u32, String)> {
    // SAFETY: a system-wide process snapshot; the handle is closed by the wrapper.
    let snapshot = match unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) } {
        Ok(handle) => OwnedHandle::new(handle),
        Err(_) => return Vec::new(),
    };
    // SAFETY: PROCESSENTRY32W is a plain-old-data struct; dwSize must be set before the first call.
    let mut entry: PROCESSENTRY32W = unsafe { std::mem::zeroed() };
    entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
    let mut entries = Vec::new();
    // SAFETY: `entry` is a valid out pointer with dwSize set.
    if unsafe { Process32FirstW(snapshot.get(), &mut entry) }.is_err() {
        return entries;
    }
    loop {
        let end = entry
            .szExeFile
            .iter()
            .position(|unit| *unit == 0)
            .unwrap_or(entry.szExeFile.len());
        entries.push((
            entry.th32ProcessID,
            entry.th32ParentProcessID,
            String::from_utf16_lossy(&entry.szExeFile[..end]),
        ));
        // SAFETY: same struct, same size, as Process32FirstW requires.
        if unsafe { Process32NextW(snapshot.get(), &mut entry) }.is_err() {
            break;
        }
    }
    entries
}

/// Open handles of this process. A failed spawn must not raise it: the error path closed the console,
/// both pipe ends and the process handle it created (should-fix 1).
pub fn current_handle_count() -> u32 {
    let mut count = 0u32;
    // SAFETY: GetCurrentProcess returns a borrowed pseudo handle (never closed) and `count` is a valid
    // out pointer.
    let ok = unsafe { GetProcessHandleCount(GetCurrentProcess(), &mut count) }.is_ok();
    if ok {
        count
    } else {
        0
    }
}

/// Opens a process with the rights a liveness check needs.
fn open_for_query(pid: u32) -> Option<OwnedHandle> {
    if pid == 0 {
        return None;
    }
    // SAFETY: no inheritance, the returned handle is owned by the wrapper.
    unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) }
        .ok()
        .map(|handle| OwnedHandle::new(handle as HANDLE))
}

/// True while the process exists and has not exited (B9: liveness is the process, never a status).
pub fn process_alive(pid: u32) -> bool {
    const STILL_ACTIVE: u32 = 259;
    let Some(process) = open_for_query(pid) else {
        return false;
    };
    let mut code = 0u32;
    // SAFETY: the handle is open for query and `code` is a valid out pointer.
    match unsafe { GetExitCodeProcess(process.get(), &mut code) } {
        Ok(()) => code == STILL_ACTIVE,
        Err(_) => false,
    }
}

/// Force-terminates every process in `root`'s tree; parents first so a dying parent cannot respawn a
/// child in the window between the walk and the kill. Returns the pids it reached.
pub fn terminate_tree(root: u32) -> Vec<u32> {
    let mut killed = Vec::new();
    for pid in tree_of(root) {
        if pid == 0 {
            continue;
        }
        // SAFETY: no inheritance; the handle is closed by the wrapper after the call.
        if let Ok(handle) = unsafe { OpenProcess(PROCESS_TERMINATE, false, pid) } {
            let process = OwnedHandle::new(handle);
            // SAFETY: the handle has PROCESS_TERMINATE and is closed below by `OwnedHandle`.
            if unsafe { TerminateProcess(process.get(), 1) }.is_ok() {
                killed.push(pid);
            }
        }
    }
    killed
}

#[cfg(test)]
mod tests {
    //! The protection rests on two pure pieces: the pid file's `(pid, processStartTime)` pair, and the walk
    //! that cuts a protected instance out together with its subtree. Both cases below feed the walk a fake
    //! process table and a fake creation-time callback, so no real daemon is needed (and none is touched).

    use super::*;

    /// A scratch `<codex_home>` of this case's own, inside the workspace build tree: the pid files are real
    /// files, but no directory of the machine's Codex installation is ever read or written by the tests.
    fn scratch_home(label: &str) -> PathBuf {
        let manifest = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
        let root = manifest
            .parent()
            .expect("the crate sits inside the terminal-core workspace")
            .join("target")
            .join("test-scratch");
        let stamp = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|elapsed| elapsed.as_nanos())
            .unwrap_or(0);
        let home = root.join(format!("conpty-codex-{label}-{}-{stamp}", std::process::id()));
        std::fs::create_dir_all(home.join("app-server-daemon"))
            .unwrap_or_else(|error| panic!("scratch codex home {}: {error}", home.display()));
        home
    }

    fn write_pid_file(home: &Path, name: &str, pid: u32, creation_time: u64) {
        let text = format!(
            "{{\"pid\": {pid}, \"processStartTime\": \"{creation_time}\", \"startedAt\": \"2026-11-30T09:12:16Z\"}}"
        );
        std::fs::write(home.join("app-server-daemon").join(name), text).expect("pid file");
    }

    #[test]
    fn pid_file_parsing_reads_the_pid_and_the_start_time() {
        // The shape the official client writes (other fields ignored).
        let text = r#"{"pid": 65532, "processStartTime": "134404353639204337", "listen": "unix://x"}"#;
        assert_eq!(parse_pid_file(text), Some((65532, 134404353639204337)));
        // The same value as a JSON number is accepted; anything else is not a daemon.
        assert_eq!(
            parse_pid_file(r#"{"pid": 7, "processStartTime": 134404353639204337}"#),
            Some((7, 134404353639204337))
        );
        assert_eq!(parse_pid_file(r#"{"pid": 7}"#), None, "a pid without a start time proves nothing");
        assert_eq!(parse_pid_file(r#"{"processStartTime": "13"}"#), None);
        assert_eq!(parse_pid_file(r#"{"pid": 0, "processStartTime": "13"}"#), None);
        assert_eq!(parse_pid_file(r#"{"pid": 7, "processStartTime": "0"}"#), None);
        assert_eq!(parse_pid_file(r#"{"pid": 7, "processStartTime": "not-a-number"}"#), None);
        assert_eq!(parse_pid_file("not json at all"), None);
        assert_eq!(parse_pid_file(""), None);
    }

    #[test]
    fn protected_roots_match_only_the_recorded_instance() {
        let home = scratch_home("match");
        write_pid_file(&home, "daemon.pid", 65532, 134404353639204337);
        write_pid_file(&home, "daemon-updater.pid", 65600, 134404353639204400);
        let created = |pid: u32| match pid {
            65532 => Some(134404353639204337),
            65600 => Some(134404353639204400),
            _ => None,
        };
        assert_eq!(
            protected_roots_in(Some(home.as_path()), &created),
            vec![
                ProtectedRoot {
                    pid: 65532,
                    creation_time: 134404353639204337,
                },
                ProtectedRoot {
                    pid: 65600,
                    creation_time: 134404353639204400,
                },
            ]
        );
        // A pid the OS reused is another process: the file then names nothing on this machine.
        let reused = |pid: u32| match pid {
            65532 => Some(134404353639204337 + 1),
            65600 => None,
            _ => None,
        };
        assert!(protected_roots_in(Some(home.as_path()), &reused).is_empty());
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn missing_or_corrupt_pid_files_protect_nothing() {
        let home = scratch_home("broken");
        let created = |_pid: u32| Some(134404353639204337u64);
        assert!(protected_roots_in(Some(home.as_path()), &created).is_empty());
        std::fs::write(home.join("app-server-daemon").join("daemon.pid"), "{ truncated")
            .expect("corrupt pid file");
        assert!(protected_roots_in(Some(home.as_path()), &created).is_empty());
        std::fs::write(home.join("app-server-daemon").join("daemon-updater.pid"), "")
            .expect("empty pid file");
        assert!(protected_roots_in(Some(home.as_path()), &created).is_empty());
        // No home at all (neither CODEX_HOME nor USERPROFILE) is not a root either.
        assert!(protected_roots_in(None, &created).is_empty());
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn tree_excluding_cuts_the_daemon_out_with_its_whole_subtree() {
        // 100 (session) -> 200 (node.exe) -> 300 (codex.exe TUI) -> 400 (daemon) -> 500, 600 (the daemon's
        // own children); 700 is an ordinary sibling of 200 and must still be killed. The walk is breadth
        // first in table order, hence the order the assertions below spell out.
        let pairs = vec![
            (200, 100),
            (300, 200),
            (400, 300),
            (500, 400),
            (600, 400),
            (700, 100),
        ];
        let protected = vec![ProtectedRoot {
            pid: 400,
            creation_time: 42,
        }];
        let created = |pid: u32| Some(if pid == 400 { 42 } else { pid as u64 });
        assert_eq!(
            tree_of_excluding(100, &pairs, &protected, &created),
            vec![100, 200, 700, 300],
            "the daemon 400 and everything under it (500, 600) must be cut, the rest kept"
        );
        // The daemon as the walk's own root: nothing to kill at all, its subtree included.
        assert!(tree_of_excluding(400, &pairs, &protected, &created).is_empty());
        // An unprotected table walks the same nodes as `tree_of`.
        assert_eq!(
            tree_of_excluding(100, &pairs, &[], &created),
            vec![100, 200, 700, 300, 400, 500, 600]
        );
    }

    #[test]
    fn tree_excluding_does_not_protect_a_reused_pid() {
        let pairs = vec![(200, 100), (300, 200)];
        let protected = vec![ProtectedRoot {
            pid: 200,
            creation_time: 42,
        }];
        // The pid 200 that exists now was created at 99, not at the recorded 42: a different process, so it
        // and its subtree stay in the kill.
        let created = |pid: u32| Some(if pid == 200 { 99 } else { pid as u64 });
        assert_eq!(
            tree_of_excluding(100, &pairs, &protected, &created),
            vec![100, 200, 300],
            "a reused pid must never inherit the daemon's protection"
        );
        assert!(!is_protected(200, &protected, &created));
        let matching = |_pid: u32| Some(42u64);
        assert!(is_protected(200, &protected, &matching));
    }
}
