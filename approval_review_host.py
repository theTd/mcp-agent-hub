"""Adapter between the Hub's terminal interactions and the isolated reviewer."""
import asyncio
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

from approval_review_policy import AGY_WRITE_PROMPTS, approve_once_option, subject_hash
from approval_review_payload import POLICY_VERSION
from approval_reviewer_secrets import FILENAME, TEMP_PREFIX
from approval_subject import subject_from_interaction
from hub_persistence import PersistenceUnavailable
from windows_paths import windows_path_key

ANSWERED = frozenset({"sending", "sent", "unconfirmed", "confirmed"})
# How many recent review rows a session is counted over when the low-risk lane's own quota is
# measured. The lane is capped at a few dozen per session, so this window is the whole history in
# every case that matters, and the count can never be inflated by an old review.
LOW_RISK_WINDOW = 400


class HubApprovalReviewHost:
    def __init__(self, hub, *, parsers, clipped, key_guards):
        self.hub = hub
        self.parsers = parsers
        self.clipped = clipped
        self.key_guards = key_guards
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
        return {
            "cwd": str(session.cwd),
            "extra_roots": list(profile.get("extra_roots") or []),
            "forbidden": forbidden, "clipped": self.clipped,
            "intent": {"task_title": session.title, "task_excerpt": session.last_task,
                       "review_notes": opt.get("notes")},
            "max_auto_approvals": opt.get("max_auto_approvals"),
            # The gate reads the mode from here and the coordinator from its own instance config;
            # both come from the same validated config, so a session cannot widen what it runs.
            "gate_mode": str(getattr(config, "gate_mode", "layered") or "layered"),
            "max_low_risk_auto": int(getattr(config, "max_low_risk_auto_per_session", 0) or 0),
            # Principles are per session unless a spawn group was declared for this one.
            "group": str(profile.get("spawn_group") or profile.get("group_name") or "").strip() or None,
            "engine_private_roots": self._engine_private_roots(session),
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
            home = os.path.expanduser("~")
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
                await asyncio.to_thread(database.revoke_conflicting_permits,
                                        session.session_id, family, "parent_denied",
                                        group_name=record["group_name"])
            elif not one_off and not opaque and said:
                # A later approval that comes with its own reasoning replaces the old "no" for the
                # same family instead of leaving the session deadlocked behind it (P1-10).
                await asyncio.to_thread(database.revoke_conflicting_forbids,
                                        session.session_id, family,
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
                 "summary": str(subject.content.get("raw") or "")[:200]}
        dirs = []
        for value in paths:
            parent = os.path.dirname(value.replace("/", os.sep))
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
            argv = [str(token) for token in content.get("argv") or ()]
            script = str(content.get("script") or "").strip()
            prefix = []
            if script:
                # The script file the command runs is the narrowest true key: `python run.py status`
                # and `python run.py sessions` are one job, `python other.py` is not.
                prefix = [token for token in argv[1:]
                          if os.path.basename(token.replace("/", os.sep)).casefold()
                          == script.casefold()][:1]
            if prefix:
                scope["argv_prefix"] = prefix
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
                context["forbidden"],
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

    @staticmethod
    def _collapse(value):
        """A prompt line with every run of whitespace removed (agy folds and indents its rows)."""
        return re.sub(r"\s+", "", str(value or ""))

    def _agy_file_prompt(self, session, inter, parsed):
        """`(parsed, key)` while the screen still shows the same agy file prompt, else None.

        Entering the approve key on the strength of a path means every part of the prompt that named
        that path must still be on screen: the header, the rows recorded as its subject, the options
        (the digit that approves is read from them), and the file itself - the prompt's own section
        still names it (compared through `windows_path_key`, so `E:/x` and `E:\\x` are one path),
        and the transcript call is still the one that owns it. A section the parser could not fill
        (`command` empty, agy's framed block) compares nothing about its text: the header, the
        options and the bound call already identify it. A path the screen could only spell as a
        HEAD (`screen_path_truncated`) must still lead into the file the record names, and the
        bound call proves the rest.
        """
        meta = inter["metadata"]
        header = str(parsed.get("header") or "")
        command = str(parsed.get("command") or "").strip()
        recorded = str(meta.get("review_screen_command") or "").strip()
        if (header != meta.get("review_screen_header")
                or not header.startswith(("Accept this file edit", "Allow creation of"))
                or parsed.get("options") != meta.get("agy_options")
                or self.clipped(command)):
            self._note_prompt_mismatch(inter, "no_match:header")
            return None
        if command and recorded and command != recorded:
            self._note_prompt_mismatch(inter, "no_match:command")
            return None
        wanted = windows_path_key(meta.get("screen_path") or meta.get("target_path"))
        shown = windows_path_key(parsed.get("path"))
        if not shown or not wanted:
            self._note_prompt_mismatch(inter, "no_match:path")
            return None
        if meta.get("screen_path_truncated") is True:
            if not wanted.startswith(shown):
                self._note_prompt_mismatch(inter, "no_match:path")
                return None
        elif shown != wanted:
            self._note_prompt_mismatch(inter, "no_match:path")
            return None
        calls = [call for call in (session._agy_response_tools or [session._inflight_transcript_tool])
                 if isinstance(call, dict)]
        call_id = str(meta.get("call_id") or "")
        call = next((call for call in calls if str(call.get("call_id") or "") == call_id), None)
        if not call or call.get("args") != meta.get("tool_input_json"):
            self._note_prompt_mismatch(inter, "no_match:call")
            return None
        keys = [opt["key"] for opt in parsed.get("options") or []
                if opt.get("action") == "approve_once" and opt.get("key") in tuple("123456789")]
        if not keys or len(keys) > 1:
            self._note_prompt_mismatch(inter, "no_match:options")
            return None
        return parsed, keys[0]

    def _agy_mcp_prompt(self, session, inter, parsed):
        """`(parsed, key)` for agy's MCP prompt: the same server and tool, still on screen.

        agy frames the prompt's subject block, so the parser can leave `command` empty; the server
        and tool are then proved by the header, the option rows and the bound call (whose recorded
        arguments name exactly that `server/tool`), never by text the parser could not read. When
        the parser did read the block, the pair has to appear in it, whitespace-folded.
        """
        meta = inter["metadata"]
        header = str(parsed.get("header") or "")
        server = str(meta.get("mcp_server") or "").strip()
        tool = str(meta.get("mcp_tool") or "").strip()
        args = meta.get("tool_input_json") if isinstance(meta.get("tool_input_json"), dict) else {}
        if (not server or not tool
                or header != str(meta.get("review_screen_header") or "")
                or not header.startswith(("Allow calling this tool", "Allow this MCP",
                                          "Run this tool"))):
            self._note_prompt_mismatch(inter, "no_match:header")
            return None
        if (str(args.get("ServerName") or args.get("server") or "").strip() != server
                or str(args.get("ToolName") or args.get("tool") or "").strip() != tool):
            self._note_prompt_mismatch(inter, "no_match:arguments")
            return None
        shown = self._collapse(f"{parsed.get('command') or ''}{parsed.get('header') or ''}")
        if str(parsed.get("command") or "").strip() and (
                self._collapse(server) not in shown or self._collapse(tool) not in shown):
            self._note_prompt_mismatch(inter, "no_match:subject")
            return None
        calls = [call for call in (session._agy_response_tools or [session._inflight_transcript_tool])
                 if isinstance(call, dict)]
        call = next((call for call in calls
                     if str(call.get("call_id") or "") == str(meta.get("call_id") or "")), None)
        if not call or call.get("args") != meta.get("tool_input_json"):
            self._note_prompt_mismatch(inter, "no_match:call")
            return None
        if parsed.get("options") != meta.get("agy_options"):
            self._note_prompt_mismatch(inter, "no_match:options")
            return None
        keys = [opt["key"] for opt in parsed.get("options") or []
                if opt.get("action") == "approve_once" and opt.get("key") in tuple("123456789")]
        if not keys or len(keys) > 1:
            self._note_prompt_mismatch(inter, "no_match:options")
            return None
        return parsed, keys[0]

    def _omp_eval_prompt(self, session, inter, parsed):
        """`(parsed, key)` for omp's eval box, bound by call id and tool rather than by code text.

        The box shows the code block, but its copy is what the terminal chose to draw; the record
        is what would run. So the binding is: one open call, the same tool, the same arguments as
        recorded, and the same option rows - plus the block's first and last lines still on screen,
        which is enough to know the box did not become a different box.
        """
        meta = inter["metadata"]
        tool = str(meta.get("tool") or "").casefold()
        calls = session._open_transcript_tools
        call = calls.get(meta.get("call_id"))
        if (not call or str(call.get("tool_name") or "").casefold() != tool
                or call.get("args") != meta.get("tool_input_json")):
            return None
        options = list(parsed.get("options") or [])
        if (options.count("Approve") != 1 or options != meta.get("omp_options")
                or any(key != meta.get("call_id")
                       and str(item.get("tool_name") or "").casefold() == tool
                       for key, item in calls.items())):
            return None
        code = str((meta.get("tool_input_json") or {}).get("code") or "")
        lines = [line.strip() for line in code.splitlines() if line.strip()]
        screen = str(parsed.get("command") or "")
        if not lines or not screen.strip():
            return None
        if lines[0] not in screen or (len(lines) > 1 and lines[-1] not in screen):
            return None
        return parsed, "\x11"

    def _matching_prompt(self, session, inter):
        parsed = self._screen(session)
        self._agy_prompt_mismatch.pop(str(inter.get("request_id") or ""), None)
        if not parsed:
            return None
        if session.engine in ("claude", "codex", "kimi"):
            return self._native_prompt(session, inter, parsed)
        meta = inter["metadata"]
        if session.engine == "agy" and meta.get("approval_prompt_kind") in AGY_WRITE_PROMPTS:
            return self._agy_file_prompt(session, inter, parsed)
        if session.engine == "agy" and (str(meta.get("approval_prompt_kind") or "") == "mcp_tool"
                                        or str(meta.get("mcp_server") or "").strip()):
            return self._agy_mcp_prompt(session, inter, parsed)
        if session.engine == "omp" and str(meta.get("tool") or "").casefold() in (
                "eval", "execute_python", "code_interpreter"):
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
        if session.engine in ("claude", "codex", "kimi") and match != inter["metadata"].get("review_live_prompt"):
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
