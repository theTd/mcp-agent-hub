//! Advisory provenance only. Authorization always uses the authenticated actor.
use std::{collections::HashMap, ffi::c_void, net::SocketAddr};
#[link(name = "iphlpapi")]
extern "system" {
    fn GetExtendedTcpTable(
        table: *mut c_void,
        size: *mut u32,
        sort: i32,
        family: u32,
        class: u32,
        reserved: u32,
    ) -> u32;
}
#[repr(C)]
struct Process {
    size: u32,
    usage: u32,
    pid: u32,
    heap: usize,
    module: u32,
    threads: u32,
    parent: u32,
    priority: i32,
    flags: u32,
    name: [u16; 260],
}
#[link(name = "kernel32")]
extern "system" {
    fn CreateToolhelp32Snapshot(flags: u32, pid: u32) -> isize;
    fn Process32FirstW(handle: isize, p: *mut Process) -> i32;
    fn Process32NextW(handle: isize, p: *mut Process) -> i32;
    fn CloseHandle(handle: isize) -> i32;
}
pub struct Peer {
    pub pid: u32,
    pub process: String,
    pub ancestors: Vec<u32>,
}
pub fn resolve(peer: SocketAddr, server: u16) -> Option<Peer> {
    // The listener is IPv4 loopback only. MIB_TCPROW_OWNER_PID has six DWORDs.
    if !peer.is_ipv4() || !peer.ip().is_loopback() {
        return None;
    }
    let mut n = 0;
    // SAFETY: first query asks for the required size, second owns n aligned bytes.
    unsafe { GetExtendedTcpTable(std::ptr::null_mut(), &mut n, 0, 2, 4, 0) };
    if !(4..=8388608).contains(&n) {
        return None;
    }
    let mut table = vec![0u32; (n as usize).div_ceil(4)];
    if unsafe { GetExtendedTcpTable(table.as_mut_ptr().cast(), &mut n, 0, 2, 4, 0) } != 0 {
        return None;
    }
    let pid = table[1..]
        .chunks_exact(6)
        .take(table[0] as usize)
        .find(|r| {
            r[0] == 5
                && r[1].to_ne_bytes() == [127, 0, 0, 1]
                && r[3] == r[1]
                && u16::from_be(r[2] as u16) == peer.port()
                && u16::from_be(r[4] as u16) == server
        })?[5];
    let mut processes = HashMap::new();
    // SAFETY: PROCESSENTRY32W has the native layout and size. The snapshot is
    // closed exactly once and all names are copied before advancing.
    unsafe {
        let handle = CreateToolhelp32Snapshot(2, 0);
        if handle == -1 {
            return None;
        }
        let mut p: Process = std::mem::zeroed();
        p.size = std::mem::size_of::<Process>() as u32;
        let mut more = Process32FirstW(handle, &mut p);
        while more != 0 {
            let end = p.name.iter().position(|c| *c == 0).unwrap_or(260);
            processes.insert(p.pid, (p.parent, String::from_utf16_lossy(&p.name[..end])));
            more = Process32NextW(handle, &mut p);
        }
        CloseHandle(handle);
    }
    let process = processes.get(&pid)?.1.clone();
    let mut ancestors = vec![];
    let mut current = pid;
    while current != 0 && ancestors.len() < 32 && !ancestors.contains(&current) {
        ancestors.push(current);
        let Some((parent, _)) = processes.get(&current) else {
            break;
        };
        current = *parent;
    }
    Some(Peer {
        pid,
        process,
        ancestors,
    })
}

#[test]
fn peer_is_the_client_end_of_this_connection() {
    use std::net::{TcpListener, TcpStream};
    let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
    let addr = listener.local_addr().unwrap();
    let _stream = TcpStream::connect(addr).unwrap();
    let (_accepted, peer) = listener.accept().unwrap();
    let found = resolve(peer, addr.port()).unwrap();
    assert_eq!(found.pid, std::process::id());
    assert_eq!(found.ancestors.first(), Some(&found.pid));
    assert!(!found.process.is_empty());
}
