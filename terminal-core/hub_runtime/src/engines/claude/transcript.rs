//! Claude's own session record, read forward only. Everything the adapter
//! reports about a turn comes from here.
use serde_json::{json, Value};
use std::{
    collections::HashSet,
    fs::File,
    io::{self, Read, Seek, SeekFrom},
    path::Path,
    time::{Duration, Instant},
};

const CHUNK: u64 = 8 * 1024 * 1024;
const ROW: usize = 64 * 1024 * 1024;
/// Claude writes `turn_duration` right after the answer. Without it, silence
/// for this long ends the turn.
const QUIET: Duration = Duration::from_secs(3);

#[derive(Default)]
struct Tail {
    offset: u64,
    partial: Vec<u8>,
    /// A crash may have left half a row before our first one.
    torn: bool,
}
impl Tail {
    fn read(&mut self, path: &Path) -> io::Result<Vec<Value>> {
        let mut file = match File::open(path) {
            Err(e) if e.kind() == io::ErrorKind::NotFound && self.offset > 0 => {
                return Err(io::ErrorKind::InvalidData.into())
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(vec![]),
            other => other?,
        };
        if file.metadata()?.len() < self.offset {
            return Err(io::ErrorKind::InvalidData.into());
        }
        file.seek(SeekFrom::Start(self.offset))?;
        let before = self.partial.len();
        let read = file
            .take(CHUNK)
            .read_to_end(&mut self.partial)
            .inspect_err(|_| self.partial.truncate(before))?;
        self.offset += read as u64;
        let Some(end) = self.partial.iter().rposition(|&c| c == b'\n') else {
            if self.partial.len() > ROW {
                return Err(io::ErrorKind::InvalidData.into());
            }
            return Ok(vec![]);
        };
        let mut rows = Vec::new();
        for line in self.partial[..=end].split(|&c| c == b'\n') {
            if line.iter().all(u8::is_ascii_whitespace) {
                continue;
            }
            match serde_json::from_slice(line) {
                Ok(row) => rows.push(row),
                Err(_) if self.torn => {}
                Err(_) => return Err(io::ErrorKind::InvalidData.into()),
            }
            self.torn = false;
        }
        self.partial.drain(..=end);
        Ok(rows)
    }
}

pub struct Call {
    pub id: String,
    pub tool: String,
    pub input: Value,
    closed: bool,
    /// Whether Claude lets it run, once its record proves either.
    pub ruled: Option<bool>,
    /// What a permission hook decided about it, by the same record.
    pub hooked: Option<bool>,
}

/// What a terminal and Claude's record leave of a text: neither spaces nor
/// invisible signs, nor accents, which may be composed or not.
pub fn dense(text: &str) -> String {
    let mut out = String::new();
    for c in text.chars() {
        match c {
            '\u{300}'..='\u{36f}' if out.ends_with(|c: char| c.is_ascii_alphabetic()) => {
                out.pop();
            }
            '\u{c0}'..='\u{36f}' | '\u{1e00}'..='\u{1eff}' => {}
            c if c.is_alphanumeric() || c.is_ascii_punctuation() => out.push(c),
            _ => {}
        }
    }
    out
}
/// The directory in which the conversation was started.
pub fn began_in(path: &Path) -> io::Result<Option<String>> {
    let mut tail = Tail::default();
    let rows = tail.read(path)?;
    Ok(rows
        .iter()
        .find_map(|row| row["cwd"].as_str().map(str::to_owned)))
}
/// The record of the main conversation or of one of its subagents.
#[derive(Default)]
pub struct Record {
    pub(super) interjections: crate::engines::Interjections,
    pub(super) evidence: crate::insights::Evidence,
    observing: bool,
    tail: Tail,
    session: String,
    side: bool,
    invalid: bool,
    pub calls: Vec<Call>,
    /// Whether every request to the model came without tools, once Claude has
    /// noted what one looked like.
    pub toolless: Option<bool>,
    /// What this turn typed, as `dense` leaves it.
    pub words: String,
    /// The native names of the prompts of this turn.
    prompts: HashSet<String>,
    prompted: bool,
    /// Another prompt came instead of ours.
    foreign: bool,
    message: Option<String>,
    text: String,
    answered: Option<Instant>,
    background: bool,
    ended: bool,
    error: Option<(&'static str, Value)>,
}
impl Record {
    pub fn new(session: &str, side: bool) -> Self {
        Self {
            session: session.into(),
            side,
            ..Self::default()
        }
    }
    /// Continue after what an earlier process or turn has already written.
    pub fn resume_at(&mut self, path: &Path, offset: u64) -> io::Result<()> {
        self.tail = Tail {
            offset,
            ..Tail::default()
        };
        if offset > 0 {
            let mut file = File::open(path)?;
            file.seek(SeekFrom::Start(offset - 1))?;
            let mut last = [0];
            file.read_exact(&mut last)?;
            self.tail.torn = last[0] != b'\n';
        }
        Ok(())
    }
    pub fn offset(&self) -> u64 {
        self.tail.offset - self.tail.partial.len() as u64
    }
    pub fn next_turn(&mut self, words: String) {
        let tail = std::mem::take(&mut self.tail);
        *self = Self {
            tail,
            invalid: self.invalid,
            words,
            ..Self::new(&self.session, self.side)
        };
    }
    pub fn read(&mut self, path: &Path) -> io::Result<()> {
        // A broken row never becomes valid because later ones can be read.
        if self.invalid {
            return Err(io::ErrorKind::InvalidData.into());
        }
        // To the end: after a restart nobody may ask again.
        let result = loop {
            let before = self.tail.offset;
            let step = self
                .tail
                .read(path)
                .and_then(|rows| rows.iter().try_for_each(|row| self.row(row)));
            if step.is_err() || self.tail.offset < before + CHUNK {
                break step;
            }
        };
        if let Err(e) = &result {
            self.invalid = e.kind() == io::ErrorKind::InvalidData;
        }
        result
    }

    fn is_tool_result_row(row: &Value) -> bool {
        row["message"]["content"]
            .as_array()
            .is_some_and(|parts| parts.iter().any(|p| p["type"] == "tool_result"))
    }

    fn row(&mut self, row: &Value) -> io::Result<()> {
        let kind = row["type"].as_str().unwrap_or_default();
        // Classify subsequent typed prompts in user(), where authorized echoes
        // and direct console input can be distinguished even without promptId.
        let direct_typed_user = kind == "user"
            && self.prompted
            && row["promptSource"] == "typed"
            && row["isMeta"] != true
            && !Self::is_tool_result_row(row);
        if self.observing
            && !self.side
            && !direct_typed_user
            && row["sessionId"] == self.session
            && row["isSidechain"] != true
            && self.knows(&row["promptId"])
        {
            self.evidence.observe("claude", row);
        }
        // A call that starts is noted for the main conversation only.
        if !matches!(
            kind,
            "user" | "assistant" | "attachment" | "system" | "call-started" | "api-request-shape"
        ) || (row["isSidechain"] == true) != self.side
        {
            return Ok(());
        }
        if row["sessionId"].as_str().is_some_and(|s| s != self.session) {
            return Err(io::ErrorKind::InvalidData.into());
        }
        match kind {
            "attachment" => {
                let note = &row["attachment"];
                // What a hook says before the native rules is not the outcome.
                let decision = match note["decision"].as_str() {
                    _ if note["type"] != "hook_permission_decision" => None,
                    _ if note["hookEvent"] == "PreToolUse" => None,
                    Some("allow") => Some(true),
                    Some("deny") => Some(false),
                    _ => None,
                };
                if let Some(call) = self.call(&note["toolUseID"]).filter(|_| decision.is_some()) {
                    (call.ruled, call.hooked) = (decision, decision);
                }
            }
            "call-started" => {
                if let Some(call) = self.call(&row["toolUseId"]) {
                    call.ruled.get_or_insert(true);
                }
            }
            "system" if row["subtype"] == "turn_duration" => {
                self.background = row["pendingBackgroundAgentCount"]
                    .as_u64()
                    .is_some_and(|n| n > 0);
                self.ended = !self.background;
            }
            "api-request-shape" => {
                let bare = row["shape"]["tools"] == json!([]);
                self.toolless = Some(bare && self.toolless != Some(false));
            }
            "user" => self.user(row),
            "assistant" => self.assistant(row)?,
            _ => {}
        }
        Ok(())
    }
    fn call(&mut self, id: &Value) -> Option<&mut Call> {
        self.calls.iter_mut().find(|call| *id == call.id)
    }
    fn user(&mut self, row: &Value) {
        let content = &row["message"]["content"];
        let mut result = false;
        let mut text = content.as_str().unwrap_or_default().to_owned();
        for part in content.as_array().into_iter().flatten() {
            if part["type"] == "tool_result" {
                result = true;
                if let Some(call) = self.call(&part["tool_use_id"]) {
                    call.closed = true;
                    // A hook's own decision was recorded before the result.
                    call.ruled.get_or_insert(row["toolDenialKind"].is_null());
                }
                self.background |= row["toolUseResult"]["status"] == "async_launched";
            } else {
                text += part["text"].as_str().unwrap_or_default();
            }
        }
        if result || row["isMeta"] == true {
            return;
        }
        if text.starts_with("[Request interrupted by user") {
            self.error = Some(("interrupted", Value::Null));
            return;
        }
        // Claude starts a turn itself when background work reports back. A
        // prompt that is not ours starts nothing that this turn could report.
        if !self.prompted {
            self.prompted = row["promptSource"] != "system" && dense(&text).contains(&self.words);
            self.foreign |= !self.prompted && row["promptSource"] == "typed";
            if !self.prompted {
                return;
            }
            self.calls.clear();
            self.observing =
                !self.foreign && !self.words.is_empty() && row["sessionId"] == self.session;
        } else if row["promptSource"] == "typed" {
            if self.observing
                && !self.side
                && row["sessionId"] == self.session
                && row["isSidechain"] != true
            {
                if self.interjections.accept(&text) {
                    self.evidence.observe("claude", row);
                } else {
                    self.evidence.observe_direct_user("claude", row);
                    self.observing = false;
                }
            } else {
                self.observing = false;
            }
        }
        self.prompts
            .extend(row["promptId"].as_str().map(String::from));
        self.reopen();
        self.background = false;
        self.error = None;
    }
    fn reopen(&mut self) {
        self.message = None;
        self.text.clear();
        self.answered = None;
        self.ended = false;
    }
    fn assistant(&mut self, row: &Value) -> io::Result<()> {
        let message = &row["message"];
        if row["isApiErrorMessage"] == true {
            let detail = message["content"][0]["text"].as_str().unwrap_or_default();
            self.error = Some((
                "engine_error",
                json!({"status":row["apiErrorStatus"],"kind":row["error"],
                    "message":detail.chars().take(500).collect::<String>()}),
            ));
            return Ok(());
        }
        // One message spans several rows, one for each content block.
        let id = message["id"].as_str().map(str::to_owned);
        if id.is_none() || self.message != id {
            self.reopen();
            self.message = id;
        }
        for part in message["content"].as_array().into_iter().flatten() {
            match part["type"].as_str() {
                Some("tool_use") => {
                    let field = |key: &str| {
                        let value = part[key].as_str().filter(|v| !v.is_empty());
                        value.map(str::to_owned).ok_or(io::ErrorKind::InvalidData)
                    };
                    let (id, tool) = (field("id")?, field("name")?);
                    if self.calls.iter().any(|c| c.id == id) {
                        return Err(io::ErrorKind::InvalidData.into());
                    }
                    self.calls.push(Call {
                        id,
                        tool,
                        input: part["input"].clone(),
                        closed: false,
                        ruled: None,
                        hooked: None,
                    });
                    self.answered = None;
                }
                Some("text") => {
                    if !self.text.is_empty() {
                        self.text.push('\n');
                    }
                    self.text
                        .push_str(part["text"].as_str().unwrap_or_default());
                }
                _ => {}
            }
        }
        if matches!(
            message["stop_reason"].as_str(),
            Some("end_turn" | "stop_sequence")
        ) {
            self.answered = Some(Instant::now());
        }
        Ok(())
    }

    pub fn prompted(&self) -> bool {
        self.prompted
    }
    /// Whether a hook that names this prompt can belong to the turn.
    pub fn knows(&self, prompt: &Value) -> bool {
        prompt.is_null()
            || self.prompts.is_empty()
            || prompt.as_str().is_some_and(|id| self.prompts.contains(id))
    }
    /// Whether the model has said or done anything in this turn.
    pub fn replied(&self) -> bool {
        self.message.is_some()
    }
    /// The turn was cancelled in a way that leaves no row of its own.
    pub fn cancel(&mut self) {
        self.error = Some(("interrupted", Value::Null));
    }
    /// The outcome of the turn once the engine itself has finished it.
    pub fn outcome(&self) -> Option<Result<String, (&'static str, Value)>> {
        if !self.prompted {
            return self
                .foreign
                .then_some(Err(("prompt_mismatch", Value::Null)));
        }
        if let Some(error) = &self.error {
            return Some(Err(error.clone()));
        }
        let quiet = !self.background && self.answered.is_some_and(|at| at.elapsed() >= QUIET);
        if !(self.ended || quiet) || self.calls.iter().any(|c| !c.closed) {
            return None;
        }
        Some(if self.text.trim().is_empty() {
            Err(("empty_response", Value::Null))
        } else {
            Ok(self.text.clone())
        })
    }
}

#[cfg(test)]
pub mod tests {
    use super::*;
    use std::io::Write;

    pub fn say(id: &str, stop: &str, parts: Value) -> Value {
        json!({"type":"assistant","sessionId":"S","isSidechain":false,
            "message":{"id":id,"content":parts,"stop_reason":stop}})
    }
    pub fn prompt(text: &str) -> Value {
        json!({"type":"user","sessionId":"S","isSidechain":false,"promptSource":"typed",
            "message":{"content":text}})
    }
    pub fn result(call: &str, denial: Value) -> Value {
        json!({"type":"user","sessionId":"S","isSidechain":false,"toolDenialKind":denial,
            "message":{"content":[{"type":"tool_result","tool_use_id":call,"content":"x"}]}})
    }
    pub fn tool(call: &str, name: &str, input: Value) -> Value {
        json!([{"type":"tool_use","id":call,"name":name,"input":input}])
    }
    pub fn ruled(call: &str, decision: &str) -> Value {
        json!({"type":"attachment","sessionId":"S","isSidechain":false,"attachment":{
            "type":"hook_permission_decision","decision":decision,"toolUseID":call,
            "hookEvent":"PermissionRequest"}})
    }
    pub fn started(call: &str) -> Value {
        json!({"type":"call-started","sessionId":"S","toolUseId":call})
    }
    pub fn end() -> Value {
        json!({"type":"system","subtype":"turn_duration","sessionId":"S","isSidechain":false})
    }
    fn feed(r: &mut Record, rows: &[Value]) {
        rows.iter().for_each(|row| r.row(row).unwrap());
    }
    fn text(t: &str) -> Value {
        json!([{"type":"text","text":t}])
    }

    #[test]
    fn only_a_finished_native_turn_has_an_outcome() {
        let mut r = Record::new("S", false);
        // An answer without this turn's own prompt belongs to an older one.
        feed(&mut r, &[say("m0", "end_turn", text("old")), end()]);
        assert!(r.outcome().is_none());
        let ls = json!({"command":"ls"});
        feed(
            &mut r,
            &[prompt("go"), say("m1", "tool_use", tool("A", "Bash", ls))],
        );
        feed(&mut r, &[end()]);
        assert!(r.outcome().is_none(), "a call is still open");
        feed(&mut r, &[result("A", Value::Null)]);
        feed(&mut r, &[say("m2", "end_turn", text("one"))]);
        feed(&mut r, &[say("m2", "end_turn", text("two"))]);
        assert!(r.outcome().is_none(), "the turn may still continue");
        feed(&mut r, &[end()]);
        assert_eq!(r.outcome().unwrap().unwrap(), "one\ntwo");
        assert_eq!((r.calls[0].ruled, r.calls[0].hooked), (Some(true), None));
        r.next_turn(dense("again"));
        assert!(r.outcome().is_none() && r.calls.is_empty());
        feed(&mut r, &[prompt("again"), say("m3", "end_turn", text("x"))]);
        r.answered = Instant::now().checked_sub(QUIET);
        assert_eq!(r.outcome().unwrap().unwrap(), "x");
    }
    #[test]
    fn background_agents_keep_the_turn_open() {
        let mut r = Record::new("S", false);
        let mut waiting = end();
        waiting["pendingBackgroundAgentCount"] = json!(1);
        feed(&mut r, &[prompt("go"), say("m1", "end_turn", text("soon"))]);
        feed(&mut r, &[waiting]);
        r.answered = Instant::now().checked_sub(QUIET);
        assert!(r.outcome().is_none());
        let mut notice = prompt("<task-notification>");
        notice["promptSource"] = json!("system");
        feed(
            &mut r,
            &[notice, say("m2", "end_turn", text("done")), end()],
        );
        assert_eq!(r.outcome().unwrap().unwrap(), "done");
    }
    #[test]
    fn denials_interrupts_and_api_errors_are_distinct() {
        let mut r = Record::new("S", false);
        let calls = [
            say("m1", "tool_use", tool("A", "Bash", json!({}))),
            say("m1", "tool_use", tool("B", "Bash", json!({}))),
        ];
        feed(&mut r, &[prompt("go")]);
        feed(&mut r, &calls);
        assert!(r.row(&calls[0]).is_err(), "a native call id is unique");
        let mut early = ruled("A", "allow");
        early["attachment"]["hookEvent"] = json!("PreToolUse");
        feed(&mut r, &[early, ruled("A", "ask")]);
        assert_eq!(r.calls[0].ruled, None);
        feed(&mut r, &[ruled("A", "allow"), result("A", Value::Null)]);
        feed(&mut r, &[result("B", json!("user-rejected"))]);
        assert_eq!(
            (r.calls[0].hooked, r.calls[1].hooked, r.calls[1].ruled),
            (Some(true), None, Some(false))
        );
        feed(
            &mut r,
            &[prompt("[Request interrupted by user for tool use]")],
        );
        assert_eq!(r.outcome().unwrap().unwrap_err().0, "interrupted");
        r.next_turn(String::new());
        let mut failed = say("m2", "stop_sequence", text("API Error: 529"));
        failed["isApiErrorMessage"] = json!(true);
        failed["apiErrorStatus"] = json!(529);
        feed(&mut r, &[prompt("go"), failed]);
        let (code, detail) = r.outcome().unwrap().unwrap_err();
        assert_eq!((code, &detail["status"]), ("engine_error", &json!(529)));
    }
    #[test]
    fn only_our_own_prompt_starts_the_turn() {
        // As Claude records a pasted message: marked, and without the invisible.
        let sent = "[Hub]\ncafe\u{301} z\u{200b}w \u{1f469}\u{200d}\u{1f4bb} a\tb  \n\n 说明";
        let kept = "\n\n<pasted_content id=\"1\">\n[Hub]\ncafé zw \u{1f469}\u{200d}\u{1f4bb} a    b  \n\n 说明\n</pasted_content>";
        let mut r = Record::new("S", false);
        r.words = dense(sent);
        let mut notice = prompt("<task-notification>");
        notice["promptSource"] = json!("system");
        feed(&mut r, &[notice, say("m0", "end_turn", text("old")), end()]);
        assert!(r.outcome().is_none());
        let mut own = prompt(kept);
        own["promptId"] = json!("P");
        feed(&mut r, &[own, say("m1", "end_turn", text("new")), end()]);
        assert_eq!(r.outcome().unwrap().unwrap(), "new");
        assert!(r.knows(&json!("P")) && r.knows(&Value::Null) && !r.knows(&json!("O")));
        r.next_turn(dense("next"));
        feed(
            &mut r,
            &[
                prompt("by a person"),
                say("m2", "end_turn", text("x")),
                end(),
            ],
        );
        assert_eq!(r.outcome().unwrap().unwrap_err().0, "prompt_mismatch");
    }
    #[test]
    fn a_long_record_is_read_to_its_end() {
        let path = std::env::temp_dir().join(format!("{}.jsonl", uuid::Uuid::new_v4()));
        let filler = json!({"type":"progress","x":"y".repeat(1 << 20)});
        let mut file = std::fs::File::create(&path).unwrap();
        for _ in 0..(2 * CHUNK >> 20) + 1 {
            writeln!(file, "{filler}").unwrap();
        }
        for row in [prompt("go"), say("m", "end_turn", text("last")), end()] {
            writeln!(file, "{row}").unwrap();
        }
        drop(file);
        let mut r = Record::new("S", false);
        r.read(&path).unwrap();
        assert_eq!(r.outcome().unwrap().unwrap(), "last");
        std::fs::remove_file(path).unwrap();
    }
    #[test]
    fn foreign_and_broken_rows_are_not_evidence() {
        let path = std::env::temp_dir().join(format!("{}.jsonl", uuid::Uuid::new_v4()));
        let add = |text: &str| {
            let mut file = std::fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(&path)
                .unwrap();
            file.write_all(text.as_bytes()).unwrap();
        };
        let mut r = Record::new("S", false);
        r.read(&path).unwrap();
        let row = prompt("雪").to_string();
        // A row is invisible until its newline has been written.
        add(&row[..row.len() - 4]);
        r.read(&path).unwrap();
        assert!(!r.prompted);
        add(&format!("{}\n", &row[row.len() - 4..]));
        r.read(&path).unwrap();
        assert!(r.prompted);
        // A continued file may start with the rest of a torn row, once.
        add("{\"half");
        let size = std::fs::metadata(&path).unwrap().len();
        let mut next = Record::new("S", false);
        next.resume_at(&path, size).unwrap();
        add(&format!("\n{row}\n"));
        next.read(&path).unwrap();
        assert!(next.prompted);
        assert_eq!(next.offset(), std::fs::metadata(&path).unwrap().len());
        assert!(r.read(&path).is_err() && r.read(&path).is_err());
        let mut other = Record::new("T", false);
        assert!(other.row(&prompt("x")).is_err());
        let mut side = Record::new("S", true);
        feed(&mut side, &[prompt("x")]);
        assert!(!side.prompted, "main rows are not a subagent's");
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn r2_3_claude_multi_row_content_blocks_survive_and_dedup_final() {
        let rows = [
            prompt("go"),
            json!({
                "type": "assistant", "sessionId": "S", "uuid": "u1",
                "message": {"id": "m1", "content": [{"type": "thinking", "thinking": "think A"}]}
            }),
            json!({
                "type": "assistant", "sessionId": "S", "uuid": "u2",
                "message": {"id": "m1", "content": [{"type": "thinking", "thinking": "think B"}]}
            }),
            json!({
                "type": "assistant", "sessionId": "S", "uuid": "u3",
                "message": {"id": "m1", "content": [{"type": "text", "text": "part A"}]}
            }),
            json!({
                "type": "assistant", "sessionId": "S", "uuid": "u4",
                "message": {"id": "m1", "content": [{"type": "text", "text": "part B"}]}
            }),
            say("m1", "tool_use", tool("A", "Bash", json!({"command": "ls"}))),
            result("A", json!("ok")),
            say("m2", "end_turn", text("one")),
            say("m2", "end_turn", text("two")),
            end(),
        ];

        let run_case = |drain_each_row: bool, replay: bool| {
            let dir = std::env::temp_dir().join(crate::contract::id("claude-r2-3-"));
            std::fs::create_dir_all(&dir).unwrap();
            let mut store =
                crate::store::Store::open(&dir.join("runtime.db"), "owner", Default::default())
                    .unwrap();
            let mut s = crate::contract::Session::new("owner", "claude", "claude", "go");
            s.status = crate::contract::Status::Running;
            let sid = s.binding.session_id.clone();
            let inst = s.binding.session_instance.clone();
            let turn = s.binding.turn_id.clone();
            store
                .save(&mut s, "spawn_accepted", json!({}), None, None)
                .unwrap();

            let mut r = Record::new("S", false);
            r.next_turn(dense("go"));
            for row in &rows {
                r.row(row).unwrap();
                if drain_each_row {
                    let deltas = r.evidence.take_feed();
                    store.save_feed(&sid, &inst, &turn, &deltas).unwrap();
                }
            }
            let deltas = r.evidence.take_feed();
            store.save_feed(&sid, &inst, &turn, &deltas).unwrap();

            if replay {
                let mut r2 = Record::new("S", false);
                r2.next_turn(dense("go"));
                for row in &rows {
                    r2.row(row).unwrap();
                }
                let deltas2 = r2.evidence.take_feed();
                store.save_feed(&sid, &inst, &turn, &deltas2).unwrap();
            }

            let final_text = r.outcome().unwrap().unwrap();
            assert_eq!(final_text, "one\ntwo");
            s.status = crate::contract::Status::Done;
            s.final_response = Some(final_text.clone());
            store
                .save(
                    &mut s,
                    "turn_ended",
                    json!({"error": null, "final_response": final_text}),
                    None,
                    None,
                )
                .unwrap();

            let out = store.feed("owner", &sid, 80, None).unwrap();
            let entries = out["entries"].as_array().unwrap();
            let think: Vec<&str> = entries
                .iter()
                .filter(|e| e["kind"] == "thinking")
                .filter_map(|e| e["text"].as_str())
                .collect();
            let asst: Vec<&str> = entries
                .iter()
                .filter(|e| e["kind"] == "assistant")
                .filter_map(|e| e["text"].as_str())
                .collect();
            let finals: Vec<&str> = entries
                .iter()
                .filter(|e| e["kind"] == "final")
                .filter_map(|e| e["text"].as_str())
                .collect();

            assert_eq!(think, vec!["think A\n\nthink B"]);
            assert_eq!(asst, vec!["part A\npart B"]);
            assert_eq!(finals, vec!["one\ntwo"]);

            drop(store);
            let _ = std::fs::remove_dir_all(&dir);
        };

        // Tested batched, per-row drained, and after full replay!
        run_case(false, false);
        run_case(true, false);
        run_case(true, true);
    }

    #[test]
    fn r3_4_claude_over_6000_char_multi_block_final_is_not_duplicated() {
        let part1 = "a".repeat(3500);
        let part2 = "b".repeat(3500);
        let rows = [
            prompt("go"),
            say("m_long", "end_turn", text(&part1)),
            say("m_long", "end_turn", text(&part2)),
            end(),
        ];
        let dir = std::env::temp_dir().join(crate::contract::id("claude-r3-4-"));
        std::fs::create_dir_all(&dir).unwrap();
        let mut store =
            crate::store::Store::open(&dir.join("runtime.db"), "owner", Default::default())
                .unwrap();
        let mut s = crate::contract::Session::new("owner", "claude", "claude", "go");
        s.status = crate::contract::Status::Running;
        let sid = s.binding.session_id.clone();
        let inst = s.binding.session_instance.clone();
        let turn = s.binding.turn_id.clone();
        store
            .save(&mut s, "spawn_accepted", json!({}), None, None)
            .unwrap();

        let mut r = Record::new("S", false);
        r.next_turn(dense("go"));
        for row in &rows {
            r.row(row).unwrap();
        }
        let final_text = r.outcome().unwrap().unwrap();
        assert_eq!(final_text.len(), 7001);
        store
            .save_feed(&sid, &inst, &turn, &r.evidence.take_feed())
            .unwrap();
        // Replay pass
        let mut r2 = Record::new("S", false);
        r2.next_turn(dense("go"));
        for row in &rows {
            r2.row(row).unwrap();
        }
        store
            .save_feed(&sid, &inst, &turn, &r2.evidence.take_feed())
            .unwrap();

        s.status = crate::contract::Status::Done;
        s.final_response = Some(final_text.clone());
        store
            .save(
                &mut s,
                "turn_ended",
                json!({"error": null, "final_response": final_text}),
                None,
                None,
            )
            .unwrap();
        s.archive();
        store
            .save(&mut s, "archived", json!({}), None, None)
            .unwrap();

        let out = store.feed("owner", &sid, 80, None).unwrap();
        let entries = out["entries"].as_array().unwrap();
        let asst_count = entries.iter().filter(|e| e["kind"] == "assistant").count();
        let finals: Vec<&str> = entries
            .iter()
            .filter(|e| e["kind"] == "final")
            .filter_map(|e| e["text"].as_str())
            .collect();
        assert_eq!(asst_count, 0, "truncated >6000-char assistant projection must deduplicate against final");
        assert_eq!(finals.len(), 1);
        assert_eq!(finals[0].len(), 7001);

        drop(store);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn r4_3_claude_repeated_direct_input_survives_with_null_and_explicit_prompt_id() {
        for explicit_ids in [false, true] {
            let mut p1 = prompt("check logs");
            let mut p2 = prompt("check logs");
            if explicit_ids {
                p1["promptId"] = json!("pid-1");
                p2["promptId"] = json!("pid-2");
                p2["uuid"] = json!("u-direct-2");
            }
            let mut r = Record::new("S", false);
            r.next_turn(dense("check logs"));
            r.row(&p1).unwrap();
            r.row(&p2).unwrap();
            let deltas = r.evidence.take_feed();
            assert_eq!(
                deltas.len(),
                1,
                "explicit_ids={explicit_ids}: expected exactly one direct user delta, got {deltas:?}"
            );
            assert_eq!(deltas[0]["payload"]["direct"], true);

            let dir = std::env::temp_dir().join(crate::contract::id("claude-r4-3-"));
            std::fs::create_dir_all(&dir).unwrap();
            let mut store =
                crate::store::Store::open(&dir.join("runtime.db"), "owner", Default::default())
                    .unwrap();
            let mut s = crate::contract::Session::new("owner", "claude", "claude", "check logs");
            s.status = crate::contract::Status::Running;
            let sid = s.binding.session_id.clone();
            let inst = s.binding.session_instance.clone();
            let turn = s.binding.turn_id.clone();
            store
                .save(&mut s, "spawn_accepted", json!({}), None, None)
                .unwrap();
            store.save_feed(&sid, &inst, &turn, &deltas).unwrap();

            let feed = store.feed("owner", &sid, 80, None).unwrap();
            let entries = feed["entries"].as_array().unwrap();
            let tasks: Vec<&str> = entries
                .iter()
                .filter(|e| e["kind"] == "task")
                .filter_map(|e| e["text"].as_str())
                .collect();
            let users: Vec<(&str, &str)> = entries
                .iter()
                .filter(|e| e["kind"] == "parent")
                .map(|e| {
                    (
                        e["origin"].as_str().unwrap_or(""),
                        e["text"].as_str().unwrap_or(""),
                    )
                })
                .collect();
            assert_eq!(tasks, vec!["check logs"]);
            assert_eq!(users, vec![("user", "check logs")]);

            drop(store);
            let _ = std::fs::remove_dir_all(&dir);
        }
    }
}

#[cfg(test)]
#[path = "../../insights/checks/claude.rs"]
mod insights_native;
