use super::super::{Binding, Codex};
use super::*;
use crate::engines::Adapter;

#[test]
fn notifications_only_reach_the_bound_main_turn() {
    assert!(!QUIET.contains(&"thread/tokenUsage/updated"));
    let b = Binding::new("codex");
    let link = Link::of(PathBuf::from(&b.session_instance), None);
    let state = link.claim(Thread::new("T")).unwrap();
    lock(&state).begin(&b.turn_id);
    let mut c = Codex::default();
    c.binding = Some(b.clone());
    c.link = Some(link.clone());
    c.thread = Some(state.clone());
    let usage = |thread, turn, n| json!({"method":"thread/tokenUsage/updated","params":{"threadId":thread,"turnId":turn,"tokenUsage":{"last":{"totalTokens":n},"modelContextWindow":256}}});
    link.receive(usage("T", "N", 90));
    link.receive(json!({"method":"turn/started","params":{"threadId":"T","turn":{"id":"N"}}}));
    link.receive(json!({"method":"item/started","params":{"threadId":"T","turnId":"N","item":{"type":"userMessage","clientId":b.turn_id}}}));
    assert!(c.observe(&b, 0, "").unwrap()["insights"].is_null());
    link.receive(usage("T", "N", 12));
    link.receive(usage("KID", "N", 77));
    link.receive(usage("T", "stale", 88));
    let item = json!({"id":"a","type":"commandExecution","command":"x","status":"completed","exitCode":0,"aggregatedOutput":"ok"});
    lock(&state).reconcile(
        "T",
        &json!([{"id":"N","status":"inProgress","items":[item]}]),
        Instant::now(),
    );
    let v = c.observe(&b, 0, "").unwrap();
    assert_eq!(v["insights"]["context_window"]["used_tokens"], 12);
    assert_eq!(v["insights"]["recent_actions"][0]["output"], "ok");
    assert_eq!(c.observe(&b, 0, "").unwrap(), json!({}));
    link.receive(json!({"method":"turn/completed","params":{"threadId":"T","turn":{"id":"N","status":"completed"}}}));
    link.receive(usage("T", "N", 92));
    assert!(c.observe(&b, 0, "").unwrap()["insights"].is_null());
    lock(&state).begin("next");
    link.receive(usage("T", "N", 91));
    assert!(c.observe(&b, 0, "").unwrap()["insights"].is_null());
    c.thread = None; // No live connection to stop on drop.
}
