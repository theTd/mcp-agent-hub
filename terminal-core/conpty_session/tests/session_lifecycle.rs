//! Session mechanics that the gates in step 1 do not otherwise reach, each pinned to one review finding.
//!
//! Every case runs a console client headless through the system ConPTY — `cmd.exe`, or the crate's own
//! `detached_client` for the cases about a client that starts a console-less child: no window is opened
//! that a person would see.

use std::collections::HashMap;
use std::sync::{mpsc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use conpty_session::job_tree::{
    children_of, count_processes_named_by_parent, current_handle_count, process_name,
};
use conpty_session::{Core, CoreError, CoreOptions, JobPolicy, SessionFlags, SpawnRequest};

/// The handle and conhost counts are process-wide, so the cases in this file run one at a time: a
/// parallel spawn would otherwise look exactly like the leak these tests exist to catch.
static SERIAL: Mutex<()> = Mutex::new(());

/// Diagnostic conhost children of the test process for the leak checks. An incomplete snapshot
/// (failure or an unreadable creation time) reads as empty here; the production spawn path uses
/// `try_conhost_children_of` directly and never turns `None` into a host claim.
fn conhost_children_of(parent_pid: u32) -> Vec<(u32, u64)> {
    conpty_session::job_tree::try_conhost_children_of(parent_pid).unwrap_or_default()
}

fn serialized() -> MutexGuard<'static, ()> {
    SERIAL
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn core() -> std::sync::Arc<Core> {
    Core::new(
        Box::new(|| true),
        Box::new(|_message: &str| {}),
        CoreOptions {
            drain_interval: Duration::from_millis(50),
            tick_interval: Duration::from_millis(5),
            ..CoreOptions::default()
        },
    )
    .expect("core")
}

fn request(id: &str, argv: &[&str]) -> SpawnRequest {
    SpawnRequest {
        session_id: id.to_string(),
        argv: argv.iter().map(|arg| arg.to_string()).collect(),
        cwd: None,
        env: std::env::vars().collect(),
        cols: 80,
        rows: 24,
        flags: SessionFlags {
            // The legacy lifecycle cases below test the kill-tree mechanics; ConPtyConsole gets
            // explicit cases at the end of this file.
            job_policy: JobPolicy::KillTree,
            ..SessionFlags::default()
        },
        seed_history: None,
        ws_prefix: None,
    }
}

fn wait_dead(core: &Core, id: &str, within: Duration) -> Option<conpty_session::DrainRecord> {
    let end = Instant::now() + within;
    while Instant::now() < end {
        if let Some(record) = core
            .drain()
            .into_iter()
            .find(|record| record.session_id == id && !record.alive)
        {
            return Some(record);
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    None
}

/// The session's raw tail once it carries `needle`: the client's `wait_for`, used as the "the child is
/// past ConPTY's start-up" signal. A cold console on Windows Server takes seconds, so a case that waits
/// for output with a fixed short deadline measures the host's speed rather than the behaviour it pins.
///
/// `raw_tail` consumes no drain record, so a death published while this waits is still in a later drain.
fn wait_for_output(core: &Core, id: &str, needle: &str, within: Duration) -> String {
    let end = Instant::now() + within;
    let mut tail = String::new();
    while Instant::now() < end {
        tail = core
            .raw_tail(id, 64 * 1024, Duration::from_millis(50))
            .unwrap_or_default();
        if tail.contains(needle) {
            return tail;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    panic!("session {id}: {needle:?} never reached the raw buffer within {within:?}; tail was {tail:?}")
}

/// B1: a child that exits on its own is reported, its last output is in the buffer first, and the id can
/// be spawned again — releasing the replaced session's console instead of leaking an HPCON, a conhost and
/// a thread. On `0a4111a` the reader blocked in `ReadFile` forever, so no record ever arrived.
#[test]
fn natural_exit_is_reported_with_its_code_and_output() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    core.spawn(request(
        "natural",
        &["cmd.exe", "/c", "echo natural-exit", "&", "exit", "7"],
    ))
    .expect("spawn");

    // The command's own output is what says the child got past ConPTY's start-up, so wait for that first:
    // a fixed 1 s from `spawn` measured the console's cold start on Windows Server instead of the exit
    // this case is about (`test_terminal_core_client.py` waits for the output the same way). `raw_tail`
    // consumes no drain record, so the death of this same run is still in a drain afterwards.
    wait_for_output(&core, "natural", "natural-exit", Duration::from_secs(15));
    let record = wait_dead(&core, "natural", Duration::from_secs(1))
        .expect("no dead record within 1 s of a child that exited on its own");
    assert_eq!(record.exit_code, Some(7), "record: {record:?}");
    assert!(!record.crashed, "record: {record:?}");

    let tail = core
        .raw_tail("natural", 4096, Duration::from_millis(50))
        .unwrap();
    assert!(record.bytes_total > 0, "record: {record:?}");
    assert!(
        tail.contains("natural-exit"),
        "the last output must be in the raw buffer before or with the death record, tail: {tail:?}"
    );

    // The natural exit left `alive = false`, so the id is spawnable again, and the old session (its reader
    // hit EOF) is released instead of leaking an HPCON, a conhost and a thread.
    let again = core
        .spawn(request("natural", &["cmd.exe", "/c", "exit", "0"]))
        .expect("respawn of a naturally exited id");
    assert!(again.pid != 0);
    // Under load the second spawn's teardown can take longer than the first; the assertion is about
    // being reported at all, not about 1 s.
    let record = wait_dead(&core, "natural", Duration::from_secs(3)).expect("second death");
    assert_eq!(record.exit_code, Some(0));

    // Both dead sessions' consoles must be gone; after a third spawn exactly one conhost belongs to this
    // process. A replaced session whose reader never returned would keep its console (and its handle).
    core.spawn(request("natural", &["cmd.exe"]))
        .expect("respawn of a naturally exited id");
    let self_pid = std::process::id();
    // `ClosePseudoConsole` makes conhost exit asynchronously, and a cold Windows Server can take seconds
    // over two consoles; 3 s measured the host's scheduler rather than the console release this pins.
    let end = Instant::now() + Duration::from_secs(10);
    while count_processes_named_by_parent(self_pid, "conhost.exe") > 1 && Instant::now() < end {
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(
        count_processes_named_by_parent(self_pid, "conhost.exe") <= 1,
        "the replaced sessions kept their consoles: {} conhost processes",
        count_processes_named_by_parent(self_pid, "conhost.exe")
    );
    core.kill_all(Duration::from_millis(2000))
        .expect("kill_all");
    core.shutdown();
}

/// B1 + should-fix 1: a failed spawn leaks nothing. On `0a4111a` the HPCON and the suspended child were
/// left behind: +27 handles and +5 `conhost.exe` per 8 failed spawns.
#[test]
fn failed_spawns_leak_no_handles_and_no_conhost() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    // Warm up once so first-use lazily loaded modules are not counted as a leak.
    let _ = core.spawn(SpawnRequest {
        cwd: Some("Z:\\hub-terminal-core-no-such-dir".to_string()),
        ..request("warm-bad-cwd", &["cmd.exe"])
    });
    std::thread::sleep(Duration::from_millis(200));
    let handles_before = current_handle_count();
    // Counted by parent: `conhost.exe` is created by the process that opened the console, so another
    // app starting one at the same moment cannot be mistaken for our leak.
    let self_pid = std::process::id();
    let conhosts_before = count_processes_named_by_parent(self_pid, "conhost.exe");

    for index in 0..8 {
        let failed = core.spawn(SpawnRequest {
            cwd: Some("Z:\\hub-terminal-core-no-such-dir".to_string()),
            ..request(&format!("bad-cwd-{index}"), &["cmd.exe"])
        });
        assert!(failed.is_err(), "a bad cwd must fail the spawn");
    }
    std::thread::sleep(Duration::from_millis(500));

    // Thread-pool and console bookkeeping handles settle a moment after the close; poll instead of
    // sampling once, and allow the two handles a warm run can hold beyond the baseline.
    let end = Instant::now() + Duration::from_secs(3);
    loop {
        let settled = current_handle_count() <= handles_before + 2
            && count_processes_named_by_parent(self_pid, "conhost.exe") <= conhosts_before;
        if settled || Instant::now() >= end {
            break;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    let handles_after = current_handle_count();
    let conhosts_after = count_processes_named_by_parent(self_pid, "conhost.exe");
    assert!(
        handles_after <= handles_before + 4,
        "8 failed spawns raised the handle count from {handles_before} to {handles_after}"
    );
    assert!(
        conhosts_after <= conhosts_before,
        "8 failed spawns left conhost processes behind: {conhosts_before} -> {conhosts_after}"
    );
    core.shutdown();
}

/// Should-fix 2: a session marked dead by a thread panic still loses its tree when `kill` runs. On
/// `0a4111a` `kill` returned the cached code and never touched the job.
#[cfg(feature = "test-hooks")]
#[test]
fn kill_still_terminates_a_tree_that_was_marked_dead() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    let reply = core
        .spawn(request("dead-then-kill", &["cmd.exe"]))
        .expect("spawn");
    let pid = reply.pid;
    assert!(job_tree_alive(pid), "cmd.exe {pid} did not start");

    // The shape of a reader panic: crashed, alive = false, exit untouched, process still running.
    let session = {
        let core_session = session_of(&core, "dead-then-kill");
        core_session.mark_crashed_for_test("reader thread panicked");
        core_session
    };
    assert!(!session.alive());
    assert!(
        job_tree_alive(pid),
        "the crash mark must not have killed the tree by itself"
    );

    let code = core
        .kill("dead-then-kill", Duration::from_millis(2000))
        .expect("kill");
    let end = Instant::now() + Duration::from_secs(2);
    while job_tree_alive(pid) && Instant::now() < end {
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(
        !job_tree_alive(pid),
        "cmd.exe {pid} survived kill of a crashed session"
    );
    // The dead marker had no code, so the kill's termination code is what the hub sees.
    assert!(
        code.is_some(),
        "a killed session reports its code: {code:?}"
    );
    core.shutdown();
}

/// Should-fix 3: `kill_all` over 10 live sessions finishes inside one budget instead of serially.
#[test]
fn kill_all_over_ten_sessions_returns_within_its_budget() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    let mut pids = Vec::new();
    for index in 0..10 {
        let reply = core
            .spawn(request(&format!("bulk-{index}"), &["cmd.exe"]))
            .expect("spawn");
        pids.push(reply.pid);
    }
    let started = Instant::now();
    core.kill_all(Duration::from_millis(2000))
        .expect("kill_all");
    let elapsed = started.elapsed();
    assert!(
        elapsed <= Duration::from_millis(2500),
        "kill_all of 10 sessions took {elapsed:?}"
    );
    for pid in pids {
        assert!(!job_tree_alive(pid), "cmd.exe {pid} survived kill_all");
    }
    core.shutdown();
}

/// Should-fix 4 as a session-level check: the queue is shared by all callers of `write`, so a full queue
/// must raise the timeout instead of reporting "0 bytes queued" (which an empty write also returns).
#[test]
fn a_full_write_queue_times_out_with_nothing_queued() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    // `ping` never reads stdin, but the input pipe only backs up once the console's own input buffer is
    // full, and ConPTY can move a small write into that buffer by itself. So the child announces that it
    // is past start-up and only then starts the `ping` that leaves stdin unread
    // (`test_terminal_core_client.py::test_gil_is_released_while_write_blocks` waits for the same
    // announcement). `cmd.exe /c` receives this one quoted argument, and cmd strips its quotes because
    // the string holds `&`/`>`, so the child runs both commands.
    core.spawn(request(
        "full-queue",
        &[
            "cmd.exe",
            "/d",
            "/c",
            "echo writer-ready & ping -n 60 127.0.0.1 >nul",
        ],
    ))
    .expect("spawn");
    wait_for_output(&core, "full-queue", "writer-ready", Duration::from_secs(15));

    // A 4 MiB write is accepted whole while the 1 MiB queue is empty (SF2) and keeps it over the cap for
    // as long as `WriteFile` blocks on the pipe, so the next one cannot fit and must time out. If ConPTY
    // finishes a write before its deadline, keep feeding it — the queue only has to stay full for one
    // whole deadline, never for every call.
    let payload = vec![b'x'; 4 * 1024 * 1024];
    let mut refused = None;
    for _ in 0..16 {
        match core.write("full-queue", &payload, Duration::from_millis(250)) {
            Ok(queued) => assert_eq!(
                queued,
                payload.len(),
                "a write is queued whole or not at all"
            ),
            Err(error) => {
                refused = Some(error);
                break;
            }
        }
    }
    match refused {
        Some(CoreError::Deadline(message)) => {
            assert!(message.contains("nothing queued"), "{message}")
        }
        Some(other) => panic!("expected a deadline error, got {other:?}"),
        None => panic!("the write queue never stayed full for a whole deadline"),
    }
    // Nothing was queued by the refused call, so the same bytes can be retried without duplication.
    assert!(
        matches!(
            core.write("full-queue", b"", Duration::from_millis(5)),
            Ok(0)
        ),
        "an empty write is not a timeout"
    );
    core.kill_all(Duration::from_millis(2000))
        .expect("kill_all");
    core.shutdown();
}

/// B2, core side: the ticker keeps notifying while another thread holds a lock the ticker does not
/// need, and `shutdown` still returns. The Python-level case lives in `test_terminal_core_client.py`,
/// where the GIL is the contended lock.
#[test]
fn shutdown_does_not_wait_for_a_notify_in_flight() {
    let _serial = serialized();
    let (started, started_rx) = mpsc::channel::<()>();
    let (release, release_rx) = mpsc::channel::<()>();
    let release_rx = std::sync::Mutex::new(Some(release_rx));
    let core = Core::new(
        Box::new(move || {
            let _ = started.send(());
            // One slow notify, then return: shutdown must not wait for a second one.
            if let Some(rx) = release_rx.lock().unwrap_or_else(|e| e.into_inner()).take() {
                let _ = rx.recv_timeout(Duration::from_secs(5));
            }
            true
        }),
        Box::new(|_message: &str| {}),
        CoreOptions {
            drain_interval: Duration::from_millis(10),
            tick_interval: Duration::from_millis(5),
            ..CoreOptions::default()
        },
    )
    .expect("core");
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    core.spawn(request(
        "notify",
        &["cmd.exe", "/c", "echo tick & ping -n 5 127.0.0.1"],
    ))
    .expect("spawn");
    started_rx
        .recv_timeout(Duration::from_secs(5))
        .expect("the ticker never notified");
    let started_at = Instant::now();
    release.send(()).expect("the notify callback is waiting");
    core.shutdown();
    assert!(
        started_at.elapsed() < Duration::from_secs(2),
        "shutdown took {:?}",
        started_at.elapsed()
    );
    core.kill_all(Duration::from_millis(2000))
        .expect("kill_all");
}

/// B1: the death record carries every byte the session ever produced, and no later record reports more.
/// `stats` reads the live counters, so after the reader is done it is the settled total.
fn assert_death_keeps_every_byte(core: &Core, id: &str) -> conpty_session::DrainRecord {
    let record = wait_dead(core, id, Duration::from_secs(3)).expect("no death record");
    assert!(!record.crashed, "record: {record:?}");
    // A late flush would still raise the live counter; give the reader a moment before comparing.
    std::thread::sleep(Duration::from_millis(300));
    let settled = core.stats(Duration::from_millis(50)).bytes_total;
    assert_eq!(
        record.bytes_total, settled,
        "the death record was published before the reader filed its last bytes: {record:?}"
    );
    let end = Instant::now() + Duration::from_millis(300);
    while Instant::now() < end {
        for later in core.drain() {
            assert!(
                later.bytes_total <= record.bytes_total,
                "a record after the death grew: {later:?} after {record:?}"
            );
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    record
}

/// B1: `kill` during a natural-exit teardown. The child exits on its own and the reaper is already
/// closing the console when `kill` arrives, which is the interleaving that published an empty record on
/// `1b593ba` (the reaper's empty slot answered "closed").
#[test]
fn kill_during_a_natural_exit_keeps_every_byte() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    // A delayed close helper holds the "closing" window open, so `kill` really races the teardown.
    #[cfg(feature = "test-hooks")]
    conpty_session::test_hooks::set_close_delay(Duration::from_millis(400));
    let reply = core
        .spawn(request(
            "kill-at-exit",
            &["cmd.exe", "/c", "echo sentinel & exit 3"],
        ))
        .expect("spawn");
    let end = Instant::now() + Duration::from_secs(5);
    while job_tree_alive(reply.pid) && Instant::now() < end {
        std::thread::sleep(Duration::from_millis(1));
    }
    assert!(
        !job_tree_alive(reply.pid),
        "cmd.exe {} never exited",
        reply.pid
    );
    let code = core
        .kill("kill-at-exit", Duration::from_millis(2000))
        .expect("kill");
    assert_eq!(code, Some(3), "kill reported {code:?}");
    assert_death_keeps_every_byte(&core, "kill-at-exit");
    #[cfg(feature = "test-hooks")]
    conpty_session::test_hooks::set_close_delay(Duration::ZERO);
    core.shutdown();
}

/// B1, with bytes in flight: an exit right after a ~64 KiB burst, `kill` racing the teardown. This is the
/// case where publishing before the reader's last read loses a visible amount of output.
#[test]
fn an_exit_right_after_a_burst_keeps_every_byte() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    #[cfg(feature = "test-hooks")]
    conpty_session::test_hooks::set_close_delay(Duration::from_millis(400));
    let reply = core
        .spawn(request(
            "burst",
            &[
                "cmd.exe",
                "/c",
                "for /L %i in (1,1,2000) do @echo 0123456789012345678901234567890123456789",
            ],
        ))
        .expect("spawn");
    let end = Instant::now() + Duration::from_secs(20);
    while job_tree_alive(reply.pid) && Instant::now() < end {
        std::thread::sleep(Duration::from_millis(1));
    }
    assert!(!job_tree_alive(reply.pid), "the burst child never exited");
    let _ = core.kill("burst", Duration::from_millis(2000));
    let record = assert_death_keeps_every_byte(&core, "burst");
    assert!(
        record.bytes_total >= 64 * 1024,
        "the burst never reached 64 KiB: {record:?}"
    );
    #[cfg(feature = "test-hooks")]
    conpty_session::test_hooks::set_close_delay(Duration::ZERO);
    core.shutdown();
}

/// SF2: a single write larger than the queue cap (1 MiB by default) is accepted whole when nothing is
/// queued — a paste behaves as it did under pywinpty — and a second one while the first is still queued
/// is a `Timeout` with nothing queued. On `1b593ba` the first one could never succeed.
#[test]
fn an_oversize_write_is_accepted_on_an_idle_session() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    // `ping` never reads stdin, so the input pipe backs up and the chunk stays queued.
    core.spawn(request(
        "paste",
        &["cmd.exe", "/c", "ping", "-n", "60", "127.0.0.1"],
    ))
    .expect("spawn");
    std::thread::sleep(Duration::from_millis(300));
    let payload = vec![b'x'; 2 * 1024 * 1024];
    match core.write("paste", &payload, Duration::from_millis(200)) {
        Ok(queued) => assert_eq!(
            queued,
            payload.len(),
            "a 2 MiB write into an idle queue must be accepted whole"
        ),
        Err(error) => panic!("a 2 MiB write into an idle queue was refused: {error}"),
    }
    match core.write("paste", &payload, Duration::from_millis(200)) {
        Err(CoreError::Deadline(message)) => {
            assert!(message.contains("nothing queued"), "{message}")
        }
        other => {
            panic!("expected a deadline refusal while the first write is queued, got {other:?}")
        }
    }
    core.kill_all(Duration::from_millis(2000))
        .expect("kill_all");
    core.shutdown();
}

/// SF1 + B1: one session whose console slot is held (a `resize` stalled inside the test hook) must not
/// stop `kill_all` from returning inside its budget, and every session's death must still publish.
#[cfg(feature = "test-hooks")]
#[test]
fn kill_all_with_a_held_console_slot_still_returns_and_publishes() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    let mut ids = Vec::new();
    for index in 0..3 {
        let id = format!("held-kill-all-{index}");
        core.spawn(request(&id, &["cmd.exe"])).expect("spawn");
        ids.push(id);
    }
    conpty_session::test_hooks::hold_resize();
    let resizing = std::sync::Arc::clone(&core);
    let holder = std::thread::spawn(move || {
        resizing.resize("held-kill-all-0", 90, 30, Duration::from_secs(20))
    });
    let entered = conpty_session::test_hooks::wait_until_resize_holds(Duration::from_secs(5));
    let started = Instant::now();
    core.kill_all(Duration::from_millis(500)).expect("kill_all");
    let elapsed = started.elapsed();
    conpty_session::test_hooks::release_resize();
    let _ = holder.join();
    assert!(entered, "the resize never took the console slot");
    assert!(
        elapsed <= Duration::from_millis(2500),
        "kill_all of 3 sessions took {elapsed:?} with one console slot held"
    );
    // Every death must be in a drain by the time `kill_all` returned. Collected in one pass: a `drain`
    // clears every session's record, so waiting per id would consume the others.
    let mut records = HashMap::new();
    let settle = Instant::now() + Duration::from_secs(2);
    while records.len() < ids.len() && Instant::now() < settle {
        for record in core.drain() {
            if !record.alive {
                records.insert(record.session_id.clone(), record);
            }
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    for id in &ids {
        assert!(
            records.contains_key(id),
            "{id} never published its death: {records:?}"
        );
    }
    core.shutdown();
}

/// SF1: a held console slot does not stop the death record of a process that exits on its own. On
/// `1b593ba` the reaper blocked on the console mutex before publishing anything.
#[cfg(feature = "test-hooks")]
#[test]
fn a_held_console_slot_does_not_stop_the_death_record() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    core.spawn(request("held-exit", &["cmd.exe"]))
        .expect("spawn");
    conpty_session::test_hooks::hold_resize();
    let resizing = std::sync::Arc::clone(&core);
    let holder =
        std::thread::spawn(move || resizing.resize("held-exit", 100, 30, Duration::from_secs(20)));
    assert!(
        conpty_session::test_hooks::wait_until_resize_holds(Duration::from_secs(5)),
        "the resize never took the console slot"
    );
    // The child exits by itself while the slot is held: the reaper must publish on its close deadline.
    core.write("held-exit", b"exit 5\r\n", Duration::from_millis(50))
        .expect("write");
    let dead = wait_dead(&core, "held-exit", Duration::from_secs(6))
        .expect("the reaper never published under a held console slot");
    assert_eq!(dead.exit_code, Some(5), "{dead:?}");
    conpty_session::test_hooks::release_resize();
    let _ = holder.join();
    core.kill_all(Duration::from_millis(2000))
        .expect("kill_all");
    core.shutdown();
}

/// SF3: an exit code learned after the death record went out must still reach the hub, whose only
/// exit-code source is the next drain. On `1b593ba` the second drain returned nothing.
#[cfg(feature = "test-hooks")]
#[test]
fn a_late_exit_code_reaches_the_next_drain() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    core.spawn(request("late-code", &["cmd.exe"]))
        .expect("spawn");
    // The shape of a reader panic: crashed and dead, no code, process still alive.
    session_of(&core, "late-code").mark_crashed_for_test("reader thread panicked");
    let first = wait_dead(&core, "late-code", Duration::from_secs(3)).expect("no death record");
    assert_eq!(first.exit_code, None, "{first:?}");
    let code = core
        .kill("late-code", Duration::from_millis(2000))
        .expect("kill");
    assert!(code.is_some(), "the kill learned no code: {code:?}");
    let carried = wait_dead(&core, "late-code", Duration::from_secs(2))
        .expect("the late exit code never reached a drain record");
    assert_eq!(carried.exit_code, code, "{carried:?}");
    core.shutdown();
}

fn job_tree_alive(pid: u32) -> bool {
    conpty_session::job_tree::process_alive(pid)
}

/// The same request with a job policy: `SessionFlags` carries it, and `conpty::spawn` reads it before the
/// child is assigned, so the job exists with the policy's limit flags.
fn request_with_policy(id: &str, argv: &[&str], job_policy: JobPolicy) -> SpawnRequest {
    SpawnRequest {
        flags: SessionFlags {
            job_policy,
            ..SessionFlags::default()
        },
        ..request(id, argv)
    }
}

/// The crate's test client (`src/bin/detached_client.rs`): a session client that starts one child with
/// `DETACHED_PROCESS` and waits for it.
const DETACHED_CLIENT: &str = env!("CARGO_BIN_EXE_detached_client");

/// That client, asked for a long-lived child in its own service mode: `[client, program, args...]` — the
/// same executable started again with no console, which is the shape of `doubao.exe` starting
/// `doubao.exe --type=service`, the process `AttachConsole` finds console-less (`ERROR_INVALID_HANDLE`)
/// and which therefore outlives the session's pseudoconsole by itself. Only a job object can reach such a
/// child, which is exactly what these two cases measure.
const DETACHED_CLIENT_WITH_A_SERVICE: [&str; 4] =
    [DETACHED_CLIENT, DETACHED_CLIENT, "--sleep", "30"];

/// The pid the client announced on the session's console (`detached-pid <pid>`): the exact child under
/// test, read out of the session's own output instead of guessed from a snapshot.
///
/// Matched as a substring, not token by token: ConPTY prepends its own escape sequences
/// (`ESC[?25l ESC[2J ESC[m ESC[H` and the like) straight onto the first character of the tail, so the
/// marker can arrive glued to `\x1b[...` on its left, and trailing escapes can touch the digits on the
/// right. The digits are therefore the run of ASCII digits that follows the marker, and nothing after
/// them is parsed.
fn announced_pid(tail: &str) -> Option<u32> {
    let digits: String = tail
        .split("detached-pid ")
        .nth(1)?
        .chars()
        .take_while(|c| c.is_ascii_digit())
        .collect();
    digits.parse().ok()
}

/// The client's detached child, once the client has announced it, with the model's facts checked: the
/// process runs, its image is the client's own executable (the service mode of the same binary), and it is
/// a child of the session's client — so a job that owned the client would own it too, which is the premise
/// both cases measure.
fn detached_child_of(core: &Core, id: &str, client: u32) -> u32 {
    let exe = std::path::Path::new(DETACHED_CLIENT)
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or_default()
        .to_string();
    let end = Instant::now() + Duration::from_secs(15);
    while Instant::now() < end {
        let tail = core
            .raw_tail(id, 4096, Duration::from_millis(20))
            .unwrap_or_default();
        if let Some(child) = announced_pid(&tail) {
            assert!(
                job_tree_alive(child),
                "the child {child} the client announced is not running"
            );
            assert!(
                process_name(child).is_some_and(|name| name.eq_ignore_ascii_case(&exe)),
                "the announced pid {child} is not {exe:?}"
            );
            assert!(
                child != client && children_of(client).contains(&child),
                "the announced pid {child} is not a child of the client {client}: the case would not model \
                 a process the client starts"
            );
            return child;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    panic!("session {id}: client {client} never announced the detached child it started");
}

/// The announcement survives the escape sequences ConPTY writes around it: the init sequence is glued to
/// the first character of the tail (`\x1b[?25l\x1b[2J\x1b[m\x1b[Hdetached-pid …`), and a cursor or colour
/// escape can follow the digits. Needs no console, so it runs everywhere, including hosts where ConPTY
/// itself is unavailable.
#[test]
fn the_announced_pid_survives_conpty_escapes() {
    assert_eq!(
        announced_pid("\x1b[?25l\x1b[2J\x1b[m\x1b[Hdetached-pid 4242\x1b[m"),
        Some(4242u32)
    );
    assert_eq!(announced_pid("C:\\> detached-pid 77\r\n"), Some(77u32));
    assert_eq!(announced_pid("\x1b[mdetached-pid 9\x1b[?25h"), Some(9u32));
    // Only the leading digits count, and a marker without digits is not an announcement.
    assert_eq!(announced_pid("detached-pid 1x2"), Some(1u32));
    assert_eq!(announced_pid("detached-pid \x1b[m"), None);
    assert_eq!(announced_pid("no announcement here"), None);
}

/// Ends the test's child on every path, so a failed assertion cannot leave a sleeping process behind.
struct KillChild(u32);

impl Drop for KillChild {
    fn drop(&mut self) {
        if self.0 != 0 {
            conpty_session::job_tree::terminate_tree(self.0);
        }
    }
}

/// Ends the core's sessions and stops its ticker on every path, panicking included.
///
/// A case that panics between `spawn` and `kill` would otherwise leave its client, its job and its
/// conhost alive for the rest of the run — and the counts these cases compare (`conhost.exe` by parent,
/// open handles) are process-wide, so one leaked console makes the *next* case fail. `kill_all` is what
/// terminates the clients (the job's kill-on-close only follows the last job handle, which the session's
/// own threads hold), and `shutdown` stops the ticker; the core is then dropped with the guard.
///
/// Every case holds one, declared right after `core()` and therefore dropped before `_serial` releases
/// the process-wide lock. Both calls are idempotent (`Core::shutdown` says so, and a second `kill_all`
/// over dead sessions only answers their cached codes), so a case that cleaned up explicitly — including
/// the ones that measure `shutdown` or `kill_all` themselves — pays nothing for the guard.
struct ShutdownOnDrop(std::sync::Arc<Core>);

impl Drop for ShutdownOnDrop {
    fn drop(&mut self) {
        let _ = self.0.kill_all(Duration::from_millis(2000));
        self.0.shutdown();
    }
}

/// `JobPolicy::ClientOnly`: `kill` ends the client and only the client. The child the client started is
/// outside the session's job — the policy sets `JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK`, so a child of a job
/// member is created outside it — and it is console-detached on top of that, so neither
/// `TerminateJobObject` nor `ClosePseudoConsole` can reach it. Surviving a `TerminateJobObject` is exactly
/// what "not a member of the job" means: that call ends every member synchronously.
#[test]
fn client_only_kills_the_client_and_spares_its_grandchild() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    let reply = core
        .spawn(request_with_policy(
            "client-only",
            &DETACHED_CLIENT_WITH_A_SERVICE,
            JobPolicy::ClientOnly,
        ))
        .expect("spawn");
    let client = reply.pid;
    let grandchild = detached_child_of(&core, "client-only", client);
    let _guard = KillChild(grandchild);

    core.kill("client-only", Duration::from_millis(2000))
        .expect("kill");
    let end = Instant::now() + Duration::from_secs(2);
    while job_tree_alive(client) && Instant::now() < end {
        std::thread::sleep(Duration::from_millis(10));
    }
    assert!(
        !job_tree_alive(client),
        "the client {client} survived kill under ClientOnly"
    );

    // A member of the job would already be gone; the settle window only keeps a dying process from being
    // read as alive.
    std::thread::sleep(Duration::from_millis(300));
    assert!(
        job_tree_alive(grandchild),
        "the grandchild {grandchild} died with the client: ClientOnly's job still owned it, or the \
         pseudo console still owned its console"
    );
}

/// `JobPolicy::KillTree` (the legacy default): the same detached child is inside the session's job, so `kill`
/// takes it down with the client. Paired with the case above, the two runs differ in nothing but the
/// policy, which is what pins that the policy — not the console — decides what a kill reaches.
#[test]
fn kill_tree_still_terminates_the_clients_descendants() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    let reply = core
        .spawn(request("kill-tree-policy", &DETACHED_CLIENT_WITH_A_SERVICE))
        .expect("spawn");
    let client = reply.pid;
    let grandchild = detached_child_of(&core, "kill-tree-policy", client);
    let _guard = KillChild(grandchild);

    core.kill("kill-tree-policy", Duration::from_millis(2000))
        .expect("kill");
    let end = Instant::now() + Duration::from_secs(3);
    while job_tree_alive(grandchild) && Instant::now() < end {
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(!job_tree_alive(client), "the client {client} survived kill");
    assert!(
        !job_tree_alive(grandchild),
        "the grandchild {grandchild} outlived kill under KillTree: the job no longer owns the tree"
    );
}

// ---- `KillTreeAllowBreakaway`: the Codex shape ------------------------------------------------------
//
// The session client has to create one child that stays in the job and one that leaves it with
// `CREATE_BREAKAWAY_FROM_JOB`, and `cmd.exe` cannot be told to pass that flag. The test binary therefore
// re-executes itself as the session's client: it starts both children, writes their pids to a report file,
// and stays alive as the client the session kills. The session's job is assigned before the client runs
// (`CREATE_SUSPENDED` in `conpty::spawn`), so no gate is needed here.

/// A filter argument unique to the launcher, so the re-executed harness runs that case and nothing else.
const BREAKAWY_LAUNCHER_FILTER: &str = "breakaway_launcher_for_the_session_lifecycle_case";
const BREAKAWY_REPORT_ENV: &str = "CONPTY_TEST_BREAKAWAY_REPORT";
const BREAKAWY_SLEEP_ENV: &str = "CONPTY_TEST_BREAKAWAY_SLEEP_MS";
/// `CREATE_NO_WINDOW` (0x08000000): the plain child must not pop a console window.
const PLAIN_CREATION_FLAGS: u32 = 0x0800_0000;
/// `CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB`: no console window *and* out of the job — the shape of the global
/// `codex.exe app-server --listen unix:// --managed-daemon`.
const BREAKAWY_CREATION_FLAGS: u32 = 0x0800_0000 | 0x0100_0000;

/// The re-executed client, inert in a normal run: without its report path it returns at once.
#[test]
fn breakaway_launcher_for_the_session_lifecycle_case() {
    use std::os::windows::process::CommandExt;

    let Some(report) = std::env::var_os(BREAKAWY_REPORT_ENV) else {
        return;
    };
    let mut lines = Vec::new();
    for (key, flags) in [
        ("normal", PLAIN_CREATION_FLAGS),
        ("breakaway", BREAKAWY_CREATION_FLAGS),
    ] {
        let mut command = std::process::Command::new("ping.exe");
        command.args(["-n", "30", "127.0.0.1"]);
        command
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .creation_flags(flags);
        match command.spawn() {
            Ok(child) => lines.push(format!("{key}={}", child.id())),
            Err(error) => lines.push(format!("{key}-failed={error}")),
        }
    }
    let _ = std::fs::write(
        std::path::PathBuf::from(report),
        format!("{}\n", lines.join("\n")),
    );
    let sleep = std::env::var(BREAKAWY_SLEEP_ENV)
        .ok()
        .and_then(|value| value.parse::<u64>().ok())
        .unwrap_or(20_000);
    std::thread::sleep(Duration::from_millis(sleep));
}

fn breakaway_scratch_report() -> std::path::PathBuf {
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
    let dir = root.join(format!(
        "conpty-session-breakaway-{}-{stamp}",
        std::process::id()
    ));
    std::fs::create_dir_all(&dir)
        .unwrap_or_else(|error| panic!("scratch dir {}: {error}", dir.display()));
    dir.join("report.txt")
}

fn breakaway_report_pid(report: &[(String, String)], key: &str) -> u32 {
    match report.iter().find(|(name, _)| name == key) {
        Some((_, value)) => value
            .parse()
            .unwrap_or_else(|_| panic!("{key} is not a pid ({value:?}) in {report:?}")),
        None => panic!("no {key} in {report:?}"),
    }
}

/// `JobPolicy::KillTreeAllowBreakaway`: `kill` ends the client and its ordinary child, while the child the
/// client created *with* `CREATE_BREAKAWAY_FROM_JOB` survives — the global Codex daemon outliving the session
/// that cold-started it, which is what lets every later session reuse it.
#[test]
fn kill_tree_allow_breakaway_session_spares_an_explicit_breakaway_child() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    let report_path = breakaway_scratch_report();
    let exe = std::env::current_exe().expect("the test binary's own path");
    let exe = exe.to_string_lossy().into_owned();
    let mut spawn = request_with_policy(
        "allow-breakaway",
        &[exe.as_str(), BREAKAWY_LAUNCHER_FILTER],
        JobPolicy::KillTreeAllowBreakaway,
    );
    spawn.env.insert(
        BREAKAWY_REPORT_ENV.to_string(),
        report_path.to_string_lossy().into_owned(),
    );
    spawn
        .env
        .insert(BREAKAWY_SLEEP_ENV.to_string(), "20000".to_string());
    let client = core.spawn(spawn).expect("spawn").pid;
    assert_ne!(client, 0, "the session client did not start");

    let report = wait_for_breakaway_report(&report_path, Duration::from_secs(20));
    let normal = breakaway_report_pid(&report, "normal");
    let breakaway = breakaway_report_pid(&report, "breakaway");
    let _guard = KillChild(breakaway);
    assert!(
        job_tree_alive(normal) && job_tree_alive(breakaway),
        "the launcher's children did not stay alive: {report:?}"
    );

    core.kill("allow-breakaway", Duration::from_millis(2000))
        .expect("kill");
    let end = Instant::now() + Duration::from_secs(3);
    while (job_tree_alive(client) || job_tree_alive(normal)) && Instant::now() < end {
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(!job_tree_alive(client), "the client {client} survived kill");
    assert!(
        !job_tree_alive(normal),
        "the plain child {normal} outlived kill under KillTreeAllowBreakaway: the job no longer owns the tree"
    );
    // A member would already be gone; the settle window only keeps a dying process from reading alive.
    std::thread::sleep(Duration::from_millis(300));
    assert!(
        job_tree_alive(breakaway),
        "the explicit breakaway child {breakaway} died with the session"
    );
}

fn wait_for_breakaway_report(path: &std::path::Path, within: Duration) -> Vec<(String, String)> {
    let end = Instant::now() + within;
    while Instant::now() < end {
        if let Ok(text) = std::fs::read_to_string(path) {
            return text
                .lines()
                .filter_map(|line| line.split_once('='))
                .map(|(key, value)| (key.to_string(), value.to_string()))
                .collect();
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    panic!("the session's launcher never wrote {}", path.display());
}

// ---- `ConPtyConsole`: the console-ownership default ----------------------------------------------

fn console_request(id: &str, argv: &[&str], env: &[(&str, &str)]) -> SpawnRequest {
    let mut request = request_with_policy(id, argv, JobPolicy::ConPtyConsole);
    for (key, value) in env {
        request.env.insert((*key).to_string(), (*value).to_string());
    }
    request
}

fn conhost_image(pid: u32) -> Option<String> {
    conpty_session::job_tree::process_name(pid)
}

fn assert_client_and_child_dead(_core: &Core, id: &str, client: u32, child: u32) {
    let end = Instant::now() + Duration::from_secs(4);
    while (job_tree_alive(client) || job_tree_alive(child)) && Instant::now() < end {
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(
        !job_tree_alive(client),
        "client {client} survived kill of {id}"
    );
    assert!(
        !job_tree_alive(child),
        "consoles child {child} survived kill of {id}"
    );
}

/// The new default owns a session's console members, not just its direct client.
#[test]
fn conpty_console_kills_the_client_and_its_console_attached_child() {
    let _serial = serialized();
    assert_eq!(SessionFlags::default().job_policy, JobPolicy::ConPtyConsole);
    assert_eq!(JobPolicy::default(), JobPolicy::ConPtyConsole);
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    let request = console_request(
        "conpty-default",
        &[DETACHED_CLIENT, DETACHED_CLIENT, "--sleep", "30"],
        &[("CONPTY_TEST_CHILD_FLAGS", "0")],
    );
    let client = core.spawn(request).expect("spawn").pid;
    let child = detached_child_of(&core, "conpty-default", client);
    let _guard = KillChild(child);
    core.kill("conpty-default", Duration::from_millis(2000))
        .expect("kill");
    assert_client_and_child_dead(&core, "conpty-default", client, child);
}

/// A console-less service singleton (the `doubao.exe --type=service` shape) outlives the session.
#[test]
fn conpty_console_spares_the_detached_service_grandchild() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    let request = console_request("conpty-service", &DETACHED_CLIENT_WITH_A_SERVICE, &[]);
    let client = core.spawn(request).expect("spawn").pid;
    let grandchild = detached_child_of(&core, "conpty-service", client);
    let _guard = KillChild(grandchild);
    core.kill("conpty-service", Duration::from_millis(2000))
        .expect("kill");
    let end = Instant::now() + Duration::from_secs(2);
    while job_tree_alive(client) && Instant::now() < end {
        std::thread::sleep(Duration::from_millis(10));
    }
    assert!(!job_tree_alive(client), "client {client} survived kill");
    std::thread::sleep(Duration::from_millis(300));
    assert!(
        job_tree_alive(grandchild),
        "the detached service {grandchild} was killed with the session"
    );
}

/// A child with its own console (`CREATE_NO_WINDOW` or `CREATE_NEW_CONSOLE`) is not a member of this
/// session's console and survives its teardown.
#[test]
fn conpty_console_spares_create_no_window_and_new_console_children() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    for (label, flags) in [("no-window", "0x08000000"), ("new-console", "0x00000010")] {
        let id = format!("conpty-{label}");
        let request = console_request(
            &id,
            &[DETACHED_CLIENT, DETACHED_CLIENT, "--sleep", "30"],
            &[("CONPTY_TEST_CHILD_FLAGS", flags)],
        );
        let client = core.spawn(request).expect("spawn").pid;
        let child = detached_child_of(&core, &id, client);
        let _guard = KillChild(child);
        core.kill(&id, Duration::from_millis(2000)).expect("kill");
        let end = Instant::now() + Duration::from_secs(2);
        while job_tree_alive(client) && Instant::now() < end {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(
            !job_tree_alive(client),
            "{id}: client {client} survived kill"
        );
        std::thread::sleep(Duration::from_millis(300));
        assert!(
            job_tree_alive(child),
            "{id}: a child with its own console ({child}) was killed"
        );
    }
}

/// `TerminateProcess(root)` can fail because the wrapper already exited; the console association on the
/// session handle still finds the attached child and the real exit code (37) is preserved.
#[test]
fn conpty_console_kill_survives_a_root_that_exited_first() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    let request = console_request(
        "conpty-exited-root",
        &[DETACHED_CLIENT, DETACHED_CLIENT, "--sleep", "30"],
        &[
            ("CONPTY_TEST_CHILD_FLAGS", "0"),
            ("CONPTY_TEST_EXIT_AFTER_SPAWN", "1"),
            ("CONPTY_TEST_EXIT_AFTER_MS", "400"),
            ("CONPTY_TEST_EXIT_CODE", "37"),
        ],
    );
    let client = core.spawn(request).expect("spawn").pid;
    let child = detached_child_of(&core, "conpty-exited-root", client);
    let _guard = KillChild(child);
    let end = Instant::now() + Duration::from_secs(5);
    while job_tree_alive(client) && Instant::now() < end {
        std::thread::sleep(Duration::from_millis(10));
    }
    assert!(!job_tree_alive(client), "wrapper {client} never exited");
    let code = core
        .kill("conpty-exited-root", Duration::from_millis(2000))
        .expect("kill");
    let record = wait_dead(&core, "conpty-exited-root", Duration::from_secs(2));
    let reported = code.or_else(|| record.as_ref().and_then(|row| row.exit_code));
    assert_eq!(reported, Some(37), "kill={code:?} record={record:?}");
    let settle = Instant::now() + Duration::from_secs(3);
    while job_tree_alive(child) && Instant::now() < settle {
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(
        !job_tree_alive(child),
        "attached child {child} survived after the root exited first"
    );
}

/// Killing immediately after spawn (before waiting for any output) still terminates the root.
#[test]
fn conpty_console_immediate_kill_after_spawn_still_ends_the_root() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    let reply = core
        .spawn(console_request("conpty-immediate", &["cmd.exe"], &[]))
        .expect("spawn");
    assert_ne!(reply.pid, 0, "the root did not start");
    core.kill("conpty-immediate", Duration::from_millis(2000))
        .expect("kill");
    let end = Instant::now() + Duration::from_secs(4);
    while job_tree_alive(reply.pid) && Instant::now() < end {
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(
        !job_tree_alive(reply.pid),
        "root {} survived an immediate kill",
        reply.pid
    );
}

/// Console ownership is per session: killing B never sweeps A's console members, while killing A ends
/// both A's client and its attached child.
#[test]
fn conpty_console_kill_spares_the_members_of_another_session() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    let request_a = console_request(
        "conpty-a",
        &[DETACHED_CLIENT, DETACHED_CLIENT, "--sleep", "30"],
        &[("CONPTY_TEST_CHILD_FLAGS", "0")],
    );
    let client_a = core.spawn(request_a).expect("spawn A").pid;
    let child_a = detached_child_of(&core, "conpty-a", client_a);
    let _guard = KillChild(child_a);
    let client_b = core
        .spawn(console_request("conpty-b", &["cmd.exe"], &[]))
        .expect("spawn B")
        .pid;
    core.kill("conpty-b", Duration::from_millis(2000))
        .expect("kill B");
    let end = Instant::now() + Duration::from_secs(2);
    while job_tree_alive(client_b) && Instant::now() < end {
        std::thread::sleep(Duration::from_millis(10));
    }
    assert!(!job_tree_alive(client_b), "session B client survived kill");
    std::thread::sleep(Duration::from_millis(300));
    assert!(
        job_tree_alive(client_a),
        "killing B killed session A's client"
    );
    assert!(
        job_tree_alive(child_a),
        "killing B killed session A's console child"
    );
    core.kill("conpty-a", Duration::from_millis(2000))
        .expect("kill A");
    assert_client_and_child_dead(&core, "conpty-a", client_a, child_a);
}

/// The helper's conhost liveness check follows the real console host and rejects it once the console
/// is gone; repeated spawn/kill cycles leave no attached children or consoles behind.
#[test]
fn conpty_console_does_not_leak_conhost_or_handles() {
    let _serial = serialized();
    let core = core();
    let _shutdown = ShutdownOnDrop(std::sync::Arc::clone(&core));
    let self_pid = std::process::id();
    // Warm up lazy imports and console bookkeeping before taking the handle baseline.
    let warm = core
        .spawn(console_request("conpty-warm", &["cmd.exe"], &[]))
        .expect("warm spawn");
    core.kill("conpty-warm", Duration::from_millis(2000))
        .expect("warm kill");
    assert_client_and_child_dead(&core, "conpty-warm", warm.pid, warm.pid);
    let _ = wait_dead(&core, "conpty-warm", Duration::from_secs(2));
    core.retire("conpty-warm").expect("retire warm");
    let settle = Instant::now() + Duration::from_secs(5);
    while !conhost_children_of(self_pid).is_empty() && Instant::now() < settle {
        std::thread::sleep(Duration::from_millis(20));
    }
    std::thread::sleep(Duration::from_millis(200));
    let conhosts_before = conhost_children_of(self_pid).len();
    let handles_before = conpty_session::job_tree::current_handle_count();
    for index in 0..4 {
        let id = format!("conpty-cycle-{index}");
        let before_pids: Vec<u32> = conhost_children_of(self_pid)
            .into_iter()
            .map(|(pid, _)| pid)
            .collect();
        let request = console_request(
            &id,
            &[DETACHED_CLIENT, DETACHED_CLIENT, "--sleep", "30"],
            &[("CONPTY_TEST_CHILD_FLAGS", "0")],
        );
        let client = core.spawn(request).expect("spawn").pid;
        let child = detached_child_of(&core, &id, client);
        let _guard = KillChild(child);
        let new_hosts: Vec<(u32, u64)> = conhost_children_of(self_pid)
            .into_iter()
            .filter(|(pid, _)| !before_pids.contains(pid))
            .collect();
        assert_eq!(
            new_hosts.len(),
            1,
            "{id}: expected one new console host, got {new_hosts:?}"
        );
        let (host_pid, created) = new_hosts[0];
        assert!(
            conhost_image(host_pid).is_some_and(|name| name.eq_ignore_ascii_case("conhost.exe")
                || name.eq_ignore_ascii_case("openconsole.exe")),
            "{id}: host {host_pid} is not conhost/OpenConsole"
        );
        assert!(
            conpty_session::job_tree::is_live_session_conhost(host_pid, Some(created), self_pid),
            "{id}: the freshly spawned host {host_pid} was not recognized"
        );
        core.kill(&id, Duration::from_millis(2000)).expect("kill");
        assert_client_and_child_dead(&core, &id, client, child);
        let end = Instant::now() + Duration::from_secs(4);
        while conpty_session::job_tree::is_live_session_conhost(host_pid, Some(created), self_pid)
            && Instant::now() < end
        {
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(
            !conpty_session::job_tree::is_live_session_conhost(host_pid, Some(created), self_pid),
            "{id}: console host {host_pid} stayed live after kill"
        );
        let _ = wait_dead(&core, &id, Duration::from_secs(2));
        core.retire(&id).expect("retire cycle session");
    }
    let end = Instant::now() + Duration::from_secs(4);
    while (conhost_children_of(self_pid).len() > conhosts_before
        || conpty_session::job_tree::current_handle_count() > handles_before + 4)
        && Instant::now() < end
    {
        std::thread::sleep(Duration::from_millis(50));
    }
    assert!(
        conhost_children_of(self_pid).len() <= conhosts_before,
        "console hosts leaked: before={conhosts_before} after={}",
        conhost_children_of(self_pid).len()
    );
    assert!(
        conpty_session::job_tree::current_handle_count() <= handles_before + 4,
        "handles leaked: before={handles_before} after={}",
        conpty_session::job_tree::current_handle_count()
    );
}

/// The session behind an id, for the tests that must put it in a state a real thread panic would. A
/// `test-hooks` item: `session_for_test` only exists when the crate is built with that feature.
#[cfg(feature = "test-hooks")]
fn session_of(core: &Core, id: &str) -> std::sync::Arc<conpty_session::session::Session> {
    core.session_for_test(id).expect("session present")
}

#[allow(dead_code)]
fn environment() -> HashMap<String, String> {
    std::env::vars().collect()
}
