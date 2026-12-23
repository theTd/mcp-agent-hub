"""Adapter between the Hub's terminal interactions and the isolated reviewer."""
import asyncio
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

from approval_review_policy import (AGY_WRITE_PROMPTS, approve_once_option, shell_path_operands,
                                    subject_hash)
from approval_review_payload import POLICY_VERSION
from approval_reviewer_secrets import FILENAME, TEMP_PREFIX
from approval_subject import family_spellings, subject_from_interaction
from hub_persistence import PersistenceUnavailable
from windows_paths import display_path_matches, resolve_approval_path, windows_path_key


def _real(value):
    """A path canonicalised for comparison: the realpath, or the value when it cannot be resolved."""
    text = str(value or "").strip()
    if not text:
        return text
    try:
        return os.path.realpath(text)
    except (OSError, ValueError):
        return text


# A permit for one of these covers its sibling kind too: the same file written or edited is one
# decision, not two.
_KIND_SIBLINGS = {
    "file_write": ("file_write", "file_edit"),
    "file_edit": ("file_edit", "file_write"),
    "file_read": ("file_read",),
    "file_delete": ("file_delete",),
}


def _permitted_kinds(kind):
    """The subject kinds one principle row's scope stands for (a write permit covers an edit)."""
    return list(_KIND_SIBLINGS.get(str(kind or ""), (str(kind or ""),) if kind else []))

ANSWERED = frozenset({"sending", "sent", "unconfirmed", "confirmed"})
# How many recent review rows a session is counted over when the low-risk lane's own quota is
# measured. The lane is capped at a few dozen per session, so this window is the whole history in
# every case that matters, and the count can never be inflated by an old review.
LOW_RISK_WINDOW = 400
_OMP_EVAL_TOOLS = frozenset({"eval", "execute_python", "code_interpreter"})


class HubApprovalReviewHost:
    def __init__(self, hub, *, parsers, clipped, key_guards, agy_binding):
        self.hub = hub
        self.parsers = parsers
        self.clipped = clipped
        self.key_guards = key_guards
        self.agy_binding = agy_binding
        # Why a prompt match was refused, per request id (`no_match:path`, …), so a key that was
        # held back says what changed instead of only "screen_changed". Reviews of several
        # sessions run side by side, so a reason is never shared between them.
        self._agy_prompt_mismatch: dict = {}

    def _note_prompt_mismatch(self, inter, why: str) -> None:
        """Record why the re-read prompt did not match the one this request was made from."""
        request_id = str(inter.get("request_id") or "")
        self._agy_prompt_mismatch[request_id] = why
        while len(self._agy_prompt_mismatch) > 64:
            self._agy_prompt_mismatch.pop(next(iter(self._agy_prompt_mismatch)))

    def _prompt_mismatch(self, inter) -> str:
        """The last recorded mismatch for this request, or "" when there was none."""
        return self._agy_prompt_mismatch.get(str(inter.get("request_id") or ""), "")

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
        config = getattr(hub, "approval_reviews", None)
        config = getattr(config, "config", None)
        # Keep the declared spellings so the gate can compare lexical and resolved protection.
        return {
            "cwd": _real(str(session.cwd)),
            "extra_roots": [str(root) for root in profile.get("extra_roots") or []
                            if str(root or "").strip()],
            "forbidden": forbidden,
            "clipped": self.clipped,
            "intent": {"task_title": session.title, "task_excerpt": session.last_task,
                       "review_notes": opt.get("notes")},
            "max_auto_approvals": opt.get("max_auto_approvals"),
            # The gate reads the mode from here and the coordinator from its own instance config;
            # both come from the same validated config, so a session cannot widen what it runs.
            "gate_mode": str(getattr(config, "gate_mode", "layered") or "layered"),
            "max_low_risk_auto": int(getattr(config, "max_low_risk_auto_per_session", 0) or 0),
            # Principles are per session unless a spawn group was declared for this one.
            "group": str(profile.get("spawn_group") or profile.get("group_name") or "").strip() or None,
            "engine_private_roots": [str(root)
                                     for root in self._engine_private_roots(session)],
        }

    @staticmethod
    def _engine_private_roots(session):
        """Where an engine keeps its own generated state, so a scratch write is not an escalation.

        The profile may declare them; otherwise agy's brain directories are the known ones.
        """
        declared = (session.profile_snapshot or {}).get("engine_private_roots")
        if isinstance(declared, (list, tuple)):
            return [str(item) for item in declared if str(item or "").strip()]
        if str(session.engine or "").casefold() == "agy":
            snapshot = session.profile_snapshot or {}
            home = snapshot["env"]["USERPROFILE"] if snapshot.get("account_id") else os.path.expanduser("~")
            return [os.path.join(home, ".gemini", "antigravity-cli", "brain"),
                    os.path.join(home, ".gemini", "cli", "brain")]
        return []

    @property
    def _database(self):
        """The SQLite layer behind the ordered writer, for the tables it does not proxy.

        Approval principles are read and written by the reviewer alone (parent answers are the
        only writer, one per decision), so they go straight to the backend rather than through a
        write unit; `_conn()` gives each thread its own connection, which is what makes that safe.
        """
        return getattr(self.hub.db, "_backend", None)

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
        recent, (count, repeats), rows = await asyncio.gather(
            self.hub.db.list_approval_reviews(session_id, 12),
            self.hub.db.approval_review_usage(session_id, since),
            self.hub.db.list_approval_reviews(session_id, LOW_RISK_WINDOW),
        )
        # The low-risk lane has its own allowance, so a deterministic approval must not count
        # against the model's: the model's usage is what is left after the auto presses.
        low_risk = sum(
            1 for row in rows
            if str(row.get("actor")) == "approval_reviewer"
            and str(row.get("decision")) == "approve_once"
            and str(row.get("lane") or "") == "auto"
            and (row.get("state") == "approving"
                 or row.get("executed_state") in ("sent", "confirmed", "unknown"))
        )
        return count, low_risk, repeats, [row for row in recent if row["decision"]]

    async def review_principles(self, session_id, group_name=None):
        """This session's active principles (all bans, plus the newest permits), and the group's."""
        database = self._database
        if database is None:
            return []
        try:
            rows = await asyncio.to_thread(
                database.list_approval_principles, session_id,
                group_name=str(group_name or "").strip() or None,
            )
        except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error):
            # A gate without the parent's principles is stricter, never looser: every boundary
            # simply goes back to the parent as a first-time ask.
            return []
        return [row for row in rows if isinstance(row, dict)]

    async def review_principles_count(self, session_id, group_name=None):
        """The full number of active principles, uncut by any page size."""
        database = self._database
        if database is None:
            return 0
        try:
            return int(await asyncio.to_thread(
                database.count_approval_principles, session_id,
                group_name=str(group_name or "").strip() or None,
            ))
        except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error):
            return 0

    async def _reserve_principle_use(self, principle_id):
        database = self._database
        if database is None:
            return False
        reservation = asyncio.create_task(asyncio.to_thread(database.increment_principle_use, principle_id))
        try:
            return await asyncio.shield(reservation)
        except asyncio.CancelledError:
            # Cancellation cannot stop a running SQLite update. Return any capacity it acquired.
            if await reservation:
                await asyncio.shield(self._release_principle_use(principle_id))
            raise
        except (OSError, sqlite3.Error) as exc:
            raise PersistenceUnavailable("Approval permit capacity could not be checked") from exc

    async def _release_principle_use(self, principle_id):
        for attempt in range(3):
            try:
                await asyncio.to_thread(self._database.release_principle_use, principle_id)
                return
            except sqlite3.OperationalError:
                if attempt == 2:
                    raise
                await asyncio.sleep(0.05)

    async def record_parent_principle(self, session, inter, decision, *, text="", fallback_text="",
                                      one_off=False, group_name=None, turn_id=None):
        """Turn a parent's answer into standing guidance for this session.

        An approval becomes a permit; a denial becomes a forbid and revokes the permits for the
        same subject family (and the group's shared ones), so the newest answer wins. A denial is
        recorded even when the parent wrote no principle: stopping a request is the safe answer,
        and a `forbid` with the subject restated is exactly what stops the next identical ask.

        `one_off` is only what the caller says it is (`principle_one_off`): the key that was pressed
        ("approve once") says nothing about how long the *principle* stands. A one-off principle is
        audit history only - it never carries a permission and is never listed as active.

        Nothing is recorded for a request with no subject; an `other` subject (an opaque card) still
        gets its principle stored, because it is what the next payload shows the model, but it never
        carries `allow_sandbox_bypass` / `allow_outside_roots`.
        """
        if session is None or not isinstance(inter, dict) or inter.get("kind") != "approval_request":
            return None
        database = self._database
        subject = self._subject_of(session, inter)
        if database is None or subject is None:
            return None
        words = str(decision or "").casefold().strip()
        denied = words in ("deny", "denied", "deny_feedback", "reject", "rejected")
        approved = words in ("approve", "approved", "approve_once", "accept", "accepted",
                             "allow", "allowed", "allow_once")
        if not denied and not approved:
            # An answer this method cannot read must not become a permit by default.
            return None
        one_off = bool(one_off)
        opaque = subject.kind == "other"
        bypass = bool(approved and not one_off and not opaque and subject.sandbox_bypass)
        outside = bool(approved and not one_off and not opaque and subject.outside_roots)
        family = f"other|{str(getattr(session, 'engine', '') or '').casefold()}" if opaque else subject.family
        review = inter.get("review") if isinstance(inter.get("review"), dict) else {}
        said = str(text or "").strip()
        fallback = str(fallback_text or "").strip()
        spoken = said if said else fallback
        if not spoken:
            spoken = f"Parent {'denied' if denied else 'approved'} {subject.summary or subject.family}"
        record = {
            "session_id": session.session_id,
            "group_name": str(group_name or "").strip() or None,
            "group_shared": bool(str(group_name or "").strip()),
            "turn_id": turn_id if turn_id is not None else session.turn_id,
            "review_id": review.get("review_id"), "request_id": inter.get("request_id"),
            "decision": "forbid" if denied else "permit",
            "subject_kind": subject.kind, "subject_family": family,
            "scope_kind": "parent_answer",
            "scope_json": self._principle_scope(subject),
            "text": spoken[:300],
            "one_off": one_off, "allow_sandbox_bypass": bypass, "allow_outside_roots": outside,
        }
        try:
            if denied:
                # P1-11: a denial also stops the permits its group shared, not only this session's.
                for spelled in family_spellings(family):
                    await asyncio.to_thread(database.revoke_conflicting_permits,
                                            session.session_id, spelled, "parent_denied",
                                            group_name=record["group_name"])
            elif not one_off and not opaque and said:
                # A later approval that comes with its own reasoning replaces the old "no" for the
                # same family instead of leaving the session deadlocked behind it (P1-10).
                for spelled in family_spellings(family):
                    await asyncio.to_thread(database.revoke_conflicting_forbids,
                                            session.session_id, spelled,
                                            group_name=record["group_name"],
                                            reason="parent_approved")
            stored = await asyncio.to_thread(database.save_approval_principle, record)
        except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error):
            return None
        if stored:
            await self.review_event(session.session_id, "approval_principle_recorded", {
                "principle_id": stored.get("principle_id"), "decision": stored.get("decision"),
                "subject_kind": stored.get("subject_kind"),
                "subject_family": stored.get("subject_family"),
                "one_off": bool(stored.get("one_off")),
            })
        return stored

    @staticmethod
    def _principle_scope(subject):
        """The bounded range a permit covers, so it is an exception and not a master key (P1-1).

        File subjects record the directories their targets sit in; an exec records its program and
        the leading non-option tokens (the script or sub-command) it was granted for. The gate only
        applies a permit whose recorded range covers the request in front of it.
        """
        paths = [str(target.value) for target in subject.targets
                 if target.kind == "path" and str(target.value or "").strip()]
        scope = {"paths": paths[:10],
                 # What class of thing this permit was written for. `class_key` is stable across a
                 # renamed or relocated workspace, so the permit follows the class rather than a
                 # path spelling (the row keeps its old `subject_family` beside it for the audit).
                 "class_key": str(subject.class_key or "")[:120],
                 "subject_kinds": _permitted_kinds(subject.kind),
                 "summary": str(subject.content.get("raw") or "")[:200]}
        dirs = []
        for value in paths:
            try:
                resolved, _ = resolve_approval_path(value)
            except (OSError, ValueError, RuntimeError):
                continue
            parent = str(resolved.parent) if os.path.isabs(value) else ""
            if parent and parent not in dirs:
                dirs.append(parent)
        if dirs:
            scope["allowed_dirs"] = dirs[:10]
            scope["target_paths"] = paths[:10]
        if subject.kind == "exec":
            content = subject.content if isinstance(subject.content, dict) else {}
            program = str(content.get("program") or "").strip()
            if program:
                scope["program"] = program
            argv = subject.argv
            script = str(content.get("script") or "").strip()
            prefix = []
            if script:
                # The script file the command runs is the narrowest true key: `python run.py status`
                # and `python run.py sessions` are one job, `python other.py` is not.
                for index, token in enumerate(argv[1:], 1):
                    if os.path.basename(token.replace("/", os.sep)).casefold() == script.casefold():
                        prefix = list(argv[1:index + 1])
                        break
            if prefix:
                scope["argv_prefix"] = prefix
        if subject.kind == "mcp_call":
            scope.update(mcp_server=subject.content.get("mcp_server"),
                         mcp_tool=subject.content.get("mcp_tool"))
        return scope

    @staticmethod
    def _principle_text(subject):
        """A one-line restatement of the subject, for a principle the parent gave no words for."""
        summary = str(subject.summary or "").strip()
        if summary:
            return summary
        targets = ", ".join(str(path.value) for path in subject.targets[:3])
        return f"{subject.kind} {subject.family}" + (f": {targets}" if targets else "")

    def _subject_of(self, session, inter):
        context = self.review_context(session)
        metadata = inter.get("metadata") or {}
        try:
            return subject_from_interaction(
                session.engine, inter, session.cwd, context["extra_roots"],
                context.get("engine_private_roots"), metadata.get("mcp_annotations"),
                context["forbidden"], shell_operands=shell_path_operands,
            )
        except (OSError, ValueError, TypeError, RuntimeError):
            return None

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
        if session.engine == "omp":
            screen = session.read_screen(max_lines=max(38, session.rows))
            return self.parsers["omp"](screen.text, cols=screen.cols)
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
        elif session.engine in ("claude", "qoder"):
            request = getattr(session, "_claude_review_request", None)
            if (not request or request[0] != inter["request_id"]
                    or any(meta.get(field) != value for field, value in request[1].items())):
                return None
            if session.engine == "qoder":
                if (parsed.get("header") != "Allow this command to run?"
                        or parsed.get("tool", "").casefold() != str(meta.get("tool") or "").casefold()
                        or parsed.get("command") != command
                        or parsed.get("screen_command_clipped")):
                    return None
            elif (parsed.get("header") != "Do you want to proceed?"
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
            if session.engine == "qoder":
                if (rows == parsed["options"] and len(once) == 1
                        and once[0] == {"key": "1", "label": "Allow once", "action": "approve_once"}
                        and sum(row["key"] == "1" for row in rows) == 1):
                    return parsed, "1"
            elif (rows == parsed["options"] and len(once) == 1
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

    def _agy_bound_prompt(self, session, inter, parsed, expected_kind):
        meta = inter["metadata"]
        kind, full, call, binding = self.agy_binding(session, parsed)
        if kind != expected_kind or parsed.get("header") != meta.get("review_screen_header"):
            self._note_prompt_mismatch(inter, "no_match:header")
            return None
        if binding and not display_path_matches(binding["path"], meta.get("target_path"),
                                                truncated=binding["truncated"]):
            self._note_prompt_mismatch(inter, "no_match:path")
            return None
        if (not call or str(call.get("call_id") or "") != meta.get("call_id")
                or call.get("tool_name") != (meta.get("tool") or meta.get("transcript_tool"))
                or call.get("args") != meta.get("tool_input_json")):
            self._note_prompt_mismatch(inter, "no_match:call")
            return None
        options = parsed.get("options") or []
        keys = [opt["key"] for opt in options
                if opt.get("action") == "approve_once" and opt.get("key") in tuple("123456789")]
        if (options != meta.get("agy_options") or len(keys) != 1
                or sum(opt.get("key") == keys[0] for opt in options) != 1):
            self._note_prompt_mismatch(inter, "no_match:options")
            return None
        return keys[0], full, binding

    def _agy_file_prompt(self, session, inter, parsed):
        meta = inter["metadata"]
        kind = meta.get("approval_prompt_kind")
        match = self._agy_bound_prompt(session, inter, parsed, kind)
        if not match:
            return None
        key, _, binding = match
        truncated = bool(meta.get("screen_path_truncated"))
        if (not binding or bool(binding["truncated"]) != truncated
                or windows_path_key(binding["path"]) != windows_path_key(meta.get("screen_path"))
                or truncated and binding["head"] != meta.get("screen_path_head")):
            self._note_prompt_mismatch(inter, "no_match:path")
            return None
        try:
            path, linked = resolve_approval_path(meta["target_path"])
            info = path.stat() if path.exists() else None
        except (OSError, ValueError, RuntimeError):
            self._note_prompt_mismatch(inter, "no_match:path")
            return None
        identity = (info.st_dev, info.st_ino, info.st_nlink) if info else None
        return {**parsed, "target_identity": (str(path), linked, identity)}, key

    def _agy_read_prompt(self, session, inter, parsed):
        """Rebind the native file access action and its approve-once digit."""
        return self._agy_file_prompt(session, inter, parsed)

    def _agy_mcp_prompt(self, session, inter, parsed):
        match = self._agy_bound_prompt(session, inter, parsed, "mcp_tool")
        return (parsed, match[0]) if match else None

    def _agy_exec_prompt(self, session, inter, parsed):
        meta = inter["metadata"]
        kind = meta.get("approval_prompt_kind") or "command"
        match = self._agy_bound_prompt(session, inter, parsed, kind)
        if not match or self.clipped(parsed.get("command")):
            return None
        key, command, _ = match
        if kind == "sandbox_bypass":
            args = meta.get("tool_input_json") or {}
            command = args.get("CommandLine") if args.get("BypassSandbox") is True else None
        return (parsed, key) if command and command == meta.get("command") else None

    def _omp_eval_prompt(self, session, inter, parsed):
        """Bind OMP's visible eval preview and approve-once option to one open transcript call."""
        meta = inter["metadata"]
        detected_by = str(meta.get("detected_by") or "")
        # With omp's approval events live, a box seen through the screen is not the request: the
        # event owns that call, and the screen detector only registered this one because the event
        # was missing (the box uncovered for the grace window). Its preview proves nothing about
        # which of two sequential evals the box belongs to (audit P2-2).
        if getattr(session, "_omp_approval_events_live", False) and detected_by != "omp_event":
            return None
        # A compact preview is one rendered line of the code (`Language: … · Code: …`). Two
        # sequential evals can share that line, and the transcript watcher lags ~0.25s behind a
        # human answering box B in the terminal, so only the event path - its open call, its unread
        # resolution and the transcript at the end of its log - makes the preview fresh enough to
        # press on. A legacy box that draws the whole block keeps working from the screen.
        if parsed.get("compact_eval") and detected_by != "omp_event":
            return None
        tool = str(meta.get("tool") or "")
        call_id = meta.get("call_id")
        calls = session._open_transcript_tools
        call = calls.get(call_id)
        if (not call_id or not call or call.get("call_id") != call_id or call.get("tool_name") != tool
                or call.get("args") != meta.get("tool_input_json")
                or not self.hub._omp_box_shows_call(parsed, tool, call)):
            return None
        if detected_by == "omp_event" and (
                call_id not in session._omp_open_approvals
                or not self._at_native_log_end(self.hub._omp_approval_log_path(session),
                                               session._omp_approval_offset)):
            return None
        options = list(parsed.get("options") or [])
        if (options.count("Approve") != 1 or options != meta.get("omp_options")
                or any(key != call_id and str(item.get("tool_name") or "").casefold() == tool.casefold()
                       for key, item in calls.items())):
            return None
        return parsed, "\x11"

    def _matching_prompt(self, session, inter):
        parsed = self._screen(session)
        self._agy_prompt_mismatch.pop(str(inter.get("request_id") or ""), None)
        if not parsed:
            return None
        if session.engine in ("claude", "qoder", "codex", "kimi"):
            return self._native_prompt(session, inter, parsed)
        meta = inter["metadata"]
        if session.engine == "agy":
            kind = meta.get("approval_prompt_kind")
            if kind in AGY_WRITE_PROMPTS:
                return self._agy_file_prompt(session, inter, parsed)
            if kind == "file_access":
                return self._agy_read_prompt(session, inter, parsed)
            if kind == "mcp_tool":
                return self._agy_mcp_prompt(session, inter, parsed)
            return self._agy_exec_prompt(session, inter, parsed)
        if session.engine == "omp" and str(meta.get("tool") or "").casefold() in _OMP_EVAL_TOOLS:
            return self._omp_eval_prompt(session, inter, parsed)
        command = str(parsed.get("command") or "").strip()
        full_command = meta["command"].strip()
        if session.engine == "doubao":
            # The card is the record: its signature, its rows and its actions are what identity
            # means here. The command text is added only when the card shows one, because a card
            # that shows none is enriched from elsewhere and would never equal the screen.
            if (parsed.get("signature") != meta.get("prompt_signature")
                    or parsed.get("doubao_prompt") != "approval"):
                return None
            actions = parsed.get("option_actions") or []
            if (not approve_once_option(inter) or actions != meta.get("option_actions")
                    or len(actions) != len(parsed.get("options") or [])):
                return None
            title = str(parsed.get("title") or "").strip()
            if title and str(inter.get("title") or "").strip() and title != str(inter["title"]).strip():
                return None
            if command and command != full_command:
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
        return None

    async def review_stable_screen(self, snapshot):
        target = self.review_target(snapshot)
        if not target:
            return False
        engine = target[0].engine
        match = self._matching_prompt(*target)
        if engine in ("claude", "qoder", "kimi"):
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
        if engine == "omp" and match[0]["tool"].casefold() in _OMP_EVAL_TOOLS:
            target[1]["metadata"]["review_live_prompt"] = match
            return True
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

    async def review_approve_once(self, snapshot, review_id, recheck, *, principle_id=""):
        """`(the state written to the review row)`, or `"blocked:<why>"` when no key may go out."""
        target = self.review_target(snapshot)
        if not target:
            return "blocked:stale"
        session, inter = target
        delay = self.key_guards.get(session.engine, 0) - (time.time() - inter["created_at"])
        if delay > 0:
            await asyncio.sleep(delay)
        if not await recheck():
            return "blocked:recheck"
        match = self._matching_prompt(session, inter)
        if not match:
            return "blocked:" + (self._prompt_mismatch(inter) or "no_match")
        compare_live_prompt = session.engine in ("claude", "qoder", "codex", "kimi") or (
            session.engine == "omp" and match[0]["tool"].casefold() in _OMP_EVAL_TOOLS
        )
        if compare_live_prompt and match != inter["metadata"].get("review_live_prompt"):
            return "blocked:no_match:live_prompt"
        parsed, key = match
        if session.engine == "doubao":
            target_index = key
            current = parsed.get("selected_index")
            if type(current) is not int or not 1 <= current <= len(parsed["option_actions"]):
                return "blocked:no_match:cursor"
            # Navigation can yield to a human answer. Recheck identity and ownership after
            # every arrow, then claim and press Enter in the same event-loop step.
            while current != target_index:
                step = 1 if target_index > current else -1
                if not session.write_input("\x1b[B" if step == 1 else "\x1b[A"):
                    return "blocked:cursor_move"
                match = None
                for _ in range(9):
                    await asyncio.sleep(0.05)
                    if not self.review_target(snapshot):
                        return "blocked:stale"
                    match = self._matching_prompt(session, inter)
                    if not match or match[1] != target_index or match[0].get("selected_index") == current + step:
                        break
                if not match or match[1] != target_index or match[0].get("selected_index") != current + step:
                    return "blocked:cursor_move"
                current += step
            if not await recheck():
                return "blocked:recheck"
            match = self._matching_prompt(session, inter)
            if not match:
                return "blocked:" + (self._prompt_mismatch(inter) or "no_match")
            parsed, live_index = match
            if (live_index != target_index or parsed.get("selected_index") != target_index
                    or parsed["option_actions"][target_index - 1] != "approve_once"):
                return "blocked:no_match:cursor"
            key = "\r"

        if principle_id:
            if not await self._reserve_principle_use(principle_id):
                return "blocked:permit_unavailable"
            # The database update yielded to screen polling and human input. Rebind without
            # yielding between this check and the terminal key.
            try:
                current = self.review_target(snapshot) and self._matching_prompt(session, inter)
            except BaseException:
                await asyncio.shield(self._release_principle_use(principle_id))
                raise
            if current != match:
                await asyncio.shield(self._release_principle_use(principle_id))
                return "blocked:no_match:after_permit"
        meta = inter["metadata"]
        meta["response_state"] = "sending"
        try:
            sent = session.write_input(key)
        except Exception:
            state = "unknown"
        else:
            if not sent:
                meta.pop("response_state", None)
                if principle_id:
                    await asyncio.shield(self._release_principle_use(principle_id))
                return "blocked"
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
