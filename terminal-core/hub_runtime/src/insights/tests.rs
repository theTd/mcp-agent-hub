use super::*;
use std::{fs, path::Path};

// Reuse the two Git-created, staged fixtures. Return observations so cleanup
// happens before assertions, including on a failed regression.
pub(super) fn windows_checkouts(
    repo: &Path,
    linked: &Path,
) -> Vec<(&'static str, Value, Option<&'static str>)> {
    let config = repo.join(".git/config");
    let original = fs::read_to_string(&config).unwrap();
    let defaults = format!(
        "{original}\n[core]\n fscache = true\n quotepath = false\n protectNTFS = true\n\
         [push]\n default = simple\n[pull]\n rebase = false\n[merge]\n ff = only\n\
         [init]\n defaultBranch = main\n"
    );
    fs::write(&config, &defaults).unwrap();
    let mixed = linked.with_file_name("SecOND");
    let mut drive = repo.to_str().unwrap().to_owned();
    drive[..1].make_ascii_lowercase();
    let mut cases = vec![("Windows defaults", git(Path::new(&drive)), Some("main"))];
    // A different spelling must really resolve before we expect success.
    if mixed.canonicalize().ok() == Some(linked.canonicalize().unwrap()) {
        let marker = linked.join(".git");
        let admin = repo.join(".git/worktrees/second");
        let back = admin.join("gitdir");
        let forward = fs::read_to_string(&marker).unwrap();
        let reverse = fs::read_to_string(&back).unwrap();
        let target = forward.strip_prefix("gitdir: ").unwrap();
        fs::write(&marker, format!("gitdir: {}", target.to_ascii_uppercase())).unwrap();
        fs::write(&back, reverse.to_ascii_uppercase()).unwrap();
        cases.push((
            "mixed cwd and both gitdir pointers",
            git(&mixed),
            Some("topic"),
        ));
        fs::write(&marker, forward).unwrap();
        let other = repo.join("second");
        fs::create_dir(&other).unwrap();
        fs::copy(&marker, other.join(".git")).unwrap();
        fs::write(&back, format!("{}\n", other.join(".git").display())).unwrap();
        cases.push(("other parent", git(linked), None));
        fs::write(&back, reverse).unwrap();
    }
    for (case, extra) in [
        ("monitor", "[core]\n fsmonitor = false"),
        ("include", "[include]\n path = missing-local-file"),
    ] {
        fs::write(&config, format!("{defaults}{extra}\n")).unwrap();
        cases.push((case, git(repo), None));
    }
    fs::write(&config, original).unwrap();
    cases
}

fn snapshot(engine: &str, rows: &[Value]) -> Value {
    let mut e = Evidence::default();
    for row in rows {
        e.observe(engine, row)
    }
    let mut facts = json!({});
    e.attach(&mut facts);
    let mut idle = json!({});
    e.attach(&mut idle);
    assert!(idle.get("insights").is_none());
    facts["insights"].take()
}

#[test]
fn measured_not_estimated() {
    let codex = json!({"type":"event_msg","payload":{"type":"token_count","info":{
        "model_context_window":258400,"total_token_usage":{"total_tokens":99999},
        "last_token_usage":{"total_tokens":40500,"cached_input_tokens":35000}}}});
    let claude = json!({"type":"assistant","message":{"model":"m","usage":{
        "input_tokens":1200,"cache_creation_input_tokens":3000,"cache_read_input_tokens":45000,"output_tokens":400}}});
    let side =
        json!({"type":"assistant","isSidechain":true,"message":{"usage":{"input_tokens":77}}});
    let cases = [
        ("codex", vec![codex], 40500, Some(258400)),
        (
            "codex",
            vec![
                json!({"method":"thread/tokenUsage/updated","params":{"tokenUsage":{
            "last":{"totalTokens":90},"total":{"totalTokens":300},"modelContextWindow":200}}}),
            ],
            90,
            Some(200),
        ),
        (
            "claude",
            vec![
                claude,
                side,
                json!({"type":"result","modelUsage":{"m":{"contextWindow":1000000}}}),
            ],
            49600,
            Some(1000000),
        ),
        (
            "agy",
            vec![
                json!({"type":"PLANNER_RESPONSE","status":"DONE","input_tokens":3000,"cache_read_tokens":40000,"output_tokens":500}),
            ],
            43500,
            None,
        ),
        (
            "omp",
            vec![
                json!({"type":"message","message":{"role":"assistant","usage":{"totalTokens":15301,"orchestration":1}}}),
                json!({"type":"message","message":{"role":"assistant","stopReason":"aborted","usage":{"totalTokens":10}}}),
            ],
            15300,
            None,
        ),
        (
            "kimi",
            vec![
                json!({"message":{"type":"token_counting.measured","agentId":"main","tokens":64000}}),
                json!({"type":"token_counting.measured","agentId":"sub","tokens":999}),
            ],
            64000,
            None,
        ),
    ];
    for (engine, rows, n, cap) in cases {
        let s = snapshot(engine, &rows);
        assert_eq!(s["context_window"]["used_tokens"], n, "{engine}");
        assert_eq!(s["context_window"]["window_tokens"], json!(cap), "{engine}");
    }
    for engine in [
        "pwsh", "doubao", "other", "codex", "kimi", "agy", "claude", "omp",
    ] {
        assert!(
            snapshot(engine, &[json!({"type":"token_count","tokens":123})])["context_window"]
                .is_null()
        );
    }
}

#[test]
fn compaction_invalidates_prior_counts() {
    let rows = [
        json!({"type":"PLANNER_RESPONSE","status":"DONE","input_tokens":30}),
        json!({"type":"CHECKPOINT","status":"DONE","output_tokens":100}),
    ];
    let s = snapshot("agy", &rows);
    assert!(s["context_window"]["used_tokens"].is_null());
    assert_eq!(s["context_window"]["awaiting_post_compact"], true);
    assert_eq!(
        snapshot(
            "kimi",
            &[json!({"type":"context.apply_compaction","tokensAfter":14})]
        )["context_window"]["used_tokens"],
        14
    );
    let bad =
        json!({"type":"assistant","message":{"usage":{"input_tokens":u64::MAX,"output_tokens":1}}});
    assert!(snapshot("claude", &[bad])["context_window"].is_null());
}

#[test]
fn actions_require_matching_native_ids() {
    let mut rows = vec![
        json!({"type":"message","message":{"role":"assistant","content":[
        {"type":"toolCall","name":"shell","id":"a","arguments":{"cmd":"one"}},
        {"type":"toolCall","name":"shell","id":"b","arguments":{"cmd":"two"}}]}}),
    ];
    for (id, name, failed) in [
        ("c", "shell", false),
        ("a", "wrong", false),
        ("b", "shell", true),
        ("b", "shell", false),
    ] {
        rows.push(json!({"type":"message","message":{"role":"toolResult","toolName":name,"toolCallId":id,"isError":failed,"content":"out"}}));
    }
    let ev = snapshot("omp", &rows);
    assert_eq!(ev["recent_actions"][0]["status"], "pending");
    let b = &ev["recent_actions"][1];
    assert_eq!(b["status"], "failed");
    assert_eq!(b["output"], "out");
    assert!(b["input"].as_str().unwrap().contains("two"));
    assert!(snapshot("omp", &rows[1..])["recent_actions"].is_null());
}

#[test]
fn tools_by_adapter() {
    for (engine, call, result) in [
        (
            "claude",
            json!({"type":"assistant","message":{"content":[{"type":"tool_use","id":"a","name":"x","input":"i"}]}}),
            json!({"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"a","content":"o"}]}}),
        ),
        (
            "kimi",
            json!({"type":"context.append_loop_event","event":{"type":"tool.call","call_id":"a","name":"x","args":"i"}}),
            json!({"type":"tool.result","call_id":"a","output":"o"}),
        ),
        (
            "agy",
            json!({"type":"PLANNER_RESPONSE","step_index":1,"status":"DONE","tool_calls":[{"name":"x","args":"i"}]}),
            json!({"type":"GENERIC","step_index":2,"status":"DONE","content":"o"}),
        ),
        (
            "doubao",
            json!({"role":"assistant","tool_calls":[{"id":"a","function":{"name":"x","arguments":"i"}}]}),
            json!({"role":"tool","tool_call_id":"a","content":"o"}),
        ),
    ] {
        let ev = snapshot(engine, &[call, result]);
        let a = &ev["recent_actions"][0];
        assert_eq!(a["status"], "completed", "{engine}");
        assert_eq!(a["input"], "i", "{engine}");
        assert_eq!(a["output"], "o", "{engine}");
    }
}

#[test]
fn missing_identity_is_not_an_anonymous_pair() {
    let ev = snapshot(
        "kimi",
        &[
            json!({"type":"tool.call","name":"x","args":"in"}),
            json!({"type":"tool.result","output":"orphan"}),
        ],
    );
    assert_eq!(ev["unpaired"], true);
    assert_eq!(ev["recent_actions"], json!([]));
    assert!(ev["context_window"].is_null());
}

#[test]
fn no_screen_or_partial_answer() {
    let mut session = json!({"session_id":"s","engine":"omp","session_instance":"i","turn_id":"t","screen":"private","status":"running","final_response":"draft"});
    let mut e = Evidence::default();
    for i in 0..15 {
        e.action(&json!(i.to_string()), &json!("x"), &json!("文".repeat(500)));
    }
    let mut facts = json!({"session_instance":"i","turn_id":"t"});
    e.attach(&mut facts);
    let view = summary(&session, "task", &facts["insights"]);
    for key in ["session_instance", "turn_id"] {
        let mut other = session.clone();
        other[key] = json!("another");
        assert_eq!(
            summary(&other, "task", &facts["insights"])["recent_actions"],
            json!([])
        );
    }
    assert_eq!(view["recent_actions"].as_array().unwrap().len(), 12);
    assert_eq!(view["recent_actions"][0]["truncated"], true);
    assert_eq!(view["truncated"], true);
    assert!(!view.to_string().contains("private"));
    assert!(view["latest_conclusion"].is_null());
    session["status"] = json!("failed");
    session["error"] = json!("engine_exited");
    let failed = summary(&session, "task", &Value::Null);
    assert!(failed["latest_conclusion"].is_null());
    assert_eq!(failed["error"], "engine_exited");
    session["status"] = json!("done");
    session["error"] = Value::Null;
    session["final_response"] = json!("文".repeat(2000));
    let done = summary(&session, "task", &Value::Null);
    assert_eq!(done["truncated"], true);
    assert!(done["latest_conclusion"].as_str().unwrap().len() <= 4096);
}

#[test]
fn doubao_needs_non_screen_provenance() {
    let session = json!({"session_instance":"one","turn_id":"two","engine":"doubao","status":"done","final_response":"candidate"});
    for source in ["screen", "unknown", "trajectory", "export"] {
        let mut facts = session.clone();
        facts["trace"] = json!({"source":source});
        Evidence::default().attach(&mut facts);
        let out = summary(&session, "task", &facts["insights"]);
        assert_eq!(
            out["latest_conclusion"] == "candidate",
            matches!(source, "trajectory" | "export")
        );
    }
}

#[test]
fn bounded_plain_text() {
    let result = rendered(
        "history\n\u{1b}]52;c;hidden\u{7}\npassword=fixture\n\u{202e}屏幕",
        42,
    );
    assert_eq!(
        result["text"],
        "history\n[control sequence]\npassword=***\n屏幕"
    );
    let result = rendered(&("文".repeat(40000) + "tail"), 77);
    assert_eq!(result["truncated"], true);
    let tail = result["text"].as_str().unwrap();
    assert!(tail.len() <= 65536 && tail.ends_with("tail"));
    let result = rendered(&"line\n".repeat(2000), 5);
    assert_eq!(result["text"].as_str().unwrap().lines().count(), 1024);
}

#[test]
fn terminal_history_is_rendered_and_instance_local() {
    let core =
        conpty_session::Core::new(Box::new(|| true), Box::new(|_| {}), Default::default()).unwrap();
    for (id, text) in [
        (
            "a",
            "first\r\n\x1b]52;c;private\x07\x1b[32msecond\x1b[0m\r\nthird",
        ),
        ("b", "foreign"),
    ] {
        core.attach_text(conpty_session::TextRequest {
            session_id: id.to_owned(),
            cols: 60,
            rows: 2,
            flags: Default::default(),
            seed_history: None,
            seed: None,
        })
        .unwrap();
        core.feed(id, text, Duration::from_secs(1)).unwrap();
    }
    let first = history(&core, "a");
    let second = history(&core, "b");
    let missing = history(&core, "missing");
    core.shutdown();
    assert_eq!(first["text"], "first\nsecond\nthird");
    assert_eq!(second["text"], "foreign");
    assert!(missing.is_null());
}

#[test]
fn feed_capture_covers_all_six_engines_diffs_and_streaming() {
    // 1. AGY: thinking, assistant, JSON-valued args + truncated arg + GENERIC result
    let mut agy = Evidence::default();
    agy.observe(
        "agy",
        &json!({
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 10,
            "timestamp": "2026-12-30T01:00:00.000Z",
            "thinking": "check status first",
            "content": "Running check",
            "tool_calls": [{
                "name": "edit_file",
                "args": {
                    "Path": "\"W:\\\\repo\\\\src\\\\a.rs\"",
                    "Target": "\"let x = 1;\"",
                    "Replacement": "\"let x = 2;\""
                }
            }]
        }),
    );
    agy.observe(
        "agy",
        &json!({
            "type": "GENERIC",
            "status": "DONE",
            "step_index": 11,
            "timestamp": "2026-12-30T01:00:01.250Z",
            "content": "Applied 1 edit"
        }),
    );
    let deltas = agy.take_feed();
    assert_eq!(deltas.len(), 4);
    assert_eq!(deltas[0]["kind"], "thinking");
    assert_eq!(deltas[1]["kind"], "assistant");
    assert_eq!(deltas[2]["op"], "tool_call");
    assert_eq!(deltas[2]["payload"]["title"], "…\\a.rs");
    assert_eq!(deltas[2]["payload"]["diff"]["kind"], "edit");
    assert_eq!(deltas[2]["payload"]["files_changed"], json!(["W:/repo/src/a.rs"]));
    assert_eq!(deltas[3]["op"], "tool_result");
    assert_eq!(deltas[3]["payload"]["status"], "ok");
    let merged = feed::merge_item_payload(Some(&deltas[2]["payload"]), &deltas[3]["payload"], "tool_result");
    assert_eq!(merged["duration_ms"], 1250);
    assert_eq!(merged["files_changed"], json!(["W:/repo/src/a.rs"]));

    // 2. Codex: fileChange diff + commandExecution exit code & duration + agentMessage
    let mut codex = Evidence::default();
    codex.codex_item(
        &json!({
            "id": "fc1",
            "type": "fileChange",
            "changes": [{"path": "src/lib.rs", "diff": "@@ -1 +1 @@\n-a\n+b\n"}]
        }),
        false,
    );
    codex.codex_item(
        &json!({
            "id": "fc1",
            "type": "fileChange",
            "changes": [{"path": "src/lib.rs", "diff": "@@ -1 +1 @@\n-a\n+b\n"}],
            "status": "completed"
        }),
        true,
    );
    codex.codex_item(
        &json!({
            "id": "cmd1",
            "type": "commandExecution",
            "command": "cargo test",
            "status": "completed",
            "exitCode": 0,
            "durationMs": 820,
            "aggregatedOutput": "ok"
        }),
        true,
    );
    codex.codex_item(
        &json!({"id": "m1", "type": "agentMessage", "phase": "commentary", "text": "Checking tests"}),
        true,
    );
    let cdeltas = codex.take_feed();
    assert!(cdeltas.iter().any(|d| d["key"] == "tool:fc1" && d["payload"]["diff"]["kind"] == "unified"));
    assert!(cdeltas.iter().any(|d| d["key"] == "tool:cmd1" && d["op"] == "tool_result" && d["payload"]["exit_code"] == 0 && d["payload"]["duration_ms"] == 820));
    assert!(cdeltas.iter().any(|d| d["key"] == "asst:m1" && d["payload"]["text"] == "Checking tests"));

    // 3. Claude: Edit failed result clears files_changed; thinking + text preserved
    let mut claude = Evidence::default();
    claude.observe(
        "claude",
        &json!({
            "type": "assistant",
            "message": {
                "id": "msg_1",
                "content": [
                    {"type": "thinking", "thinking": "inspect"},
                    {"type": "text", "text": "editing file"},
                    {"type": "tool_use", "id": "tu1", "name": "Edit", "input": {"file_path": "src/x.rs", "old_string": "a", "new_string": "b"}}
                ]
            }
        }),
    );
    claude.observe(
        "claude",
        &json!({
            "type": "user",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "tu1", "is_error": true, "content": [{"type": "text", "text": "not found"}]}]
            }
        }),
    );
    let cl = claude.take_feed();
    let call_p = &cl.iter().find(|d| d["op"] == "tool_call").unwrap()["payload"];
    let res_p = &cl.iter().find(|d| d["op"] == "tool_result").unwrap()["payload"];
    assert_eq!(call_p["files_changed"], json!(["src/x.rs"]));
    let failed_merge = feed::merge_item_payload(Some(call_p), res_p, "tool_result");
    assert_eq!(failed_merge["status"], "error");
    assert!(failed_merge.get("files_changed").is_none());

    // 4. Kimi: streaming content.part chunks coalesce cleanly per step
    let mut kimi = Evidence::default();
    for ev in [
        json!({"type":"context.append_loop_event","event":{"type":"step.begin","turnId":"1"}}),
        json!({"type":"context.append_loop_event","event":{"type":"content.part","turnId":"1","part":{"type":"think","think":"step "}}}),
        json!({"type":"context.append_loop_event","event":{"type":"content.part","turnId":"1","part":{"type":"think","think":"one"}}}),
        json!({"type":"context.append_loop_event","event":{"type":"content.part","turnId":"1","part":{"type":"text","text":"hi "}}}),
        json!({"type":"context.append_loop_event","event":{"type":"content.part","turnId":"1","part":{"type":"text","text":"there"}}}),
    ] {
        kimi.observe("kimi", &ev);
    }
    let kd = kimi.take_feed();
    assert_eq!(kd.len(), 2);
    assert_eq!(kd[0]["payload"]["text"], "step one");
    assert_eq!(kd[1]["payload"]["text"], "hi there");

    // 5. Doubao: reasoning_content + content + tool_calls + tool result
    let mut db = Evidence::default();
    db.observe(
        "doubao",
        &json!({
            "role": "assistant",
            "reasoning_content": "plan",
            "content": "running",
            "tool_calls": [{"id": "d1", "function": {"name": "Bash", "arguments": "{\"command\":\"ls -la\"}"}}]
        }),
    );
    db.observe("doubao", &json!({"role": "tool", "tool_call_id": "d1", "content": "README.md"}));
    let dd = db.take_feed();
    assert!(dd.iter().any(|d| d["kind"] == "thinking" && d["payload"]["text"] == "plan"));
    assert!(dd.iter().any(|d| d["kind"] == "assistant" && d["payload"]["text"] == "running"));
    assert!(dd.iter().any(|d| d["op"] == "tool_call" && d["payload"]["title"] == "ls -la"));
    assert!(dd.iter().any(|d| d["op"] == "tool_result" && d["payload"]["output"] == "README.md"));

    // 6. OMP: >12 tool calls still pair results cleanly via omp_calls
    let mut omp = Evidence::default();
    for i in 0..15 {
        omp.observe(
            "omp",
            &json!({"type":"message","message":{"role":"assistant","content":[{"type":"toolCall","id":format!("c{i}"),"name":"bash","arguments":{"cmd":"echo ok"}}]}}),
        );
    }
    omp.observe(
        "omp",
        &json!({"type":"message","message":{"role":"toolResult","toolCallId":"c0","toolName":"bash","content":"done0"}}),
    );
    let od = omp.take_feed();
    assert!(od.iter().any(|d| d["key"] == "tool:c0" && d["op"] == "tool_result" && d["payload"]["output"] == "done0"));
}

#[test]
fn store_feed_is_idempotent_atomic_and_suppresses_internal_noise() {
    let dir = std::env::temp_dir().join(crate::contract::id("feed-store-"));
    fs::create_dir(&dir).unwrap();
    let db_path = dir.join("runtime.db");
    let mut store = crate::store::Store::open(&db_path, "owner", Default::default()).unwrap();
    let mut s = crate::contract::Session::new("owner", "codex", "codex", "inspect repo");
    s.status = crate::contract::Status::Running;
    let sid = s.binding.session_id.clone();
    let inst = s.binding.session_instance.clone();
    let turn = s.binding.turn_id.clone();
    store.save(&mut s, "spawn_accepted", json!({}), None, None).unwrap();
    store.save(&mut s, "started", json!({"pid":1}), None, None).unwrap();
    // Simulate legacy empty insights / approval_published noise already in DB
    store.save(&mut s, "insights", json!({}), None, None).unwrap();
    store.save(&mut s, "approval_published", json!({"request_id":"r1"}), None, None).unwrap();

    // Persist context_window via save_insights without bumping revision or inserting events
    let rev_before = s.revision;
    s.insights = json!({"session_instance": inst, "turn_id": turn, "context_window": {"used_tokens": 12000, "window_tokens": 200000}});
    store.save_insights(&s).unwrap();
    assert_eq!(s.revision, rev_before);

    // Save tool call + thinking + assistant, then replay tool call after result (idempotent!)
    let call = feed::delta_tool_call("c1", "edit_file", &json!({"path":"src/main.rs","old_string":"a","new_string":"b"}), 1000, "");
    let res = feed::delta_tool_result("c1", "edit_file", &json!("edited"), None, false, 1500);
    let think = feed::delta_thinking("1", "thinking carefully", 900).unwrap();
    let asst = feed::delta_assistant("1", "Intermediate update", 1600).unwrap();
    let asst_final = feed::delta_assistant("2", "All finished!", 2000).unwrap();
    store.save_feed(&sid, &inst, &turn, &[think, call.clone(), res, asst, asst_final]).unwrap();
    // Replay tool_call as after Hub restart: must NOT erase completed result or create duplicate
    store.save_feed(&sid, &inst, &turn, &[call]).unwrap();

    let first = store.feed("owner", &sid, 80, None).unwrap();
    assert_eq!(first["context_window"]["used_tokens"], 12000);
    let kinds: Vec<&str> = first["entries"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|e| e["kind"].as_str())
        .collect();
    assert_eq!(kinds, vec!["task", "thinking", "tool", "assistant", "assistant"]);
    // Zero "insights" or "approval_published" notices
    assert!(!first["entries"].to_string().contains("approval_published"));
    let tool = &first["entries"][2]["tool"];
    assert_eq!(tool["status"], "ok");
    assert_eq!(tool["output"], "edited");
    assert_eq!(tool["duration_ms"], 500);

    // Same since -> unchanged: true
    let ver = first["version"].as_str().unwrap().to_owned();
    let same = store.feed("owner", &sid, 80, Some(&ver)).unwrap();
    assert_eq!(same["unchanged"], true);

    // End turn with matching final_response -> deduplicates the matching assistant entry
    s.status = crate::contract::Status::Done;
    s.final_response = Some("All finished!".into());
    store
        .save(&mut s, "turn_ended", json!({"error": null, "final_response": "All finished!"}), None, None)
        .unwrap();
    let after = store.feed("owner", &sid, 80, Some(&ver)).unwrap();
    assert!(after.get("unchanged").is_none());
    let texts: Vec<(&str, &str)> = after["entries"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|e| matches!(e["kind"].as_str(), Some("assistant" | "final")))
        .map(|e| (e["kind"].as_str().unwrap(), e["text"].as_str().unwrap()))
        .collect();
    assert_eq!(texts, vec![("assistant", "Intermediate update"), ("final", "All finished!")]);

    // Legacy v1.3.7 archive conversion
    let legacy = json!({
        "session_id": "legacy_abc",
        "engine": "claude",
        "status": "done",
        "task": "old task",
        "final_response": "old done",
        "events": [
            {"seq": 1, "kind": "reasoning", "at_ms": 1000, "payload": {"content": "pondering"}},
            {"seq": 2, "kind": "tool_call", "at_ms": 2000, "payload": {"data": {"call_id": "t1", "tool": "Read", "input": {"file_path": "a.txt"}}}},
            {"seq": 3, "kind": "tool_result", "at_ms": 2500, "payload": {"data": {"call_id": "t1", "tool": "Read", "output": "hello"}}}
        ]
    });
    let leg_feed = feed::build_legacy_feed(&legacy, 80, None);
    let leg_kinds: Vec<&str> = leg_feed["entries"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|e| e["kind"].as_str())
        .collect();
    assert_eq!(leg_kinds, vec!["task", "thinking", "tool", "final"]);
    assert_eq!(leg_feed["entries"][2]["tool"]["output"], "hello");
    assert_eq!(leg_feed["entries"][2]["tool"]["status"], "ok");

    // Access control: another non-admin actor cannot read owner's feed
    assert!(store.feed("stranger", &sid, 80, None).is_err());

    // Archive + delete_archive must cleanly delete transcript_items without FK failure
    s.archived = true;
    store.save(&mut s, "archived", json!({}), None, None).unwrap();
    let del = crate::contract::Command {
        v: 1,
        command_id: "del-feed-test".into(),
        action: "delete_archive".into(),
        target: json!({"session_id": sid}),
        payload: json!({"expected_revision": s.revision}),
    };
    assert_eq!(store.delete_archive(&s, &del).unwrap()["state"], "deleted");

    // Upgrade compatibility fallback: pre-upgrade session with recent_actions but 0 transcript_items
    let mut pre = crate::contract::Session::new("owner", "doubao", "doubao", "old running");
    pre.status = crate::contract::Status::Running;
    pre.insights = json!({
        "session_instance": pre.binding.session_instance,
        "turn_id": pre.binding.turn_id,
        "recent_actions": [{"call_id":"a1","tool":"Bash","input":"{\"command\":\"git status\"}","output":"clean","status":"completed"}]
    });
    let psid = pre.binding.session_id.clone();
    store.save(&mut pre, "spawn_accepted", json!({}), None, None).unwrap();
    let pre_feed = store.feed("owner", &psid, 80, None).unwrap();
    let pre_tools: Vec<&Value> = pre_feed["entries"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|e| e["kind"] == "tool")
        .collect();
    assert_eq!(pre_tools.len(), 1);
    assert_eq!(pre_tools[0]["tool"]["title"], "git status");
    assert_eq!(pre_tools[0]["tool"]["status"], "ok");

    drop(store);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn b2_rollback_delete_archive_and_cascade_migration() {
    let dir = std::env::temp_dir().join(crate::contract::id("feed-b2-"));
    fs::create_dir(&dir).unwrap();
    let db_path = dir.join("runtime.db");

    // Part A: Fresh upgraded DB supports v2.0.4's exact archive deletion SQL under PRAGMA foreign_keys=ON.
    let sid = {
        let mut store = crate::store::Store::open(&db_path, "owner", Default::default()).unwrap();
        let mut s = crate::contract::Session::new("owner", "codex", "codex", "rollback check");
        s.status = crate::contract::Status::Running;
        let sid = s.binding.session_id.clone();
        let inst = s.binding.session_instance.clone();
        let turn = s.binding.turn_id.clone();
        store
            .save(&mut s, "spawn_accepted", json!({}), None, None)
            .unwrap();
        let call = feed::delta_tool_call("c1", "Read", &json!({"path": "a.rs"}), 1000, "");
        store.save_feed(&sid, &inst, &turn, &[call]).unwrap();
        s.status = crate::contract::Status::Done;
        s.archive();
        store
            .save(&mut s, "archived", json!({}), None, None)
            .unwrap();
        sid
    };

    // Simulate v2.0.4 binary deleting the archive (knows ONLY events + sessions, NOT transcript_*).
    {
        let conn = rusqlite::Connection::open(&db_path).unwrap();
        conn.execute_batch("PRAGMA foreign_keys=ON;").unwrap();
        conn.execute("DELETE FROM events WHERE sid=?", [&sid])
            .unwrap();
        let deleted = conn
            .execute("DELETE FROM sessions WHERE sid=? AND archived=1", [&sid])
            .unwrap();
        assert_eq!(deleted, 1);
        let orphan_items: i64 = conn
            .query_row(
                "SELECT count(*) FROM transcript_items WHERE sid=?",
                [&sid],
                |r| r.get(0),
            )
            .unwrap();
        let orphan_meta: i64 = conn
            .query_row(
                "SELECT count(*) FROM transcript_meta WHERE sid=?",
                [&sid],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(orphan_items, 0);
        assert_eq!(orphan_meta, 0);
    }

    // Part B: Pre-existing non-CASCADE transcript_items table is migrated in-place by Store::open.
    let db_old = dir.join("old_non_cascade.db");
    let keep_sid = {
        let mut store = crate::store::Store::open(&db_old, "owner", Default::default()).unwrap();
        let mut s = crate::contract::Session::new("owner", "codex", "codex", "keep me");
        s.status = crate::contract::Status::Done;
        s.archive();
        let sid = s.binding.session_id.clone();
        store
            .save(&mut s, "archived", json!({}), None, None)
            .unwrap();
        sid
    };
    {
        let conn = rusqlite::Connection::open(&db_old).unwrap();
        conn.execute_batch(
            "PRAGMA foreign_keys=OFF;
             DROP TABLE transcript_items;
             CREATE TABLE transcript_items(
                 seq INTEGER PRIMARY KEY AUTOINCREMENT,
                 sid TEXT NOT NULL REFERENCES sessions(sid),
                 instance TEXT NOT NULL, turn TEXT NOT NULL, item_key TEXT NOT NULL,
                 kind TEXT NOT NULL, payload TEXT NOT NULL, at_ms INTEGER NOT NULL,
                 updated_at_ms INTEGER NOT NULL, UNIQUE(sid, instance, turn, item_key)
             );
             INSERT INTO transcript_items(sid,instance,turn,item_key,kind,payload,at_ms,updated_at_ms)
             VALUES (?1,'i1','t1','think:1','thinking','{\"text\":\"kept\"}',100,100),
                    ('ghost-sid','i1','t1','think:2','thinking','{\"text\":\"orphan\"}',100,100);",
        )
        .unwrap_or_else(|_| {
            conn.execute_batch(
                "PRAGMA foreign_keys=OFF;
                 DROP TABLE IF EXISTS transcript_items;
                 CREATE TABLE transcript_items(
                     seq INTEGER PRIMARY KEY AUTOINCREMENT,
                     sid TEXT NOT NULL REFERENCES sessions(sid),
                     instance TEXT NOT NULL, turn TEXT NOT NULL, item_key TEXT NOT NULL,
                     kind TEXT NOT NULL, payload TEXT NOT NULL, at_ms INTEGER NOT NULL,
                     updated_at_ms INTEGER NOT NULL, UNIQUE(sid, instance, turn, item_key)
                 );",
            )
            .unwrap();
            conn.execute(
                "INSERT INTO transcript_items(sid,instance,turn,item_key,kind,payload,at_ms,updated_at_ms)
                 VALUES (?1,'i1','t1','think:1','thinking','{\"text\":\"kept\"}',100,100)",
                [&keep_sid],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO transcript_items(sid,instance,turn,item_key,kind,payload,at_ms,updated_at_ms)
                 VALUES ('ghost-sid','i1','t1','think:2','thinking','{\"text\":\"orphan\"}',100,100)",
                [],
            )
            .unwrap();
        });
    }
    let store = crate::store::Store::open(&db_old, "owner", Default::default()).unwrap();
    let migrated_feed = store.feed("owner", &keep_sid, 80, None).unwrap();
    assert!(migrated_feed["entries"].to_string().contains("kept"));
    drop(store);

    let conn = rusqlite::Connection::open(&db_old).unwrap();
    let ddl: String = conn
        .query_row(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='transcript_items'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert!(ddl.to_ascii_uppercase().contains("ON DELETE CASCADE"));
    conn.execute_batch("PRAGMA foreign_keys=ON;").unwrap();
    conn.execute("DELETE FROM events WHERE sid=?", [&keep_sid])
        .unwrap();
    conn.execute("DELETE FROM sessions WHERE sid=?", [&keep_sid])
        .unwrap();
    let remaining: i64 = conn
        .query_row("SELECT count(*) FROM transcript_items", [], |r| r.get(0))
        .unwrap();
    assert_eq!(remaining, 0);
    drop(conn);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn b3_redacts_secret_paths_and_sanitizes_native_keys() {
    let dir = std::env::temp_dir().join(crate::contract::id("feed-b3-"));
    fs::create_dir(&dir).unwrap();
    let db_path = dir.join("runtime.db");
    let mut store = crate::store::Store::open(&db_path, "owner", Default::default()).unwrap();
    let mut s = crate::contract::Session::new("owner", "codex", "codex", "check redaction");
    s.status = crate::contract::Status::Running;
    let sid = s.binding.session_id.clone();
    let inst = s.binding.session_instance.clone();
    let turn = s.binding.turn_id.clone();
    store
        .save(&mut s, "spawn_accepted", json!({}), None, None)
        .unwrap();

    let s1 = "FAKE_SECRET_SENTINEL_1111";
    let s2 = "FAKE_SECRET_SENTINEL_2222";
    let s3 = "FAKE_SECRET_SENTINEL_3333";
    let s4 = "FAKE_KEY_SENTINEL_4444";

    // 1. Secret path in edit args + explicit files_changed metadata alongside a normal path
    let call_edit = feed::delta_tool_call(
        "c1",
        "edit_file",
        &json!({
            "file_path": format!("src/token={s1}/secret.txt"),
            "old_string": "a",
            "new_string": "b"
        }),
        1000,
        "",
    );
    let res_edit = feed::delta_tool_result(
        "c1",
        "edit_file",
        &json!("ok"),
        Some(&json!({
            "files_changed": [format!("cfg/password={s2}/a.env"), "src/safe_file.rs"]
        })),
        false,
        1100,
    );

    // 2. Secret path in Codex fileChange changes array alongside normal path
    let mut ev = Evidence::default();
    ev.codex_item(
        &json!({
            "type": "fileChange",
            "id": "fc_1",
            "changes": [
                {"path": format!("dir/api_key={s3}/k.txt"), "kind": "update", "diff": "+x"},
                {"path": "src/normal_codex.rs", "kind": "update", "diff": "+y"}
            ]
        }),
        true,
    );
    // 3. Secret-shaped native message ID in Claude assistant message
    ev.observe(
        "claude",
        &json!({
            "type": "assistant",
            "message": {
                "id": format!("token={s4}"),
                "content": [{"type": "text", "text": "safe assistant text"}]
            }
        }),
    );
    let mut batch = vec![call_edit, res_edit];
    batch.extend(ev.take_feed());
    store.save_feed(&sid, &inst, &turn, &batch).unwrap();

    // Check raw SQLite rows contain ZERO sentinels!
    let conn = rusqlite::Connection::open(&db_path).unwrap();
    let mut stmt = conn
        .prepare("SELECT item_key, payload FROM transcript_items WHERE sid=?")
        .unwrap();
    let rows: Vec<(String, String)> = stmt
        .query_map([&sid], |r| Ok((r.get(0)?, r.get(1)?)))
        .unwrap()
        .map(std::result::Result::unwrap)
        .collect();
    for (k, p) in &rows {
        for sentinel in [s1, s2, s3, s4] {
            assert!(!k.contains(sentinel), "sentinel leaked in item_key: {k}");
            assert!(!p.contains(sentinel), "sentinel leaked in SQLite payload: {p}");
        }
    }

    // Check feed JSON contains ZERO sentinels and preserves normal navigable paths
    let out = store.feed("owner", &sid, 80, None).unwrap();
    let rendered = out.to_string();
    for sentinel in [s1, s2, s3, s4] {
        assert!(!rendered.contains(sentinel), "sentinel leaked in feed JSON");
    }
    let tools: Vec<&Value> = out["entries"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|e| e["kind"] == "tool")
        .collect();
    assert_eq!(tools[0]["tool"]["files_changed"], json!(["src/safe_file.rs"]));
    assert_eq!(
        tools[1]["tool"]["files_changed"],
        json!(["src/normal_codex.rs"])
    );

    // 4. Legacy archive record with secret-shaped path
    let legacy = json!({
        "session_id": "legacy_sec",
        "engine": "codex",
        "status": "done",
        "events": [{
            "seq": 1,
            "kind": "tool_call",
            "at_ms": 1000,
            "payload": {
                "files_changed": [format!("x/token={s1}/bad.txt"), "src/leg_ok.rs"],
                "data": {"call_id": "lt1", "tool": "write_file", "input": {"file_path": format!("x/token={s2}/bad2.txt")}}
            }
        }],
        "records": {
            "tool_calls": [{
                "id": 9,
                "timestamp": 2.0,
                "tool_name": "edit_file",
                "input_summary": format!("{{\"file_path\":\"y/secret={s3}/bad3.txt\"}}"),
                "output_summary": "ok",
                "status": "completed"
            }],
            "intermediate_messages": [],
            "approval_reviews": []
        }
    });
    let leg = feed::build_legacy_feed(&legacy, 80, None);
    let leg_str = leg.to_string();
    for sentinel in [s1, s2, s3] {
        assert!(!leg_str.contains(sentinel), "sentinel leaked in legacy feed");
    }
    assert!(leg_str.contains("src/leg_ok.rs"));

    drop(stmt);
    drop(conn);
    drop(store);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn b5_monotonic_feed_version_invalidates_same_ms_updates() {
    let dir = std::env::temp_dir().join(crate::contract::id("feed-b5-"));
    fs::create_dir(&dir).unwrap();
    let db_path = dir.join("runtime.db");
    let mut store = crate::store::Store::open(&db_path, "owner", Default::default()).unwrap();
    let mut s = crate::contract::Session::new("owner", "codex", "codex", "version monotonicity");
    s.status = crate::contract::Status::Running;
    let sid = s.binding.session_id.clone();
    let inst = s.binding.session_instance.clone();
    let turn = s.binding.turn_id.clone();
    store
        .save(&mut s, "spawn_accepted", json!({}), None, None)
        .unwrap();

    // 1. Persist running call + a SEPARATE untouched row with a future updated_at_ms
    // so MAX(updated_at_ms) stays strictly constant at 9_999_999_999_999 across updates.
    let call = feed::delta_tool_call("c1", "Bash", &json!({"command": "echo hi"}), 5000, "");
    let untouched = feed::delta_thinking("future_pin", "pinned thought", 4000).unwrap();
    store
        .save_feed(&sid, &inst, &turn, &[untouched, call])
        .unwrap();
    {
        let conn = rusqlite::Connection::open(&db_path).unwrap();
        conn.execute(
            "UPDATE transcript_items SET updated_at_ms=9999999999999 WHERE sid=? AND item_key='think:future_pin'",
            [&sid],
        )
        .unwrap();
    }
    let f1 = store.feed("owner", &sid, 80, None).unwrap();
    let v1 = f1["version"].as_str().unwrap().to_owned();
    assert_eq!(store.feed("owner", &sid, 80, Some(&v1)).unwrap()["unchanged"], true);

    // 2. Persist tool result on c1 (while untouched row still holds MAX(updated_at_ms)!) -> MUST invalidate v1!
    let res = feed::delta_tool_result("c1", "Bash", &json!("hi"), None, false, 5000);
    store.save_feed(&sid, &inst, &turn, &[res]).unwrap();
    let f2 = store.feed("owner", &sid, 80, Some(&v1)).unwrap();
    assert!(f2.get("unchanged").is_none());
    let v2 = f2["version"].as_str().unwrap().to_owned();
    assert_ne!(v2, v1);
    let c1_entry = f2["entries"]
        .as_array()
        .unwrap()
        .iter()
        .find(|e| e["kind"] == "tool" && e["tool"]["call_id"] == "c1")
        .unwrap();
    assert_eq!(c1_entry["tool"]["status"], "ok");

    // 3. Same-key streaming assistant replacement with identical at_ms=5000 -> MUST invalidate v2!
    let a1 = feed::delta_assistant("stream1", "part 1", 5000).unwrap();
    store.save_feed(&sid, &inst, &turn, &[a1]).unwrap();
    let f3 = store.feed("owner", &sid, 80, Some(&v2)).unwrap();
    let v3 = f3["version"].as_str().unwrap().to_owned();
    assert_ne!(v3, v2);
    let a2 = feed::delta_assistant("stream1", "part 1 + part 2", 5000).unwrap();
    store.save_feed(&sid, &inst, &turn, &[a2]).unwrap();
    let f4 = store.feed("owner", &sid, 80, Some(&v3)).unwrap();
    assert!(f4.get("unchanged").is_none());
    assert_ne!(f4["version"], v3);
    assert!(f4["entries"].to_string().contains("part 1 + part 2"));

    // 4. Pre-upgrade session with 0 transcript_items: recent_actions update via save_insights invalidates since!
    let mut pre = crate::contract::Session::new("owner", "doubao", "doubao", "pre-upgrade");
    pre.status = crate::contract::Status::Running;
    let psid = pre.binding.session_id.clone();
    store
        .save(&mut pre, "spawn_accepted", json!({}), None, None)
        .unwrap();
    pre.insights = json!({
        "session_instance": pre.binding.session_instance,
        "turn_id": pre.binding.turn_id,
        "recent_actions": [{"call_id":"a1","tool":"Bash","input":"{\"command\":\"ls\"}","status":"pending"}]
    });
    store.save_insights(&pre).unwrap();
    let p1 = store.feed("owner", &psid, 80, None).unwrap();
    let pv1 = p1["version"].as_str().unwrap().to_owned();
    pre.insights = json!({
        "session_instance": pre.binding.session_instance,
        "turn_id": pre.binding.turn_id,
        "recent_actions": [{"call_id":"a1","tool":"Bash","input":"{\"command\":\"ls\"}","output":"done","status":"completed"}]
    });
    store.save_insights(&pre).unwrap();
    let p2 = store.feed("owner", &psid, 80, Some(&pv1)).unwrap();
    assert!(p2.get("unchanged").is_none());
    assert_eq!(p2["entries"][1]["tool"]["status"], "ok");

    drop(store);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn b6_legacy_feed_merges_records_and_approvals_read_only() {
    // Mirrors exact import::detail() output for tools/test_rust_import.py's codex-a fixture.
    let t0 = 1_700_000_000.0;
    let fixture = json!({
        "session_id": "legacy_codex-a",
        "engine": "codex",
        "status": "done",
        "archived": true,
        "read_only": true,
        "task": "old task",
        "final_response": "done-A 完成",
        "events": [
            {
                "seq": 1,
                "kind": "approval_request",
                "at_ms": ((t0 + 2.5) * 1000.0) as i64,
                "payload": {
                    "seq": 1,
                    "type": "approval_request",
                    "category": "ask",
                    "content": "rm x",
                    "status": "open",
                    "request_id": "req-codex-a",
                    "timestamp": t0 + 2.5,
                    "data": {"tool": "bash", "input": {"command": "rm x"}}
                }
            }
        ],
        "records": {
            "tool_calls": [
                {
                    "id": 1, "step_num": 1, "timestamp": t0 + 0.2,
                    "tool_name": "bash", "input_summary": "echo 1 中文",
                    "output_summary": "ok", "status": "completed", "source": "native"
                },
                {
                    "id": 2, "step_num": 2, "timestamp": t0 + 0.5,
                    "tool_name": "bash", "input_summary": "echo 2 中文",
                    "output_summary": "ok", "status": "completed", "source": "native"
                }
            ],
            "intermediate_messages": [
                {
                    "id": 1, "step_num": 1, "timestamp": t0 + 1.0,
                    "content": "message of codex-a", "source": "native"
                },
                {
                    "id": 2, "step_num": 1, "timestamp": t0 + 1.2,
                    "content": "internal proxy note", "source": "parent_approval_proxy"
                }
            ],
            "approval_reviews": [
                {
                    "review_id": "rev-1",
                    "request_id": "req-codex-a",
                    "state": "decided",
                    "decision": "approve_once",
                    "decided_at": t0 + 3.0
                }
            ]
        }
    });

    let out = feed::build_legacy_feed(&fixture, 80, None);
    assert_eq!(out["archived"], true);
    assert_eq!(out["read_only"], true);
    assert!(out["pending_request"].is_null());

    let entries = out["entries"].as_array().unwrap();
    let kinds: Vec<&str> = entries
        .iter()
        .filter_map(|e| e["kind"].as_str())
        .collect();
    assert_eq!(
        kinds,
        vec!["task", "tool", "tool", "assistant", "interaction", "final"]
    );
    assert_eq!(entries[1]["tool"]["input"], "echo 1 中文");
    assert_eq!(entries[2]["tool"]["input"], "echo 2 中文");
    assert_eq!(entries[3]["text"], "message of codex-a");
    assert!(!out.to_string().contains("internal proxy note"));
    assert_eq!(entries[4]["id"], "req-codex-a");
    assert_eq!(entries[4]["pending"], false);
    assert_eq!(entries[4]["resolution_state"], "resolved");
    assert_eq!(entries[4]["approved"], true);
}

#[test]
fn b7_resume_follow_up_and_direct_tui_user_messages() {
    let dir = std::env::temp_dir().join(crate::contract::id("feed-b7-"));
    fs::create_dir(&dir).unwrap();
    let db_path = dir.join("runtime.db");
    let mut store = crate::store::Store::open(&db_path, "owner", Default::default()).unwrap();
    let mut s = crate::contract::Session::new("owner", "codex", "codex", "initial task");
    s.status = crate::contract::Status::Running;
    let sid = s.binding.session_id.clone();
    let inst = s.binding.session_instance.clone();
    let turn = s.binding.turn_id.clone();
    store
        .save(&mut s, "spawn_accepted", json!({}), None, None)
        .unwrap();
    store
        .save(
            &mut s,
            "turn_started",
            json!({"command_id": "web-1", "text": "console follow-up"}),
            None,
            None,
        )
        .unwrap();
    store
        .save(
            &mut s,
            "resume_accepted",
            json!({"command_id": "mcp-2", "text": "immediate resumed prompt"}),
            None,
            None,
        )
        .unwrap();
    store
        .save(
            &mut s,
            "resume_queued",
            json!({"command_id": "web-3", "text": "queued resumed prompt"}),
            None,
            None,
        )
        .unwrap();

    // Native TUI capture across engines + Hub prompt dedup + boilerplate filtering
    let mut ev = Evidence::default();
    // Echo of Hub initial task with bridge footer -> must be deduplicated!
    ev.codex_item(
        &json!({
            "type": "userMessage",
            "id": "u_echo_1",
            "content": [{"type": "text", "text": "initial task\n[Hub Session: session_id=s1]\n[Sub-Agent Bridge Info] ignore"}]
        }),
        true,
    );
    // Engine boilerplate -> must be filtered!
    ev.observe(
        "claude",
        &json!({
            "type": "user",
            "uuid": "u_boiler",
            "message": {"content": "<system-reminder>do not show</system-reminder>"}
        }),
    );
    // Genuine direct TUI input -> must appear once with origin="user"!
    ev.codex_item(
        &json!({
            "type": "userMessage",
            "id": "u_tui_1",
            "content": [{"type": "text", "text": "direct TUI steer message"}]
        }),
        true,
    );
    // Kimi direct TUI user turn.prompt -> must appear with origin="user"!
    ev.observe(
        "kimi",
        &json!({
            "type": "turn.prompt",
            "turnId": 7,
            "origin": {"kind": "user"},
            "input": [{"type": "text", "text": "kimi direct tui message"}]
        }),
    );
    let deltas = ev.take_feed();
    store.save_feed(&sid, &inst, &turn, &deltas).unwrap();

    let out = store.feed("owner", &sid, 80, None).unwrap();
    let parents: Vec<(&str, &str)> = out["entries"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|e| e["kind"] == "parent")
        .map(|e| {
            (
                e["origin"].as_str().unwrap_or(""),
                e["text"].as_str().unwrap_or(""),
            )
        })
        .collect();
    assert_eq!(
        parents,
        vec![
            ("console", "console follow-up"),
            ("parent", "immediate resumed prompt"),
            ("console", "queued resumed prompt"),
            ("user", "direct TUI steer message"),
            ("user", "kimi direct tui message"),
        ]
    );
    assert!(!out.to_string().contains("do not show"));

    drop(store);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn b8_historical_unfinished_tool_stays_unknown_on_new_turn() {
    let dir = std::env::temp_dir().join(crate::contract::id("feed-b8-"));
    fs::create_dir(&dir).unwrap();
    let db_path = dir.join("runtime.db");
    let mut store = crate::store::Store::open(&db_path, "owner", Default::default()).unwrap();

    let mut s = crate::contract::Session::new("owner", "codex", "codex", "turn A");
    s.status = crate::contract::Status::Running;
    let sid = s.binding.session_id.clone();
    let inst = s.binding.session_instance.clone();
    let turn_a = s.binding.turn_id.clone();
    store
        .save(&mut s, "spawn_accepted", json!({}), None, None)
        .unwrap();
    let call_a = feed::delta_tool_call("c_old", "Bash", &json!({"command": "sleep 99"}), 1000, "");
    store.save_feed(&sid, &inst, &turn_a, &[call_a]).unwrap();

    // Turn A interrupted without tool result -> c_old shows unknown
    s.fail("interrupted");
    store
        .save(
            &mut s,
            "turn_ended",
            json!({"error": "interrupted", "final_response": null}),
            None,
            None,
        )
        .unwrap();
    let after_a = store.feed("owner", &sid, 80, None).unwrap();
    let tool_status = |feed: &Value, cid: &str| -> String {
        feed["entries"]
            .as_array()
            .unwrap()
            .iter()
            .find(|e| e["kind"] == "tool" && e["tool"]["call_id"] == cid)
            .unwrap()["tool"]["status"]
            .as_str()
            .unwrap()
            .to_owned()
    };
    assert_eq!(tool_status(&after_a, "c_old"), "unknown");

    // Start Turn B with a new running tool -> c_old MUST remain unknown while c_new is running!
    let from = (s.binding.clone(), false);
    s.next_turn(None, "turn B".into());
    s.status = crate::contract::Status::Running;
    let turn_b = s.binding.turn_id.clone();
    store
        .advance(
            &mut s,
            "turn_started",
            json!({"command_id": "web-2", "text": "turn B"}),
            None,
            from,
        )
        .unwrap();
    let call_b = feed::delta_tool_call("c_new", "Read", &json!({"path": "b.rs"}), 2000, "");
    store.save_feed(&sid, &inst, &turn_b, &[call_b]).unwrap();

    let during_b = store.feed("owner", &sid, 80, None).unwrap();
    assert_eq!(tool_status(&during_b, "c_old"), "unknown");
    assert_eq!(tool_status(&during_b, "c_new"), "running");

    // Completing c_new leaves c_old untouched as unknown
    let res_b = feed::delta_tool_result("c_new", "Read", &json!("contents"), None, false, 2200);
    store.save_feed(&sid, &inst, &turn_b, &[res_b]).unwrap();
    let after_b = store.feed("owner", &sid, 80, None).unwrap();
    assert_eq!(tool_status(&after_b, "c_old"), "unknown");
    assert_eq!(tool_status(&after_b, "c_new"), "ok");

    drop(store);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn r2_5_legacy_overlapping_dedup_preserves_repeated_calls_results_and_shared_prefixes() {
    let prefix = "P".repeat(130);
    let msg_alpha = format!("{prefix} alpha");
    let msg_beta = format!("{prefix} beta");
    let fixture = json!({
        "session_id": "legacy_overlap",
        "engine": "codex",
        "status": "done",
        "archived": true,
        "read_only": true,
        "task": "check repo twice",
        "final_response": "all checked",
        "events": [
            {
                "seq": 1,
                "kind": "tool_call",
                "at_ms": 1000,
                "payload": {
                    "data": {"call_id": "c_ev1", "tool": "Bash", "input": "git status"}
                }
            },
            {
                "seq": 2,
                "kind": "message",
                "at_ms": 1500,
                "payload": {"content": msg_alpha}
            }
        ],
        "records": {
            "tool_calls": [
                {
                    "id": 10, "step_num": 1, "timestamp": 1.05,
                    "tool_name": "Bash", "input_summary": "git status",
                    "output_summary": "clean step 1", "status": "completed"
                },
                {
                    "id": 11, "step_num": 2, "timestamp": 3.0,
                    "tool_name": "Bash", "input_summary": "git status",
                    "output_summary": "modified step 2", "status": "completed"
                }
            ],
            "intermediate_messages": [
                {"id": 20, "step_num": 1, "timestamp": 1.5, "content": msg_alpha, "source": "native"},
                {"id": 21, "step_num": 2, "timestamp": 2.5, "content": msg_beta, "source": "native"}
            ],
            "approval_reviews": []
        }
    });

    let out = feed::build_legacy_feed(&fixture, 80, None);
    let entries = out["entries"].as_array().unwrap();
    let tools: Vec<(&str, &str)> = entries
        .iter()
        .filter(|e| e["kind"] == "tool")
        .map(|e| {
            (
                e["tool"]["status"].as_str().unwrap_or(""),
                e["tool"]["output"].as_str().unwrap_or(""),
            )
        })
        .collect();
    assert_eq!(
        tools,
        vec![("ok", "clean step 1"), ("ok", "modified step 2")]
    );
    let msgs: Vec<&str> = entries
        .iter()
        .filter(|e| e["kind"] == "assistant")
        .filter_map(|e| e["text"].as_str())
        .collect();
    assert_eq!(msgs, vec![msg_alpha.as_str(), msg_beta.as_str()]);
}

#[test]
fn r2_6_prompt_dedup_preserves_shared_prefix_and_earlier_tui_messages() {
    let dir = std::env::temp_dir().join(crate::contract::id("feed-r2-6-"));
    fs::create_dir(&dir).unwrap();
    let db_path = dir.join("runtime.db");
    let mut store = crate::store::Store::open(&db_path, "owner", Default::default()).unwrap();

    let shared = "A".repeat(130);
    let hub_task = format!("{shared} inspect only");
    let tui_fix = format!("{shared} apply the fix");

    let mut s = crate::contract::Session::new("owner", "codex", "codex", &hub_task);
    s.status = crate::contract::Status::Running;
    let sid = s.binding.session_id.clone();
    let inst = s.binding.session_instance.clone();
    let turn1 = s.binding.turn_id.clone();
    store
        .save(&mut s, "spawn_accepted", json!({}), None, None)
        .unwrap();

    // Turn 1:
    // 1. Exact Hub echo (with suffix) -> suppressed once.
    // 2. Shared-130-char-prefix TUI instruction with different ending -> MUST survive!
    // 3. Direct TUI message "check logs" -> MUST survive even after Turn 2 repeats "check logs"!
    let t1_base = crate::contract::now_ms() + 10;
    let t1_echo = feed::delta_user(
        "u1",
        &format!("{hub_task}\n[Hub Session: session_id={sid}]"),
        t1_base,
    )
    .unwrap();
    let t1_prefix_diff = feed::delta_user("u2", &tui_fix, t1_base + 10).unwrap();
    let t1_direct = feed::delta_user("u3", "check logs", t1_base + 20).unwrap();
    store
        .save_feed(&sid, &inst, &turn1, &[t1_echo, t1_prefix_diff, t1_direct])
        .unwrap();

    // Turn 2: Hub follow-up with the exact same text "check logs", plus its own native echo
    // and a second manual TUI repetition of "check logs".
    std::thread::sleep(std::time::Duration::from_millis(50));
    let from = (s.binding.clone(), false);
    s.next_turn(None, "check logs".into());
    s.status = crate::contract::Status::Running;
    let turn2 = s.binding.turn_id.clone();
    store
        .advance(
            &mut s,
            "turn_started",
            json!({"command_id": "web-2", "text": "check logs"}),
            None,
            from,
        )
        .unwrap();
    let t2_base = crate::contract::now_ms() + 10;
    let t2_echo = feed::delta_user("u4", "check logs", t2_base).unwrap();
    let t2_manual_repeat = feed::delta_user("u5", "check logs", t2_base + 10).unwrap();
    store
        .save_feed(&sid, &inst, &turn2, &[t2_echo, t2_manual_repeat])
        .unwrap();

    let out = store.feed("owner", &sid, 80, None).unwrap();
    let parents: Vec<(&str, &str)> = out["entries"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|e| e["kind"] == "parent")
        .map(|e| {
            (
                e["origin"].as_str().unwrap_or(""),
                e["text"].as_str().unwrap_or(""),
            )
        })
        .collect();
    assert_eq!(
        parents,
        vec![
            ("user", tui_fix.as_str()),
            ("user", "check logs"),
            ("console", "check logs"),
            ("user", "check logs"),
        ]
    );

    drop(store);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn nb1_chronological_pagination_and_exact_hidden_count() {
    let dir = std::env::temp_dir().join(crate::contract::id("feed-nb1-"));
    fs::create_dir(&dir).unwrap();
    let db_path = dir.join("runtime.db");
    let mut store = crate::store::Store::open(&db_path, "owner", Default::default()).unwrap();
    let mut s = crate::contract::Session::new("owner", "codex", "codex", "paginate");
    s.status = crate::contract::Status::Running;
    let sid = s.binding.session_id.clone();
    let inst = s.binding.session_instance.clone();
    let turn = s.binding.turn_id.clone();
    store
        .save(&mut s, "spawn_accepted", json!({}), None, None)
        .unwrap();

    // Insert 12 visible assistant items with intentionally out-of-order timestamps, plus
    // 1 Hub prompt echo and 1 duplicate final assistant message (both invisible after dedup).
    let mut deltas = Vec::new();
    for i in 0..12usize {
        // Reverse timestamp vs insertion seq for the first 4 items to test chronological ordering.
        let ts = if i < 4 {
            10_000 - (i as i64) * 100
        } else {
            10_000 + (i as i64) * 100
        };
        deltas.push(feed::delta_assistant(&format!("m{i}"), &format!("msg-{i}"), ts).unwrap());
    }
    deltas.push(feed::delta_user("echo", "paginate", 1000).unwrap());
    deltas.push(feed::delta_assistant("final_dup", "DONE_TEXT", 20_000).unwrap());
    store.save_feed(&sid, &inst, &turn, &deltas).unwrap();

    s.status = crate::contract::Status::Done;
    s.final_response = Some("DONE_TEXT".into());
    store
        .save(
            &mut s,
            "turn_ended",
            json!({"error": null, "final_response": "DONE_TEXT"}),
            None,
            None,
        )
        .unwrap();

    // Total visible entries: 1 task + 12 distinct assistant + 1 final = 14 (the 2 duplicates must NOT inflate hidden_count!).
    let all = store.feed("owner", &sid, 80, None).unwrap();
    assert_eq!(all["entries"].as_array().unwrap().len(), 14);
    assert_eq!(all["hidden_count"], 0);
    assert_eq!(all["has_more"], false);

    let page = store.feed("owner", &sid, 10, None).unwrap();
    assert_eq!(page["entries"].as_array().unwrap().len(), 10);
    assert_eq!(page["hidden_count"], 4);
    assert_eq!(page["has_more"], true);
    // Page entries must be the exact last 10 entries of the chronological full list!
    assert_eq!(
        page["entries"].as_array().unwrap(),
        &all["entries"].as_array().unwrap()[4..]
    );

    drop(store);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn nb2_kimi_streaming_chunk_bound_and_exact_total_chars() {
    let mut ev = Evidence::default();
    let big1 = "x".repeat(20_000);
    let big2 = "y".repeat(5_000);
    ev.observe(
        "kimi",
        &json!({"type":"context.append_loop_event","event":{"type":"step.begin","turnId":"0"}}),
    );
    ev.observe(
        "kimi",
        &json!({"type":"context.append_loop_event","event":{"type":"content.part","turnId":"0","part":{"type":"text","text":big1}}}),
    );
    ev.observe(
        "kimi",
        &json!({"type":"context.append_loop_event","event":{"type":"content.part","turnId":"0","part":{"type":"text","text":big2}}}),
    );
    assert!(
        ev.kimi_text.stored_chars() <= feed::ASSISTANT_LIMIT + 128,
        "buffer must stay strictly bounded even on oversized first chunk"
    );
    let deltas = ev.take_feed();
    assert_eq!(deltas.len(), 1);
    let rendered = deltas[0]["payload"]["text"].as_str().unwrap();
    assert!(
        rendered.contains("原文 25000 字符"),
        "truncation note must report exact combined total: {rendered}"
    );
}

#[test]
fn r3_3_legacy_conflicting_ids_and_over_limit_unclipped_matching() {
    let long_in_prefix = "x".repeat(4100);
    let long_in_1 = format!("{long_in_prefix}_ONE");
    let long_in_2 = format!("{long_in_prefix}_TWO");
    let long_msg_prefix = "m".repeat(6100);
    let long_msg_1 = format!("{long_msg_prefix}_AAAAA");
    let long_msg_2 = format!("{long_msg_prefix}_BBBBB");

    let fixture = json!({
        "session_id": "legacy_r3_3",
        "engine": "codex",
        "status": "done",
        "archived": true,
        "read_only": true,
        "task": "conflict check",
        "final_response": "done",
        "events": [
            {
                "seq": 1,
                "kind": "tool_call",
                "at_ms": 1000,
                "payload": {"data": {"call_id": "A", "tool": "Bash", "input": "git status"}}
            },
            {
                "seq": 2,
                "kind": "tool_call",
                "at_ms": 2000,
                "payload": {"data": {"tool": "Bash", "input": long_in_1}}
            },
            {
                "seq": 3,
                "kind": "message",
                "at_ms": 3000,
                "payload": {"content": long_msg_1}
            }
        ],
        "records": {
            "tool_calls": [
                {
                    "id": 10, "step_num": 1, "timestamp": 1.1,
                    "call_id": "B",
                    "tool_name": "Bash", "input_summary": "git status",
                    "output_summary": "B result", "status": "completed"
                },
                {
                    "id": 11, "step_num": 2, "timestamp": 2.1,
                    "tool_name": "Bash", "input_summary": long_in_2,
                    "output_summary": "long 2 out", "status": "completed"
                }
            ],
            "intermediate_messages": [
                {"id": 20, "step_num": 1, "timestamp": 3.1, "content": long_msg_2, "source": "native"}
            ],
            "approval_reviews": []
        }
    });

    let out = feed::build_legacy_feed(&fixture, 80, None);
    let entries = out["entries"].as_array().unwrap();
    let tools: Vec<(&str, &str)> = entries
        .iter()
        .filter(|e| e["kind"] == "tool")
        .map(|e| {
            (
                e["tool"]["status"].as_str().unwrap_or(""),
                e["tool"]["output"].as_str().unwrap_or(""),
            )
        })
        .collect();
    // Conflicting call_id A vs B must NOT merge B's result onto A, and >4000-char distinct inputs must both survive!
    assert_eq!(
        tools,
        vec![
            ("unknown", ""),
            ("ok", "B result"),
            ("unknown", ""),
            ("ok", "long 2 out"),
        ]
    );
    let msgs: Vec<&Value> = entries.iter().filter(|e| e["kind"] == "assistant").collect();
    assert_eq!(
        msgs.len(),
        2,
        "distinct >6000-char intermediate messages sharing prefix must both survive"
    );
}

#[test]
fn r3_4_turn_scoped_final_dedup_and_over_6000_char_kimi_final() {
    let dir = std::env::temp_dir().join(crate::contract::id("feed-r3-4-"));
    fs::create_dir(&dir).unwrap();
    let db_path = dir.join("runtime.db");
    let mut store = crate::store::Store::open(&db_path, "owner", Default::default()).unwrap();

    // Part A: Turn A intermediate assistant "Checks complete" must survive when Turn B ends with "Checks complete".
    let mut s = crate::contract::Session::new("owner", "codex", "codex", "turn A");
    s.status = crate::contract::Status::Running;
    let sid = s.binding.session_id.clone();
    let inst = s.binding.session_instance.clone();
    let turn_a = s.binding.turn_id.clone();
    store
        .save(&mut s, "spawn_accepted", json!({}), None, None)
        .unwrap();
    let t_a_msg = feed::delta_assistant("m_a", "Checks complete", 1000).unwrap();
    store.save_feed(&sid, &inst, &turn_a, &[t_a_msg]).unwrap();
    s.status = crate::contract::Status::Done;
    s.final_response = Some("Ready for review".into());
    store
        .save(
            &mut s,
            "turn_ended",
            json!({"error": null, "final_response": "Ready for review"}),
            None,
            None,
        )
        .unwrap();

    let from = (s.binding.clone(), false);
    s.next_turn(None, "turn B".into());
    s.status = crate::contract::Status::Running;
    let turn_b = s.binding.turn_id.clone();
    store
        .advance(
            &mut s,
            "turn_started",
            json!({"command_id": "web-2", "text": "turn B"}),
            None,
            from,
        )
        .unwrap();
    let t_b_msg = feed::delta_assistant("m_b", "Checks complete", 2000).unwrap();
    store.save_feed(&sid, &inst, &turn_b, &[t_b_msg]).unwrap();
    s.status = crate::contract::Status::Done;
    s.final_response = Some("Checks complete".into());
    store
        .save(
            &mut s,
            "turn_ended",
            json!({"error": null, "final_response": "Checks complete"}),
            None,
            None,
        )
        .unwrap();

    let out = store.feed("owner", &sid, 80, None).unwrap();
    let asst: Vec<&str> = out["entries"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|e| e["kind"] == "assistant")
        .filter_map(|e| e["text"].as_str())
        .collect();
    assert_eq!(
        asst,
        vec!["Checks complete"],
        "Turn A's intermediate text must survive Turn B's identical final, while Turn B's own echo deduplicates"
    );

    // Part B: Streaming Kimi final >6,000 chars deduplicates cleanly with zero truncated duplicate bubble.
    let mut k_sess = crate::contract::Session::new("owner", "kimi", "kimi", "long kimi");
    k_sess.status = crate::contract::Status::Running;
    let ksid = k_sess.binding.session_id.clone();
    let kinst = k_sess.binding.session_instance.clone();
    let kturn = k_sess.binding.turn_id.clone();
    store
        .save(&mut k_sess, "spawn_accepted", json!({}), None, None)
        .unwrap();

    let chunk1 = "k".repeat(4000);
    let chunk2 = "z".repeat(4000);
    let full_kimi = format!("{chunk1}{chunk2}");
    let mut ev = Evidence::default();
    ev.observe(
        "kimi",
        &json!({"type":"context.append_loop_event","event":{"type":"step.begin","turnId":"0"}}),
    );
    ev.observe(
        "kimi",
        &json!({"type":"context.append_loop_event","event":{"type":"content.part","turnId":"0","part":{"type":"text","text":chunk1}}}),
    );
    ev.observe(
        "kimi",
        &json!({"type":"context.append_loop_event","event":{"type":"content.part","turnId":"0","part":{"type":"text","text":chunk2}}}),
    );
    store
        .save_feed(&ksid, &kinst, &kturn, &ev.take_feed())
        .unwrap();

    k_sess.status = crate::contract::Status::Done;
    k_sess.final_response = Some(full_kimi.clone());
    store
        .save(
            &mut k_sess,
            "turn_ended",
            json!({"error": null, "final_response": full_kimi}),
            None,
            None,
        )
        .unwrap();

    let k_out = store.feed("owner", &ksid, 80, None).unwrap();
    let k_asst = k_out["entries"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|e| e["kind"] == "assistant")
        .count();
    let k_finals: Vec<&str> = k_out["entries"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|e| e["kind"] == "final")
        .filter_map(|e| e["text"].as_str())
        .collect();
    assert_eq!(k_asst, 0, "streaming >6000-char Kimi final must not leave a truncated assistant bubble");
    assert_eq!(k_finals.len(), 1);
    assert_eq!(k_finals[0].len(), 8000);

    drop(store);
    let _ = fs::remove_dir_all(&dir);
}
