//! The real hub, started through pipes as the desktop app starts it.
use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    net::TcpStream,
    os::windows::process::CommandExt,
    path::PathBuf,
    process::{Child, ChildStdout, Command, Stdio},
    thread::sleep,
    time::{Duration, Instant},
};

const OWNER: &str = "owner-0123456789abcdef";
const CLIENT: &str = "client-0123456789abcdef";
const LINKED: [&str; 3] = ["--supervised", "--shutdown-on-stdin-close", "--desktop"];

/// A directory of its own, with its own copy of the program.
struct Place(PathBuf);
impl Place {
    fn new(name: &str) -> Self {
        let root = std::env::temp_dir();
        let dir = root.join(format!("desktop-{name}-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        fs::copy(env!("CARGO_BIN_EXE_hub"), dir.join("hub.exe")).unwrap();
        let profile = json!({"v":1,"actor":"boss","token":OWNER,"profiles":{},
            "clients":[{"actor":"agent","token":CLIENT}]});
        fs::write(dir.join("profile.json"), profile.to_string()).unwrap();
        Self(dir)
    }
    fn launch(&self, flags: &[&str]) -> Child {
        const NO_WINDOW: u32 = 0x0800_0000;
        Command::new(self.0.join("hub.exe"))
            .args(["serve", "--profile"])
            .arg(self.0.join("profile.json"))
            .arg("--data-dir")
            .arg(self.0.join("data"))
            .args(flags)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .creation_flags(NO_WINDOW)
            .spawn()
            .unwrap()
    }
    fn start(&self, flags: &[&str]) -> Hub {
        let mut child = self.launch(flags);
        let mut output = BufReader::new(child.stdout.take().unwrap());
        let first = line(&mut output);
        let port = first["base_url"].as_str().unwrap();
        let port = port.rsplit(':').next().unwrap().parse().unwrap();
        Hub {
            child,
            output: Some(output),
            port,
        }
    }
}
impl Drop for Place {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn line(output: &mut impl BufRead) -> Value {
    let mut line = String::new();
    output.read_line(&mut line).unwrap();
    serde_json::from_str(&line).unwrap()
}
struct Hub {
    child: Child,
    output: Option<BufReader<ChildStdout>>,
    port: u16,
}
impl Drop for Hub {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}
impl Hub {
    fn http(&self, token: &str, path: &str, body: Option<Value>) -> (u16, Value) {
        let mut stream = TcpStream::connect(("127.0.0.1", self.port)).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let method = if body.is_some() { "POST" } else { "GET" };
        let body = body.map(|body| body.to_string()).unwrap_or_default();
        let head = format!(
            "{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nAuthorization: Bearer {token}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            self.port,
            body.len()
        );
        stream.write_all((head + &body).as_bytes()).unwrap();
        let mut answer = String::new();
        stream.read_to_string(&mut answer).unwrap();
        let (head, body) = answer.split_once("\r\n\r\n").unwrap();
        let status = head.split(' ').nth(1).unwrap().parse().unwrap();
        (status, serde_json::from_str(body).unwrap())
    }
    fn send(&self, id: &str, action: &str, payload: Value) -> (u16, Value) {
        let command = json!({"v":1,"command_id":id,"action":action,"payload":payload});
        self.http(OWNER, "/api/commands", Some(command))
    }
    fn say(&mut self, text: &str) {
        let input = self.child.stdin.as_mut().unwrap();
        input.write_all(text.as_bytes()).unwrap();
    }
    fn report(&mut self, id: &str, state: &str) {
        let report = json!({"v":1,"type":"desktop","id":id,"state":state});
        self.say(&format!("{report}\n"));
    }
    fn state(&self, id: &str) -> Value {
        let (status, body) = self.http(OWNER, &format!("/api/commands/{id}"), None);
        assert_eq!(status, 200, "{body}");
        body["state"].clone()
    }
    fn until(&self, id: &str, state: &str) {
        let end = Instant::now() + Duration::from_secs(10);
        while self.state(id) != state {
            assert!(Instant::now() < end, "{id} never was {state}");
            sleep(Duration::from_millis(20));
        }
    }
    fn code(&mut self) -> i32 {
        let end = Instant::now() + Duration::from_secs(15);
        loop {
            if let Some(status) = self.child.try_wait().unwrap() {
                return status.code().unwrap();
            }
            assert!(Instant::now() < end, "the hub does not stop");
            sleep(Duration::from_millis(20));
        }
    }
    fn close(mut self) {
        drop(self.child.stdin.take());
        assert_eq!(self.code(), 0);
    }
}

#[test]
fn only_a_supervised_start_can_be_the_desktops() {
    let place = Place::new("flags");
    for flags in [&LINKED[2..], &LINKED[1..], &[LINKED[0], LINKED[2]]] {
        let done = place.launch(flags).wait_with_output().unwrap();
        assert_eq!((done.status.code(), done.stdout.len()), (Some(3), 0));
        assert!(String::from_utf8_lossy(&done.stderr).contains("--desktop"));
    }
    // An ordinary supervisor stays one, whatever it writes.
    let mut hub = place.start(&LINKED[..2]);
    let healthy = json!({"ok":true,"v":1,"socket_dropped_bytes":0});
    assert_eq!(hub.http(OWNER, "/health", None), (200, healthy));
    let (status, body) = hub.send("a", "desktop", json!({"op":"restart"}));
    assert_eq!(
        (status, &body["code"]),
        (409, &json!("desktop_unavailable"))
    );
    assert_eq!(hub.http(OWNER, "/api/commands/a", None).0, 404);
    hub.report("a", "restarted");
    hub.close();
}

#[test]
fn requests_and_reports_cross_the_pipe_and_a_restart() {
    let place = Place::new("link");
    let mut hub = place.start(&LINKED);
    let healthy = json!({"ok":true,"v":1,"socket_dropped_bytes":0,"desktop":true});
    assert_eq!(hub.http(OWNER, "/health", None), (200, healthy));
    assert_eq!(
        hub.http(CLIENT, "/health", None).1,
        json!({"ok":true,"v":1})
    );
    assert_eq!(hub.http("nobody", "/health", None).0, 401);

    let summary = "/api/desktop/summary";
    let none =
        json!({"v":1,"seq":0,"counts":{"live":0,"waiting":0,"running":0,"starting":0},"waits":[]});
    assert_eq!(hub.http(OWNER, summary, None), (200, none.clone()));
    let (status, body) = hub.http(CLIENT, summary, None);
    assert_eq!((status, &body["code"]), (403, &json!("owner_only")));
    for bad in ["after=x", "timeout=301", "limit=1"] {
        assert_eq!(hub.http(OWNER, &format!("{summary}?{bad}"), None).0, 400);
    }
    let began = Instant::now();
    let poll = format!("{summary}?after=0&timeout=0.5");
    assert_eq!(hub.http(OWNER, &poll, None), (200, none));
    assert!(began.elapsed() >= Duration::from_millis(400));

    // The desktop does not read. That fills the pipe and then the queue, and
    // delays nobody.
    let exe = format!("X:\\{}.exe", "n".repeat(900));
    let ask = json!({"op":"preview","exe":exe});
    let mut sent = 0;
    loop {
        let began = Instant::now();
        let (status, body) = hub.send(&format!("r{sent}"), "desktop", ask.clone());
        assert!(began.elapsed() < Duration::from_secs(2));
        if status != 200 {
            assert_eq!(
                (status, &body["code"]),
                (409, &json!("desktop_unavailable"))
            );
            break;
        }
        assert_eq!(
            body,
            json!({"v":1,"command_id":format!("r{sent}"),"op":"preview","state":"accepted"})
        );
        sent += 1;
        assert!(sent < 200, "the queue has no end");
    }
    assert_eq!(hub.http(OWNER, "/health", None).0, 200);
    // A repeat of an accepted one needs no room and is not sent again.
    assert_eq!(
        hub.send("r0", "desktop", ask.clone()).1["state"],
        "accepted"
    );
    let mut output = hub.output.take().unwrap();
    for n in 0..sent {
        let request = line(&mut output);
        assert_eq!(
            (&request["type"], &request["id"]),
            (&json!("desktop"), &json!(format!("r{n}")))
        );
        assert_eq!(request["payload"]["exe"], exe);
    }
    assert_eq!(hub.send("last", "desktop", json!({"op":"restart"})).0, 200);
    assert_eq!(line(&mut output)["id"], "last");

    let long =
        json!({"v":1,"type":"desktop","id":"r1","state":"replaced","message":"x".repeat(20_000)});
    hub.say(&format!("noise\n{long}\n"));
    hub.report("nobody", "failed");
    hub.report("r0", "confirming");
    hub.until("r0", "confirming");
    assert_eq!(
        hub.state("r1"),
        "accepted",
        "a line over the limit was used"
    );
    hub.report("r0", "cancelled");
    hub.report("r0", "working");
    hub.report("last", "working");
    hub.until("last", "working");
    assert_eq!(hub.state("r0"), "cancelled");

    let (status, body) = hub.send("last.restart", "restart", json!({}));
    assert_eq!((status, &body["state"]), (200, &json!("restarting")));
    assert_eq!(body["sessions"], json!([]));
    assert_eq!(hub.code(), 75);
    assert_eq!(output.read_to_end(&mut vec![]).unwrap(), 0);
    let mut hub = place.start(&LINKED);
    for (id, state) in [
        ("last.restart", "restarted"),
        ("r0", "cancelled"),
        ("r1", "unconfirmed"),
        ("last", "unconfirmed"),
    ] {
        assert_eq!(hub.state(id), state, "{id}");
    }
    hub.report("last", "restarted");
    hub.until("last", "restarted");
    hub.close();
}

#[test]
fn a_desktop_that_is_gone_gets_no_requests_and_its_last_word_counts() {
    let place = Place::new("gone");
    let mut hub = place.start(&LINKED);
    drop(hub.output.take());
    assert_eq!(hub.send("a", "desktop", json!({"op":"restart"})).0, 200);
    hub.until("a", "unconfirmed");
    let (status, body) = hub.send("b", "desktop", json!({"op":"restart"}));
    assert_eq!(
        (status, &body["code"]),
        (409, &json!("desktop_unavailable"))
    );
    assert_eq!(hub.http(OWNER, "/health", None).0, 200);
    // Its last report is saved before the end of the pipe stops the hub.
    hub.report("a", "failed");
    hub.close();
    let hub = place.start(&LINKED);
    assert_eq!(hub.state("a"), "failed");
    hub.close();
}
