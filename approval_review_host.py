"""Adapter between the Hub's terminal interactions and the isolated reviewer."""
import asyncio
import json
from pathlib import Path
import secrets
import time

from approval_review_policy import AGY_WRITE_PROMPTS, approve_once_option, subject_hash
from approval_review_payload import POLICY_VERSION
from approval_reviewer_secrets import FILENAME, TEMP_PREFIX
from hub_persistence import PersistenceUnavailable
from windows_paths import windows_path_key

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
                     str(hub.data_dir / "wait_inbox.db"),
                     str(hub.data_dir / FILENAME), str(hub.data_dir / TEMP_PREFIX)]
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

    def review_reviewer_sessions(self):
        return [session_id for session_id, session in self.hub.sessions.items()
                if (session.pending_interaction or {}).get("waiting_on") == "reviewer"]

    def review_cancel_pending(self, session_id, reason_code):
        """Hand a request the reviewer no longer owns back to the parent exactly once."""
        session = self.hub.sessions.get(session_id)
        inter = session.pending_interaction if session is not None else None
        if not inter or inter.get("waiting_on") != "reviewer":
            return
        if (inter.get("metadata") or {}).get("response_state") in ANSWERED:
            return
        inter["waiting_on"] = "parent"
        inter["review"] = {"decision": "escalate", "reason_code": reason_code,
                           "summary": "", "suggestion": None}
        session.current_activity = "Waiting for parent approval"
        return session, inter

    async def review_publish_pending(self, session, inter):
        if session.pending_interaction is not inter or inter.get("waiting_on") != "parent":
            return
        try:
            await self.hub._emit_pending_interaction(session, inter)
        except PersistenceUnavailable:
            pass

    def _screen(self, session):
        screen = session.read_screen(max_lines=session.rows).text
        return self.parsers[session.engine](screen) if screen.strip() else None

    @staticmethod
    def _at_native_log_end(path, offset):
        try:
            return path is not None and Path(path).stat().st_size == offset
        except OSError:
            return False

    def _native_prompt(self, session, inter, parsed):
        meta = inter["metadata"]
        command = meta["command"]
        if (parsed.get("command") != command or parsed.get("screen_command_clipped")
                or self.clipped(command) or not approve_once_option(inter)):
            return None
        if session.engine == "codex":
            call = self.hub._review_tool_call(session)
            if (not call or call["call_id"] != inter["request_id"]
                    or any(call[field] != meta.get(field) for field in ("tool", "tool_input_json"))
                    or parsed.get("prompt_kind") != "command" or not parsed.get("review_modal")
                    or parsed.get("destination") or parsed != meta.get("review_screen")):
                return None
            rows = parsed["options"]
            once = [row for row in rows if row["action"] == "approve_once"]
            if (len(once) == 1 and once[0]["key"] == "1" and once[0]["shortcut"] == "y"
                    and once[0]["label"].casefold() == "yes, proceed (y)"
                    and sum(row["shortcut"] == "y" or row["key"] == "1" for row in rows) == 1
                    and any(row["action"] == "deny" for row in rows)):
                return parsed, "y"
        elif session.engine == "claude":
            request = getattr(session, "_claude_review_request", None)
            if (not request or request[0] != inter["request_id"]
                    or any(meta.get(field) != value for field, value in request[1].items())
                    or parsed.get("header") != "Do you want to proceed?"
                    or parsed.get("shell_title") not in ("command", f"{meta['tool'].lower()} command")):
                return None
            log = self.hub._claude_hook_log_path(session)
            if log is not None and not self._at_native_log_end(log, getattr(session, "_claude_hook_offset", 0)):
                return None
            if getattr(session, "_review_tool_log", None) is not None:
                call = self.hub._review_tool_call(session)
                if (not call or call["call_id"] != meta["call_id"] or call["tool"] != meta["tool"]
                        or call["tool_input_json"] != meta["tool_input_json"]
                        or (call.get("cwd") and call["cwd"] != meta["execution_cwd"])):
                    return None
            rows = parsed["screen_options"]
            once = [row for row in rows if row["action"] == "approve_once"]
            if (rows == parsed["options"] and len(once) == 1
                    and once[0] == {"key": "1", "label": "Yes", "action": "approve_once"}
                    and sum(row["key"] == "1" for row in rows) == 1):
                return parsed, "1"
        elif session.engine == "kimi":
            opened = getattr(session, "_kimi_review_open", {})
            request = opened.get(inter["request_id"])
            display = request.get("display") if isinstance(request, dict) else None
            if (len(opened) == 1 and isinstance(display, dict)
                    and request.get("toolName") == meta.get("tool")
                    and parsed.get("tool", "").casefold() == meta["tool"].casefold()
                    and display.get("command") == command and display.get("cwd") == meta.get("execution_cwd")
                    and self._at_native_log_end(session.transcript_path, session._kimi_wire_interaction_offset)
                    and parsed.get("key") == "1"):
                return parsed, "1"
        return None

    def _agy_file_prompt(self, session, inter, parsed):
        """`(parsed, key)` while the screen still shows the same agy file-edit prompt, else None.

        Entering `1` on the strength of a path means every part of the prompt that named that path
        must still be on screen: the header, the rows recorded as its subject, the options (the
        digit that approves is read from them), and the file itself - the prompt's own section still
        names it, and the transcript call is still the one that owns it.
        """
        meta = inter["metadata"]
        header = str(parsed.get("header") or "")
        command = str(parsed.get("command") or "").strip()
        if (header != meta.get("review_screen_header")
                or not header.startswith(("Accept this file edit", "Allow creation of"))
                or parsed.get("options") != meta.get("agy_options")
                or command != str(meta.get("review_screen_command") or "").strip()
                or self.clipped(command)
                or windows_path_key(parsed.get("path")) != windows_path_key(
                    meta.get("screen_path") or meta.get("target_path"))):
            return None
        calls = [call for call in (session._agy_response_tools or [session._inflight_transcript_tool])
                 if isinstance(call, dict)]
        call_id = str(meta.get("call_id") or "")
        call = next((call for call in calls if str(call.get("call_id") or "") == call_id), None)
        if not call or call.get("args") != meta.get("tool_input_json"):
            return None
        keys = [opt["key"] for opt in parsed.get("options") or []
                if opt.get("action") == "approve_once" and opt.get("key") in tuple("123456789")]
        return (parsed, keys[0]) if len(keys) == 1 else None

    def _matching_prompt(self, session, inter):
        parsed = self._screen(session)
        if not parsed:
            return None
        if session.engine in ("claude", "codex", "kimi"):
            return self._native_prompt(session, inter, parsed)
        meta = inter["metadata"]
        if session.engine == "agy" and meta.get("approval_prompt_kind") in AGY_WRITE_PROMPTS:
            return self._agy_file_prompt(session, inter, parsed)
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
        if not target:
            return False
        engine = target[0].engine
        match = self._matching_prompt(*target)
        if engine in ("claude", "kimi"):
            # The native request is logged before the terminal draws its panel.
            for _ in range(8):
                if match:
                    break
                await asyncio.sleep(0.05)
                target = self.review_target(snapshot)
                if not target:
                    return False
                match = self._matching_prompt(*target)
        if not match:
            return False
        if engine in ("omp", "agy"):
            return True
        await asyncio.sleep(0.05)
        target = self.review_target(snapshot)
        if not target:
            return False
        current = self._matching_prompt(*target)
        if engine == "doubao":
            return bool(current)
        if current != match:
            return False
        target[1]["metadata"]["review_live_prompt"] = match
        return True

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
        if session.engine in ("claude", "codex", "kimi") and match != inter["metadata"].get("review_live_prompt"):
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
        # AGY can only signal disappearance. Debounce redraws before recording unknown.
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
