use super::super::Doubao;
use super::{tests::*, *};
use serde_json::json;

#[test]
fn trajectory_rotation_invalidates_tools() {
    let dir = Scratch::new();
    let mut r = Record::new(dir.0.clone(), "s", Some("c"));
    r.begin("go");
    let main = system(&dir.0, "c", "a").join("trajectory.jsonl");
    let sub = system(&dir.0, "c", "b").join("trajectory.jsonl");
    let call = |id| json!({"role":"assistant","tool_calls":[{"id":id,"function":{"name":"read","arguments":"x"}}]});
    append(&main, &[json!({"role":"user","content":"go"}), call("a")]);
    append(&sub, &[call("b")]);
    r.refresh(0).unwrap();
    let mut d = Doubao::default();
    d.record = Some(r);
    d.instance = "i".into();
    d.turn = "t".into();
    let v = d.sign(Default::default());
    assert_eq!(v["insights"]["recent_actions"].as_array().unwrap().len(), 1);
    fs::write(&main, b"{}\n").unwrap();
    d.record.as_mut().unwrap().refresh(0).unwrap();
    let cleared = d.sign(Default::default());
    assert_eq!(cleared["insights"]["recent_actions"], json!([]));
    let mut out = Default::default();
    d.finish(&mut out, "text".into(), "screen");
    assert_eq!(d.sign(out)["insights"]["answer_source"], "screen");
}
