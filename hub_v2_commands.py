"""Conditional Hub commands. Only value snapshots cross the SQLite writer boundary."""

import asyncio
from contextvars import ContextVar
import hmac
import json
import logging
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit
from starlette.responses import JSONResponse

import hub_v2_events as native
from hub_v2_schema import API_VERSION, canonical, conflict, digest
from hub_v2_store import append, current, task_for
from hub_v2_reads import error

# asyncio timers inherit this binding, including multi-key native answers.
# A late confirmation key must not land on a replacement card or turn.
answer_writer = ContextVar("v2_answer_writer", default=None)


class WriteRefused(Exception):
    pass


class AnswerWriter:
    def __init__(self, hub, session, interaction):
        self.hub = hub
        self.session = session
        self.turn = session.turn_id
        self.interaction = interaction
        self.owner = asyncio.current_task()
        self.written = False

    def write(self, session, text):
        if (
            session is self.session
            and self.hub.sessions.get(session.session_id) is session
            and session.turn_id == self.turn
            and (
                session.pending_interaction is self.interaction
                or (self.written and session.pending_interaction is None)
            )
        ):
            if session._write_input(text):
                self.written = True
                return True
        if self.owner is asyncio.current_task():
            raise WriteRefused
        return False


logger = logging.getLogger(__name__)
MAX_BODY_BYTES = 1024 * 1024
SCOPES = {"pause_dispatch", "resume_dispatch"}
FIELDS = {
    "pause_dispatch": ("scope_kind scope_id", "reason"),
    "resume_dispatch": ("scope_kind scope_id", "reason"),
    "cancel_queued": ("queue_ticket", "reason"),
    "send_message": ("text intent allow_wake", ""),
    "interrupt_turn": ("", "reason"),
    "terminate_session": ("", "reason"),
    "respond_approval": (
        "request_id option_digest scope",
        "option_index decision custom_input deny_reason approval_principle",
    ),
    "handoff": ("owner_ref", "reason takeover"),
}


def now():
    return datetime.now(timezone.utc)


def stamp(t):
    return t.isoformat().replace("+00:00", "Z")


def exact_origin(scope, hosts, origins, allowed):
    host = hosts[0]
    if any(c in host for c in "@?#%\\,") or host.endswith(":"):
        return False
    if not origins or origins == [scope["scheme"] + "://" + host]:
        return True
    url = urlsplit(origins[0])
    return (
        origins[0] == url.scheme + "://" + url.netloc
        and "@" not in url.netloc
        and (
            url.scheme,
            url.hostname,
            url.port or (443 if url.scheme == "https" else 80),
        )
        in allowed
    )


def require(check):
    if not check:
        raise ValueError


def unique(items):
    obj = dict(items)
    require(len(obj) == len(items))
    return obj


def token(v):
    return isinstance(v, str) and native.TOKEN.fullmatch(v)


def reject_number(value):
    raise ValueError("only integer numbers are supported")


def validate(raw):
    c = json.loads(
        raw.decode("utf8"),
        object_pairs_hook=unique,
        parse_float=reject_number,
        parse_constant=reject_number,
    )
    require(
        isinstance(c, dict)
        and set(c)
        == set(
            "schema_version command_id actor action target_id session_instance expected_turn expected_revision payload payload_digest expires_at".split()
        )
    )
    require(c["schema_version"] == API_VERSION)
    for key in ("command_id", "actor", "target_id"):
        require(token(c[key]))
    action = c["action"]
    required, optional = FIELDS[action]
    p = c["payload"]
    require(
        isinstance(p, dict)
        and set(required.split())
        <= p.keys()
        <= set((required + " " + optional).split())
    )
    for key, value in p.items():
        if key in ("takeover", "allow_wake"):
            require(type(value) is bool)
        elif key == "option_index":
            require(type(value) is int and value >= 0)
        elif key in ("reason", "text", "approval_principle", "custom_input"):
            require(isinstance(value, str) and value.strip())
        elif key == "deny_reason":
            require(isinstance(value, str))
        else:
            require(token(value))
    for key, absent in (
        ("session_instance", action in SCOPES),
        ("expected_turn", action in SCOPES | {"terminate_session", "cancel_queued"}),
    ):
        require(c[key] is None if absent else token(c[key]))
    require(type(c["expected_revision"]) is int and c["expected_revision"] >= 0)
    if action in SCOPES:
        require(
            p["scope_kind"] in ("scope", "task") and p["scope_id"] == c["target_id"]
        )
    if action == "send_message":
        require(p["intent"] in ("message", "steer"))
    if action == "handoff" or (action in SCOPES and p["scope_kind"] == "task"):
        require(re.fullmatch(r"task-[A-Za-z0-9][A-Za-z0-9._-]{0,95}", c["target_id"]))
    if action == "respond_approval":
        require(
            re.fullmatch(r"request-[A-Za-z0-9][A-Za-z0-9._-]{0,95}", p["request_id"])
        )
        choice_keys = p.keys() & {"custom_input", "option_index", "decision"}
        if "deny_reason" in p:
            require(len(choice_keys) <= 1)
            if (
                "custom_input" in p
                and p["deny_reason"].strip()
                and p["deny_reason"].strip() != p["custom_input"].strip()
            ):
                raise ValueError
        else:
            require(len(choice_keys) == 1)
        require(
            p["scope"] in ("once", "session")
            and re.fullmatch("[a-f0-9]{64}", p["option_digest"])
        )
    require(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", c["expires_at"]))
    datetime.fromisoformat(c["expires_at"])
    require(
        c["payload_digest"]
        == digest({k: v for k, v in c.items() if k != "payload_digest"})
    )
    return c


def response(status, body):
    if isinstance(body, str):
        body = error(status, body)[1]
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def authenticate(headers, configured_tokens):
    auth = headers.getlist("authorization")
    try:
        tokens = json.loads(
            os.environ.get("HUB_API_V2_TOKENS", configured_tokens),
            object_pairs_hook=unique,
        )
        match = len(auth) == 1 and re.fullmatch(
            r"Bearer ([A-Za-z0-9._~+/=-]+)", auth[0]
        )
        require(match and isinstance(tokens, dict))
        grant = None
        for secret, candidate in tokens.items():
            if hmac.compare_digest(secret.encode(), match[1].encode()):
                grant = candidate
        require(isinstance(grant, dict) and token(grant["actor"]))
        for key in ("allowed_scopes", "allowed_actions", "allowed_targets"):
            require(isinstance(grant[key], list) and all(token(v) for v in grant[key]))
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    return grant


async def handle(hub, request, configured_tokens):
    headers = request.headers
    grant = authenticate(headers, configured_tokens)
    if grant is None:
        return response(401, "unauthorized")
    try:
        require(
            not request.scope["query_string"]
            and len(set(headers.keys())) == len(headers)
        )
        require(0 <= int(headers.get("content-length", "0")) <= MAX_BODY_BYTES)
        raw = bytearray()
        async for chunk in request.stream():
            require(len(raw) + len(chunk) <= MAX_BODY_BYTES)
            raw.extend(chunk)
        cid = request.path_params.get("command_id")
        if request.method == "GET":
            require(not raw and (cid is None or token(cid)))
        else:
            c = validate(raw)
    except (ValueError, TypeError, KeyError, RecursionError):
        return response(400, "invalid")
    if request.method == "GET":
        return response(*await hub.db.v2_command("lookup", grant, cid))
    if c["actor"] != grant["actor"] or not permitted(
        grant, c["action"], c["target_id"]
    ):
        return response(403, "forbidden")
    # Disconnect must not release a lock between durable admission and its publication.
    return response(*await asyncio.shield(execute(hub, c, grant)))


def permitted(g, action, target, scopes=None):
    return (
        action in g["allowed_actions"]
        and target in g["allowed_targets"]
        and (scopes is None or bool(scopes) and set(scopes) <= set(g["allowed_scopes"]))
    )


def saved(db, g, cid):
    row = db.execute(
        "SELECT action,target_id,scopes,status_code,body,payload_digest FROM hub_v2_command_receipts WHERE actor=? AND command_id=?",
        (g["actor"], cid),
    ).fetchone()
    if row and not permitted(g, row[0], row[1], json.loads(row[2])):
        raise Denied
    return row


class Denied(Exception):
    pass


def pauses(db):
    return [
        dict(
            scope_kind=k,
            scope_id=i,
            paused=bool(p),
            scope_revision=r,
            updated_at=t,
            updated_by=a,
            reason=reason,
        )
        for k, i, p, r, t, a, reason in db.execute(
            "SELECT scope_kind,scope_id,paused,scope_revision,updated_at,actor,reason FROM hub_v2_dispatch_pauses ORDER BY scope_kind,scope_id"
        )
    ]


def lookup(db, g, cid):
    if cid is not None:
        try:
            row = saved(db, g, cid)
        except Denied:
            return error(403, "forbidden")
        return (200, json.loads(row[4])) if row else error(404, "unknown")
    if not SCOPES.intersection(g["allowed_actions"]):
        return error(403, "forbidden")
    items = []
    for item in pauses(db):
        target = item["scope_id"]
        scopes = (
            [target]
            if item["scope_kind"] == "scope"
            else (current(db, target) or {}).get("scope_refs", [])
        )
        if permitted(
            g,
            "pause_dispatch" if item["paused"] else "resume_dispatch",
            target,
            scopes,
        ):
            items.append(item)
    return 200, dict(schema_version=API_VERSION, pauses=items)


def record(db, c, scopes, revision, state, result, code=200):
    body = (
        dict(
            schema_version=API_VERSION,
            command_id=c["command_id"],
            target_id=c["target_id"],
            payload_digest=c["payload_digest"],
            target_revision=revision,
            state=state,
            result=result,
        )
        if code == 200
        else result
    )
    data = canonical(body).decode()
    at = stamp(now())
    db.execute(
        "INSERT OR REPLACE INTO hub_v2_command_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            c["actor"],
            c["command_id"],
            c["payload_digest"],
            c["target_id"],
            revision,
            code,
            state,
            data,
            at,
            c["action"],
            json.dumps(scopes),
        ),
    )
    seq = db.execute(
        "INSERT INTO hub_v2_command_events VALUES(NULL,?,?,?,?,?,?,?)",
        (c["actor"], c["command_id"], c["action"], c["target_id"], state, at, data),
    ).lastrowid
    db.execute(
        "INSERT INTO hub_v2_command_audit VALUES(?,?,?)",
        (seq, c["payload_digest"], code),
    )
    return code, body


def mismatch(field, expected, actual, reason=None):
    body = conflict("stale", field, expected, actual)
    if reason:
        body["reason"] = reason
    return body


def claim_answer(db, key, native_id, actor, result):
    return (
        db.execute(
            "INSERT OR IGNORE INTO hub_v2_answer_claims VALUES(?,?,?,?,?,?)",
            (*key, native_id, actor, canonical(result).decode()),
        ).rowcount
        == 1
    )


def answer_key(s, inter):
    return (
        s.session_id,
        s.session_instance,
        inter.setdefault("v2_request_id", native.uid("request")),
    )


def answer_result(rid, index, label, action):
    return dict(
        resolved_request_id=rid,
        chosen_option_index=index,
        chosen_label=label,
        requested_approval_action=action,
        approval_action=action,
        response_state="accepted",
        delivered=False,
    )


def finish_answer(db, key, result):
    db.execute(
        "UPDATE hub_v2_answer_claims SET result=? WHERE session_id=? AND instance=? AND request_id=?",
        (canonical(result).decode(), *key),
    )


def is_approving_action(action):
    return action not in ("deny", "deny_feedback", "custom")


def requires_principle(action):
    return True


def _principle_usable(text):
    from session_manager import principle_text_is_usable

    return principle_text_is_usable(text)


def _deny_reason_usable(text):
    from session_manager import deny_reason_is_usable

    return deny_reason_is_usable(text)


def _refusal_payload(refusal):
    code = getattr(refusal, "code", None) or "principle_required"
    return dict(
        error=code,
        code=code,
        reason_code=getattr(refusal, "reason_code", "") or "",
        detail=getattr(refusal, "detail", "") or "",
        message=getattr(refusal, "message", None) or str(refusal) or code,
    )


def _deny_reason_refusal_payload():
    from session_manager import deny_reason_refusal

    return _refusal_payload(deny_reason_refusal())


def _metadata_principle_refusal():
    return dict(
        error="principle_required",
        code="principle_required",
        reason_code="escalate",
        detail="",
        message=(
            "principle_required: 该审批请求要求附带有效的 approval_principle"
            "（说明放行或禁止的范围、原因与边界；「可以」「拒绝」「deny」等空话不算原则）。"
        ),
    )


def select_answer(p, inter):
    opts = native.options(inter)
    meta = inter.get("metadata") or {}
    if digest(opts) != p["option_digest"]:
        return 409, mismatch("option_digest", p["option_digest"], digest(opts))
    if "deny_reason" in p and str(inter.get("kind") or "approval_request") != "approval_request":
        return error(400, "invalid")
    i = p.get("option_index")
    deny_reason = str(p.get("deny_reason") or "").strip()
    if "custom_input" in p:
        if meta.get("custom_allowed") is not True:
            return error(403, "forbidden")
        label, action = p["custom_input"], "custom"
    elif "deny_reason" in p and "decision" not in p and "option_index" not in p:
        # Standalone deny_reason implies deny and does NOT require meta.custom_allowed == True,
        # because the Hub auto-delivers deny_reason after denying even without inline custom text.
        deny_matches = [idx for idx, o in enumerate(opts) if o["action"] == "deny_feedback"]
        if not deny_matches:
            deny_matches = [idx for idx, o in enumerate(opts) if o["action"] == "deny"]
        if deny_matches:
            i = deny_matches[0]
            label, action = opts[i]["label"], opts[i]["action"]
        else:
            i = None
            label, action = deny_reason or "deny", "deny_feedback"
    else:
        if "decision" in p:
            matches = [idx for idx, o in enumerate(opts) if o["action"] == p["decision"]]
            if len(matches) != 1:
                return error(400, "invalid")
            i = matches[0]
        if i >= len(opts) or not opts[i]["action"]:
            return error(400, "invalid")
        label, action = opts[i]["label"], opts[i]["action"]
        if deny_reason and is_approving_action(action):
            return error(400, "invalid")
    if action in ("persist", "always") or (
        action == "approve_session" and meta.get("codex_session_key") == "p"
    ):
        return error(403, "forbidden")
    if action in ("session", "approve_session", "allow_session") and (
        p["scope"] != "session" or meta.get("scope") == "once"
    ):
        return error(403, "forbidden")
    return 200, answer_result(p["request_id"], i, label, action)


def dispatch_context(db, ctx, sid=None):
    task = task_for(db, sid) if sid else None
    if task:
        return task["payload"]
    parent = (
        current(db, ctx["parent_task_id"])
        if ctx.get("parent_task_id")
        else task_for(db, ctx.get("parent_session_id"))
    )
    if parent:
        ctx["parent_task_id"] = parent["task_ref"]
        if ctx.get("scope_refs") is None:
            ctx["scope_refs"] = parent["scope_refs"]
    return ctx


def dispatch_scopes(ctx):
    keys = {("scope", p) for p in ctx.get("scope_refs") or []}
    keys.update(("task", ctx[k]) for k in ("task_id", "parent_task_id") if ctx.get(k))
    return keys


def begin(db, c, g, live):
    action, target, p = c["action"], c["target_id"], c["payload"]
    if action in SCOPES and p["scope_kind"] == "scope":
        event = None
        scopes = [target]
    else:
        event = (
            current(db, target)
            if action in SCOPES | {"handoff"}
            else task_for(db, target)
        )
        scopes = event["scope_refs"] if event else None
    if not permitted(g, action, target, scopes):
        return error(403, "forbidden")
    try:
        prior = saved(db, g, c["command_id"])
    except Denied:
        return error(403, "forbidden")
    if prior:
        if prior[5] != c["payload_digest"]:
            return 409, conflict(
                "key_reuse", "payload_digest", c["payload_digest"], prior[5]
            )
        return prior[3], json.loads(prior[4])
    if scopes is None or (event and event["payload"]["request_id"]):
        return error(404, "unknown")
    rev = event["revision"] if event else 0

    def fail(body):
        return record(db, c, scopes, rev, "conflict", body, 409)

    def stale(*args):
        return fail(mismatch(*args))

    if now() > datetime.fromisoformat(c["expires_at"]):
        return fail(error(409, "expired")[1])
    if action in SCOPES:
        kind = p["scope_kind"]
        row = db.execute(
            "SELECT scope_revision FROM hub_v2_dispatch_pauses WHERE scope_kind=? AND scope_id=?",
            (kind, target),
        ).fetchone()
        rev = row[0] if row else 0
        if rev != c["expected_revision"]:
            return stale("expected_revision", c["expected_revision"], rev)
        paused = action == "pause_dispatch"
        db.execute(
            "INSERT OR REPLACE INTO hub_v2_dispatch_pauses VALUES(?,?,?,?,?,?,?)",
            (kind, target, paused, rev + 1, stamp(now()), c["actor"], p.get("reason")),
        )
        running = sorted(
            {
                ctx["task_id"]
                for sid, raw in live.items()
                if (ctx := dispatch_context(db, raw, sid)).get("task_id")
                and (kind, target) in dispatch_scopes(ctx)
            }
        )
        return (
            *record(
                db,
                c,
                scopes,
                rev + 1,
                "succeeded",
                dict(
                    paused=paused,
                    scope_revision=rev + 1,
                    running_tasks=running,
                    uncovered_dispatchers=[],
                ),
            ),
            "scope",
        )
    task = event["payload"]
    if action == "handoff":
        rev = task["owner_revision"]
    if action == "cancel_queued" and live["state"] != "queued":
        return stale("state", "queued", live["state"], "already_dequeued")
    for instance in (
        task["session_instance"],
        live.get("instance") or task["session_instance"],
    ):
        if instance != c["session_instance"]:
            return stale("session_instance", c["session_instance"], instance)
    if action == "respond_approval":
        key = (target, instance, p["request_id"])
        winner = db.execute(
            "SELECT result FROM hub_v2_answer_claims WHERE session_id=? AND instance=? AND request_id=?",
            key,
        ).fetchone()
        if winner:
            return fail(
                dict(
                    schema_version=API_VERSION,
                    error="already_resolved",
                    winner=json.loads(winner[0]),
                )
            )
    if c["expected_turn"] is not None:
        for turn in (live.get("turn", task["turn_id"]), task["turn_id"]):
            if turn != c["expected_turn"]:
                return stale("expected_turn", c["expected_turn"], turn)
    if action in ("send_message", "interrupt_turn") and live.get("pending"):
        return stale(
            "pending_interaction", None, live["pending"], "pending_interaction"
        )
    if action == "cancel_queued":
        for ticket in (live["ticket"], task["queue_ticket"]):
            if p["queue_ticket"] != ticket:
                return stale(
                    "queue_ticket", p["queue_ticket"], ticket, "ticket_changed"
                )
    if rev != c["expected_revision"]:
        return stale("expected_revision", c["expected_revision"], rev)
    if action == "handoff":
        owner = p["owner_ref"]
        if task["state"] in native.BROKEN:
            if not p.get("takeover") or owner != c["actor"]:
                return error(403, "forbidden")
        elif p.get("takeover") or task["owner_ref"] != c["actor"]:
            return error(403, "forbidden")
        if owner == task["owner_ref"]:
            return error(400, "invalid")
        native.handoff(db, task, owner)
        return record(
            db,
            c,
            scopes,
            rev + 1,
            "succeeded",
            dict(
                owner_ref=owner,
                owner_revision=rev + 1,
            ),
        )
    state = live["state"]
    if action == "cancel_queued":
        if (
            task.get("dequeued")
            or task.get("underlying_state", task["state"]) != "queued"
        ):
            return stale(
                "state",
                "queued",
                "starting" if task.get("dequeued") else task["state"],
                "already_dequeued",
            )
        native.transition(db, target, "cancelled", reason="cancelled")
        return (
            *record(
                db,
                c,
                scopes,
                rev + 1,
                "succeeded",
                dict(queue_ticket=p["queue_ticket"], cancelled=True),
            ),
            "cancel",
        )
    if state in ("queued", "starting"):
        return stale("state", "running", state)
    if state == "ended" and not (action == "terminate_session" and live["recovering"]):
        if action == "terminate_session":
            return record(
                db, c, scopes, rev, "succeeded", dict(outcome="already_ended")
            )
        if action != "send_message":
            return stale("state", "running", state)
        if not p["allow_wake"]:
            return stale("allow_wake", False, True, "wake_required")
    if action == "interrupt_turn" and not live["dedicated"]:
        return fail(error(409, "unsupported_action")[1])
    choice = None
    if action == "respond_approval":
        inter = live["interaction"]
        if live["pending"] != p["request_id"]:
            return stale("request_id", p["request_id"], live["pending"])
        req = current(db, p["request_id"])
        if (
            not req
            or any(
                req["payload"].get(k) != task[k]
                for k in ("task_id", "session_instance", "turn_id")
            )
            or req["payload"]["state"] != "open"
            or req["payload"]["native_request_id"] != inter["request_id"]
        ):
            return stale("request_id", p["request_id"], None)
        status, choice = select_answer(p, inter)
        if status != 200:
            return fail(choice) if status == 409 else (status, choice)
        # B6: an approval of an incomplete / clipped / opaque command is refused BEFORE the durable
        # claim exists: the same rule respond_to_interaction enforces for agent entries (which checks
        # it BEFORE the principle guard so the typed `incomplete_command_cannot_approve` refusal wins
        # over `principle_required`), decided from the admission snapshot so no claim is left
        # behind and no key can be pressed.
        refusal = live.get("incomplete_refusal")
        if refusal:
            return 403, dict(schema_version=API_VERSION, **refusal)
        if (
            inter.get("kind", "approval_request") == "approval_request"
            and requires_principle(choice["approval_action"])
        ):
            principle_refusal = live.get("principle_refusal")
            if (
                not principle_refusal
                and (inter.get("metadata") or {}).get("principle_required")
                and not _principle_usable(p.get("approval_principle"))
            ):
                principle_refusal = _metadata_principle_refusal()
            if principle_refusal:
                return 403, dict(schema_version=API_VERSION, **principle_refusal)
        if (
            inter.get("kind", "approval_request") == "approval_request"
            and not is_approving_action(choice["approval_action"])
        ):
            deny_refusal = live.get("deny_reason_refusal")
            effective_reason = (
                (p.get("deny_reason") or "").strip()
                or (p.get("custom_input") or "").strip()
            )
            if not deny_refusal and not _deny_reason_usable(effective_reason):
                deny_refusal = _deny_reason_refusal_payload()
            if deny_refusal:
                return 403, dict(schema_version=API_VERSION, **deny_refusal)
        if live["answered"]:
            return stale("state", "open", "answered")
        claim_answer(db, key, inter["request_id"], c["actor"], choice)
    if action != "terminate_session":
        evidence_id = (
            live.get("native_turn")
            if action == "interrupt_turn"
            else p.get("request_id")
        )
        db.execute(
            "INSERT INTO hub_v2_command_pending VALUES(?,?,?,?,?,?,?)",
            (
                c["actor"],
                c["command_id"],
                target,
                instance,
                c["expected_turn"],
                action,
                evidence_id,
            ),
        )
    record(db, c, scopes, rev, "accepted", {})
    return None, scopes, choice


def finish(db, c, scopes, state, result):
    # Delayed evidence may arrive before the adapter returns its initial ACK.
    prior = db.execute(
        "SELECT state,body FROM hub_v2_command_receipts WHERE actor=? AND command_id=?",
        (c["actor"], c["command_id"]),
    ).fetchone()
    if prior[0] in ("succeeded", "failed"):
        return 200, json.loads(prior[1])
    if state not in ("accepted_async", "unknown_outcome"):
        db.execute(
            "DELETE FROM hub_v2_command_pending WHERE actor=? AND command_id=?",
            (c["actor"], c["command_id"]),
        )
    event = task_for(db, c["target_id"])
    if c["action"] == "respond_approval":
        key = (c["target_id"], c["session_instance"], c["payload"]["request_id"])
        # Keep the command receipt, but allow another answer after a refused write.
        if state == "conflict" or (
            state == "failed" and result.get("delivered") is False
        ):
            release_answer(db, key)
        elif result:
            finish_answer(db, key, result)
    if state == "conflict":
        return record(db, c, scopes, event["revision"], state, result, 409)
    if (
        event["revision"] == c["expected_revision"]
        and result.get("outcome") != "already_ended"
    ):
        event = append(
            db,
            dict(event["payload"], last_command_digest=c["payload_digest"]),
            c["actor"],
        )
    return record(db, c, scopes, event["revision"], state, result)


def evidence(db, action, key, ok=True):
    # Session-native identifiers never authorize another incarnation. Messages
    # carry the exact actor/command pair on their private writer submission.
    if action == "send_message":
        where = "p.actor=? AND p.command_id=?"
    else:
        where = "p.session_id=? AND p.instance=? AND p.evidence_id=?"
    rows = db.execute(
        f"""SELECT p.actor,p.command_id,p.session_id,p.turn_id,r.payload_digest,r.scopes,
                     r.target_revision,r.body FROM hub_v2_command_pending p
                     JOIN hub_v2_command_receipts r USING(actor,command_id)
                     WHERE p.action=? AND {where}""",
        (action, *key),
    ).fetchall()
    for actor, cid, sid, turn, signature, scopes, revision, body in rows:
        if action == "interrupt_turn":
            result = dict(interrupted_turn=turn)
        elif action == "send_message":
            result = dict(delivery_state="delivered" if ok else "undelivered")
        else:
            result = json.loads(body)["result"]
            if not result:
                continue
            result.update(response_state="delivered" if ok else "undelivered", delivered=ok)
        c = dict(
            action=action,
            actor=actor,
            command_id=cid,
            target_id=sid,
            payload_digest=signature,
        )
        db.execute(
            "DELETE FROM hub_v2_command_pending WHERE actor=? AND command_id=?",
            (actor, cid),
        )
        if json.loads(body)["state"] == "accepted":
            task = task_for(db, sid)
            if task["revision"] == revision:
                task = append(
                    db, dict(task["payload"], last_command_digest=signature), actor
                )
            revision = task["revision"]
        record(
            db,
            c,
            json.loads(scopes),
            revision,
            "succeeded" if ok else "failed",
            result,
        )


def confirm_answer(db, key):
    row = db.execute(
        "SELECT result FROM hub_v2_answer_claims WHERE session_id=? AND instance=? AND request_id=?",
        key,
    ).fetchone()
    if row:
        evidence(db, "respond_approval", key)
        finish_answer(
            db,
            key,
            dict(json.loads(row[0]), delivered=True, response_state="delivered"),
        )


def release_answer(db, key):
    db.execute(
        "DELETE FROM hub_v2_answer_claims WHERE session_id=? AND instance=? AND request_id=?",
        key,
    )


def session_for_task(db, task_id):
    event = current(db, task_id)
    return (
        event["payload"]["session_id"]
        if event and not event["payload"]["request_id"]
        else None
    )


def revision(db, sid):
    return (task_for(db, sid) or {}).get("revision", 0)


TRANSACTIONS = dict(
    revision=revision,
    session_for_task=session_for_task,
    evidence=evidence,
    confirm_answer=confirm_answer,
    release_answer=release_answer,
    begin=begin,
    finish=finish,
    lookup=lookup,
    pauses=pauses,
    context=dispatch_context,
    claim_answer=claim_answer,
    finish_answer=finish_answer,
)


def live_state(hub, sid):
    queued = hub.queued_launches.get(sid)
    starting = hub._launching_queued.get(sid)
    if queued or starting:
        item = queued or starting
        return dict(
            state="queued" if queued else "starting",
            instance=item.session_instance,
            ticket=native.context(item).get("queue_ticket"),
        )
    s = hub.sessions.get(sid)
    if not s:
        if sid in hub._starting_queued:
            return dict(state="starting")
        return dict(state="ended")
    inter = s.pending_interaction
    client = s._codex_daemon
    return dict(
        state="running" if s.is_process_alive() else "ended",
        instance=s.session_instance,
        turn=s.turn_id,
        native_turn=s.codex_active_turn_id,
        pending=(inter.get("v2_request_id") or inter["request_id"]) if inter else None,
        interaction={
            k: inter.get(k) for k in ("kind", "options", "metadata", "request_id")
        }
        if inter
        else None,
        answered=bool(inter and inter.get("metadata", {}).get("response_state")),
        dedicated=bool(
            s.engine == "codex"
            and client
            and client.connected
            and callable(getattr(client, "interrupt_turn", None))
            and s.codex_thread_id
            and s.codex_active_turn_id
            and (
                not s._codex_subscribed
                or s._native_turn_binding == (s.turn_id, s.codex_active_turn_id)
            )
            and s._codex_rollout_turn_id in (None, s.codex_active_turn_id)
        ),
    )


async def execute(hub, c, g):
    action, sid, p = c["action"], c["target_id"], c["payload"]
    if action in SCOPES | {"cancel_queued"}:
        async with hub._admission_lock:
            if action in SCOPES:
                live = {
                    s.session_id: native.context(s)
                    for s in hub.sessions.values()
                    if s.is_process_alive()
                }
                live.update(hub._starting_queued)
                live.update(
                    {k: native.context(v) for k, v in hub._launching_queued.items()}
                )
            else:
                live = live_state(hub, sid)
                hub._cancelling_queued.add(sid)
            try:
                result = await hub.db.v2_command("begin", c, g, live)
            finally:
                hub._cancelling_queued.discard(sid)
            if len(result) == 2:
                return result
            if result[2] == "scope":
                key = (p["scope_kind"], sid)
                if action == "pause_dispatch":
                    hub._paused_scopes.add(key)
                else:
                    hub._paused_scopes.discard(key)
            else:
                entry = hub._take_queued(sid)
        if action == "resume_dispatch":
            try:
                await hub._drain_queues()
            except Exception:
                logger.warning(
                    "Queue drain failed after committed dispatch resume", exc_info=True
                )
        elif action == "cancel_queued":
            await hub._finish_cancelled(entry, reason="cancelled", activity=None)
        return result[:2]
    if action == "handoff":
        target = await hub.db.v2_command("session_for_task", sid)
        if not target:
            return await hub.db.v2_command("begin", c, g, {})
        async with hub._resume_lock(target):
            return await hub.db.v2_command("begin", c, g, live_state(hub, target))
    # Cancelling the recovery is itself a side effect. When it owns the
    # lifecycle lock, authorize and durably admit first so a stale request,
    # unauthorized caller or replay cannot tear down a different launch.
    recovery = hub._recovery_tasks.get(sid)
    admission = None
    if recovery is not None and not recovery.done():
        admission = await admit_session(hub, c, g, recovering=True)
        result, session, _, _, _ = admission
        if result[0] is not None:
            return result
        if (
            hub.sessions.get(sid) is not session
            or hub._recovery_tasks.get(sid) is not recovery
        ):
            return await hub.db.v2_command(
                "finish",
                c,
                result[1],
                "conflict",
                mismatch("state", "recovering", live_state(hub, sid)["state"]),
            )
    await hub._cancel_doubao_recovery(sid)
    lock = hub._resume_lock(sid)
    try:
        # A spawn that suppresses cancellation must not strand this request.
        async with asyncio.timeout(5):
            await lock.acquire()
    except TimeoutError:
        return error(503, "unavailable")
    try:
        if admission is None:
            admission = await admit_session(hub, c, g)
        result, session, inter, binding, live = admission
        if result[0] is not None:
            return result
        _, scopes, choice = result
        if live["recovering"]:
            revision = await hub.db.v2_command("revision", sid)
            if revision != c["expected_revision"]:
                return await hub.db.v2_command(
                    "finish",
                    c,
                    scopes,
                    "conflict",
                    mismatch("expected_revision", c["expected_revision"], revision),
                )
        # The event loop owns registrations and turn changes. From this final
        # comparison through dispatch there is no yield to another claimant.
        fresh = live_state(hub, sid)
        if hub.sessions.get(sid) is not session or live.get("instance") != fresh.get(
            "instance"
        ):
            state, out = (
                "conflict",
                mismatch(
                    "session_instance", c["session_instance"], fresh.get("instance")
                ),
            )
        elif live.get("turn") != fresh.get("turn"):
            state, out = (
                "conflict",
                mismatch("expected_turn", c["expected_turn"], fresh.get("turn")),
            )
        elif (
            action != "terminate_session"
            and session
            and (
                session.pending_interaction is not inter
                or fresh.get("pending") != live.get("pending")
            )
        ):
            state, out = (
                "conflict",
                mismatch(
                    "pending_interaction",
                    live.get("pending"),
                    fresh.get("pending"),
                    "pending_interaction",
                ),
            )
        elif action == "interrupt_turn" and (
            binding != interrupt_binding(session) or not fresh["dedicated"]
        ):
            state, out = "conflict", mismatch("expected_turn", c["expected_turn"], None)
        elif live["state"] != fresh["state"]:
            state, out = "conflict", mismatch("state", live["state"], fresh["state"])
        elif action == "terminate_session" and fresh["state"] == "ended":
            state, out = "succeeded", dict(outcome="already_ended")
        else:
            try:
                state, out = await effect(
                    hub, c, session, inter, binding, choice, live["state"]
                )
            except Exception as exc:
                refusal = typed_approval_refusal(exc)
                if refusal is not None:
                    # B6: respond_to_interaction refused with a typed reason (incomplete command /
                    # missing principle). Nothing was written to the engine and finish("failed",
                    # delivered=False) releases the durable claim, so the refusal is recorded as a
                    # failed answer with its typed fields instead of a dangling unknown_outcome.
                    state = "failed"
                    out = refusal
                else:
                    state = "unknown_outcome"
                    out = (
                        dict(outcome=state)
                        if action == "terminate_session"
                        else {}
                    )
        return await hub.db.v2_command("finish", c, scopes, state, out)

    finally:
        lock.release()


async def admit_session(hub, c, g, *, recovering=False):
    action, sid, p = c["action"], c["target_id"], c["payload"]
    session = hub.sessions.get(sid)
    inter = session.pending_interaction if session else None
    binding = interrupt_binding(session)
    live = live_state(hub, sid)
    live["recovering"] = recovering
    if action == "respond_approval" and inter:
        status, selected = select_answer(p, inter)
        if status == 200:
            kind = str(inter.get("kind") or "approval_request")
            if kind == "approval_request" and requires_principle(
                selected["approval_action"]
            ):
                principle_refusal = hub._principle_refusal(
                    inter,
                    selected["approval_action"],
                    p.get("approval_principle"),
                    True,
                )
                if principle_refusal is not None:
                    live["principle_refusal"] = _refusal_payload(principle_refusal)
                elif (
                    isinstance(inter.get("metadata"), dict)
                    and inter["metadata"].get("principle_required")
                    and not _principle_usable(p.get("approval_principle"))
                ):
                    live["principle_refusal"] = _metadata_principle_refusal()
            # B6: the admission snapshot also carries the incomplete-command refusal, decided here
            # with the hub's own helpers so `begin` can reject before claiming the answer. The
            # effect path's respond_to_interaction(require_principle=True) guard stays as the last
            # line of defence (see typed_approval_refusal below).
            if kind == "approval_request" and is_approving_action(
                selected["approval_action"]
            ):
                meta = (
                    inter.get("metadata")
                    if isinstance(inter.get("metadata"), dict)
                    else {}
                )
                fields = list(hub._incomplete_approval_fields(inter, meta))
                if fields:
                    refusal = hub._incomplete_command_refusal(fields)
                    live["incomplete_refusal"] = dict(
                        error=refusal.code,
                        code=refusal.code,
                        reason_code=refusal.reason_code,
                        detail=refusal.detail,
                        message=refusal.message,
                    )
            if kind == "approval_request" and not is_approving_action(
                selected["approval_action"]
            ):
                effective_reason = (
                    (p.get("deny_reason") or "").strip()
                    or (p.get("custom_input") or "").strip()
                )
                if not _deny_reason_usable(effective_reason):
                    live["deny_reason_refusal"] = _deny_reason_refusal_payload()
    result = await hub.db.v2_command("begin", c, g, live)
    return result, session, inter, binding, live


def typed_approval_refusal(exc):
    """B6: the failed-result payload for an `ApprovalPrincipleRequired` raised while answering.

    `session_manager` imports this module at load time, so the exception class is imported lazily.
    Any other exception is not a typed refusal and keeps the unknown_outcome handling in execute().
    """
    from session_manager import ApprovalPrincipleRequired

    if not isinstance(exc, ApprovalPrincipleRequired):
        return None
    return dict(
        error=exc.code,
        code=exc.code,
        reason_code=exc.reason_code,
        detail=exc.detail,
        message=exc.message,
        delivered=False,
        response_state="undelivered",
    )


def interrupt_binding(s):
    return (s._codex_daemon, s.codex_thread_id, s.codex_active_turn_id) if s else None


async def effect(hub, c, s, inter, binding, choice, state):
    action, sid, p = c["action"], c["target_id"], c["payload"]
    if action == "interrupt_turn":
        client, thread, turn = binding
        s._interrupting_turn = turn
        ack = await client.interrupt_turn(thread, turn_id=turn)
        if (
            ack.get("state") == "stopped"
            and ack.get("thread_id") == thread
            and ack.get("turn_id") == turn
        ):
            return "succeeded", dict(interrupted_turn=c["expected_turn"])
        return "accepted_async", {}
    if action == "terminate_session":
        result = await hub._close_session(sid, "hub_v2", bound_session=s)
        if (
            result.get("was_alive")
            and result.get("status") == "terminated"
            and not s.is_process_alive()
        ):
            return "succeeded", dict(outcome="terminated")
        return "unknown_outcome", dict(outcome="unknown_outcome")
    if action == "send_message":
        result = await hub.deliver_conditional_message(
            sid,
            p["text"],
            state == "ended",
            c["expected_turn"],
            (c["actor"], c["command_id"]),
        )
        if result.get("injection") == "pending" or result.get("delivered") is None:
            return "accepted_async", dict(delivery_state="accepted")
        if result.get("delivered") and result.get("injection") != "none":
            return "succeeded", dict(delivery_state="delivered")
        return "failed", dict(delivery_state="undelivered")
    idx = choice["chosen_option_index"]
    writer = AnswerWriter(hub, s, inter)
    marker = answer_writer.set(writer)
    try:
        answer = await hub.respond_to_interaction(
            sid,
            request_id=inter["request_id"],
            option_index=idx + 1 if idx is not None else None,
            custom_input=p.get("custom_input"),
            deny_reason=p.get("deny_reason"),
            approval_principle=p.get("approval_principle"),
            require_principle=requires_principle(choice["approval_action"]),
            conditional_binding=(
                s.session_instance,
                s.turn_id,
                p["request_id"],
                p["option_digest"],
                p["scope"],
            ),
        )
    except WriteRefused:
        if writer.written:
            return "unknown_outcome", {}
        return "failed", dict(choice, response_state="undelivered")
    finally:
        answer_writer.reset(marker)
    actual = answer.get("approval_action")
    if idx is not None and answer.get("chosen_option_index"):
        choice.update(
            chosen_option_index=answer["chosen_option_index"] - 1,
            chosen_label=answer["chosen_label"],
        )
    if actual and actual != answer.get("requested_approval_action", actual):
        choice["approval_action"] = actual
    if answer.get("deny_reason_delivery"):
        choice["deny_reason_delivery"] = answer["deny_reason_delivery"]
    delivered = answer.get("delivered") is True and answer.get(
        "response_state"
    ) not in ("unconfirmed", "unknown", "sending")
    pending = answer.get("response_state") in (
        "accepted",
        "unconfirmed",
        "unknown",
        "sending",
    )
    choice.update(
        delivered=delivered,
        response_state="delivered"
        if delivered
        else "accepted"
        if pending
        else "undelivered",
    )
    return (
        "succeeded" if delivered else "accepted_async" if pending else "failed"
    ), choice
