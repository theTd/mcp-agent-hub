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
