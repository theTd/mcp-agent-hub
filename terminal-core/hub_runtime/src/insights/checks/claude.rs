use super::{tests::*, *};
use serde_json::json;

#[test]
fn main_prompt_only_across_turns() {
    let mut r = Record::new("S", false);
    r.next_turn("go".into());
    let mut m = say("M", "tool_use", tool("a", "read", json!("i")));
    m["message"]["model"] = json!("stub");
    m["message"]["usage"] = json!({"input_tokens":7});
    r.row(&prompt("go")).unwrap();
    r.row(&m).unwrap();
    r.row(&result("a", Value::Null)).unwrap();
    r.row(&json!({"type":"result","sessionId":"S","modelUsage":{"stub":{"contextWindow":30}}}))
        .unwrap();
    m["isSidechain"] = json!(true);
    m["message"]["usage"]["input_tokens"] = json!(90);
    r.row(&m).unwrap();
    let mut v = json!({});
    r.evidence.attach(&mut v);
    assert_eq!(v["insights"]["context_window"]["used_tokens"], 7);
    assert_eq!(v["insights"]["context_window"]["window_tokens"], 30);
    assert_eq!(v["insights"]["recent_actions"][0]["status"], "completed");
    m["isSidechain"] = json!(false);
    m["message"]["usage"]["input_tokens"] = json!(7);
    m["message"]["content"] = json!([]);
    r.row(&m).unwrap();
    let mut idle = json!({});
    r.evidence.attach(&mut idle);
    assert_eq!(idle, json!({}));
    m["message"]["content"] = tool("b", "read", json!("i"));
    r.row(&m).unwrap();
    r.row(&result("b", json!("denied"))).unwrap();
    r.evidence.attach(&mut v);
    assert_eq!(v["insights"]["recent_actions"][1]["status"], "failed");
    r.next_turn("next".into());
    r.row(&m).unwrap();
    r.evidence.attach(&mut idle);
    assert_eq!(idle, json!({}));
}
