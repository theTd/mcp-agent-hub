//! Control transactions on the runtime's sole writer. The only controller is
//! sessions.owner. Queue entries and workers cache that value, never grant it.
use super::*;

pub(super) const SCHEMA: &str = "
    CREATE TABLE IF NOT EXISTS dispatch_pauses(
        kind TEXT NOT NULL, name TEXT NOT NULL, paused INTEGER NOT NULL,
        revision INTEGER NOT NULL, PRIMARY KEY(kind,name));";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Scope {
    scope_kind: String,
    scope_id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Version {
    expected_revision: i64,
}

fn expected(c: &Command) -> Result<i64> {
    serde_json::from_value::<Version>(c.payload.clone())
        .map(|v| v.expected_revision)
        .map_err(|_| INVALID)
}

impl Store {
    /// Multi-statement reads (including access checks) see a single commit.
    pub(crate) fn snapshot<T>(&self, read: impl FnOnce(&Self) -> Result<T>) -> Result<T> {
        let tx = self.db.unchecked_transaction()?;
        let result = read(self)?;
        tx.commit()?;
        Ok(result)
    }

    pub(crate) fn pauses(&self, actor: &str) -> Result<Value> {
        if !self.admin(actor) {
            return Err(Error(403, "owner_only"));
        }
        let mut q = self
            .db
            .prepare("SELECT kind,name,paused,revision FROM dispatch_pauses ORDER BY kind,name")?;
        let rows = q.query_map([], |row| {
            Ok(
                json!({"scope_kind":row.get::<_,String>(0)?, "scope_id":row.get::<_,String>(1)?,
                "paused":row.get::<_,bool>(2)?, "scope_revision":row.get::<_,i64>(3)?}),
            )
        })?;
        let pauses = rows.collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(json!({"v":1,"pauses":pauses}))
    }

    pub(crate) fn pause(&mut self, actor: &str, c: &Command) -> Result<Value> {
        if !self.admin(actor) {
            return Err(Error(403, "owner_only"));
        }
        let Scope {
            scope_kind: kind,
            scope_id: name,
        } = serde_json::from_value(c.target.clone()).map_err(|_| INVALID)?;
        let old = expected(c)?;
        let paused = c.action == "pause_dispatch";
        let tx = self.db.transaction()?;
        match kind.as_str() {
            "scope"
                if name == "all"
                    || matches!(name.split_once(':'),
                Some(("actor" | "engine" | "profile", id)) if key(id)) => {}
            "task" if key(&name) => {
                let exists: bool = tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM sessions WHERE json_extract(image,'$.task_id')=?)",
                    [&name],
                    |r| r.get(0),
                )?;
                if !exists {
                    return Err(UNKNOWN);
                }
            }
            _ => return Err(INVALID),
        }
        let current: Option<i64> = tx
            .query_row(
                "SELECT revision FROM dispatch_pauses WHERE kind=? AND name=?",
                [&kind, &name],
                |r| r.get(0),
            )
            .optional()?;
        if current.unwrap_or(0) != old {
            return Err(STALE);
        }
        let revision = old.checked_add(1).ok_or(STALE)?;
        tx.execute(
            "INSERT INTO dispatch_pauses VALUES(?1,?2,?3,?4)
             ON CONFLICT(kind,name) DO UPDATE SET paused=?3,revision=?4",
            params![kind, name, paused, revision],
        )?;
        let body = json!({"v":1,"command_id":c.command_id,"state":"accepted",
            "scope_kind":kind,"scope_id":name,"paused":paused,"scope_revision":revision});
        Receipt {
            actor,
            command: c,
            body: &body,
        }
        .insert(&tx)?;
        tx.commit()?;
        Ok(body)
    }

    /// A pause is never a cached property of an already admitted ticket.
    pub(crate) fn stopped(&self, s: &Session) -> Result<bool> {
        if s.owner.is_empty() {
            return Ok(true);
        }
        let mut q = self.db.prepare(
            "SELECT EXISTS(SELECT 1 FROM dispatch_pauses WHERE paused=1 AND
             ((kind='task' AND name=?1) OR (kind='scope' AND name IN
             ('all','actor:'||?2,'profile:'||?3,'engine:'||?4))))",
        )?;
        Ok(q.query_row(
            params![s.binding.task_id, s.owner, s.agent_type, s.engine],
            |r| r.get(0),
        )?)
    }

    pub(crate) fn dispatchable(&self, s: &Session) -> Result<()> {
        if self.stopped(s)? {
            return Err(Error(409, "dispatch_paused"));
        }
        Ok(())
    }

    /// A receipt belongs to its original submitter, but completion may have
    /// patched it with a later controller's session image. Check every member
    /// on GET and replay. Never turn a denied receipt into a missing command.
    pub(super) fn check_receipt(&self, actor: &str, body: &Value) -> Result<()> {
        if self.admin(actor) || actor == REVIEWER {
            return Ok(());
        }
        for item in std::iter::once(body).chain(body["members"].as_array().into_iter().flatten()) {
            if let Some(sid) = item["session_id"].as_str() {
                self.session(actor, sid)?;
            } else if let Some(handle) = item["wait_handle"]
                .as_str()
                .filter(|h| !h.starts_with(GROUP))
            {
                self.by_handle(actor, handle)?;
            }
        }
        Ok(())
    }

    /// Clear departed identities before restoring queue entries. Absence of
    /// an actor is durable, even when its name is configured again later.
    pub(crate) fn detach_missing(&mut self, known: &[String]) -> Result<()> {
        let missing = {
            let mut q = self.db.prepare(
                "SELECT sid FROM sessions WHERE owner NOT IN ('',?1,?2)
                 AND (owner NOT IN (SELECT value FROM json_each(?3))
                      OR json_extract(image,'$.engine')='pwsh')",
            )?;
            let rows = q.query_map(
                params![self.admin, REVIEWER, json!(known).to_string()],
                |r| r.get::<_, String>(0),
            )?;
            rows.collect::<rusqlite::Result<Vec<_>>>()?
        };
        for sid in missing {
            let s = self.session(&self.admin, &sid)?;
            self.transfer(s, "", None)?;
        }
        Ok(())
    }

    /// Called after the writer has fenced all terminal access. Keep the
    /// original receipt keys on queued work and claims: they cannot be moved
    /// into the recipient's command namespace.
    pub(crate) fn transfer(
        &mut self,
        mut s: Session,
        owner: &str,
        c: Option<&Command>,
    ) -> Result<Value> {
        if s.owner == owner || owner == REVIEWER || s.owner == REVIEWER {
            return Err(STALE);
        }
        let old = std::mem::replace(&mut s.owner, owner.to_owned());
        let b = &s.binding;
        let sid = &b.session_id;
        s.relink.due_ms = None;
        s.draft_rev = None;
        s.group = None;
        let previous = s.revision;
        s.revision = previous.checked_add(1).ok_or(STALE)?;
        s.updated_at_ms = now_ms();
        let tx = self.db.transaction()?;
        let ctx = json!({"session_id":sid,"now_ms":s.updated_at_ms,"engine":s.engine});
        let settings = ledger::settings(&tx, &ctx, &Value::Null)?;
        let denies: Vec<_> = settings["rules"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|rule| rule["effect"] == "deny")
            .map(|rule| {
                // Keep the restriction across ownership changes, never the
                // previous owner's free-form feedback text.
                let mut kept = rule.clone();
                if let Some(obj) = kept.as_object_mut() {
                    obj.insert("deny_reason".into(), Value::Null);
                }
                kept
            })
            .collect();
        // Only the session moves. No old queued input or wake belongs to its successor.
        for m in s.messages.drain(..) {
            if tx.execute(
                "UPDATE receipts SET body=json_set(body,'$.state','cancelled',
                '$.accepted',json('false'),'$.reason','control_changed','$.revision',?1)
                WHERE actor=?2 AND cid=?3 AND json_extract(body,'$.session_id')=?4
                AND json_extract(body,'$.state')='queued'",
                params![s.revision, m.origin.actor, m.origin.command_id, sid],
            )? != 1
            {
                return Err(STALE);
            }
        }
        tx.execute("DELETE FROM undelivered WHERE sid=?", [sid])?;
        for f in s.feedback.iter().filter(|f| f.turn_id.is_none()) {
            tx.execute(
                "UPDATE receipts SET body=json_set(body,'$.feedback','failed')
                WHERE actor=?1 AND cid=?2 AND json_extract(body,'$.session_id')=?3
                AND json_extract(body,'$.feedback')='pending'",
                params![f.origin.actor, f.origin.command_id, sid],
            )?;
        }
        s.feedback.retain(|f| f.turn_id.is_some());
        let mut rotated = None;
        s.judged = !denies.is_empty();
        if let Some(r) = &mut s.request {
            if let Some(claim) = &mut r.claim {
                r.held = false;
                // Version 1 omitted the actor.
                if claim.actor.is_empty() {
                    claim.actor = old.clone();
                }
                if claim.owner.is_none() && claim.actor == REVIEWER {
                    claim.owner = Some(old.clone());
                }
                claim.transferred = true;
            } else {
                // Invalidate late verdicts and any old pending form.
                rotated = Some(std::mem::replace(&mut r.request_id, id("request-")));
                // Keep the recorded requirement. Deny rules alone do not create it.
                let native_auto = matches!(s.engine.as_str(), "codex" | "claude")
                    && s.spawn["approval_mode"] == "auto";
                r.held = !owner.is_empty()
                    && s.judged
                    && !native_auto
                    && !r.question
                    && !r.incomplete_command;
                r.advice = Value::Null;
            }
        }
        for old_card in &mut s.replaced {
            if old_card.claim.actor.is_empty() {
                old_card.claim.actor = old.clone();
            }
            if old_card.claim.owner.is_none() && old_card.claim.actor == REVIEWER {
                old_card.claim.owner = Some(old.clone());
            }
            old_card.claim.transferred = true;
        }
        if tx.execute(
            "UPDATE sessions SET owner=?,revision=?,image=?
             WHERE sid=? AND owner=? AND revision=? AND instance=? AND turn=? AND archived=?",
            params![
                owner,
                s.revision,
                json!(s).to_string(),
                sid,
                old,
                previous,
                b.session_instance,
                b.turn_id,
                s.archived
            ],
        )? != 1
        {
            return Err(STALE);
        }
        // A fresh controller must explicitly re-enable automation. Never
        // revive the old controller's grants on the next settings change.
        ledger::withdraw(&tx, &ctx)?;
        ledger::configure(
            &tx,
            &ctx,
            &json!({"approval_reviewer":false,"rules":denies,
            "approve_once_prefixes":[],"gate_mode":null}),
        )?;
        tx.execute(
            "UPDATE policy_principles SET revoked_at=?,revoke_reason='handoff'
            WHERE sid=? AND revoked_at IS NULL AND json_extract(body,'$.decision')<>'forbid'",
            params![s.updated_at_ms, sid],
        )?;
        // Late evidence still settles the original command, but cannot
        // introduce its controller's standing permit into a new tenancy.
        tx.execute(
            "UPDATE policy_decisions SET body=json_remove(
                json_set(body,'$.revoked_principle',json_extract(body,'$.principle')),'$.principle')
             WHERE sid=? AND state IN ('claimed','unconfirmed')
                AND json_extract(body,'$.principle.body.decision')='permit'",
            [sid],
        )?;
        let mut body = json!({"v":1,"state":"accepted","session_id":sid,
            "owner":owner,"needs_takeover":owner.is_empty(),"revision":s.revision,
            "request_id":s.request.as_ref().map(|r| &r.request_id),
            "held":s.request.as_ref().is_some_and(|r| r.held && r.claim.is_none())});
        if let Some(command) = c {
            body["command_id"] = json!(command.command_id);
            Receipt {
                actor: &self.admin,
                command,
                body: &body,
            }
            .insert(&tx)?;
        }
        let mut event = body.clone();
        if let Some(old_id) = rotated {
            event["previous_request_id"] = json!(old_id);
            event["request"] = json!(s.request);
        }
        let kind = if owner.is_empty() {
            "needs_takeover"
        } else {
            "handoff"
        };
        tx.execute(
            "INSERT INTO events(sid,revision,kind,binding,payload) VALUES(?,?,?,?,?)",
            params![
                sid,
                s.revision,
                kind,
                json!(b).to_string(),
                event.to_string()
            ],
        )?;
        let seq = tx.last_insert_rowid();
        tx.commit()?;
        self.changed.saved(&s, seq);
        Ok(body)
    }

    /// A final response is not proof that an answer was delivered. This also
    /// covers earlier claims which no longer fit in the session image.
    pub(crate) fn check_turn(&self, s: &Session) -> Result<()> {
        let pending = !s.replaced.is_empty()
            || s.request.is_some()
            || self.db.query_row("SELECT EXISTS(SELECT 1 FROM policy_decisions WHERE sid=?1
                AND state IN ('reviewing','claimed','unconfirmed')) OR EXISTS(SELECT 1 FROM receipts
                WHERE json_extract(body,'$.session_id')=?1 AND json_extract(body,'$.state')='unconfirmed'
                AND json_extract(body,'$.ended_draft') IS NOT 1)",
                [&s.binding.session_id], |r| r.get::<_,bool>(0))?;
        if pending {
            return Err(Error(409, "transition_pending"));
        }
        Ok(())
    }

    /// Neither deletion nor resume may erase unresolved delivery evidence.
    pub(crate) fn check_archived(&self, s: &Session) -> Result<()> {
        let sid = &s.binding.session_id;
        if sid.starts_with("legacy_") || s.owner == REVIEWER {
            return Err(UNKNOWN);
        }
        if !s.archived || !s.settled() {
            return Err(STALE);
        }
        let busy: bool = self.db.query_row(
            "SELECT EXISTS(SELECT 1 FROM policy_decisions WHERE sid=?1 AND state IN
                 ('reviewing','claimed','unconfirmed')) OR
             EXISTS(SELECT 1 FROM receipts WHERE json_extract(body,'$.session_id')=?1
                 AND json_extract(body,'$.state') IN ('starting','queued','closing','unconfirmed')
                 AND json_extract(body,'$.ended_draft') IS NOT 1)",
            [sid],
            |r| r.get(0),
        )?;
        if busy
            || !s.replaced.is_empty()
            || s.ticket.is_some()
            || !s.messages.is_empty()
            || !s.feedback.is_empty()
            || s.request.is_some()
            || s.launching.is_some()
            || s.closing.is_some()
        {
            return Err(Error(409, "transition_pending"));
        }
        Ok(())
    }

    /// The writer has already excluded lingering workers and queued work.
    /// Delete only Hub state. The native log and any legacy import are outside
    /// this database. Leave command keys occupied even after all content goes.
    pub(crate) fn delete_archive(&mut self, s: &Session, c: &Command) -> Result<Value> {
        let b = &s.binding;
        let sid = &b.session_id;
        self.check_archived(s)?;
        if s.revision != expected(c)? {
            return Err(STALE);
        }
        let tx = self.db.transaction()?;
        // Advance the AUTOINCREMENT watermark without retaining an event
        // (or foreign key) that would keep a deleted session alive.
        tx.execute(
            "INSERT INTO events(sid,revision,kind,binding,payload)
            VALUES(?,?,'deleted','{}','{}')",
            params![sid, s.revision.checked_add(1).ok_or(STALE)?],
        )?;
        let seq = tx.last_insert_rowid();
        tx.execute("DELETE FROM events WHERE sid=?", [sid])?;
        tx.execute("DELETE FROM transcript_items WHERE sid=?", [sid])?;
        tx.execute("DELETE FROM transcript_meta WHERE sid=?", [sid])?;
        if tx.execute(
            "DELETE FROM sessions WHERE sid=? AND owner=? AND instance=?
                       AND turn=? AND revision=? AND archived=1",
            params![sid, s.owner, b.session_instance, b.turn_id, s.revision],
        )? != 1
        {
            return Err(STALE);
        }
        tx.execute("DELETE FROM policy_sessions WHERE sid=?", [sid])?;
        tx.execute("DELETE FROM policy_principles WHERE sid=?", [sid])?;
        tx.execute("DELETE FROM policy_decisions WHERE sid=?", [sid])?;
        tx.execute(
            "DELETE FROM dispatch_pauses WHERE kind='task' AND name=?",
            [&b.task_id],
        )?;
        tx.execute(
            "DELETE FROM undelivered WHERE sid=?1 OR handle IN (
            SELECT handle FROM groups WHERE EXISTS(
                SELECT 1 FROM json_each(groups.members) WHERE value=?2))",
            params![sid, s.wait_handle],
        )?;
        tx.execute(
            "DELETE FROM groups WHERE EXISTS(
                SELECT 1 FROM json_each(groups.members) WHERE value=?)",
            [&s.wait_handle],
        )?;
        tx.execute(
            "UPDATE receipts SET body=json_object('v',1,'command_id',cid,'state','deleted')
             WHERE json_extract(body,'$.session_id')=?1 OR EXISTS(
              SELECT 1 FROM json_each(receipts.body,'$.members') m
               WHERE json_extract(m.value,'$.session_id')=?1 OR json_extract(m.value,'$.wait_handle')=?2)",
            params![sid,s.wait_handle])?;
        let body = json!({"v":1,"command_id":c.command_id,"state":"deleted"});
        Receipt {
            actor: &self.admin,
            command: c,
            body: &body,
        }
        .insert(&tx)?;
        tx.commit()?;
        self.changed.saved(s, seq);
        Ok(body)
    }
}

#[cfg(test)]
#[path = "control/tests.rs"]
mod tests;
