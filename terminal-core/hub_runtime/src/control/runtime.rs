//! Commands executed under Runtime's writer lock, after receipt lookup.
use super::*;

impl Runtime {
    pub(super) fn control(&mut self, actor: &str, c: &Command) -> Result<Value> {
        if !self.store.admin(actor) {
            return Err(Error(403, "owner_only"));
        }
        if self.restarting {
            return Err(UNAVAILABLE);
        }
        if matches!(c.action.as_str(), "pause_dispatch" | "resume_dispatch") {
            let body = self.store.pause(actor, c)?;
            self.wake.notify_one();
            return Ok(body);
        }
        let sid = session_id(c)?;
        if sid.starts_with("legacy_") {
            return Err(Error(409, "read_only"));
        }
        let s = self.store.session(actor, sid)?;
        if s.owner == REVIEWER {
            return Err(UNKNOWN);
        }
        let mut workers = self
            .workers
            .values_mut()
            .filter(|w| w.binding.session_id == sid);
        if c.action == "delete_archive" {
            if workers.next().is_some() || self.queue.values().any(|q| q.sid == sid) {
                return Err(Error(409, "transition_pending"));
            }
            return self.store.delete_archive(&s, c);
        }
        let revision = c.payload["expected_revision"].as_i64().ok_or(INVALID)?;
        let owner = match c.action.as_str() {
            "release_control" if c.payload == json!({"expected_revision":revision}) => "",
            "handoff" if c.payload.as_object().is_some_and(|f| f.len() == 2) => {
                let next = c.payload["owner"]
                    .as_str()
                    .filter(|name| key(name))
                    .ok_or(INVALID)?;
                if next == REVIEWER || !self.config.known(next) {
                    return Err(INVALID);
                }
                next
            }
            _ => return Err(INVALID),
        };
        if s.owner == owner || s.revision != revision {
            return Err(STALE);
        }
        if engines::features(&s.engine).interactive
            || (s.spawn["approval_mode"] == "bypass"
                && !owner.is_empty()
                && !self.store.admin(owner))
        {
            return Err(Error(409, "unsupported"));
        }
        let worker = workers.next();
        if workers.next().is_some()
            || s.closing.is_some()
            || s.status == Status::Starting
            || worker.as_ref().is_some_and(|w| {
                w.binding != s.binding || !w.ready() || w.facts.is_some() || w.clearing.is_some()
            })
        {
            return Err(Error(409, "transition_pending"));
        }
        // Revoke before commit, including handshakes in progress. A rollback
        // may cost the old viewer a reconnect, never grant access to the new one.
        if let Some(w) = worker.as_ref() {
            self.core
                .revoke_viewers(&w.binding.session_instance)
                .map_err(|_| UNAVAILABLE)?;
        }
        let body = self.store.transfer(s, owner, Some(c))?;
        if let Some(w) = worker {
            let _ = lock(&w.engine).extra(&w.binding, &json!({"action":"cancel_feedback"}));
            w.owner = owner.into();
            w.interrupt = None;
            w.held = body["held"] == true;
            w.disk = None;
            if let Some(judge) = w.judge.take() {
                self.dismissed.extend(judge.reviewer());
            }
            w.dirty = true;
        }
        self.queue.retain(|_, item| {
            if item.sid != sid {
                return true;
            }
            if item.message {
                return false;
            }
            item.owner = owner.into();
            true
        });
        self.relinks.remove(sid);
        self.wake.notify_one();
        Ok(body)
    }
}
