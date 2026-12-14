"""SQLite schema and atomic event publication for external observers."""

import json
from datetime import datetime, timezone

from hub_v2_schema import API_VERSION, canonical, uid


def initialize(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS hub_v2_source(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            instance TEXT NOT NULL, secret BLOB NOT NULL, watermark INTEGER NOT NULL,
            coverage_start INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS hub_v2_events(
            seq INTEGER PRIMARY KEY, object_id TEXT NOT NULL, event TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS hub_v2_history ON hub_v2_events(object_id,seq DESC);
        CREATE TABLE IF NOT EXISTS hub_v2_objects(
            object_id TEXT PRIMARY KEY, seq INTEGER NOT NULL, session_id TEXT NOT NULL,
            kind TEXT NOT NULL, state TEXT NOT NULL, task_id TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS hub_v2_session ON hub_v2_objects(session_id,kind,seq);
        CREATE INDEX IF NOT EXISTS hub_v2_open ON hub_v2_objects(task_id,kind,state);
        CREATE TABLE IF NOT EXISTS hub_v2_command_receipts(
            actor TEXT, command_id TEXT, payload_digest TEXT, target_id TEXT,
            target_revision INTEGER, status_code INTEGER, state TEXT, body TEXT,
            recorded_at TEXT, action TEXT, scopes TEXT, PRIMARY KEY(actor,command_id));
        CREATE TABLE IF NOT EXISTS hub_v2_dispatch_pauses(
            scope_kind TEXT, scope_id TEXT, paused INTEGER, scope_revision INTEGER,
            updated_at TEXT, actor TEXT, reason TEXT, PRIMARY KEY(scope_kind,scope_id));
        CREATE TABLE IF NOT EXISTS hub_v2_command_events(
            seq INTEGER PRIMARY KEY, actor TEXT, command_id TEXT, action TEXT,
            target_id TEXT, state TEXT, recorded_at TEXT, body TEXT);
        CREATE TABLE IF NOT EXISTS hub_v2_command_audit(
            event_seq INTEGER PRIMARY KEY, payload_digest TEXT, status_code INTEGER);
        CREATE TABLE IF NOT EXISTS hub_v2_command_pending(
            actor TEXT, command_id TEXT, session_id TEXT, instance TEXT, turn_id TEXT,
            action TEXT, evidence_id TEXT, PRIMARY KEY(actor, command_id));
        CREATE INDEX IF NOT EXISTS hub_v2_evidence ON hub_v2_command_pending(session_id,instance,action,evidence_id);
        CREATE TABLE IF NOT EXISTS hub_v2_answer_claims(
            session_id TEXT, instance TEXT, request_id TEXT, native_id TEXT,
            actor TEXT, result TEXT, PRIMARY KEY(session_id,instance,request_id));
    """)
    conn.execute(
        "INSERT OR IGNORE INTO hub_v2_source VALUES(1,?,randomblob(32),0,1)",
        (uid("hub"),),
    )


def current(conn, key):
    row = conn.execute(
        """SELECT event FROM hub_v2_objects JOIN hub_v2_events USING(seq)
                          WHERE hub_v2_objects.object_id=?""",
        (key,),
    ).fetchone()
    return json.loads(row[0]) if row else None


def task_for(conn, sid):
    row = conn.execute(
        """SELECT object_id FROM hub_v2_objects WHERE session_id=? AND kind='task'
                          ORDER BY seq DESC LIMIT 1""",
        (sid,),
    ).fetchone()
    return current(conn, row[0]) if row else None


def append(conn, payload, actor=None):
    """Called under BEGIN IMMEDIATE. A rollback also rolls back sequence allocation."""
    kind = "request" if payload["request_id"] else "task"
    key = payload[kind + "_id"]
    previous = current(conn, key)
    if previous and previous["payload"] == payload:
        return previous
    instance, watermark = conn.execute(
        "SELECT instance,watermark FROM hub_v2_source"
    ).fetchone()
    seq = watermark + 1
    event = dict(
        schema_version=API_VERSION,
        source="hub",
        source_instance=instance,
        source_seq=seq,
        object_id=key,
        revision=previous["revision"] + 1 if previous else 1,
        type=kind + "." + payload["state"],
        event_id=uid("event"),
        occurred_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        scope_refs=payload["scope_refs"],
        owner_ref=payload["owner_ref"],
        actor_ref=actor,
        task_ref=payload["task_id"],
        evidence_ref=None,
        payload=payload,
    )
    conn.execute(
        "INSERT INTO hub_v2_events VALUES(?,?,?)",
        (seq, key, canonical(event).decode()),
    )
    conn.execute(
        """INSERT INTO hub_v2_objects VALUES(?,?,?,?,?,?)
                    ON CONFLICT(object_id) DO UPDATE SET seq=excluded.seq,state=excluded.state""",
        (key, seq, payload["session_id"], kind, payload["state"], payload["task_id"]),
    )
    conn.execute("UPDATE hub_v2_source SET watermark=?", (seq,))
    return event


def normalized(event):
    obj = event.copy()
    obj.pop("event_id")
    obj.pop("actor_ref")
    obj["kind"], obj["state"] = obj.pop("type").split(".", 1)
    obj["responder_ref"] = obj["payload"].get("responder_ref")
    return obj
