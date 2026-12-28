//! One RFC 6455 connection. Only the profile selects a server or credentials.
use super::daemon::lock;
use native_tls::{TlsConnector, TlsStream};
use std::{
    io::{self, Cursor, ErrorKind::*, Read, Write},
    net::{Shutdown, TcpStream, UdpSocket},
    os::windows::io::FromRawSocket,
    path::{Path, PathBuf},
    sync::{mpsc, Arc, Mutex},
    time::{Duration, Instant},
};
use tungstenite::{client::IntoClientRequest, http::header::AUTHORIZATION, Message, WebSocket};
use url::{Host, Url};

const PATIENCE: Duration = Duration::from_secs(5);
const WRITE: Duration = Duration::from_millis(500);

#[derive(Clone, PartialEq)]
pub enum Place {
    Socket(PathBuf),
    Server(Url, Option<Bearer>),
}

#[derive(Clone, PartialEq)]
pub struct Bearer {
    pub name: String,
    pub value: String,
}

fn remaining(end: Instant) -> io::Result<Duration> {
    end.checked_duration_since(Instant::now())
        .filter(|d| !d.is_zero())
        .ok_or(TimedOut.into())
}

fn dial_tcp(url: &Url, end: Instant) -> io::Result<TcpStream> {
    // Bound the wait for the system resolver too. It never sees the token.
    let port = url.port_or_known_default().ok_or(InvalidInput)?;
    let addresses = match url.host().ok_or(InvalidInput)? {
        Host::Ipv4(ip) => vec![(ip, port).into()],
        Host::Ipv6(ip) => vec![(ip, port).into()],
        Host::Domain(host) => {
            use std::net::ToSocketAddrs;
            let host = host.to_owned();
            let (tx, rx) = mpsc::channel();
            std::thread::Builder::new().spawn(move || {
                let _ = tx.send((host, port).to_socket_addrs().map(|a| a.collect()));
            })?;
            rx.recv_timeout(remaining(end)?).map_err(|_| TimedOut)??
        }
    };
    for addr in addresses {
        if let Ok(s) = TcpStream::connect_timeout(&addr, remaining(end)?) {
            return Ok(s);
        }
    }
    Err(ConnectionRefused.into())
}

#[repr(C)]
struct Address {
    family: u16,
    path: [u8; 108],
}
#[link(name = "ws2_32")]
extern "system" {
    fn WSASocketW(af: i32, kind: i32, proto: i32, info: *const u8, group: u32, flags: u32)
        -> usize;
    fn connect(socket: usize, address: *const Address, size: i32) -> i32;
}

// std has no AF_UNIX on Windows, but its stream works on any connected socket.
fn dial(path: &Path) -> io::Result<TcpStream> {
    let name = path.to_str().ok_or(InvalidInput)?;
    let name = name.strip_prefix(r"\\?\").unwrap_or(name).as_bytes();
    let mut address = Address {
        family: 1,
        path: [0; 108],
    };
    if name.len() > 107 || name.contains(&0) {
        return Err(io::Error::new(
            InvalidInput,
            "CODEX_HOME is too long for its control socket",
        ));
    }
    address.path[..name.len()].copy_from_slice(name);
    // The first std socket starts Winsock for this process.
    drop(UdpSocket::bind(("127.0.0.1", 0))?);
    // SAFETY: plain scalars, no protocol info. 0x81 is overlapped, not inheritable.
    let raw = unsafe { WSASocketW(1, 1, 0, std::ptr::null(), 0, 0x81) };
    if raw == usize::MAX {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: the new socket is owned by the stream from here on.
    let stream = unsafe { TcpStream::from_raw_socket(raw as _) };
    // SAFETY: `address` is a complete sockaddr_un and outlives the call.
    if unsafe { connect(raw, &address, size_of::<Address>() as i32) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(stream)
}

// During setup the handshake reads directly, with one deadline. Afterwards
// only the listener waits for bytes, outside the protocol lock. A partial TLS
// record or WebSocket frame cannot prevent a concurrent send or shutdown.
struct Transport {
    socket: TcpStream,
    opening: Option<Instant>,
    input: Cursor<Vec<u8>>,
    write_by: Instant,
}

impl Read for Transport {
    fn read(&mut self, dst: &mut [u8]) -> io::Result<usize> {
        if let Some(end) = self.opening {
            self.socket.set_read_timeout(Some(remaining(end)?))?;
            self.socket.read(dst)
        } else {
            match self.input.read(dst)? {
                0 => Err(WouldBlock.into()),
                n => Ok(n),
            }
        }
    }
}
impl Write for Transport {
    fn write(&mut self, src: &[u8]) -> io::Result<usize> {
        self.socket
            .set_write_timeout(Some(remaining(self.write_by)?))?;
        self.socket.write(src)
    }
    fn flush(&mut self) -> io::Result<()> {
        self.socket.flush()
    }
}
trait Duplex: Read + Write + Send {
    fn transport(&mut self) -> &mut Transport;
}
impl Duplex for Transport {
    fn transport(&mut self) -> &mut Transport {
        self
    }
}
impl Duplex for TlsStream<Transport> {
    fn transport(&mut self) -> &mut Transport {
        self.get_mut()
    }
}

pub struct Wire {
    socket: TcpStream,
    ws: Mutex<WebSocket<Box<dyn Duplex>>>,
}
impl Wire {
    pub fn open(place: &Place) -> io::Result<Arc<Self>> {
        Self::connect(place, TlsConnector::new)
    }
    fn connect(
        place: &Place,
        tls: impl FnOnce() -> native_tls::Result<TlsConnector>,
    ) -> io::Result<Arc<Self>> {
        let end = Instant::now() + PATIENCE;
        let (socket, url, token) = match place {
            Place::Socket(path) => (dial(path)?, "ws://localhost/", None),
            Place::Server(url, token) => (dial_tcp(url, end)?, url.as_str(), token.as_ref()),
        };
        let transport = Transport {
            socket: socket.try_clone()?,
            opening: Some(end),
            input: Cursor::default(),
            write_by: end,
        };
        let stream: Box<dyn Duplex> =
            match place {
                Place::Server(url, _) if url.scheme() == "wss" => {
                    // Windows trust roots, SNI and SSL chain policy (including name).
                    let host = url.host_str().ok_or(InvalidInput)?.trim_matches(['[', ']']);
                    let tls = tls().map_err(|_| PermissionDenied)?;
                    Box::new(tls.connect(host, transport).map_err(|_| {
                        io::Error::new(PermissionDenied, "Codex TLS handshake failed")
                    })?)
                }
                _ => Box::new(transport),
            };
        let mut request = url.into_client_request().map_err(|_| InvalidInput)?;
        if let Some(token) = token {
            let mut auth =
                tungstenite::http::HeaderValue::from_str(&format!("Bearer {}", token.value))
                    .map_err(|_| InvalidInput)?;
            auth.set_sensitive(true);
            request.headers_mut().insert(AUTHORIZATION, auth);
        }
        // A single upgrade on this stream. Never follow a redirect or expose
        // a response body (which may include the Authorization header).
        let config = tungstenite::protocol::WebSocketConfig::default()
            .read_buffer_size(16 << 10)
            .write_buffer_size(0)
            .max_frame_size(Some(64 << 20));
        let (ws, _) = tungstenite::client::client_with_config(request, stream, Some(config))
            .map_err(|e| match e {
                tungstenite::HandshakeError::Failure(tungstenite::Error::Http(r))
                    if matches!(r.status().as_u16(), 300..=399 | 401 | 403) =>
                {
                    io::Error::new(PermissionDenied, "Codex WebSocket upgrade denied")
                }
                _ => io::Error::new(ConnectionRefused, "Codex WebSocket upgrade failed"),
            })?;
        Ok(Arc::new(Self {
            socket,
            ws: Mutex::new(ws),
        }))
    }
    pub fn ready(&self) -> io::Result<()> {
        self.socket.set_read_timeout(None)?;
        lock(&self.ws).get_mut().transport().opening = None;
        Ok(())
    }
    pub fn send(&self, body: String) -> io::Result<()> {
        let mut ws = lock(&self.ws);
        let io = ws.get_mut().transport();
        io.write_by = io.opening.unwrap_or_else(|| Instant::now() + WRITE);
        ws.send(Message::text(body)).map_err(|_| {
            self.shut();
            BrokenPipe.into()
        })
    }
    pub fn receive(&self) -> io::Result<tungstenite::Bytes> {
        loop {
            let mut ws = lock(&self.ws);
            let io = ws.get_mut().transport();
            if let Some(end) = io.opening {
                remaining(end)?;
            }
            io.write_by = io.opening.unwrap_or_else(|| Instant::now() + WRITE);
            match ws.read() {
                Ok(Message::Text(s)) => return Ok(s.into()),
                Ok(Message::Ping(_) | Message::Pong(_)) => continue,
                Ok(Message::Close(_)) => {
                    let _ = ws.flush();
                    return Err(UnexpectedEof.into());
                }
                Err(tungstenite::Error::Io(e))
                    if e.kind() == WouldBlock && ws.get_mut().transport().opening.is_none() => {}
                _ => return Err(InvalidData.into()),
            }
            let mut bytes = std::mem::take(ws.get_mut().transport().input.get_mut());
            drop(ws);
            bytes.resize(16 << 10, 0);
            let n = (&self.socket).read(&mut bytes)?;
            if n == 0 {
                return Err(UnexpectedEof.into());
            }
            bytes.truncate(n);
            lock(&self.ws).get_mut().transport().input = Cursor::new(bytes);
        }
    }
    pub fn shut(&self) {
        let _ = self.socket.shutdown(Shutdown::Both);
    }
}

#[cfg(test)]
pub fn check_tls(fixture: &serde_json::Value) {
    let url = Url::parse(fixture["url"].as_str().unwrap()).unwrap();
    let bearer = Some(Bearer {
        name: "STUB_TOKEN".into(),
        value: fixture["token"].as_str().unwrap().into(),
    });
    let server = Place::Server(url.clone(), bearer.clone());
    // No production trust for this local self-signed certificate.
    assert_eq!(Wire::open(&server).err().unwrap().kind(), PermissionDenied);
    let cert = native_tls::Certificate::from_pem(
        &std::fs::read(fixture["cert"].as_str().unwrap()).unwrap(),
    )
    .unwrap();
    let trusted = || {
        TlsConnector::builder()
            .add_root_certificate(cert.clone())
            .build()
    };
    let mut wrong = url;
    wrong.set_host(Some("127.0.0.1")).unwrap();
    assert_eq!(
        Wire::connect(&Place::Server(wrong, bearer), trusted)
            .err()
            .unwrap()
            .kind(),
        PermissionDenied
    );
    let wire = Wire::connect(&server, trusted).unwrap();
    wire.ready().unwrap();
    wire.send("out".into()).unwrap();
    assert_eq!(&wire.receive().unwrap()[..], b"ok");
    wire.shut();
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        io::{BufRead, BufReader},
        net::TcpListener,
        thread,
    };

    fn server() -> (TcpListener, Place) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = Url::parse(&format!("ws://{}/control", listener.local_addr().unwrap())).unwrap();
        (
            listener,
            Place::Server(
                url,
                Some(Bearer {
                    name: "TEST".into(),
                    value: "fixture-secret".into(),
                }),
            ),
        )
    }

    #[test]
    fn upgrade_checks_the_nonce_and_never_redirects_or_reports_echoed_secrets() {
        let (listener, place) = server();
        let (other, _) = server();
        let target = other.local_addr().unwrap();
        let handle = thread::spawn(move || {
            let mut keys = vec![];
            for status in [
                format!("307 Temporary Redirect\r\nLocation: ws://{target}/"),
                "101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: wrong".into(),
            ] {
                let (mut stream,_) = listener.accept().unwrap();
                stream.set_read_timeout(Some(PATIENCE)).unwrap();
                let lines: Vec<_> = BufReader::new(&stream).lines().map(Result::unwrap)
                    .take_while(|line| !line.is_empty()).collect();
                assert_eq!(lines[0],"GET /control HTTP/1.1");
                assert!(lines.iter().any(|l|l == "authorization: Bearer fixture-secret"));
                keys.push(lines.iter().find(|l|l.starts_with("Sec-WebSocket-Key:")).unwrap().clone());
                write!(stream,"HTTP/1.1 {status}\r\n\r\nfixture-secret").unwrap();
            }
            assert_ne!(keys[0], keys[1]);
        });
        for kind in [PermissionDenied, ConnectionRefused] {
            let err = Wire::open(&place).err().unwrap();
            assert_eq!(err.kind(), kind);
            assert!(!format!("{err:?}").contains("fixture-secret"));
        }
        handle.join().unwrap();
        other.set_nonblocking(true).unwrap();
        assert_eq!(other.accept().unwrap_err().kind(), WouldBlock);
    }

    #[test]
    fn a_revoked_credential_ends_reconnect_attempts() {
        use super::super::daemon::Link;
        let (listener, place) = server();
        let handle = thread::spawn(move || {
            let (s, _) = listener.accept().unwrap();
            s.set_read_timeout(Some(PATIENCE)).unwrap();
            let mut ws = tungstenite::accept(s).unwrap();
            ws.read().unwrap();
            ws.send(Message::text(r#"{"id":0,"result":{}}"#)).unwrap();
            ws.read().unwrap();
            ws.get_mut().shutdown(Shutdown::Both).unwrap();
            let (mut next, _) = listener.accept().unwrap();
            next.set_read_timeout(Some(PATIENCE)).unwrap();
            for line in BufReader::new(&next).lines() {
                if line.unwrap().is_empty() {
                    break;
                }
            }
            next.write_all(b"HTTP/1.1 401 Unauthorized\r\n\r\n")
                .unwrap();
            listener
        });
        let home = Path::new("W:/synthetic");
        let _hold = Link::attach(home, &place).unwrap();
        let listener = handle.join().unwrap();
        assert_eq!(
            Link::attach(home, &place).err().unwrap().kind(),
            PermissionDenied
        );
        listener.set_nonblocking(true).unwrap();
        assert_eq!(listener.accept().unwrap_err().kind(), WouldBlock);
    }

    #[test]
    fn a_partial_frame_allows_writes_and_half_close_ends_the_reader() {
        let (listener, place) = server();
        let handle = thread::spawn(move || {
            let (s, _) = listener.accept().unwrap();
            s.set_read_timeout(Some(PATIENCE)).unwrap();
            let mut ws = tungstenite::accept(s).unwrap();
            ws.get_mut()
                .write_all(b"\x01\x02hu\x89\x01p\x80\x01")
                .unwrap();
            for _ in 0..2 {
                match ws.read().unwrap() {
                    Message::Text(t) => assert_eq!(t, "out"),
                    Message::Pong(b) => assert_eq!(&b[..], b"p"),
                    _ => panic!("unexpected frame"),
                }
            }
            ws.get_mut().write_all(b"b").unwrap();
            ws.get_mut().shutdown(Shutdown::Write).unwrap();
        });
        let wire = Wire::open(&place).unwrap();
        wire.ready().unwrap();
        let reader = wire.clone();
        let read = thread::spawn(move || {
            assert_eq!(&reader.receive().unwrap()[..], b"hub");
            assert!(reader.receive().is_err());
        });
        thread::sleep(Duration::from_millis(30));
        wire.send("out".into()).unwrap();
        read.join().unwrap();
        handle.join().unwrap();
    }
}
