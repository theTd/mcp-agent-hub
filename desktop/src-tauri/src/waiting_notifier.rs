//! Coalesce desktop wait events into counts-only notifications.

use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::Arc;
use std::time::Duration;

use serde_json::Value;
use tauri::AppHandle;
use tokio::time::Instant;

use crate::desktop_toast;
use crate::hub_supervisor::{HubShell, ReadyTarget};

const POLL_INTERVAL: Duration = Duration::from_secs(1);
const COALESCE: Duration = Duration::from_secs(2);
const DEDUP_CAPACITY: usize = 2000;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum WaitKind {
    Approval,
    Principle,
    Question,
}

#[derive(Clone, PartialEq, Eq, Hash)]
enum RequestKey {
    Id(String),
    Seq(u64),
}

type WaitKey = (String, RequestKey);

fn wait_event(event: &Value) -> Option<(WaitKey, WaitKind)> {
    if event["launch_source"] == "agent" {
        return None;
    }
    let principle = [
        &event["principle_required"],
        &event["interaction"]["principle_required"],
        &event["interaction"]["metadata"]["review_view"]["principle_required"],
        &event["data"]["escalation"]["principle_required"],
    ]
    .iter()
    .any(|value| value.as_bool() == Some(true));
    let kind = match event["kind"]
        .as_str()
        .or_else(|| event["category"].as_str())?
    {
        "approval" | "approval_waiting_reply" if principle => WaitKind::Principle,
        "principle_required" => WaitKind::Principle,
        "approval" | "approval_waiting_reply" => WaitKind::Approval,
        "question" | "question_waiting_reply" => WaitKind::Question,
        _ => return None,
    };
    let session = event["session_id"].as_str().filter(|id| !id.is_empty())?;
    let request = match event["request_id"].as_str().filter(|id| !id.is_empty()) {
        Some(id) => RequestKey::Id(id.into()),
        None => RequestKey::Seq(event["seq"].as_u64()?),
    };
    Some(((session.into(), request), kind))
}

pub(crate) struct ToastDeduper {
    seen: HashSet<WaitKey>,
    order: VecDeque<WaitKey>,
    capacity: usize,
}

impl Default for ToastDeduper {
    fn default() -> Self {
        Self::new(DEDUP_CAPACITY)
    }
}

impl ToastDeduper {
    pub(crate) fn new(capacity: usize) -> Self {
        Self {
            seen: HashSet::new(),
            order: VecDeque::new(),
            capacity: capacity.max(1),
        }
    }

    fn first_time(&mut self, key: &WaitKey) -> bool {
        if !self.seen.insert(key.clone()) {
            return false;
        }
        self.order.push_back(key.clone());
        if self.order.len() > self.capacity {
            if let Some(old) = self.order.pop_front() {
                self.seen.remove(&old);
            }
        }
        true
    }
}

#[derive(Default)]
struct WaitBatch {
    deadline: Option<Instant>,
    pending: HashMap<WaitKey, WaitKind>,
    deduper: ToastDeduper,
}

impl WaitBatch {
    fn observe(&mut self, now: Instant, events: &[Value]) {
        for (key, kind) in events.iter().filter_map(wait_event) {
            if let Some(pending) = self.pending.get_mut(&key) {
                if *pending == WaitKind::Approval && kind == WaitKind::Principle {
                    *pending = WaitKind::Principle;
                }
                continue;
            }
            if !self.deduper.first_time(&key) {
                continue;
            }
            self.deadline.get_or_insert(now + COALESCE);
            self.pending.insert(key, kind);
        }
    }

    fn flush(&mut self, now: Instant, notify: impl FnOnce(&str)) {
        if !self.deadline.is_some_and(|deadline| now >= deadline) {
            return;
        }
        self.deadline = None;
        let mut counts = [0usize; 3];
        for (_, kind) in self.pending.drain() {
            counts[kind as usize] += 1;
        }
        let body = counts
            .into_iter()
            .zip(["等待审批", "审批代理升级·需原则", "提问"])
            .filter(|(count, _)| *count != 0)
            .map(|(count, label)| format!("{count} 个{label}"))
            .collect::<Vec<_>>()
            .join(" · ");
        notify(&body);
    }
}

pub async fn run(app: AppHandle, shell: Arc<HubShell>) {
    let mut changes = shell.subscribe_generation();
    loop {
        let generation = *changes.borrow_and_update();
        if let Some(target) = shell
            .ready_target()
            .filter(|target| target.generation == generation)
        {
            watch_generation(&app, &shell, &mut changes, target).await;
        } else if changes.changed().await.is_err() {
            return;
        }
    }
}

async fn watch_generation(
    app: &AppHandle,
    shell: &HubShell,
    changes: &mut tokio::sync::watch::Receiver<u64>,
    target: ReadyTarget,
) {
    let mut batch = WaitBatch::default();
    let mut cursor = None;
    let mut next_poll = Instant::now();
    loop {
        let api = &target.api;
        let read = async move {
            tokio::time::sleep_until(next_poll).await;
            api.desktop_telemetry(cursor.unwrap_or(0)).await
        };
        tokio::pin!(read);
        let reply = loop {
            let deadline = batch.deadline;
            tokio::select! {
                biased;
                _ = changes.changed() => return,
                _ = async {
                    match deadline {
                        Some(deadline) => tokio::time::sleep_until(deadline).await,
                        None => std::future::pending().await,
                    }
                } => batch.flush(Instant::now(), |body| {
                    desktop_toast::show_counts_if_away(app, body);
                }),
                reply = &mut read => break reply,
            }
        };
        next_poll = Instant::now() + POLL_INTERVAL;
        let Ok(reply) = reply else { continue };
        if let Some(counts) = reply.counts {
            shell.publish_counts(app, target.generation, counts);
        }
        if cursor.is_some_and(|after| reply.global_seq >= after) {
            batch.observe(Instant::now(), &reply.events);
        } else {
            // Baseline a fresh Hub or a legacy external Hub whose sequence rolled back.
            batch = WaitBatch::default();
        }
        cursor = Some(reply.global_seq);
    }
}

// The existing native transcript integration test also checks its legacy prompt projection.
#[cfg(test)]
pub(crate) struct LegacyWaitEvent {
    pub session_id: String,
    pub kind: WaitKind,
    pub prompt_line: String,
}

#[cfg(test)]
pub(crate) fn toasts_for_events(
    events: &[Value],
    deduper: &mut ToastDeduper,
) -> Vec<LegacyWaitEvent> {
    events
        .iter()
        .filter_map(|event| {
            let (key, kind) = wait_event(event)?;
            deduper.first_time(&key).then(|| LegacyWaitEvent {
                session_id: key.0,
                kind,
                prompt_line: event["interaction"]["prompt"]
                    .as_str()
                    .or_else(|| event["content"].as_str())
                    .unwrap_or("")
                    .lines()
                    .map(str::trim)
                    .find(|line| !line.is_empty())
                    .unwrap_or("")
                    .into(),
            })
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn event(session: &str, id: &str, kind: &str) -> Value {
        json!({"session_id":session,"request_id":id,"kind":kind,
            "prompt":"private prompt","title":"private title","path":"private path"})
    }

    #[test]
    fn ten_approvals_flush_once_at_the_fixed_deadline() {
        let t = Instant::now();
        let mut batch = WaitBatch::default();
        let events: Vec<_> = (0..10)
            .map(|i| event(&format!("private-{i}"), "same-id", "approval"))
            .collect();
        batch.observe(t, &events[..1]);
        batch.observe(t + Duration::from_millis(1999), &events[1..]);
        batch.flush(t + Duration::from_millis(1999), |_| panic!("early"));
        batch.flush(t + COALESCE, |body| assert_eq!(body, "10 个等待审批"));
        batch.flush(t + COALESCE * 2, |_| panic!("second toast"));
    }

    #[test]
    fn mixed_batch_reclassifies_and_never_includes_event_metadata() {
        let t = Instant::now();
        let mut batch = WaitBatch::default();
        batch.observe(
            t,
            &[
                event("private-session", "a", "approval"),
                event("private-session", "b", "approval"),
                event("private-session", "q", "question"),
                event("private-session", "a", "principle_required"),
                event("private-session", "a", "approval"),
            ],
        );
        batch.flush(t + COALESCE, |body| {
            assert_eq!(body, "1 个等待审批 · 1 个审批代理升级·需原则 · 1 个提问");
        });
    }

    #[test]
    fn suppressed_batch_is_consumed_and_new_generation_starts_clean() {
        let t = Instant::now();
        let events = [event("s", "a", "approval")];
        let mut batch = WaitBatch::default();
        batch.observe(t, &events);
        batch.flush(t + COALESCE, |_| {}); // Foreground policy suppresses delivery.
        batch.observe(t + COALESCE, &events);
        batch.flush(t + COALESCE * 2, |_| panic!("replayed a suppressed batch"));
        batch.observe(t + COALESCE * 2, &[event("s", "pending", "question")]);
        let mut next_generation = WaitBatch::default();
        next_generation.observe(t + COALESCE * 2, &events);
        next_generation.flush(t + COALESCE * 3, |body| assert_eq!(body, "1 个等待审批"));
    }

    #[test]
    fn legacy_events_use_session_and_seq_and_skip_agent_launches() {
        let t = Instant::now();
        let mut batch = WaitBatch::default();
        let legacy = |seq, launch_source| {
            json!({"session_id":"s","seq":seq,
            "launch_source":launch_source,"category":"approval_waiting_reply",
            "data":{"escalation":{"principle_required":true}}})
        };
        batch.observe(
            t,
            &[legacy(1, "user"), legacy(1, "user"), legacy(2, "agent")],
        );
        batch.flush(t + COALESCE, |body| {
            assert_eq!(body, "1 个审批代理升级·需原则")
        });
    }
}
