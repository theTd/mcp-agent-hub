use super::*;
use std::io::Write;
use std::net::{Shutdown, TcpListener, TcpStream};
use std::sync::Mutex;

use serde_json::json;

type Reply = (u16, String);
type Handler = Box<dyn Fn(&str, &str) -> Reply + Send>;

/// Answer one request. Fully drained and half-closed on purpose: closing a socket that still holds
/// unread request bytes makes Windows reset the connection, and the client would report a send
/// error instead of the status these tests assert on.
fn serve_request(mut stream: TcpStream, handler: &Handler, seen: &Mutex<Vec<String>>) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let Ok(copy) = stream.try_clone() else {
        return;
    };
    let mut reader = BufReader::new(copy);
    let mut line = String::new();
    let _ = reader.read_line(&mut line);
    let mut parts = line.split_whitespace();
    let (Some(method), Some(path)) = (parts.next(), parts.next()) else {
        return;
    };
    let (mut length, mut authorized) = (0usize, false);
    loop {
        let mut header = String::new();
        if reader.read_line(&mut header).is_err() || header.trim().is_empty() {
            break;
        }
        let header = header.trim().to_ascii_lowercase();
        if let Some(value) = header.strip_prefix("content-length:") {
            length = value.trim().parse().unwrap_or(0);
        }
        authorized |= header == format!("authorization: bearer {TEST_TOKEN}");
    }
    let mut body = vec![0u8; length];
    let _ = reader.read_exact(&mut body);
    seen.lock().unwrap().push(format!("{method} {path}"));
    let (status, text) = if authorized {
        handler(method, path)
    } else {
        (401, "{}".into())
    };
    if status == 0 {
        return; // The hub went away without an answer.
    }
    let _ = write!(
        stream,
        "HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}",
        text.len()
    );
    let _ = stream.shutdown(Shutdown::Write);
    let _ = std::io::copy(&mut stream, &mut std::io::sink());
}

const TEST_TOKEN: &str = "synthetic-token-0001";

/// A loopback endpoint that records the requests it saw.
pub(crate) struct FakeHub {
    pub port: u16,
    seen: Arc<Mutex<Vec<String>>>,
    stop: Arc<AtomicBool>,
    handle: Option<std::thread::JoinHandle<()>>,
}

impl FakeHub {
    pub fn new(handler: impl Fn(&str, &str) -> Reply + Send + 'static) -> Self {
        let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind a fake hub");
        let port = listener.local_addr().unwrap().port();
        let seen = Arc::new(Mutex::new(Vec::new()));
        let stop = Arc::new(AtomicBool::new(false));
        let (paths, stopping) = (seen.clone(), stop.clone());
        let handler: Handler = Box::new(handler);
        let handle = std::thread::spawn(move || {
            for stream in listener.incoming() {
                if stopping.load(Ordering::SeqCst) {
                    break;
                }
                if let Ok(stream) = stream {
                    serve_request(stream, &handler, &paths);
                }
            }
        });
        Self {
            port,
            seen,
            stop,
            handle: Some(handle),
        }
    }

    /// One running session, and `restart` / `receipt` as the answers to the command and its lookup.
    fn restarting(restart: Reply, receipt: Reply) -> Self {
        Self::new(move |method, path| match (method, path) {
            ("GET", "/api/desktop/summary") => (200, summary(1)),
            ("POST", "/api/commands") => restart.clone(),
            ("GET", "/api/commands/test-restart") => receipt.clone(),
            _ => (404, "{}".into()),
        })
    }

    pub fn seen(&self) -> Vec<String> {
        self.seen.lock().unwrap().clone()
    }
}

impl Drop for FakeHub {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        let _ = TcpStream::connect(("127.0.0.1", self.port));
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }
}

pub(crate) fn summary(live: usize) -> String {
    let counts = json!({"live": live, "waiting": 0, "running": live, "starting": 0});
    json!({"v": 1, "seq": 1, "counts": counts, "waits": []}).to_string()
}

fn unused_port() -> u16 {
    TcpListener::bind(("127.0.0.1", 0))
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

/// An owned hub whose process is `cmd /c <script>`; its stdin is not a stop signal. A fake endpoint
/// of this test process answers for it.
pub(crate) fn owned_for_test(port: u16, dir: &Path, script: &str) -> OwnedHub {
    let job = HubJob::new_kill_on_close().expect("job object");
    let mut cmd = Command::new("cmd.exe");
    cmd.args(["/d", "/c", script])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let child = windows_process::spawn_in_job(&mut cmd, &job).expect("spawn a stand-in hub");
    #[cfg(feature = "portable")]
    let (launch_path, record) = {
        let cfg = HubConfig {
            hub_exe: dir.join("hub.exe"),
            assets: dir.join("static"),
            profile: dir.join("profile.json"),
            data_dir: dir.join("data"),
            port,
        };
        let path = dir.join("launch.json");
        let record = crate::hub_config::LaunchRecord::prepared(&cfg)
            .with_owner(child.id(), std::process::id())
            .unwrap();
        crate::hub_config::write_launch_record(&path, &record).unwrap();
        (path, record)
    };
    #[cfg(not(feature = "portable"))]
    let _ = dir;
    OwnedHub {
        child,
        process: ProcessRef::open(
            windows_process::process_identity(std::process::id()).expect("this process"),
        )
        .expect("this process"),
        job,
        input: None,
        announced: Announcement::default(),
        token: Token::for_test(TEST_TOKEN),
        capability: Token::for_test("synthetic-window-0001"),
        port,
        #[cfg(feature = "portable")]
        run_id: "0123456789abcdef0123456789abcdef".into(),
        #[cfg(feature = "portable")]
        _data_lock: File::create(dir.join("data.lock")).unwrap(),
        #[cfg(feature = "portable")]
        launch_path,
        #[cfg(feature = "portable")]
        record: Some(record),
    }
}

pub(crate) const STAYS: &str = "ping -n 45 127.0.0.1 >nul";
const EXITS_FOR_RESTART: &str = "exit 75";
const CRASHES: &str = "exit 1";

fn restart(
    hub: OwnedHub,
    expected: Option<usize>,
) -> (Result<StopReport, (OwnedHub, RestartError)>, bool) {
    // The log is where an accepted restart shows first.
    let accepted = AtomicBool::new(false);
    let request = RestartRequest {
        id: "test-restart",
        expected_live_session_count: expected,
    };
    let result = tauri::async_runtime::block_on(hub.stop_for_graceful_restart(&request, &|line| {
        accepted.fetch_or(line == "graceful restart accepted", Ordering::SeqCst);
    }));
    (result, accepted.into_inner())
}

/// The hub was handed back, still running and still recorded, and nothing claimed acceptance.
fn assert_handed_back(
    outcome: (Result<StopReport, (OwnedHub, RestartError)>, bool),
    dir: &Path,
) -> RestartError {
    let (Err((mut hub, error)), accepted) = outcome else {
        panic!("an unaccepted restart must not stop the hub")
    };
    assert!(!accepted);
    assert!(
        hub.exit_status().is_none(),
        "the hub must keep running: {error}"
    );
    assert_eq!(
        dir.join("launch.json").is_file(),
        cfg!(feature = "portable")
    );
    error
}

#[test]
fn a_refused_restart_hands_the_running_hub_back() {
    for (status, body) in [(409, r#"{"v":1,"code":"busy"}"#), (403, "{}"), (404, "{}")] {
        let hub = FakeHub::restarting((status, body.into()), (404, "{}".into()));
        let dir = tempfile::tempdir().unwrap();
        let outcome = restart(owned_for_test(hub.port, dir.path(), STAYS), None);
        let error = assert_handed_back(outcome, dir.path());
        assert!(
            matches!(error, RestartError::Refused(_)),
            "{status}: {error:?}"
        );
        assert_eq!(hub.seen(), ["POST /api/commands"], "asked exactly once");
    }
}

#[test]
fn a_changed_session_count_is_never_sent_as_a_restart() {
    let hub = FakeHub::restarting((500, "{}".into()), (404, "{}".into()));
    let dir = tempfile::tempdir().unwrap();
    let outcome = restart(owned_for_test(hub.port, dir.path(), STAYS), Some(2));
    assert_eq!(
        assert_handed_back(outcome, dir.path()),
        RestartError::SessionCountChanged
    );
    assert_eq!(hub.seen(), ["GET /api/desktop/summary"]);
}

#[test]
fn an_unreachable_hub_is_left_alone() {
    let dir = tempfile::tempdir().unwrap();
    let outcome = restart(owned_for_test(unused_port(), dir.path(), STAYS), None);
    assert!(matches!(
        assert_handed_back(outcome, dir.path()),
        RestartError::Refused(_)
    ));
}

#[test]
fn only_the_receipt_of_this_very_restart_settles_a_lost_answer() {
    let restarting = (200, r#"{"v":1,"state":"restarting"}"#.to_string());
    let nothing = (404, "{}".to_string());
    for (script, receipt, accepted) in [
        (STAYS, restarting, Some(true)),
        (STAYS, nothing.clone(), None),
        // It exited for somebody else's restart: that is no answer to this one.
        (EXITS_FOR_RESTART, nothing.clone(), Some(false)),
        (CRASHES, nothing, Some(false)),
    ] {
        let hub = FakeHub::restarting((0, String::new()), receipt);
        let dir = tempfile::tempdir().unwrap();
        let mut owned = owned_for_test(hub.port, dir.path(), script);
        if script != STAYS {
            // On a busy machine the process may take longer to end than the lookup waits.
            let deadline = Instant::now() + Duration::from_secs(30);
            while owned.exit_status().is_none() {
                assert!(Instant::now() < deadline, "{script} never ended");
                std::thread::sleep(Duration::from_millis(20));
            }
        }
        let settled = tauri::async_runtime::block_on(async {
            let api = owned.api();
            let answer = api.restart("test-restart").await;
            assert_eq!(answer, Err(RestartError::Unconfirmed));
            owned.restart_took_effect(&api, "test-restart").await
        });
        assert_eq!(settled, accepted, "{script}");
    }
}

/// Stop a hub that accepted, or did not accept, a restart. Its port is `port` from then on.
fn finished(script: &str, accepted: bool, port: u16, wait: Duration) -> StopReport {
    let dir = tempfile::tempdir().unwrap();
    let owned = owned_for_test(port, dir.path(), script);
    let report = tauri::async_runtime::block_on(owned.finish_stop(accepted, wait, &|_| {}));
    assert!(!dir.path().join("launch.json").exists(), "{script}");
    report
}

#[test]
fn only_a_confirmed_exit_for_this_restart_counts_as_restarting() {
    let done = finished(EXITS_FOR_RESTART, true, unused_port(), GRACEFUL_STOP_WAIT);
    assert_eq!(done.exit, Some(RESTART_EXIT_CODE));
    assert!(done.restarting(), "{done}");
    // The code alone may belong to another command.
    let other = finished(EXITS_FOR_RESTART, false, unused_port(), GRACEFUL_STOP_WAIT);
    assert!(!other.restarting(), "{other}");
    // It accepted, then crashed.
    let crashed = finished(CRASHES, true, unused_port(), GRACEFUL_STOP_WAIT);
    assert_eq!(crashed.exit, Some(1));
    assert!(!crashed.restarting(), "{crashed}");
    // It accepted, then hung, and its job had to end it.
    let hung = finished(STAYS, true, unused_port(), Duration::from_millis(300));
    assert_eq!(hung.exit, None);
    assert!(!hung.restarting(), "{hung}");
    // Somebody still listens on its port.
    let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
    let port = listener.local_addr().unwrap().port();
    let held = finished(EXITS_FOR_RESTART, true, port, GRACEFUL_STOP_WAIT);
    assert_eq!((held.exit, held.port_released), (Some(75), false));
    assert!(!held.restarting(), "{held}");
}

#[cfg(feature = "portable")]
#[test]
fn a_stop_leaves_the_launch_record_of_another_hub_alone() {
    let dir = tempfile::tempdir().unwrap();
    let owned = owned_for_test(unused_port(), dir.path(), EXITS_FOR_RESTART);
    let path = dir.path().join("launch.json");
    let mut next = crate::hub_config::recover_launch_record(&path)
        .unwrap()
        .unwrap();
    next.creation_time += 1;
    crate::hub_config::write_launch_record(&path, &next).unwrap();
    tauri::async_runtime::block_on(owned.finish_stop(true, GRACEFUL_STOP_WAIT, &|_| {}));
    assert_eq!(
        crate::hub_config::recover_launch_record(&path),
        Ok(Some(next))
    );
}

#[test]
fn only_whole_lines_after_the_announcement_are_requests() {
    let request = |id: &str| {
        format!(r#"{{"v":1,"type":"desktop","id":"{id}","payload":{{"op":"restart"}}}}"#) + "\n"
    };
    let first = "{\"v\":1,\"base_url\":\"http://127.0.0.1:4465\"}\n";
    let long = format!("{}{}", " ".repeat(MAX_LINE), request("long"));
    let output = format!(
        "{first}{}plain output\n{long}{}{}",
        request("one"),
        request("two"),
        request("cut").trim_end()
    );
    let follow = |output: String| {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("hub.log");
        let (send, receive) = std::sync::mpsc::channel();
        let log = File::create(&path).unwrap();
        let announced = follow_stdout(std::io::Cursor::new(output), log, 4465, move |request| {
            send.send(request.id).unwrap();
        })
        .unwrap();
        // The thread drops its sender when the output ends.
        let requests: Vec<String> = receive.iter().collect();
        let written = std::fs::read_to_string(path).unwrap();
        (announced.get().cloned(), requests, written)
    };
    let (announced, requests, written) = follow(output);
    assert_eq!(announced, Some(Ok(())));
    assert_eq!(requests, ["one", "two"]);
    assert!(written.contains("plain output") && !written.contains(r#""id":"one""#));
    // A request is no announcement, so nothing it asks for happens.
    let (announced, requests, _) = follow(request("early"));
    assert!(matches!(announced, Some(Err(_))) && requests.is_empty());
}

#[test]
fn readiness_needs_the_exact_announcement_and_our_token() {
    let line = |text: &str| check_first_line(text.as_bytes(), 4465);
    assert!(line("{\"v\":1,\"base_url\":\"http://127.0.0.1:4465\"}\n").is_ok());
    for wrong in [
        r#"{"v":1,"base_url":"http://127.0.0.1:4466"}"#,
        r#"{"v":1,"base_url":"http://localhost:4465"}"#,
        r#"{"v":2,"base_url":"http://127.0.0.1:4465"}"#,
        "listening",
    ] {
        assert!(line(wrong).is_err(), "{wrong}");
    }

    let hub = FakeHub::new(|_, path| match path {
        "/health" => (200, r#"{"ok":true,"v":1}"#.into()),
        _ => (404, "{}".into()),
    });
    // An early exit and a wrong announcement both end the wait at once.
    let api = crate::hub_api::api_for_test(hub.port, TEST_TOKEN);
    let wait = |announced: Announcement, exited: Option<&str>| {
        let exited = exited.map(str::to_owned);
        let cancel = AtomicBool::new(false);
        match tauri::async_runtime::block_on(wait_ready(&api, &announced, &cancel, || {
            exited.clone()
        })) {
            Ok(info) => Ok(info.port),
            Err(ReadyError::Failed(error)) => Err(error),
            Err(ReadyError::Cancelled) => panic!("not cancelled"),
        }
    };
    assert_eq!(wait(Arc::new(OnceLock::from(Ok(()))), None), Ok(hub.port));
    assert_eq!(
        wait(Arc::new(OnceLock::from(Err("wrong".into()))), None),
        Err("wrong".into())
    );
    assert!(wait(Announcement::default(), Some("9"))
        .unwrap_err()
        .contains('9'));
}

#[test]
fn the_hub_starts_supervised_without_credentials_or_foreign_settings() {
    let cfg = HubConfig {
        hub_exe: "hub.exe".into(),
        assets: "static".into(),
        profile: "profile.json".into(),
        data_dir: "data".into(),
        port: 4465,
    };
    let args = serve_args(&cfg).join(std::ffi::OsStr::new(" "));
    let expected = "serve --listen 127.0.0.1:4465 --profile profile.json --data-dir data \
         --assets static --supervised --shutdown-on-stdin-close";
    let desktop = if cfg!(feature = "portable") {
        " --desktop"
    } else {
        ""
    };
    assert_eq!(args, format!("{expected}{desktop}").as_str());
    // Cargo's own variables stand in for "anything else": they must survive.
    let mut cmd = Command::new("unused");
    scrub_environment(&mut cmd);
    for (name, value) in cmd.get_envs() {
        let name = name.to_string_lossy().to_ascii_uppercase();
        assert!(value.is_none(), "{name} is only ever removed");
        assert!(!name.starts_with("CARGO") && name != "PATH", "{name}");
    }
}

/// `HUB_DESKTOP_TEST_HUB_EXE=<absolute hub.exe> cargo test -- --ignored live_hub`. Uses a random
/// loopback port, the default profile and a temporary data directory; starts no engine.
#[test]
#[ignore = "needs a real hub.exe"]
fn live_hub_restarts_under_supervision_and_never_outlives_its_owner() {
    let exe = std::env::var_os("HUB_DESKTOP_TEST_HUB_EXE").expect("HUB_DESKTOP_TEST_HUB_EXE");
    let root = tempfile::tempdir().unwrap();
    let logs = root.path().join("logs");
    let cfg = HubConfig {
        hub_exe: exe.into(),
        assets: root.path().join("static"),
        profile: root.path().join("private").join("hub-profile.json"),
        data_dir: root.path().join("data"),
        port: unused_port(),
    };
    std::fs::create_dir(&cfg.assets).unwrap();
    std::fs::create_dir_all(&cfg.data_dir).unwrap();
    std::fs::write(cfg.assets.join("index.html"), "<!doctype html>").unwrap();
    let log = |line: &str| eprintln!("{line}");
    #[cfg(feature = "portable")]
    let (requests, mut inbox) = tokio::sync::mpsc::channel(4);
    let start = || async {
        let mut hub = OwnedHub::launch(
            &cfg,
            &logs,
            #[cfg(feature = "portable")]
            Claim {
                data_lock: File::create(root.path().join("data.lock")).unwrap(),
                requests: requests.clone(),
            },
            &log,
        )
        .unwrap();
        let (api, announced) = (hub.api(), hub.announcement());
        let cancel = AtomicBool::new(false);
        let ready = wait_ready(&api, &announced, &cancel, || {
            hub.exit_status().map(exit_text)
        });
        match ready.await {
            Ok(info) => assert_eq!(info.pid, hub.hub_identity().unwrap().pid),
            Err(ReadyError::Failed(error)) => panic!("{error}"),
            Err(ReadyError::Cancelled) => unreachable!(),
        }
        assert!(hub.is_listening());
        let summary = hub.api().summary(None).await.unwrap();
        assert_eq!((summary.counts, summary.waits), Default::default());
        hub
    };
    let gone = |identity| {
        assert!(!windows_process::process_is_alive(identity));
        assert_eq!(windows_process::listening_pid(cfg.port), None);
    };
    tauri::async_runtime::block_on(async {
        let hub = start().await;
        let (first, token) = (hub.hub_identity().unwrap(), hub.token.as_str().to_owned());
        assert_ne!(hub.capability().as_str(), token);
        // The page's own token means nothing to the hub.
        for stranger in [
            hub.capability().clone(),
            Token::for_test("synthetic-token-0002"),
        ] {
            let api = HubApi::new(cfg.port, &stranger, hub.process.clone());
            let refused = api.health(PROBE_TIMEOUT).await.unwrap_err().to_string();
            assert!(refused.contains("401"), "{refused}");
        }

        // The hub answers, exits with the restart code, and its successor settles the receipt.
        let request = RestartRequest {
            id: "live-restart",
            expected_live_session_count: Some(0),
        };
        let Ok(report) = hub.stop_for_graceful_restart(&request, &log).await else {
            panic!("an idle supervised hub accepts a restart");
        };
        assert!(report.restarting(), "{report}");
        gone(first);
        let hub = start().await;
        assert_eq!(hub.token.as_str(), token);
        let receipt = hub.api().receipt("live-restart").await.unwrap();
        assert_eq!(receipt["state"], "restarted");
        assert_eq!(crate::hub_wire::lost(&receipt), Some((0, vec![])));

        // The app ends without a graceful stop: its job takes the hub along.
        let second = hub.hub_identity().unwrap();
        hub.terminate();
        assert!(wait_port_free(cfg.port, PORT_RELEASE_WAIT).await);
        gone(second);

        let hub = start().await;
        #[cfg(feature = "portable")]
        live_requests(&hub, &mut inbox).await;
        #[cfg(feature = "portable")]
        live_command_line_preview(&cfg, &hub, &mut inbox).await;
        #[cfg(feature = "portable")]
        let hub = {
            // The app replaces the hub in the middle of the command, which sees it through.
            let words = ["--command-id", "cli-2", "--no-auto-upgrade"];
            let asked = command_line(&cfg, &token, &words);
            let request = asked_for(&mut inbox).await;
            assert_eq!(request.payload.op, crate::hub_wire::Op::Restart);
            assert!(!request.payload.auto_upgrade);
            let own = RestartRequest {
                id: &crate::hub_wire::restart_id(&request.id),
                expected_live_session_count: Some(0),
            };
            let Ok(report) = hub.stop_for_graceful_restart(&own, &log).await else {
                panic!("an idle hub accepts it");
            };
            assert!(report.restarting(), "{report}");
            let hub = start().await;
            let receipt = hub.api().receipt(own.id).await.unwrap();
            assert_eq!(receipt["state"], "restarted");
            let mut done = Report::new("cli-2", State::Restarted);
            done.result = Some(json!({"sessions": {"kept": 0, "lost": []}}));
            assert!(hub.report(&done));
            let (code, answer) = asked.await.unwrap();
            assert_eq!((code, &answer["state"]), (Some(0), &json!("restarted")));
            assert!(inbox.try_recv().is_err(), "one command, one request");
            hub
        };
        let third = hub.hub_identity().unwrap();
        let report = hub.stop_gracefully(&log).await;
        assert_eq!((report.exit, report.port_released), (Some(0), true));
        gone(third);
        let written = std::fs::read_to_string(hub_log::hub_log_path(&logs)).unwrap();
        assert!(
            !written.contains(&token),
            "the token must not reach hub.log"
        );
    });
}

/// A request of the owner comes out of the pipe once, and the report goes back onto its receipt.
#[cfg(feature = "portable")]
async fn live_requests(hub: &OwnedHub, inbox: &mut tokio::sync::mpsc::Receiver<HubRequest>) {
    let api = hub.api();
    let body = json!({"v":1,"command_id":"live-1","action":"desktop","payload":{"op":"preview"}})
        .to_string();
    let submit = || async {
        let headers = [("content-type".to_owned(), "application/json".to_owned())];
        let request = crate::hub_api::Outgoing {
            method: "POST",
            target: "/api/commands",
            headers: &headers,
            body: body.as_bytes(),
            authorized: true,
        };
        let answer = api.send(request, PROBE_TIMEOUT).await.unwrap();
        let receipt: Value = serde_json::from_slice(&answer.body).unwrap();
        (answer.status, receipt["state"].clone())
    };
    assert_eq!(submit().await, (200, json!("accepted")));
    let request = tokio::time::timeout(PROBE_TIMEOUT, inbox.recv())
        .await
        .expect("the hub passes the request on")
        .unwrap();
    assert_eq!(request.run_id, hub.run_id);
    assert_eq!(request.request.id, "live-1");
    let mut report = Report::new("live-1", State::Refused);
    report.code = Some("update_busy".into());
    assert!(hub.report(&report));
    let deadline = Instant::now() + PROBE_TIMEOUT;
    while api.receipt("live-1").await.unwrap()["state"] != "refused" {
        assert!(Instant::now() < deadline, "the report never arrived");
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    // The same command again finds that receipt and asks for nothing.
    assert_eq!(submit().await.1, "refused");
    assert!(inbox.try_recv().is_err());
}

#[cfg(feature = "portable")]
async fn asked_for(
    inbox: &mut tokio::sync::mpsc::Receiver<HubRequest>,
) -> crate::hub_wire::Request {
    let request = tokio::time::timeout(Duration::from_secs(10), inbox.recv());
    request.await.expect("a request").unwrap().request
}

/// `hub restart …` as a person runs it: its exit code and what it printed.
#[cfg(feature = "portable")]
fn command_line(
    cfg: &HubConfig,
    token: &str,
    words: &[&str],
) -> tauri::async_runtime::JoinHandle<(Option<i32>, Value)> {
    let child = std::process::Command::new(&cfg.hub_exe)
        .args(["restart", "--timeout-seconds", "30"])
        .args(words)
        .env("HUB_API_URL", format!("http://127.0.0.1:{}", cfg.port))
        .env("HUB_TOKEN", token)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    tauri::async_runtime::spawn_blocking(move || {
        let output = child.wait_with_output().unwrap();
        let answer = serde_json::from_slice(&output.stdout).unwrap_or_default();
        (output.status.code(), answer)
    })
}

/// The owner gets a preview from the update controller itself. A client gets nothing at all.
#[cfg(feature = "portable")]
async fn live_command_line_preview(
    cfg: &HubConfig,
    hub: &OwnedHub,
    inbox: &mut tokio::sync::mpsc::Receiver<HubRequest>,
) {
    let profile: Value = serde_json::from_slice(&std::fs::read(&cfg.profile).unwrap()).unwrap();
    let parent = profile["clients"][0]["token"].as_str().unwrap();
    for words in [
        ["--command-id", "cli-0", "--no-auto-upgrade"],
        ["--command-id", "cli-0", "--dry-run"],
    ] {
        let (code, _) = command_line(cfg, parent, &words).await.unwrap();
        assert_eq!(code, Some(3));
        assert!(inbox.try_recv().is_err(), "a client reached the app");
    }
    let words = ["--command-id", "cli-1", "--dry-run"];
    let asked = command_line(cfg, hub.token.as_str(), &words);
    let request = asked_for(inbox).await;
    let root = cfg.data_dir.parent().unwrap();
    let report =
        crate::update_controller::requests::tests::preview_for_test(root, &hub.api(), &request)
            .await;
    assert!(hub.report(&report));
    let (code, answer) = asked.await.unwrap();
    assert_eq!((code, &answer["state"]), (Some(0), &json!("previewed")));
    assert_eq!(answer["result"]["would"], "restart");
    assert_eq!(answer["result"]["live_sessions"], 0);
}
