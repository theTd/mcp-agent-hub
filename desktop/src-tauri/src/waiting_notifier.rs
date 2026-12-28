//! Follow the hub's session summary: counts for the tray, and one counts-only notification for the
//! user's own sessions that started waiting. The hub decides which waits are the user's to answer
//! and sends nothing about what a session is doing.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::time::Duration;

use tauri::AppHandle;
use tokio::time::Instant;

use crate::desktop_toast;
use crate::hub_supervisor::{HubShell, ReadyTarget};
use crate::hub_wire::{Wait, WaitKind};

const POLL_INTERVAL: Duration = Duration::from_secs(1);
const RETRY_INTERVAL: Duration = Duration::from_secs(5);
const COALESCE: Duration = Duration::from_secs(2);

type RequestKey = (String, String);

/// New requests within one window become one notification.
#[derive(Default)]
struct WaitBatch {
    deadline: Option<Instant>,
    /// The requests that are open now, so each is announced once.
    open: HashSet<RequestKey>,
    /// Announced at the deadline.
    pending: HashMap<RequestKey, WaitKind>,
}

impl WaitBatch {
    fn observe(&mut self, now: Instant, waits: &[Wait], announce: bool) {
        let mut open = HashSet::new();
        for wait in waits {
            let key = (wait.session_id.clone(), wait.request_id.clone());
            if announce && !self.open.contains(&key) {
                self.pending.insert(key.clone(), wait.kind);
            }
            open.insert(key);
        }
        // Answered before the deadline: nothing is left to announce.
        self.pending.retain(|key, _| open.contains(key));
        self.open = open;
        if self.pending.is_empty() {
            self.deadline = None;
        } else {
            self.deadline.get_or_insert(now + COALESCE);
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
            .zip(["等待审批", "审批代理升级·需原则", "提问"]) // In the order of WaitKind.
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
    let api = &target.api;
    let mut batch = WaitBatch::default();
    let mut cursor = None;
    let mut next_poll = Instant::now();
    loop {
        let reply = {
            let read = async {
                tokio::time::sleep_until(next_poll).await;
                api.summary(cursor).await
            };
            tokio::pin!(read);
            loop {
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
            }
        };
        let Ok(summary) = reply else {
            next_poll = Instant::now() + RETRY_INTERVAL;
            continue;
        };
        next_poll = Instant::now() + POLL_INTERVAL;
        shell.publish_counts(app, target.generation, summary.counts);
        // What was already open when this hub became ready is shown in the console, not announced.
        batch.observe(Instant::now(), &summary.waits, cursor.is_some());
        cursor = Some(summary.seq);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn wait(session: &str, request: &str, kind: WaitKind) -> Wait {
        Wait {
            session_id: session.into(),
            request_id: request.into(),
            kind,
        }
    }

    #[test]
    fn new_requests_are_announced_once_at_the_fixed_deadline() {
        let t = Instant::now();
        let mut batch = WaitBatch::default();
        let mut open = vec![wait("private-0", "same-id", WaitKind::Approval)];
        batch.observe(t, &open, true);
        open.push(wait("private-1", "same-id", WaitKind::PrincipleRequired));
        open.push(wait("private-2", "same-id", WaitKind::Question));
        batch.observe(t + Duration::from_millis(1999), &open, true);
        batch.flush(t + Duration::from_millis(1999), |_| panic!("early"));
        batch.flush(t + COALESCE, |body| {
            assert_eq!(body, "1 个等待审批 · 1 个审批代理升级·需原则 · 1 个提问")
        });
        batch.observe(t + COALESCE, &open, true);
        batch.flush(t + COALESCE * 3, |_| panic!("announced twice"));
    }

    #[test]
    fn an_answer_before_the_deadline_and_a_baseline_stay_silent() {
        let t = Instant::now();
        let mut batch = WaitBatch::default();
        batch.observe(t, &[wait("s", "a", WaitKind::Approval)], true);
        batch.observe(t, &[], true);
        batch.flush(t + COALESCE, |_| panic!("already answered"));

        let old = [wait("s", "old", WaitKind::Approval)];
        batch.observe(t, &old, false);
        batch.observe(t, &old, true);
        batch.flush(t + COALESCE, |_| panic!("open before this hub was watched"));
    }
}
