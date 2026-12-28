use super::super::tests::{controller_in, prepared, stage, synthetic_candidate, STAGE_ID};
use super::*;
use crate::hub_api::api_for_test;
use crate::owned_hub::tests::{summary, FakeHub};

fn request(id: &str, payload: Value) -> Request {
    Request {
        id: id.into(),
        payload: Payload::parse(&payload).unwrap(),
    }
}

fn restart(id: &str) -> Request {
    request(id, json!({"op": "restart"}))
}

fn code(report: &Report) -> (State, &str) {
    (report.state, report.code.as_deref().unwrap_or_default())
}

#[test]
fn one_command_id_is_carried_out_once_even_after_the_app_was_replaced() {
    let root = tempfile::tempdir().unwrap();
    let updater = controller_in(root.path());
    let reload = || Requests::load(&updater.store);
    let mut requests = reload();
    requests.accept(&restart("R1")).unwrap();
    // While it runs, and in the next process, the same ID only gets its report again.
    for requests in [&mut requests, &mut reload()] {
        let known = requests.accept(&restart("R1")).unwrap_err();
        assert_eq!(known, Report::new("R1", State::Accepted));
    }
    let done = Report::new("R1", State::Restarted);
    requests.record(&done, None).unwrap();
    assert_eq!(reload().accept(&restart("R1")), Err(done));
    let other = request("R1", json!({"op": "restart", "auto_upgrade": false}));
    let reused = reload().accept(&other).unwrap_err();
    assert_eq!(code(&reused), (State::Refused, "key_reuse"));

    // Without the ledger nobody knows what was done already.
    fs::write(&requests.path, b"{").unwrap();
    let mut damaged = reload();
    let refused = damaged.accept(&restart("R2")).unwrap_err();
    assert_eq!(code(&refused), (State::Refused, "update_state_unavailable"));
    assert_eq!(fs::read(&requests.path).unwrap(), b"{");
}

#[test]
fn the_ledger_forgets_only_finished_requests() {
    let root = tempfile::tempdir().unwrap();
    let mut requests = Requests::load(&controller_in(root.path()).store);
    for n in 0..KEEP {
        requests.accept(&restart(&format!("R{n}"))).unwrap();
    }
    let full = requests.accept(&restart("more")).unwrap_err();
    assert_eq!(code(&full), (State::Refused, "update_busy"));
    requests
        .record(&Report::new("R5", State::Cancelled), None)
        .unwrap();
    requests.accept(&restart("more")).unwrap();
    let kept = requests.entries.as_ref().unwrap();
    assert_eq!(kept.len(), KEEP);
    assert!(kept.iter().all(|entry| entry.report.id != "R5"));
}

#[test]
fn every_new_hub_gets_the_final_reports_and_only_those() {
    let root = tempfile::tempdir().unwrap();
    let mut requests = Requests::load(&controller_in(root.path()).store);
    for id in ["R1", "R2"] {
        requests.accept(&restart(id)).unwrap();
    }
    let done = Report::new("R1", State::Restarted);
    requests.record(&done, None).unwrap();
    let sent = std::cell::RefCell::new(Vec::new());
    let mut tell = |run: &str, works: bool| {
        requests.tell(run, |report| {
            sent.borrow_mut().push(report.clone());
            works
        });
        sent.take()
    };
    // A full pipe is tried again, a delivered report is not repeated to the same hub.
    assert_eq!(tell("one", false), std::slice::from_ref(&done));
    assert_eq!(tell("one", true), std::slice::from_ref(&done));
    assert!(tell("one", true).is_empty());
    assert_eq!(tell("two", true), [done]);
}

#[test]
fn a_request_is_upgraded_only_as_far_as_it_says() {
    let root = tempfile::tempdir().unwrap();
    let mut updater = controller_in(root.path());
    let choice = |updater: &UpdateController, payload: Value| {
        let chosen = updater.choose(&request("R", payload).payload);
        match chosen {
            Ok(None) => "restart",
            Ok(Some((Selection::Stage(stage), consent))) => {
                assert_eq!(stage.stage_id, STAGE_ID);
                ["staged", "staged, asks"][usize::from(consent)]
            }
            Ok(Some((Selection::Local { .. }, consent))) => {
                ["local", "local, asks"][usize::from(consent)]
            }
            Ok(Some((Selection::Pick, _))) => unreachable!(),
            Err(error) => {
                assert_eq!(
                    code(&failure("R", &error)),
                    (State::Refused, "no_staged_update")
                );
                "refused"
            }
        }
    };
    let plain = json!({"op": "restart"});
    let same_version = json!({"op": "restart", "auto_upgrade": false});
    let staged = json!({"op": "replace", "staged": true});
    let named = json!({"op": "replace", "exe": "D:\\synthetic\\Hub.exe"});
    assert_eq!(choice(&updater, plain.clone()), "restart");
    assert_eq!(choice(&updater, staged.clone()), "refused");

    let (_, path) = updater.store.download_paths(STAGE_ID).unwrap();
    fs::write(path, b"NEW").unwrap();
    updater
        .store
        .modify_state(|state| {
            state.staged = Some(stage());
            Ok(())
        })
        .unwrap();
    assert_eq!(choice(&updater, plain.clone()), "staged");
    assert_eq!(choice(&updater, same_version.clone()), "restart");
    assert_eq!(choice(&updater, staged.clone()), "staged");
    assert_eq!(choice(&updater, named.clone()), "local, asks");
    updater.config.updater.auto_apply_on_restart = false;
    assert_eq!(choice(&updater, plain), "restart");
    assert_eq!(choice(&updater, same_version), "restart");
    assert_eq!(choice(&updater, staged), "staged, asks");
    assert_eq!(choice(&updater, named), "local, asks");
}

/// Answer a request the way the running app does, as far as that needs no window.
pub(crate) async fn preview_for_test(root: &Path, api: &HubApi, request: &Request) -> Report {
    let updater = Arc::new(controller_in(root));
    updater
        .preview(api, request)
        .await
        .unwrap_or_else(|error| failure(&request.id, &error))
}

#[test]
fn a_preview_names_the_exact_file_and_changes_nothing() {
    let root = tempfile::tempdir().unwrap();
    let hub = FakeHub::new(|_, _| (200, summary(3)));
    let api = api_for_test(hub.port, "synthetic-token-0001");
    let exe = root.path().join("candidate.exe");
    synthetic_candidate(&exe);
    let sha = update_helper::sha256_file(&exe).unwrap();
    let preview = |payload: Value| {
        let request = request("R", payload);
        tauri::async_runtime::block_on(preview_for_test(root.path(), &api, &request))
    };
    let plain = preview(json!({"op": "preview"}));
    assert_eq!(
        plain.result,
        Some(json!({"would": "restart", "needs_confirmation": false,
            "from_version": CURRENT, "live_sessions": 3}))
    );
    let named = preview(json!({"op": "preview", "exe": exe}));
    assert_eq!(named.state, State::Previewed);
    let result = named.result.unwrap();
    assert_eq!(result["would"], "replace");
    assert_eq!(result["needs_confirmation"], true);
    let candidate = &result["candidate"];
    assert_eq!(candidate["source"], "local");
    assert_eq!(candidate["sha256"], sha);
    assert_eq!(candidate["digest_checked"], false);
    let wrong = preview(json!({"op": "preview", "exe": exe, "sha256": "0".repeat(64)}));
    assert_eq!(code(&wrong), (State::Refused, "update_sha256_mismatch"));

    let updates = UpdateStore::new(root.path()).unwrap();
    assert_eq!(updates.load_state().unwrap().active_attempt, None);
    assert!(!updates.updates_dir().join("attempts").exists());
    assert_eq!(update_helper::sha256_file(&exe).unwrap(), sha);
    assert_eq!(hub.seen(), ["GET /api/desktop/summary"; 3]);
}

#[test]
fn only_a_settled_restart_is_reported_as_one() {
    let receipt = json!({"state": "restarted", "sessions": [
        {"session_id": "s1", "state": "kept"}, {"session_id": "s9", "state": "lost"}]});
    let done = restart_report("R", Ok(Settled::read(&receipt)), true);
    assert_eq!(done.state, State::Restarted);
    assert_eq!(
        done.result.unwrap()["sessions"],
        json!({"kept": 1, "lost": ["s9"]})
    );
    // A receipt that leaves a session open does not confirm the restart.
    let open = json!([{"session_id": "s1", "state": "kept"}, {"session_id": "s9"}]);
    for sessions in [Value::Null, open] {
        assert!(Settled::read(&json!({"state": "restarted", "sessions": sessions})).is_none());
    }
    let busy = RestartError::Refused(BUSY.into());
    let other = RestartError::Refused("HTTP 503".into());
    for (outcome, running, expected) in [
        (Ok(None), true, (State::Unconfirmed, "restart_unconfirmed")),
        (Ok(None), false, (State::Failed, "restart_failed")),
        (Err(busy), true, (State::Refused, "busy")),
        (Err(other), true, (State::Refused, "restart_refused")),
        (
            Err(RestartError::Unconfirmed),
            true,
            (State::Unconfirmed, "restart_unconfirmed"),
        ),
    ] {
        assert_eq!(code(&restart_report("R", outcome, running)), expected);
    }
    // The report of a restart that lost everything still fits on one line of the pipe.
    let many: Vec<String> = (0..5000).map(|n| format!("claude-{n:08x}")).collect();
    let all = Settled {
        kept: 0,
        lost: many,
    };
    let report = restarted("R", &all);
    assert!(report.line().len() < hub_wire::MAX_LINE);
    assert_eq!(report.result.unwrap()["sessions"]["lost_total"], 5000);
}

#[test]
fn a_refusal_says_that_nothing_happened_and_a_failure_does_not() {
    let failed = |code: &'static str, why: &str| OperationError::Failed(code, why.into());
    for (error, expected) in [
        ("update_busy".into(), (State::Refused, "update_busy")),
        ("stale_bridge".into(), (State::Refused, "hub_changed")),
        ("stale_stage".into(), (State::Refused, "no_staged_update")),
        (
            failed("update_prepare_failed", "same_update_exe"),
            (State::Refused, "same_update_exe"),
        ),
        (
            failed("update_prepare_failed", "build_info_timeout"),
            (State::Refused, "not_a_hub_exe"),
        ),
        (
            failed("update_prepare_failed", "missing_update_file"),
            (State::Refused, "update_prepare_failed"),
        ),
        (
            failed("helper_launch_failed", "x"),
            (State::Failed, "helper_launch_failed"),
        ),
        (
            failed("hub_restart_incomplete", "x"),
            (State::Failed, "restart_failed"),
        ),
    ] {
        assert_eq!(code(&failure("R", &error)), expected, "{error:?}");
    }
}

#[test]
fn the_next_process_reports_what_became_of_an_unfinished_request() {
    let root = tempfile::tempdir().unwrap();
    let updater = controller_in(root.path());
    let mut attempt = prepared(&updater.store);
    attempt.reserve().unwrap();
    attempt.journal.plan.hub_pid = 7;
    attempt.journal.plan.hub_creation_time = 7;
    let attempt_id = attempt.journal.restart_id.clone();
    let known = [attempt_id.clone(), "same.restart".into()];
    let hub = FakeHub::new(move |_, path| {
        let receipt = json!({"v": 1, "state": "restarted", "sessions": [
            {"session_id": "s1", "state": "kept"}, {"session_id": "s9", "state": "lost"}]});
        match known.iter().any(|id| path.ends_with(id.as_str())) {
            true => (200, receipt.to_string()),
            false => (404, "{}".into()),
        }
    });
    let api = api_for_test(hub.port, "synthetic-token-0001");
    let entry = |id: &str, state, attempt_id: Option<&String>| Entry {
        payload: restart(id).payload,
        report: Report::new(id, state),
        attempt_id: attempt_id.cloned(),
    };
    let outcome = |entry: Entry| tauri::async_runtime::block_on(updater.outcome(&api, &entry));
    // It never came to the restart itself.
    for state in [State::Accepted, State::Confirming] {
        let report = outcome(entry("early", state, None)).unwrap();
        assert_eq!(code(&report), (State::Refused, "hub_changed"));
    }
    let report = outcome(entry("same", State::Working, None)).unwrap();
    assert_eq!(report.state, State::Restarted);
    assert_eq!(report.result.unwrap()["sessions"]["lost"], json!(["s9"]));
    let report = outcome(entry("other", State::Working, None)).unwrap();
    assert_eq!(report.state, State::Unconfirmed);

    for (phase, error, expected) in [
        (AttemptPhase::Booting, None, None),
        (AttemptPhase::Committed, None, Some((State::Replaced, ""))),
        (
            AttemptPhase::RolledBack,
            Some("update_trial_exited"),
            Some((State::RolledBack, "")),
        ),
        (
            AttemptPhase::Failed,
            Some("replace_exe_failed"),
            Some((State::Failed, "replace_failed")),
        ),
        (
            AttemptPhase::RecoveryRequired,
            None,
            Some((State::Failed, "update_recovery_required")),
        ),
    ] {
        attempt.journal.phase = phase;
        attempt.journal.error = error.map(str::to_owned);
        updater.store.write_journal(&attempt.journal).unwrap();
        let report = outcome(entry("R", State::Working, Some(&attempt_id)));
        assert_eq!(report.as_ref().map(code), expected);
        if let Some(report) = report {
            assert_eq!(report.message.as_deref(), error);
            let result = report.result.unwrap();
            assert_eq!(result["attempt_id"], attempt_id);
            assert_eq!(result["sessions"], json!({"kept": 1, "lost": ["s9"]}));
        }
    }
    // Every request left open is settled once, and what this process works on is left alone.
    updater.requests().accept(&restart("early")).unwrap();
    tauri::async_runtime::block_on(updater.settle_inherited(&api));
    let state = |requests: &Requests| requests.entries.as_ref().unwrap()[0].report.state;
    assert_eq!(state(&updater.requests()), State::Accepted);
    let next = controller_in(root.path());
    tauri::async_runtime::block_on(next.settle_inherited(&api));
    assert_eq!(state(&next.requests()), State::Refused);
}
