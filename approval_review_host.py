"""Adapter between the Hub's terminal interactions and the isolated reviewer."""
import asyncio
import json
from pathlib import Path
import secrets
import time

from approval_review_policy import approve_once_option, subject_hash
from approval_review_payload import POLICY_VERSION
from hub_persistence import PersistenceUnavailable

ANSWERED = frozenset({"sending", "sent", "unconfirmed", "confirmed"})


class HubApprovalReviewHost:
    def __init__(self, hub, *, parsers, clipped, key_guards):
        self.hub = hub
        self.parsers = parsers
        self.clipped = clipped
        self.key_guards = key_guards

    def review_owned_interaction(self, snapshot):
        session = self.hub.sessions.get(snapshot.session_id)
        if (session is None or id(session) != snapshot.session_obj_id
                or session.turn_id != snapshot.turn_id or session.ended_at is not None
                or session.terminated_by_user or self.hub._shutting_down
                or not self.hub.approval_reviews.owns(snapshot)):
            return None
        inter = session.pending_interaction
        if (inter is None or inter.get("waiting_on") != "reviewer"
                or inter.get("request_id") != snapshot.request_id
                or inter["metadata"].get("response_state") in ANSWERED):
            return None
        return session, inter

    def review_target(self, snapshot):
        target = self.review_owned_interaction(snapshot)
        if target is None:
            return None
        session, inter = target
        meta = inter["metadata"]
        if (inter.get("review_version", 0) != snapshot.version
                or self.hub._interaction_ids(inter) != snapshot.request_ids
                or subject_hash(session.engine, session.cwd, meta) != snapshot.subject_hash):
            return None
        return session, inter

    def review_context(self, session):
        profile = session.profile_snapshot
        opt = profile.get("approval_reviewer") or {}
        # A source checkout can itself be the Hub data directory. Protect its runtime
        # files individually in that layout so worktrees under the checkout remain usable.
        hub = self.hub
        forbidden = [str(hub.runtime_configs_dir), str(hub.profiles_path),
                     str(hub.data_dir / "briefs"), str(hub.data_dir / "hub_state.db"),
                     str(hub.data_dir / "wait_inbox.db")]
        if hub.data_dir != hub.base_dir:
            forbidden.append(str(hub.data_dir))
        return {
            "cwd": str(session.cwd),
            "extra_roots": list(profile.get("extra_roots") or []),
            "forbidden": forbidden, "clipped": self.clipped,
            "intent": {"task_title": session.title, "task_excerpt": session.last_task,
                       "review_notes": opt.get("notes")},
            "max_auto_approvals": opt.get("max_auto_approvals"),
        }

    async def review_event(self, session_id, event_type, data):
        await self.hub.record_worker_event(session_id, {
            "type": event_type, "request_id": data.get("request_id"),
            "status": data.get("executed_state", "info"), "data": data,
        })

    async def review_save(self, row, *, durable=False):
        async with self.hub.db.unit(32768) as unit:
            await self.hub.db.save_approval_review(row)
        if durable:
            if not unit.ticket or self.hub.db.in_unit:
                raise PersistenceUnavailable("Approval intent needs its own write unit")
            await self.hub.db.flush(unit.ticket, timeout=2.0)

    async def review_history(self, session_id):
        since = time.time() - 600
        recent, (count, repeats) = await asyncio.gather(
            self.hub.db.list_approval_reviews(session_id, 12),
            self.hub.db.approval_review_usage(session_id, since),
        )
        return count, repeats, [row for row in recent if row["decision"]]

    async def review_escalate(self, snapshot, review):
        target = self.review_owned_interaction(snapshot)
        if target is None:
            return
        session, inter = target
        inter["waiting_on"] = "parent"
        inter["review"] = review
        session.current_activity = "Waiting for parent approval"
        try:
            await self.hub._emit_pending_interaction(session, inter)
        except PersistenceUnavailable:
            # WaitInbox's state provider can still collect the in-memory ask.
            pass

    def _screen(self, session):
        screen = session.read_screen(max_lines=max(38, session.rows)).text
        return self.parsers[session.engine](screen) if screen.strip() else None

    def _matching_prompt(self, session, inter):
        parsed = self._screen(session)
        if not parsed:
            return None
        meta = inter["metadata"]
        command = str(parsed.get("command") or "").strip()
        full_command = meta["command"].strip()
        if session.engine == "doubao":
            if (parsed.get("signature") != meta.get("prompt_signature")
                    or parsed.get("doubao_prompt") != "approval" or command != full_command):
                return None
            actions = parsed.get("option_actions") or []
            if (not approve_once_option(inter) or actions != meta.get("option_actions")
                    or len(actions) != len(parsed.get("options") or [])):
                return None
            return parsed, actions.index("approve_once") + 1
        if not command or command != meta.get("review_screen_command"):
            return None
        # Approval keys are bound only when the prompt exposes the full shell text.
        # The transcript can recover clipped text for human review.
        if self.clipped(command) or command != full_command:
            return None
        if session.engine == "omp":
            calls = session._open_transcript_tools
            call = calls.get(meta.get("call_id"))
            if (not call or str(call.get("command") or "").strip() != full_command
                    or call.get("args") != meta.get("tool_input_json")
                    or str(parsed.get("tool") or "") != str(call.get("tool_name") or "")
                    or (parsed.get("options") or []).count("Approve") != 1
                    or list(parsed.get("options") or []) != meta.get("omp_options")
                    or any(key != meta["call_id"] and str(item.get("command") or "").strip() == full_command
                           for key, item in calls.items())):
                return None
            return parsed, "\x11"
        calls = session._agy_response_tools or [session._inflight_transcript_tool]
        matching_calls = [call for call in calls if isinstance(call, dict)
                          and str(call.get("command") or "").strip() == full_command]
        if (len(matching_calls) != 1 or matching_calls[0].get("args") != meta.get("tool_input_json")
                or parsed.get("header") != meta.get("review_screen_header")
                or parsed.get("options") != meta.get("agy_options")
                or not str(parsed.get("header") or "").startswith(
                    ("Requesting permission for", "Run this command?")
                )):
            return None
        keys = [opt["key"] for opt in parsed.get("options") or []
                if opt.get("action") == "approve_once" and opt.get("key") in tuple("123456789")]
        return (parsed, keys[0]) if len(keys) == 1 else None

    async def review_stable_screen(self, snapshot):
        target = self.review_target(snapshot)
        if not target or not self._matching_prompt(*target):
            return False
        if target[0].engine != "doubao":
            return True
        await asyncio.sleep(0.05)
        return bool(self.review_target(snapshot) and self._matching_prompt(*target))

    async def review_approve_once(self, snapshot, review_id, recheck):
        target = self.review_target(snapshot)
        if not target:
            return "blocked"
        session, inter = target
        delay = self.key_guards.get(session.engine, 0) - (time.time() - inter["created_at"])
        if delay > 0:
            await asyncio.sleep(delay)
        if not await recheck():
            return "blocked"
        match = self._matching_prompt(session, inter)
        if not match:
            return "blocked"
        parsed, key = match
        if session.engine == "doubao":
            target_index = key
            current = parsed.get("selected_index")
            if type(current) is not int or not 1 <= current <= len(parsed["option_actions"]):
                return "blocked"
            # Navigation can yield to a human answer. Recheck identity and ownership after
            # every arrow, then claim and press Enter in the same event-loop step.
            while current != target_index:
                step = 1 if target_index > current else -1
                if not session.write_input("\x1b[B" if step == 1 else "\x1b[A"):
                    return "blocked"
                match = None
                for _ in range(9):
                    await asyncio.sleep(0.05)
                    if not self.review_target(snapshot):
                        return "blocked"
                    match = self._matching_prompt(session, inter)
                    if not match or match[1] != target_index or match[0].get("selected_index") == current + step:
                        break
                if not match or match[1] != target_index or match[0].get("selected_index") != current + step:
                    return "blocked"
                current += step
            if not await recheck():
                return "blocked"
            match = self._matching_prompt(session, inter)
            if not match:
                return "blocked"
            parsed, live_index = match
            if (live_index != target_index or parsed.get("selected_index") != target_index
                    or parsed["option_actions"][target_index - 1] != "approve_once"):
                return "blocked"
            key = "\r"

        meta = inter["metadata"]
        meta["response_state"] = "sending"
        try:
            if not session.write_input(key):
                meta.pop("response_state", None)
                return "blocked"
        except Exception:
            state = "unknown"
        else:
            state = "sent"
        meta.update(response_state="unconfirmed", review_id=review_id, review_sent_at=time.monotonic())
        inter["waiting_on"] = "confirmation"
        session.current_activity = "Awaiting native approval confirmation"
        return state

    async def refresh_shell_confirmation(self, session):
        inter = session.pending_interaction
        meta = (inter or {}).get("metadata") or {}
        if not meta.get("review_id") or meta.get("response_state") != "unconfirmed":
            return
        # OMP has a native resolution event. AGY leaves the screen, so require
        # repeated observations of its disappearance to avoid a mid-redraw ack.
        if session.engine == "agy" and not self._matching_prompt(session, inter):
            since = meta.setdefault("review_absent_at", time.monotonic())
            if time.monotonic() - since >= 0.15:
                await self.hub.clear_pending_interaction(session, inter["request_id"])
            return
        meta.pop("review_absent_at", None)
        if time.monotonic() - meta["review_sent_at"] < 8:
            return
        await self.hub.db.mark_approval_execution(meta["review_id"], "unknown")
        meta["response_state"] = "unknown"
        await self.hub.clear_pending_interaction(session, inter["request_id"])

    async def record_answer(self, session_id, snapshot, review_id):
        session = self.hub.sessions.get(session_id)
        if session is not None and id(session) == snapshot.session_obj_id:
            await self.hub._add_transcript_message(
                session_id, session.step_count, f"[Approval Reviewer -> Approve once] ({review_id})",
                source="approval_reviewer_proxy",
            )

    async def abandon_input(self, session):
        meta = (session.pending_interaction or {}).get("metadata") or {}
        if meta.get("review_id") and meta.get("response_state") == "unconfirmed":
            await self.hub.db.mark_approval_execution(meta["review_id"], "unknown")
            meta["response_state"] = "unknown"

    async def parent_answer(self, session, inter, decision, state):
        if inter.get("kind") != "approval_request":
            return
        now = time.time()
        await self.hub.db.save_approval_review({
            "review_id": "rv_" + secrets.token_hex(12), "session_id": session.session_id,
            "turn_id": session.turn_id, "request_id": inter["request_id"],
            "subject_hash": subject_hash(session.engine, session.cwd, inter["metadata"]),
            "state": "answered", "decision": decision, "reason_code": None,
            "risk_tags_json": json.dumps([]), "actor": "parent", "created_at": now,
            "decided_at": now, "executed_state": state, "policy_version": POLICY_VERSION,
        })
