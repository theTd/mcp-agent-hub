//! One change subscription for the private per-instance logs. No idle tail polling.
use conpty_session::handles::OwnedHandle;
use std::{
    path::Path,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    thread,
};
use tokio::sync::Notify;
use windows::{
    core::HSTRING,
    Win32::{
        Foundation::{HANDLE, WAIT_OBJECT_0},
        Storage::FileSystem::*,
        System::Threading::*,
    },
};

struct Subscription(HANDLE);
// SAFETY: the change notification moves to exactly one waiting thread.
unsafe impl Send for Subscription {}
impl Drop for Subscription {
    fn drop(&mut self) {
        // SAFETY: this object is the sole owner of the subscription.
        unsafe {
            let _ = FindCloseChangeNotification(self.0);
        }
    }
}
impl Subscription {
    fn listen(self, stop: Arc<OwnedHandle>, wake: Arc<Notify>, flags: Arc<Flags>) {
        loop {
            // SAFETY: both handles remain valid until the waiter returns.
            let result = unsafe { WaitForMultipleObjects(&[stop.get(), self.0], false, INFINITE) };
            if result == WAIT_OBJECT_0 {
                break;
            }
            // SAFETY: re-arm our own handle before signalling the consumer.
            if result.0 != WAIT_OBJECT_0.0 + 1
                || unsafe { FindNextChangeNotification(self.0) }.is_err()
            {
                eprintln!("hub: engine log subscription lost");
                flags.lost.store(true, Ordering::Release);
                wake.notify_one();
                break;
            }
            flags.changed.store(true, Ordering::Release);
            wake.notify_one();
        }
    }
}

#[derive(Default)]
struct Flags {
    changed: AtomicBool,
    lost: AtomicBool,
}
pub struct Watch {
    flags: Arc<Flags>,
    stop: Arc<OwnedHandle>,
    thread: Option<thread::JoinHandle<()>>,
}
impl Watch {
    pub fn changed(&self) -> bool {
        self.flags.changed.swap(false, Ordering::AcqRel)
    }
    pub fn lost(&self) -> bool {
        self.flags.lost.load(Ordering::Acquire)
    }
    pub fn start(dir: &Path, wake: Arc<Notify>) -> std::io::Result<Self> {
        let path = HSTRING::from(dir.as_os_str());
        // SAFETY: the path is NUL terminated, both returned handles are owned.
        let (sub, stop) = unsafe {
            (
                Subscription(FindFirstChangeNotificationW(
                    &path,
                    true,
                    FILE_NOTIFY_CHANGE_FILE_NAME
                        | FILE_NOTIFY_CHANGE_LAST_WRITE
                        | FILE_NOTIFY_CHANGE_SIZE,
                )?),
                Arc::new(OwnedHandle::new(CreateEventW(None, true, false, None)?)),
            )
        };
        let cancel = stop.clone();
        let flags = Arc::<Flags>::default();
        let status = flags.clone();
        let thread = thread::Builder::new()
            .name("hub-log-changes".into())
            .spawn(move || sub.listen(cancel, wake, status))?;
        Ok(Self {
            flags,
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
