use super::*;
use crate::engines::Adapter;

#[test]
fn helpers_and_another_prompt_never_contribute() {
    let b = Binding::new("agy");
    let mut a = Agy {
        instance: b.session_instance.clone(),
        ..Agy::default()
    };
    a.mark.turn = b.turn_id.clone();
    a.mark.text = "go".into();
    let prompt = |s| json!({"type":"USER_INPUT","step_index":0,"content":s});
    let plan = |n| json!({"type":"PLANNER_RESPONSE","status":"DONE","step_index":1,"input_tokens":n,"tool_calls":[{"name":"read","args":"i"}]});
    a.row(&prompt("go")).unwrap();
    a.row(&plan(13)).unwrap();
    a.step("helper", &plan(99)).unwrap();
    a.row(&json!({"type":"GENERIC","status":"ERROR","step_index":2,"error":"bad"}))
        .unwrap();
    a.row(&prompt("other")).unwrap();
    a.row(&plan(88)).unwrap();
    let v = a.observe(&b, 0, "").unwrap();
    assert_eq!(v["insights"]["context_window"]["used_tokens"], 13);
    assert_eq!(v["insights"]["recent_actions"][0]["status"], "failed");
    assert!(v["final_response"].is_null());
}
