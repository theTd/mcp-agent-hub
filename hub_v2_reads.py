"""Stateless authenticated positions over immutable event images."""

import base64
import hmac
import json
import re
import time

from hub_v2_schema import API_VERSION, canonical
from hub_v2_store import current, normalized


def error(status, code):
    return status, dict(schema_version=API_VERSION, error=code)


def encode(secret, position):
    raw = canonical(position)
    return base64.urlsafe_b64encode(hmac.digest(secret, raw, "sha256") + raw).decode()


def decode(secret, cursor):
    data = base64.b64decode(cursor, altchars=b"-_", validate=True)
    if base64.urlsafe_b64encode(data).decode() != cursor:
        raise ValueError
    raw = data[32:]
    if not hmac.compare_digest(data[:32], hmac.digest(secret, raw, "sha256")):
        raise ValueError
    return json.loads(raw)


def read(conn, route, query, subject, object_id=None, scopes=None):
    permitted = None if scopes is None else set(scopes)

    def visible(event):
        return permitted is None or (
            bool(event["scope_refs"]) and permitted.issuperset(event["scope_refs"])
        )

    conn.execute("PRAGMA query_only=ON")
    conn.execute("BEGIN")
    changes = route == "changes"
    allowed = {"limit", "cursor"}
    if changes:
        allowed.update(("after_seq", "source_instance"))
    if query.keys() - allowed:
        return error(400, "invalid")
    limit = query.get("limit", "100")
    if not re.fullmatch("[0-9]{1,3}", limit) or not 1 <= int(limit) <= 200:
        return error(400, "invalid")
    limit = int(limit)
    instance, secret, high, low = conn.execute(
        "SELECT instance,secret,watermark,coverage_start FROM hub_v2_source"
    ).fetchone()
    page = dict(
        schema_version=API_VERSION,
        source="hub",
        source_instance=instance,
        watermark_seq=high,
        coverage_start_seq=low,
        truncated=False,
        has_more=False,
        next_cursor=None,
    )
    if route == "objects":
        if query:
            return error(400, "invalid")
        event = current(conn, object_id)
        if not event or not visible(event):
            return error(404, "unknown")
        return 200, dict(page, object=normalized(event))

    after = None
    if changes:
        after = query.get("after_seq", "")
        requested = query.get("source_instance", "")
        if (
            not re.fullmatch("-?[0-9]{1,16}", after)
            or abs(int(after)) >= 2**53
            or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", requested)
        ):
            return error(400, "invalid")
        after = int(after)
        if requested != instance or not low - 1 <= after <= high:
            return 409, dict(page, truncated=True, events=[])

    binding = [
        route,
        object_id,
        instance,
        low,
        subject,
        sorted(permitted) if permitted is not None else None,
        after,
        limit,
    ]
    expires = int(time.time()) + 900
    last = after if changes else ""
    if "cursor" in query:
        try:
            bound, high, last, expires = decode(secret, query["cursor"])
            if (
                bound != binding
                or time.time() >= expires
                or high > page["watermark_seq"]
            ):
                raise ValueError
        except ValueError:
            return error(410, "resync_required")
        page["watermark_seq"] = high

    # Validate continuity before filtering. Invisible rows still advance the
    # global sequence, but never consume a slot on a caller's page.
    if changes:
        rows = conn.execute(
            "SELECT event FROM hub_v2_events WHERE seq>? AND seq<=? ORDER BY seq",
            (last, high),
        )
    else:
        rows = conn.execute(
            """SELECT event FROM hub_v2_objects o JOIN hub_v2_events e
                ON e.seq=(SELECT max(seq) FROM hub_v2_events
                          WHERE object_id=o.object_id AND seq<=?)
                WHERE o.object_id>? ORDER BY o.object_id""",
            (high, last),
        )
    events = []
    position = last
    for row in rows:
        event = json.loads(row[0])
        if changes:
            position += 1
            if event["source_seq"] != position:
                return 409, dict(page, truncated=True, events=[])
        if visible(event):
            events.append(event)
            if len(events) > limit:
                break
    else:
        if changes and position != high:
            return 409, dict(page, truncated=True, events=[])
    if changes:
        page["events"] = events[:limit]
    else:
        page["objects"] = [normalized(e) for e in events[:limit]]
    if len(events) > limit:
        last = events[limit - 1]["source_seq" if changes else "object_id"]
        page.update(
            has_more=True, next_cursor=encode(secret, [binding, high, last, expires])
        )
    return 200, page
