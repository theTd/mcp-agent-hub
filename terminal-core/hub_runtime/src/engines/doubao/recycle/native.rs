//! A candidate must be a direct child of this launch, pinned while both
//! processes are alive. Never enumerate command lines or kill a process tree.
use super::{Candidate, Lease, Reserve, Service, SystemTime};
use conpty_session::job_tree::{children_of, process_creation_time};
use std::{
    os::windows::{
        ffi::OsStrExt,
        io::{AsHandle, AsRawHandle, FromRawHandle, OwnedHandle},
    },
    path::Path,
};
use windows::{
    core::PWSTR,
    Win32::{
        Foundation::{HANDLE, WAIT_OBJECT_0, WAIT_TIMEOUT},
        System::Threading::*,
    },
};

struct Pinned {
    client: OwnedHandle,
    service: OwnedHandle,
    reserve: Reserve,
}

fn raw(process: &OwnedHandle) -> HANDLE {
    HANDLE(process.as_raw_handle())
}

fn child(
    parent: u32,
    pid: u32,
    image: &Path,
    access: PROCESS_ACCESS_RIGHTS,
) -> Option<(OwnedHandle, u64)> {
    // Check ancestry before opening even a query handle. Check it again
    // after pinning to reject a PID recycled between snapshot and open.
    if !children_of(parent).contains(&pid) {
        return None;
    }
    // SAFETY: OpenProcess transfers a new non-inheritable handle on success.
    let handle = unsafe { OpenProcess(access, false, pid) }.ok()?;
    let process = unsafe { OwnedHandle::from_raw_handle(handle.0) };
    let created = process_creation_time(pid)?;
    let mut buf = vec![0u16; 32768];
    let mut len = buf.len() as u32;
    // SAFETY: process owns the query handle and len is the writable WCHAR count.
    unsafe {
        QueryFullProcessImageNameW(
            handle,
            PROCESS_NAME_WIN32,
            PWSTR(buf.as_mut_ptr()),
            &mut len,
        )
    }
    .ok()?;
    if !image
        .as_os_str()
        .encode_wide()
        .eq(buf[..len as usize].iter().copied())
        || !children_of(parent).contains(&pid)
    {
        return None;
    }
    Some((process, created))
}

pub(super) fn pin(
    exe: &str,
    since: SystemTime,
    root: u32,
    source: u32,
    reserve: Option<Reserve>,
) -> Candidate {
    let unknown = "identity_unproven";
    let image = Path::new(exe);
    if root == 0 || source == 0 || source == root || !image.is_absolute() {
        return Err(unknown);
    }
    // No native exclusion facility means even a perfect process match cannot
    // be acted on. Avoid touching the process table or acquiring kill rights.
    let reserve = reserve.ok_or("external_exclusivity_unproven")?;
    let query = PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE;
    let (client, started) = child(std::process::id(), root, image, query).ok_or(unknown)?;
    let epoch = since
        .duration_since(SystemTime::UNIX_EPOCH)
        .map_err(|_| unknown)?;
    let lower = epoch.as_nanos() / 100 + 116_444_736_000_000_000;
    if u128::from(started) < lower {
        return Err(unknown);
    }
    let (service, born) = child(root, source, image, query | PROCESS_TERMINATE).ok_or(unknown)?;
    // SAFETY: both process handles are owned and carry SYNCHRONIZE.
    if born <= started
        || unsafe { WaitForSingleObject(raw(&client), 0) } != WAIT_TIMEOUT
        || unsafe { WaitForSingleObject(raw(&service), 0) } != WAIT_TIMEOUT
    {
        return Err(unknown);
    }
    Ok(Box::new(Pinned {
        client,
        service,
        reserve,
    }))
}

impl Service for Pinned {
    fn client_exited(&self) -> bool {
        // SAFETY: both handles remain pinned through reserve, stop and wait.
        unsafe { WaitForSingleObject(raw(&self.client), 0) == WAIT_OBJECT_0 }
    }

    fn alive(&self) -> bool {
        unsafe { WaitForSingleObject(raw(&self.service), 0) == WAIT_TIMEOUT }
    }

    fn reserve(&self) -> Option<Lease> {
        (self.reserve)(self.service.as_handle())
    }

    fn stop(&self, _: &Lease) -> bool {
        // SAFETY: no lookup by PID. Only the pinned, exclusively leased target.
        unsafe { TerminateProcess(raw(&self.service), 1) }.is_ok()
    }

    fn wait_for_exit(&self) -> bool {
        // Keep the writer's synchronous wait bounded.
        unsafe { WaitForSingleObject(raw(&self.service), 50) == WAIT_OBJECT_0 }
    }
}
