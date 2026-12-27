"""Translate native Hub transitions on the serialized writer, never on GET."""

import json
import re

from hub_v2_schema import digest, uid
from hub_v2_store import append, current, task_for

TERMINAL = {"completed", "failed", "cancelled"}
BROKEN = {"needs_owner", "needs_takeover"}
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


def dispatch(caller, owner, scopes, responder, parent, required):
    caller = caller or {}
    parent_sid = caller.get("hub_session_id")
    for ref in (owner, responder):
        if ref is not None and (not isinstance(ref, str) or not TOKEN.fullmatch(ref)):
            raise ValueError("invalid dispatch reference")
    if parent is not None and (
        not isinstance(parent, str)
        or not re.fullmatch(r"task-[A-Za-z0-9][A-Za-z0-9._-]{0,95}", parent)
    ):
        raise ValueError("invalid parent task")
    if scopes is not None and (
        not isinstance(scopes, list)
        or any(not isinstance(p, str) or not TOKEN.fullmatch(p) for p in scopes)
    ):
        raise ValueError("invalid scope references")
    return dict(
        task_id=uid("task"),
        parent_task_id=parent,
        parent_session_id=parent_sid,
        owner_ref=owner,
        scope_refs=scopes,
        responder_ref=responder,
        parent_required=bool(required or parent_sid or parent),
        queue_ticket=None,
    )


def context(session):
    snapshot = session.profile_snapshot or {}
    ctx = dict(
        snapshot.get("v2_context") or {},
        session_instance=session.session_instance,
        turn_id=session.turn_id,
        parent_session_id=(snapshot.get("spawned_by") or {}).get("hub_session_id"),
    )
    # A rollback is a one-write instruction, never inherited from a launch.
    ctx.pop("rollback_from_turn_id", None)
    ctx.pop("async_question_pending", None)
    pending = getattr(session, "pending_interaction", None) or {}
    if (pending.get("kind") == "question"
            and (pending.get("metadata") or {}).get("tool_name") == "request_user_input_async"):
        ctx["async_question_pending"] = True
    return ctx


def options(inter):
    actions = (inter.get("metadata") or {}).get("option_actions") or []
    return [
        dict(label=label, action=actions[i] if i < len(actions) else "")
        if isinstance(label, str)
        else dict(label=label["label"], action=label["action"])
        for i, label in enumerate(inter.get("options", []))
    ]


def interaction(inter):
    # A CLI may reuse a native id or adopt a second alias after screen detection.
    return dict(
        request_id=inter.setdefault("v2_request_id", uid("request")),
        native_request_id=inter["request_id"],
        title=inter.get("title"),
        options=list(inter.get("options") or []),
        waiting_on=inter.get("waiting_on"),
        interaction_kind=inter.get("kind"),
        command_options=options(inter),
        high_impact=(inter.get("metadata") or {}).get("high_impact") is True,
    )


def open_requests(conn, task_id):
    rows = conn.execute(
        """SELECT object_id FROM hub_v2_objects
                        WHERE kind='request' AND task_id=? AND state='open'""",
        (task_id,),
    ).fetchall()
    return [current(conn, row[0])["payload"] for row in rows]


def handoff(conn, task, owner):
    old = task["owner_ref"]
    if not TOKEN.fullmatch(owner) or owner == old:
        raise ValueError("invalid handoff")
    change = dict(
        owner_ref=owner,
        previous_owner_ref=old,
        owner_revision=task["owner_revision"] + 1,
        taken_over=task["state"] in BROKEN,
    )
    actor = owner if change["taken_over"] else old
    updated = dict(task, **change)
    if task["responder_ref"] == old:
        updated["responder_ref"] = owner
    updated["state"] = updated.pop("underlying_state", task["state"])
    result = append(conn, updated, actor)
    for request in open_requests(conn, task["task_id"]):
        if request["responder_ref"] == old:
            request["responder_ref"] = owner
        if task["state"] in BROKEN and not request.get("response_state"):
            request.pop("underlying_state", None)
            request["facts"]["valid"] = True
            request["facts"]["only_recipient"] = (
                request.get("waiting_on") != "reviewer"
            )
            request["facts"]["facts_revision"] += 1
        append(conn, dict(request, **change), actor)
    return result


def request_image(payload, state, previous=None):
    """Keep the command selector and its digest together through closure."""
    old = previous or payload.get("facts") or {}
    unresolved = state == "open"
    reviewer = payload.get("waiting_on") == "reviewer"
    blocked = unresolved and not payload.get("response_state")
    valid = (
        blocked
        and bool(payload["responder_ref"])
        and not payload.get("underlying_state")
    )
    choices = payload["command_options"]
    signature = digest(choices)
    facts = dict(
        valid=valid,
        unresolved=unresolved,
        step_blocked=blocked,
        only_recipient=valid and not reviewer,
        authorized_alternative=reviewer and blocked,
        request_id=payload["request_id"],
        options=choices,
        option_digest=signature,
        high_impact=payload["high_impact"],
        block_round=old.get("block_round", 0)
        + int(blocked and not old.get("step_blocked")),
    )
    changed = any(old.get(k) != value for k, value in facts.items())
    facts["facts_revision"] = old.get("facts_revision", 0) + int(changed)
    return dict(payload, state=state, facts=facts, option_digest=signature)


def request_event(conn, task, item, state="open", answer=None):
    old = current(conn, item["request_id"])
    if old and old["payload"]["state"] != "open":
        return
    if state != "open":
        # A prompt may be answered while the registration unit is still awaiting
        # a transcript read. Preserve both images even if the answer commits first.
        if not old:
            request_event(conn, task, item)
            old = current(conn, item["request_id"])
        append(
            conn,
            request_image(
                dict(
                    old["payload"],
                    native_request_id=item["native_request_id"],
                    **(answer or {}),
                ),
                state,
            ),
            (answer or {}).get("answered_by"),
        )
        return
    for pending in open_requests(conn, task["task_id"]):
        if pending["request_id"] != item["request_id"]:
            append(conn, request_image(pending, "superseded"))
    reviewer = item["waiting_on"] == "reviewer"
    recipient = "reviewer" if reviewer else task["responder_ref"]
    previous = old["payload"] if old else {}
    data = dict(task, **item, responder_ref=recipient)
    data.update(answer or {})
    append(conn, request_image(data, "open", previous.get("facts")), task["owner_ref"])


def transition(
    conn, sid, state, *, turn_id=None, context=None, title=None, reason=None
):
    prior = task_for(conn, sid)
    ctx = context or {}
    if not prior:
        if not context:
            return
        parent_id = ctx.get("parent_task_id")
        parent_sid = ctx.get("parent_session_id")
        parent = (
            current(conn, parent_id)
            if parent_id
            else (task_for(conn, parent_sid) if parent_sid else None)
        )
        inherited = parent["payload"] if parent else {}
        missing = (ctx.get("parent_required") or parent_sid or parent_id) and not parent
        owner = (
            None
            if missing
            else ctx.get("owner_ref") or (inherited.get("owner_ref") if parent else sid)
        )
        refs = ctx.get("scope_refs")
        data = dict(
            task_id=ctx.get("task_id") or uid("task"),
            parent_task_id=inherited.get("task_id", parent_id),
            owner_ref=owner,
            owner_revision=1,
            scope_refs=inherited.get("scope_refs", []) if refs is None else refs,
            responder_ref=ctx.get("responder_ref")
            or inherited.get("responder_ref")
            or owner,
            session_id=sid,
            title=title,
            queue_ticket=ctx.get("queue_ticket"),
            request_id=None,
            option_digest=None,
            session_instance=ctx["session_instance"],
            turn_id=turn_id,
        )
        if not owner:
            data["state"] = "needs_owner"
        elif inherited.get("state") in BROKEN:
            data["state"] = "needs_takeover"
    else:
        data = prior["payload"].copy()
        if ctx.get("task_id") and ctx["task_id"] != data["task_id"]:
            return
        if turn_id and turn_id != data["turn_id"]:
            # Only the writer that rolled back this exact speculative turn
            # may reactivate its predecessor. Late telemetry still loses.
            rollback = (bool(ctx.get("rollback_from_turn_id"))
                        and ctx["rollback_from_turn_id"] == data["turn_id"]
                        and ctx.get("session_instance") == data["session_instance"]
                        and data["state"] not in TERMINAL)
            if rollback:
                predecessor = conn.execute(
                    """SELECT json_extract(event,'$.payload.turn_id') FROM hub_v2_events
                       WHERE object_id=? AND json_extract(event,'$.payload.turn_id')<>?
                       ORDER BY seq DESC LIMIT 1""",
                    (data["task_id"], data["turn_id"]),
                ).fetchone()
                rollback = predecessor is not None and predecessor[0] == turn_id
            if not rollback and conn.execute(
                """SELECT 1 FROM hub_v2_events WHERE object_id=?
                            AND json_extract(event,'$.payload.turn_id')=? LIMIT 1""",
                (data["task_id"], turn_id),
            ).fetchone():
                return
            for pending in open_requests(conn, data["task_id"]):
                append(conn, request_image(pending, "superseded"))
            data.update(
                turn_id=turn_id,
                state="running" if data["state"] not in BROKEN else data["state"],
            )
            data.pop("end_reason", None)
            data["session_instance"] = ctx["session_instance"]
            if not rollback:
                append(conn, data.copy(), data["owner_ref"])
        elif data["state"] in TERMINAL:
            # The asynchronous question can be registered after task_complete.
            if not (data["state"] == "completed" and state == "waiting"
                    and ctx.get("async_question_pending")
                    and ctx.get("session_instance") == data["session_instance"]):
                return
        elif context:
            data["session_instance"] = ctx["session_instance"]
    if reason:
        data["end_reason"] = reason
    if state in TERMINAL:
        for pending in open_requests(conn, data["task_id"]):
            append(conn, request_image(pending, "cancelled"))
    if data.get("state") in BROKEN and state not in TERMINAL:
        data["underlying_state"] = state
    else:
        data["state"] = state
    return append(conn, data, data["owner_ref"])


def observe(conn, row, context):
    status = row["status"]
    outcome = row.get("last_turn_outcome")
    if outcome == "error":
        state = "failed"
    elif outcome == "aborted":
        state = "cancelled"
    elif status in ("waiting_parent", "completed", "idle") and (context or {}).get("async_question_pending"):
        state = "waiting"
    elif row.get("completion_reported") or status == "completed":
        state = "completed"
    elif status in ("terminated", "cancelled", "interrupted"):
        state = "cancelled"
    elif status in ("crashed", "exited"):
        state = "failed"
    elif status == "queued":
        state = "queued"
    elif status == "waiting_parent":
        state = "waiting"
    else:
        state = "running"
    transition(
        conn,
        row["session_id"],
        state,
        turn_id=row["turn_id"],
        context=context,
        title=row.get("title"),
        reason=row.get("end_reason") if state in TERMINAL else None,
    )
    if row.get("ended_at") and status in ("terminated", "exited", "crashed"):
        owner_lost(conn, row["session_id"])


def archive(conn, sid, fields):
    status = fields.get("status")
    if status in (
        "cancelled",
        "interrupted",
        "terminated",
        "crashed",
        "exited",
        "completed",
    ):
        state = {"crashed": "failed", "exited": "failed", "completed": "completed"}.get(
            status, "cancelled"
        )
        transition(conn, sid, state, reason=fields.get("end_reason"))


def reviewer_answer(inter, decision):
    actions = inter["metadata"].get("option_actions") or []
    index = actions.index(decision) if decision and decision in actions else None
    options = inter.get("options") or []
    status = inter["metadata"].get("response_state")
    return dict(
        answered_by="reviewer",
        resolved_request_id=inter["request_id"],
        requested_approval_action=decision,
        approval_action=decision,
        chosen_option_index=index + 1 if index is not None else None,
        chosen_label=options[index]
        if index is not None and index < len(options)
        else None,
        delivered=status == "confirmed",
        response_state=status,
    )


def owner_lost(conn, sid):
    parent = task_for(conn, sid)
    if not parent:
        return
    rows = conn.execute(
        """SELECT event FROM hub_v2_objects JOIN hub_v2_events USING(seq)
                           WHERE kind='task' AND state IN ('running','waiting','queued')
                           AND json_extract(event,'$.payload.parent_task_id')=?""",
        (parent["object_id"],),
    ).fetchall()
    for row in rows:
        task = json.loads(row[0])["payload"]
        if task["owner_revision"] == 1 and task["owner_ref"] == parent["owner_ref"]:
            append(
                conn, dict(task, state="needs_takeover", underlying_state=task["state"])
            )
            for pending in open_requests(conn, task["task_id"]):
                facts = pending["facts"]
                facts.update(
                    valid=False,
                    only_recipient=False,
                    facts_revision=facts["facts_revision"] + 1,
                )
                append(conn, pending)
