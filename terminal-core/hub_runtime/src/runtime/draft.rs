//! The Codex composer is the only idle TUI where a clear key is defined.
//! No key is sent on a guessed prompt, a stale frame, or a repeated claim.
use super::*;
use conpty_session::ScreenReply;

pub(super) struct Clearing {
    origin: Origin,
    until: Instant,
    blank: Option<Instant>,
}

fn idle(s: &Session) -> bool {
    s.engine == "codex"
        && s.status == Status::Done
        && !s.archived
        && !s.owner.is_empty()
        && s.closing.is_none()
        && s.pid.is_some()
        && s.request.is_none()
        && s.replaced.is_empty()
        && s.feedback.is_empty()
        && s.messages.is_empty()
}

// The cursor must be in the actual input. In particular a cached/degraded
// Core screen always has cursor (0,0) and cannot be used as evidence.
fn composer(frame: &ScreenReply) -> Option<bool> {
    let rows = frame.text.lines().collect::<Vec<_>>();
    let y = frame.cursor_y as usize;
    let x = frame.cursor_x;
    if y == 0 || y >= rows.len() || x < 2 || x >= frame.cols || rows.len() > frame.rows as usize {
        return None;
    }
    let bar = |line: &str| {
        line.chars().count() >= usize::from(frame.cols).max(24) - 4
            && line.chars().all(|c| c == '─')
    };
    let top = (1..=y).rev().find(|i| bar(rows[*i - 1]))?;
    let end = (y + 1..rows.len()).find(|i| bar(rows[*i]))?;
    let first = rows[top].strip_prefix('›')?;
    if !(first.is_empty() || first.starts_with(' ')) || end + 5 < rows.len() {
        return None;
    }
    let footer = rows[end + 1..].join(" ").to_lowercase();
    if !(footer.contains("gpt-") || footer.contains("? for shortcuts"))
        || [
            "esc",
            "interrupt",
            "working",
            "queued",
            "ctrl+c",
            "approve",
            "enter to",
        ]
        .iter()
        .any(|bad| footer.contains(bad))
    {
        return None;
    }
    let empty = first.trim().is_empty() || first.trim() == "Ask Codex to do anything";
    if empty && end == top + 1 && x == 2 {
        return Some(false);
    }
    if x == 2 && y == top || first.trim().is_empty() {
        return None;
    }
    Some(true)
}

fn frame(core: &Core, b: &Binding) -> Option<(bool, u64)> {
    let view = core
        .screen(&b.session_instance, 0, Duration::from_millis(30))
        .ok()?;
    Some((composer(&view)?, view.rev))
}

impl Runtime {
    pub(super) fn clear_draft(&mut self, actor: &str, c: &Command) -> Result<Value> {
        if !self.store.admin(actor) {
            return Err(Error(403, "owner_only"));
        }
        let mut s = self.store.session(actor, session_id(c)?)?;
        if c.payload != json!({"expected_revision":s.revision}) || !idle(&s) || s.clear_pending {
            return Err(STALE);
        }
        let rev = s.draft_rev.take().ok_or(STALE)?;
        let worker = self
            .workers
            .get_mut(&s.binding.session_instance)
            .filter(|w| w.ready() && w.binding == s.binding && w.settled && w.clearing.is_none())
            .ok_or(STALE)?;
        let same = || frame(&self.core, &worker.binding) == Some((true, rev));
        if !same() {
            return Err(STALE);
        }
        s.clear_pending = true;
        let mut body = reply(&s, c, "unconfirmed");
        body["checking_draft"] = json!(true);
        let receipt = Receipt {
            actor,
            command: c,
            body: &body,
        };
        self.store.save(
            &mut s,
            "draft_claimed",
            json!({"rev":rev}),
            Some(receipt),
            None,
        )?;
        let origin = Origin::new(actor, c);
        worker.dirty = true;
        self.wake.notify_one();
        if !same() || !worker.write(&self.core, b"\x03") {
            s.clear_pending = false;
            s.finish.push((origin, "failed"));
            self.store
                .save(&mut s, "draft_refused", json!({}), None, None)?;
            return self
                .store
                .receipt(actor, &c.command_id, None)?
                .ok_or(UNKNOWN);
        }
        worker.clearing = Some(Clearing {
            origin,
            until: Instant::now() + Duration::from_secs(2),
            blank: None,
        });
        Ok(body)
    }
}

pub(super) fn observe_idle(
    store: &mut Store,
    core: &Core,
    w: &mut Worker,
    s: &mut Session,
) -> Result<()> {
    if !idle(s) || !w.ready() {
        return Ok(());
    }
    let seen = frame(core, &w.binding);
    if let Some(check) = &mut w.clearing {
        let now = Instant::now();
        if !matches!(seen, Some((false, _))) {
            check.blank = None;
        }
        let done = matches!(seen, Some((false, _)))
            && now.duration_since(*check.blank.get_or_insert(now)) >= Duration::from_millis(500);
        if !done && now < check.until {
            w.due = Some(now + Duration::from_millis(100));
            return Ok(());
        }
        s.clear_pending = !done;
        s.input_count = w.input_count;
        let state = if done { "cleared" } else { "unconfirmed" };
        s.finish.push((check.origin.clone(), state));
        store.save(s, "draft_checked", json!({"state":state}), None, None)?;
        w.clearing = None;
    } else if !s.clear_pending {
        let rev = seen.and_then(|(has_text, rev)| has_text.then_some(rev));
        if s.draft_rev != rev {
            s.draft_rev = rev;
            store.save(s, "draft_changed", json!({"rev":rev}), None, None)?;
        }
    }
    Ok(())
}

#[cfg(test)]
#[test]
fn only_a_focused_idle_composer_proves_a_draft_or_a_clear() {
    let rule = "─".repeat(32);
    let mut f = ScreenReply {
        text: format!("{rule}\n› work\n{rule}\n  gpt-test"),
        cols: 32,
        rows: 12,
        cursor_x: 6,
        cursor_y: 1,
        rev: 8,
        cached: false,
    };
    assert_eq!(composer(&f), Some(true));
    f.cursor_y = 0;
    assert_eq!(composer(&f), None);
    f.cursor_y = 1;
    f.cursor_x = 2;
    assert_eq!(composer(&f), None);
    f.text = format!("{rule}\n› Ask Codex to do anything\n{rule}\n  gpt-test");
    assert_eq!(composer(&f), Some(false));
    f.text.push_str(" esc to interrupt");
    assert_eq!(composer(&f), None);
    f.text = "› do you approve?".into();
    assert_eq!(composer(&f), None);
}
