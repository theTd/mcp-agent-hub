//! Background tasks and helpers that the current answer still waits for.
use serde_json::Value;
use std::collections::HashSet;

#[derive(Default)]
pub(super) struct Tasks(HashSet<String>);

/// `<conversation>/task-2`
fn id(text: &str) -> Option<&str> {
    let ok = |c: char| c.is_ascii_alphanumeric() || "._-/".contains(c);
    (text.contains('/') && !text.contains("//") && text.chars().all(ok)).then_some(text)
}

/// The conversation of a helper that this result of `invoke_subagent` reports.
pub(super) fn helper(content: &str) -> Option<String> {
    let (_, rest) = content.split_once("Created the following subagent:")?;
    let mut told = serde_json::Deserializer::from_str(rest).into_iter::<Value>();
    let told = told.next()?.ok()?;
    let id = told["conversationId"].as_str()?;
    valid_helper(id).then(|| id.into())
}
pub(super) fn valid_helper(id: &str) -> bool {
    id.len() == 36 && id.chars().all(|c| c.is_ascii_hexdigit() || c == '-')
}

impl Tasks {
    pub fn snapshot(&self) -> Vec<String> {
        self.0.iter().cloned().collect()
    }
    pub fn add(&mut self, id: &str) {
        self.0.insert(id.into());
    }
    pub fn remove(&mut self, id: &str) {
        self.0.remove(id);
    }
    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }
    /// A tool result. The engine's own lines precede any output of the tool, so
    /// output that only looks like them does not count.
    pub fn result(&mut self, content: &str, daemon: bool) {
        // `Completed At:` belongs to a tool that ran in the foreground.
        let mut completed = false;
        for line in content.lines().skip_while(|l| l.starts_with("Created At:")) {
            let line = line.trim_end();
            completed |= line.starts_with("Completed At:");
            if let Some(task) =
                line.strip_prefix("Tool is running as a background task with task id:")
            {
                // A daemon is not expected to finish, so nothing waits for it.
                self.0.extend(
                    id(task.trim())
                        .filter(|_| !daemon && !completed)
                        .map(String::from),
                );
                return;
            }
            let ended = line
                .strip_prefix("Task \"")
                .and_then(|rest| rest.split_once("\" "));
            if let Some((task, "canceled." | "cancelled.")) = ended {
                self.0.remove(task);
                return;
            }
            if !line.is_empty() && !line.starts_with("Completed At:") {
                return;
            }
        }
    }
    /// A message from the engine to the agent.
    pub fn notice(&mut self, content: &str) -> bool {
        if content
            .trim()
            .starts_with("background tasks have been stopped due to server restart")
        {
            self.0.clear();
        }
        // `sender=system priority=… content=Subagent <id> has gone idle.`
        let (sender, text) = content
            .split_once("sender=")
            .and_then(|(_, rest)| rest.split_once(" content="))
            .unwrap_or_default();
        let idle = text
            .strip_prefix("Subagent ")
            .and_then(|t| t.split_once(" has gone idle"));
        if let (Some((id, _)), true) = (idle, sender.starts_with("system ")) {
            self.0.remove(id);
        }
        let task = sender.split_whitespace().next().unwrap_or_default();
        // Legacy format: `Task finished with result:`
        // AGY CLI 1.6.4+: `Task id "<task>" finished with result:`
        let rest = text
            .strip_prefix("Task id \"")
            .and_then(|s| s.strip_prefix(task))
            .and_then(|s| s.strip_prefix("\" "))
            .or_else(|| text.strip_prefix("Task "));
        if id(task).is_some()
            && rest.is_some_and(|body| {
                [
                    "finished with result:",
                    "was canceled with result:",
                    "was cancelled with result:",
                ]
                .iter()
                .any(|prefix| body.starts_with(prefix))
            })
        {
            return self.0.remove(task);
        }
        false
    }
}
