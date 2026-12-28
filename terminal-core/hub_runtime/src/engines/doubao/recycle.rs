//! A dispatch failure is a reason to check, never authority to stop a PID.
//! The Runtime owns the only writer. Each live launch holds one extra Arc.
mod native;
use super::{Adapter, Doubao};
use std::{
    collections::{BTreeMap, VecDeque},
    os::windows::io::BorrowedHandle,
    sync::{Arc, Mutex},
    time::{Duration, Instant, SystemTime},
};

type Reason = &'static str;
type Lease = Box<dyn Send>;
type Reserve = fn(BorrowedHandle<'_>) -> Option<Lease>;

trait Service: Send {
    fn client_exited(&self) -> bool;
    fn alive(&self) -> bool;
    fn reserve(&self) -> Option<Lease>;
    fn stop(&self, lease: &Lease) -> bool;
    fn wait_for_exit(&self) -> bool;
}

type Candidate = Result<Box<dyn Service>, Reason>;

#[derive(Default)]
struct State {
    incident: Option<(String, Candidate)>,
    attempts: VecDeque<Instant>,
}

impl State {
    fn retire(&mut self, service: &dyn Service, now: Instant) -> Reason {
        self.attempts
            .retain(|at| now.duration_since(*at) < Duration::from_secs(600));
        if self.attempts.len() >= 2 {
            return "circuit_open";
        }
        if !service.client_exited() {
            return "client_alive_or_unknown";
        }
        if !service.alive() {
            return "service_gone_or_unknown";
        }
        let Some(lease) = service.reserve() else {
            return "exclusive_idle_unproven";
        };
        if !service.alive() {
            return "service_gone_or_unknown";
        }
        self.attempts.push_back(now);
        if !service.stop(&lease) {
            "stop_refused"
        } else if service.wait_for_exit() {
            "recycled"
        } else {
            "exit_unconfirmed"
        }
    }
}

pub(crate) struct DoubaoRecycler {
    state: Arc<Mutex<State>>,
    reserve: Option<Reserve>,
}

pub(super) struct Watch {
    state: Arc<Mutex<State>>,
    reserve: Option<Reserve>,
    since: SystemTime,
    source: Option<u32>,
}

impl Default for DoubaoRecycler {
    fn default() -> Self {
        Self::new(None)
    }
}

impl DoubaoRecycler {
    /// Only a trusted, non-blocking native interlock may grant a lease. It
    /// must bind this handle to a still-degraded service, prove it idle and
    /// exclude all clients (including outside the Hub) until release. Once
    /// stopping, the instance must stay unavailable even on a wait timeout.
    /// A process snapshot or a Hub-only mutex cannot grant such a lease.
    pub(crate) fn new(reserve: Option<Reserve>) -> Self {
        Self {
            state: Default::default(),
            reserve,
        }
    }

    pub(crate) fn adapter(&self) -> Box<dyn Adapter> {
        let watch = Watch {
            state: self.state.clone(),
            reserve: self.reserve,
            since: SystemTime::now(),
            source: None,
        };
        watch.reused();
        let mut adapter = Box::<Doubao>::default();
        adapter.watch = Some(watch);
        adapter
    }

    pub(crate) fn pending(&self) -> bool {
        self.state.lock().is_ok_and(|s| s.incident.is_some())
    }

    /// Call only inside the same writer that decides dispatch, close and
    /// recovery. No background stop may outlive that decision.
    pub(crate) fn maintain(&mut self, idle: bool) -> Option<(String, Reason)> {
        self.maintain_at(idle, Instant::now())
    }

    fn maintain_at(&mut self, idle: bool, now: Instant) -> Option<(String, Reason)> {
        if !idle {
            return None;
        }
        // Also excludes adapters still held by asynchronous launch / close.
        let state = Arc::get_mut(&mut self.state)?.get_mut().ok()?;
        let (owner, service) = state.incident.take()?;
        let status = service.map_or_else(|why| why, |s| state.retire(&*s, now));
        Some((owner, status))
    }
}

impl Watch {
    pub(super) fn reused(&self) {
        if let Ok(mut state) = self.state.lock() {
            if let Some((_, candidate)) = &mut state.incident {
                *candidate = Err("service_reused");
            }
        }
    }

    pub(super) fn dispatch(
        &mut self,
        instance: &str,
        exe: &str,
        pid: u32,
        degraded: &BTreeMap<u32, String>,
    ) {
        let source = degraded
            .first_key_value()
            .map(|(&source, _)| if degraded.len() == 1 { source } else { 0 });
        if self.source == source {
            return;
        }
        self.source = source;
        let Ok(mut state) = self.state.lock() else {
            return;
        };
        if let Some((owner, candidate)) = &mut state.incident {
            if owner != instance {
                *candidate = Err("service_reused");
            } else if source.is_none() {
                state.incident = None;
            } else {
                *candidate = Err("identity_unproven");
            }
            return;
        }
        let Some(source) = source else { return };
        let candidate = if Arc::strong_count(&self.state) != 2 {
            Err("service_reused")
        } else {
            native::pin(exe, self.since, pid, source, self.reserve)
        };
        state.incident = Some((instance.to_owned(), candidate));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        cell::Cell,
        sync::atomic::{AtomicUsize, Ordering::SeqCst},
    };

    struct Fake {
        stops: Arc<AtomicUsize>,
        blocked: Option<Reason>,
        exited: bool,
        reserved: Cell<bool>,
    }
    impl Service for Fake {
        fn client_exited(&self) -> bool {
            self.blocked != Some("client_alive")
        }
        fn alive(&self) -> bool {
            self.blocked != Some("already_exited")
                && !(self.reserved.get() && self.blocked == Some("exits_during_reserve"))
        }
        fn reserve(&self) -> Option<Lease> {
            self.reserved.set(true);
            if self.blocked == Some("external_busy") {
                return None;
            }
            Some(Box::new(self.stops.clone()))
        }
        fn stop(&self, _: &Lease) -> bool {
            assert!(self.reserved.get());
            self.stops.fetch_add(1, SeqCst);
            true
        }
        fn wait_for_exit(&self) -> bool {
            // Owner, candidate and lease are still live until exit is checked.
            assert_eq!(Arc::strong_count(&self.stops), 3);
            self.exited
        }
    }
    fn incident(
        r: &DoubaoRecycler,
        stops: &Arc<AtomicUsize>,
        blocked: Option<Reason>,
        exited: bool,
    ) {
        let service = Fake {
            stops: stops.clone(),
            blocked,
            exited,
            reserved: Cell::new(false),
        };
        r.state.lock().unwrap().incident = Some(("owner".into(), Ok(Box::new(service))));
    }

    #[test]
    fn only_idle_once_and_never_across_reuse() {
        let mut r = DoubaoRecycler::default();
        let stops = Arc::new(AtomicUsize::new(0));
        let active = r.adapter();
        incident(&r, &stops, None, true);
        assert!(r.maintain(true).is_none());
        drop(active);
        // Queued, cancelling, closing or backing off for relink.
        assert!(r.maintain(false).is_none());
        assert_eq!(stops.load(SeqCst), 0);
        assert_eq!(r.maintain(true).unwrap().1, "recycled");
        assert!(r.maintain(true).is_none());
        incident(&r, &stops, None, true);
        let other = r.adapter();
        let (release, wait) = std::sync::mpsc::channel();
        let thread = std::thread::spawn(move || {
            wait.recv().unwrap();
            drop(other);
        });
        assert!(r.maintain(true).is_none());
        release.send(()).unwrap();
        thread.join().unwrap();
        assert_eq!(r.maintain(true).unwrap().1, "service_reused");
        assert_eq!(stops.load(SeqCst), 1);
    }

    #[test]
    fn no_unproven_stop_and_no_retry_after_timeout() {
        let mut r = DoubaoRecycler::default();
        let stops = Arc::new(AtomicUsize::new(0));
        let now = Instant::now();
        for (reason, outcome) in [
            ("external_busy", "exclusive_idle_unproven"),
            ("client_alive", "client_alive_or_unknown"),
            ("already_exited", "service_gone_or_unknown"),
            ("exits_during_reserve", "service_gone_or_unknown"),
        ] {
            incident(&r, &stops, Some(reason), true);
            assert_eq!(r.maintain_at(true, now).unwrap().1, outcome);
        }
        assert_eq!(stops.load(SeqCst), 0);
        for (seconds, exited, want) in [
            (0, false, "exit_unconfirmed"),
            (1, true, "recycled"),
            (599, true, "circuit_open"),
            (600, true, "recycled"),
        ] {
            incident(&r, &stops, None, exited);
            assert_eq!(
                r.maintain_at(true, now + Duration::from_secs(seconds))
                    .unwrap()
                    .1,
                want
            );
            assert!(r.maintain(true).is_none());
        }
        assert_eq!(stops.load(SeqCst), 3);
    }
}
