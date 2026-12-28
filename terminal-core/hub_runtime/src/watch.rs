//! One change subscription for the private logs of every instance. It names
//! the instance, so an edge of one terminal costs the others nothing.
use conpty_session::handles::OwnedHandle;
use std::{
    collections::HashSet,
    path::Path,
    sync::{Arc, Mutex},
    thread,
};
use tokio::sync::Notify;
use windows::{
    core::HSTRING,
    Win32::{
        Foundation::WAIT_OBJECT_0,
        Storage::FileSystem::*,
        System::{Threading::*, IO::*},
    },
};

/// Directories below the watched one that changed since the last call.
#[derive(Default)]
pub struct Changes {
    /// The buffer overflowed or the subscription ended: any of them may have changed.
    pub all: bool,
    pub names: HashSet<String>,
}
impl Changes {
    // Engines write their scratch files below `tmp` all the time.
    fn add(&mut self, path: &str) {
        let mut parts = path.split('\\');
        let (Some(name), second) = (parts.next(), parts.next()) else {
            return;
        };
        if !matches!(second, Some("tmp" | "daemon")) && !self.names.contains(name) {
            self.names.insert(name.to_owned());
        }
    }
    fn is_empty(&self) -> bool {
        !self.all && self.names.is_empty()
    }
}

#[derive(Default)]
struct State {
    changes: Changes,
    lost: bool,
}
type Shared = Arc<Mutex<State>>;

struct Subscription {
    dir: OwnedHandle,
    ready: OwnedHandle,
    stop: Arc<OwnedHandle>,
}
impl Subscription {
    fn open(dir: &Path) -> windows::core::Result<Self> {
        let path = HSTRING::from(dir.as_os_str());
        // SAFETY: the path is NUL terminated and every returned handle gets one owner.
        unsafe {
            Ok(Self {
                dir: OwnedHandle::new(CreateFileW(
                    &path,
                    FILE_LIST_DIRECTORY.0,
                    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                    None,
                    OPEN_EXISTING,
                    FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OVERLAPPED,
                    None,
                )?),
                ready: OwnedHandle::new(CreateEventW(None, true, false, None)?),
                stop: Arc::new(OwnedHandle::new(CreateEventW(None, true, false, None)?)),
            })
        }
    }
    /// `None` when asked to stop. An empty result is an overflow.
    fn next(&self, buffer: &mut [u32]) -> windows::core::Result<Option<usize>> {
        let mut pending = OVERLAPPED {
            hEvent: self.ready.get(),
            ..Default::default()
        };
        let mut size = 0;
        // SAFETY: the buffer and `pending` outlive the operation: it has
        // completed, or was cancelled and awaited, before this returns.
        unsafe {
            ReadDirectoryChangesW(
                self.dir.get(),
                buffer.as_mut_ptr().cast(),
                std::mem::size_of_val(buffer) as u32,
                true,
                FILE_NOTIFY_CHANGE_FILE_NAME
                    | FILE_NOTIFY_CHANGE_LAST_WRITE
                    | FILE_NOTIFY_CHANGE_SIZE,
                None,
                Some(&mut pending),
                None,
            )?;
            let signal =
                WaitForMultipleObjects(&[self.stop.get(), self.ready.get()], false, INFINITE);
            let stopped = signal.0 != WAIT_OBJECT_0.0 + 1;
            if stopped {
                let _ = CancelIoEx(self.dir.get(), Some(&pending));
            }
            let result = GetOverlappedResult(self.dir.get(), &pending, &mut size, true);
            if stopped {
                return Ok(None);
            }
            result?;
        }
        Ok(Some(size as usize))
    }
    fn listen(self, wake: Arc<Notify>, state: Shared) {
        let mut buffer = vec![0u32; 16 * 1024];
        loop {
            let found = self.next(&mut buffer);
            let mut state = state.lock().unwrap();
            match found {
                Ok(None) => return,
                Ok(Some(0)) => state.changes.all = true,
                Ok(Some(size)) => each(&buffer, size, |path| state.changes.add(path)),
                Err(_) => {
                    eprintln!("hub: engine log subscription lost");
                    state.lost = true;
                    wake.notify_one();
                    return;
                }
            }
            if !state.changes.is_empty() {
                wake.notify_one();
            }
        }
    }
}
/// Walk the FILE_NOTIFY_INFORMATION records: next offset, action, name length, name.
fn each(buffer: &[u32], size: usize, mut f: impl FnMut(&str)) {
    let mut at = 0;
    while let Some([next, _, bytes]) = buffer.get(at..at + 3) {
        let units = *bytes as usize / 2;
        if at * 4 + 12 + units * 2 > size {
            return;
        }
        let name = (0..units)
            .map(|i| (buffer[at + 3 + i / 2] >> (16 * (i % 2))) as u16)
            .collect::<Vec<_>>();
        f(&String::from_utf16_lossy(&name));
        if *next == 0 {
            return;
        }
        at += *next as usize / 4;
    }
}

pub struct Watch {
    state: Shared,
    stop: Arc<OwnedHandle>,
    thread: Option<thread::JoinHandle<()>>,
}
impl Watch {
    pub fn changed(&self) -> Changes {
        std::mem::take(&mut self.state.lock().unwrap().changes)
    }
    pub fn lost(&self) -> bool {
        self.state.lock().unwrap().lost
    }
    pub fn start(dir: &Path, wake: Arc<Notify>) -> std::io::Result<Self> {
        let subscription = Subscription::open(dir)?;
        let stop = subscription.stop.clone();
        let state = Shared::default();
        let shared = state.clone();
        let thread = thread::Builder::new()
            .name("hub-log-changes".into())
            .spawn(move || subscription.listen(wake, shared))?;
        Ok(Self {
            state,
            stop,
            thread: Some(thread),
        })
    }
}
impl Drop for Watch {
    fn drop(&mut self) {
        // SAFETY: we retain our handle through the join.
        unsafe {
            let _ = SetEvent(self.stop.get());
        }
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_edge_names_its_instance_and_scratch_files_are_silent() {
        let mut found = Changes::default();
        for path in [
            "one\\approval.jsonl",
            "one\\tmp\\x",
            "two\\tmp",
            "two\\tmp\\y",
        ] {
            found.add(path);
        }
        assert_eq!(found.names, HashSet::from(["one".to_owned()]));
        // Two records, the second name has an odd length.
        let mut raw = vec![];
        for (next, name) in [(20u32, "ab\\c"), (0, "x\\y")] {
            let units = name.encode_utf16().collect::<Vec<_>>();
            for word in [next, 3, units.len() as u32 * 2] {
                raw.extend(word.to_le_bytes());
            }
            raw.extend(units.iter().flat_map(|u| u.to_le_bytes()));
        }
        raw.resize(40, 0);
        let words = raw
            .chunks(4)
            .map(|b| u32::from_le_bytes(b.try_into().unwrap()))
            .collect::<Vec<_>>();
        let mut names = vec![];
        each(&words, 38, |name| names.push(name.to_owned()));
        assert_eq!(names, ["ab\\c", "x\\y"]);
        names.clear();
        each(&words, 24, |name| names.push(name.to_owned()));
        assert_eq!(names, ["ab\\c"]);
    }
}
