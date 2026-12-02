"""Replay recorded approvals through the legacy gate and the layered gate, and report the gap.

Read-only: both databases are opened with SQLite's ``mode=ro`` URI, so this command can run against
the live hub's data folder while the hub is working, and it never writes, migrates or vacuums a file.

    python tools/approval_replay.py                     # the hub's own data folder
    python tools/approval_replay.py --data-dir <folder> # a copy of another hub's data
    python tools/approval_replay.py --csv out.csv       # also write one row per replayed approval

What it answers:
  * the recorded funnel - split by who answered: the reviewer's own rows (`actor=approval_reviewer`)
    and the parent's rows (`actor=parent`) are two different populations and are never mixed; the
    reviewer's rows are then split by the gate that decided them (stage "legacy" or L0-L5);
  * the replay funnel - the same subjects pushed through ``check_request`` twice, once with
    ``gate_mode="legacy"`` and once with ``gate_mode="layered"``, so the two channels are compared
    on identical input rather than on two different periods;
  * the gap - where the layered gate asks more (or less) than legacy did, attributed to the one
    fact that caused it: missing evidence (E0-E2 where E3 is needed for a key), a target outside
    cwd/extra_roots, a sandbox bypass with no parent principle, an L0 red line, or a prompt the
    gate refuses on shape alone.

How a row is rebuilt (two sources, in this order):
  * ``approval_reviews.subject_json`` - the bounded subject snapshot, when the row has one;
  * otherwise the live ``wait_inbox.db`` / ``wait_inbox_events`` row for the same
    (request_id, session_id), whose ``payload.interaction`` is the request as the hub registered it.
    The session's real ``cwd`` and ``profile_snapshot.extra_roots`` come from ``hub_state.db``
    ``sessions``, and the hub's own data folder is passed as a forbidden root, exactly as the hub
    gates with it.

Honest limits, printed with the report:
  * a row whose request cannot be rebuilt from either source is counted as skipped, by engine and
    reason, never guessed; the replayable number is what it is, not what would look good;
  * quota, repeated-hash loops, the stable-screen check, model latency and backend failures are
    pipeline facts, not gate facts: the replay classifies the gate only. The recorded funnel still
    reports what really happened.
Standard library only.
"""
from __future__ import annotations

import argparse
import copy
import csv
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

TOOLS_DIR = Path(__file__).resolve().parent
HUB_ROOT = TOOLS_DIR.parent
if str(HUB_ROOT) not in sys.path:
    # The gate lives in the hub, not in a installable package: this script is shipped beside it.
    sys.path.insert(0, str(HUB_ROOT))

from approval_review_policy import check_request  # noqa: E402  (after sys.path)
from approval_subject import subject_from_interaction  # noqa: E402

STATE_DB = "hub_state.db"
INBOX_DB = "wait_inbox.db"
# A v1 refusal that suggested a deny rather than asking a person. v1 had no auto lane: whatever the
# grammar did not refuse went to the model, which is why "legacy" below means "model judged it".
LEGACY_DENY_REASONS = ("prompt_injection", "high_risk", "protected_path")
# Reasons that only a refusal produces (the parent's own "no" is not a gate).
REFUSAL_REASONS = ("approval_denied", "denied_by_principle", "parent_denied")
BUCKET_LABELS = {
    "l0_red_line": "L0 红线（注入 / 高危 / 受保护路径）",
    "evidence_insufficient": "证据不足（E0/E1/E2，自动需要 E3）",
    "path_boundary": "路径越界（cwd / extra_roots 之外）",
    "sandbox_bypass_no_principle": "sandbox bypass 无父级原则",
    "no_principle": "无可用原则（重复或同类请求）",
    "special_prompt": "特殊提示（读取 / 非命令，门禁拒绝按形状判断）",
    "structure": "结构不清（无法归一为 subject）",
    "other": "其他",
}


def connect_readonly(path: Path) -> Optional[sqlite3.Connection]:
    """Open one database read-only; None when it does not exist (a hub that never ran here)."""
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def read_review_rows(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    if not table_exists(conn, "approval_reviews"):
        return []
    return [dict(row) for row in conn.execute("SELECT * FROM approval_reviews ORDER BY created_at")]


def inbox_counts(path: Path) -> Dict[str, Any]:
    """How many asks the inbox ever carried, keyed by event type (a missing inbox reads as empty)."""
    conn = connect_readonly(path)
    if conn is None:
        return {"available": False, "events": {}}
    try:
        if not table_exists(conn, "wait_inbox_events"):
            return {"available": False, "events": {}}
        rows = conn.execute(
            "SELECT event_type, COUNT(*) AS n FROM wait_inbox_events GROUP BY event_type"
        ).fetchall()
        return {"available": True, "events": {row["event_type"]: int(row["n"]) for row in rows}}
    finally:
        conn.close()


def read_inbox_interactions(path: Path) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Every registered approval ask, keyed by (request_id, session_id).

    The inbox payload carries the `interaction` the hub published to the parent, metadata and all;
    that is the original request, so it is the most faithful reconstruction available after the
    review row was written without a subject snapshot.
    """
    conn = connect_readonly(path)
    if conn is None:
        return {}
    try:
        if not table_exists(conn, "wait_inbox_events"):
            return {}
        rows = conn.execute(
            "SELECT request_id, payload_json FROM wait_inbox_events "
            "WHERE event_type='approval_request' ORDER BY id"
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    index: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in rows:
        payload = _json(row["payload_json"], {})
        if not isinstance(payload, dict):
            continue
        interaction = payload.get("interaction")
        if not isinstance(interaction, dict):
            continue
        request_id = str(row["request_id"] or interaction.get("request_id") or "")
        session_id = str(payload.get("session_id") or interaction.get("session_id") or "")
        if not request_id or not session_id:
            continue
        # Later events for the same request replace earlier ones: the last publication is the
        # request as the parent finally saw it.
        index[(request_id, session_id)] = interaction
    return index


def read_session_context(conn: Optional[sqlite3.Connection]) -> Dict[str, Dict[str, Any]]:
    """Each session's real cwd and extra_roots, from its stored profile snapshot."""
    if conn is None or not table_exists(conn, "sessions"):
        return {}
    context: Dict[str, Dict[str, Any]] = {}
    for row in conn.execute("SELECT session_id, cwd, profile_snapshot FROM sessions"):
        snapshot = _json(row["profile_snapshot"], {})
        roots = []
        if isinstance(snapshot, dict):
            raw_roots = snapshot.get("extra_roots")
            if isinstance(raw_roots, list):
                roots = [str(item) for item in raw_roots if str(item or "").strip()]
        context[str(row["session_id"])] = {"cwd": str(row["cwd"] or ""), "extra_roots": roots}
    return context


def _json(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def legacy_lane(gate) -> str:
    """v1's pipeline as a lane: a refusal (deny suggestion or a person), else the model judged."""
    if gate.reason in LEGACY_DENY_REASONS:
        return "deny_suggest"
    if gate.reason:
        return "parent"
    return "model"


def channel_of(row: Dict[str, Any]) -> str:
    """Which gate wrote this row: only an explicit L0-L5 stage is the layered gate.

    Rows from before the layered gate stored no stage at all (NULL), and the rollback wrote
    "legacy": both are the v1 gate and belong in the legacy channel, not in a bucket of their own.
    """
    stage = str(row.get("gate_stage") or "").strip()
    return "layered" if stage[:1].upper() == "L" and stage[1:2].isdigit() else "legacy"


def actor_of(row: Dict[str, Any]) -> str:
    """`approval_reviewer`, `parent`, or `unknown` for a row that predates the actor column."""
    actor = str(row.get("actor") or "").strip()
    return actor or "unknown"


def _interaction_from_subject(row: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    """(interaction, state) rebuilt from the stored subject snapshot only."""
    subject = _json(row.get("subject_json"), {})
    if not isinstance(subject, dict) or not subject:
        return None, "skipped:no_subject"
    kind = str(subject.get("kind") or "")
    engine = str(subject.get("engine") or "").strip()
    if kind in ("", "other") or not engine:
        return None, "skipped:other"
    cwd = str(subject.get("cwd") or "")
    content = subject.get("content") if isinstance(subject.get("content"), dict) else {}
    targets = subject.get("targets") if isinstance(subject.get("targets"), list) else []
    path = ""
    for target in targets:
        if isinstance(target, dict) and str(target.get("kind") or "") == "path":
            path = str(target.get("value") or "")
            break
    meta: Dict[str, Any] = {
        "command_source": str(subject.get("source") or "transcript"),
        "command_truncated": False,
        "command_has_controls": False,
        # Every approval the gate ever saw offered an approve-once option (that is what an
        # approval prompt is); the subject snapshot does not keep the labels, so the one option
        # each engine always draws is restored rather than guessed from the row's verdict.
        "option_actions": ["approve_once", "deny"],
        # A request id is not stored with the subject, but every gate check that wants one only
        # compares it with itself: this sentinel says "rebuilt row", never "the original call".
        "call_id": f"replay:{row.get('review_id') or 'row'}",
        # The tool name is part of the subject, and the gate checks it against the engine's shell
        # tools: without it the prompt cannot be recognised at all, so such a row is skipped.
        "tool": str(subject.get("tool") or "").strip(),
    }
    # A prompt reaches the gate only when the engine's own shape key says it is the prompt the
    # reviewer answers; those keys describe the prompt, not its content, so they are restored from
    # the engine whose row this is. The subject snapshot does not keep the engine's own reason or
    # annotations, so none is invented here: a prompt that needed one is skipped instead.
    if engine == "omp":
        meta.update({"omp_prompt": "tool", "screen_matched": True})
    elif engine == "doubao":
        meta["doubao_prompt"] = "approval"
    elif engine == "agy":
        meta["approval_prompt_kind"] = {
            "file_read": "file_access", "file_write": "file_write", "file_edit": "file_edit",
            "file_delete": "file_delete", "mcp_call": "mcp_tool",
        }.get(kind, "command")
        if kind in ("file_write", "file_edit", "file_delete"):
            # The snapshot never stored the engine's reason; without it the gate cannot tell this
            # prompt from agy's own two-step flow, so the row is not replayed rather than guessed.
            return None, "skipped:no_reason"
    elif engine in ("claude", "codex", "kimi"):
        return None, "skipped:needs_native_record"
    approximate = False
    if kind == "exec":
        text = str(content.get("raw") or "").strip()
        if not text:
            return None, "skipped:no_command"
        if not meta["tool"]:
            # Every command prompt names the shell tool it belongs to; a row that lost it cannot
            # be told from a prompt the gate refuses on shape, so it is not replayed.
            return None, "skipped:no_tool"
        meta["command"] = text
        approximate = text.endswith("…") or len(text) >= 640
        meta["command_truncated"] = bool(approximate)
        if engine == "omp":
            # omp binds a box to its transcript call; the row says which it was, and a cut copy
            # proves no binding at all.
            meta["screen_matched"] = meta["command_source"] == "transcript" and not approximate
    elif kind in ("file_read", "file_write", "file_edit", "file_delete"):
        if not path:
            return None, "skipped:no_path"
        meta.update({
            "target_path": path, "screen_path": path, "tool_input_json": {"Path": path},
            "call_id": "replay", "tool": str(subject.get("tool") or ""),
        })
        approximate = True  # the prompt's own screen text is not stored
    elif kind == "mcp_call":
        server = str(content.get("mcp_server") or "")
        tool = str(content.get("mcp_tool") or "")
        meta.update({
            "mcp_server": server, "mcp_tool": tool, "call_id": "replay",
            "tool": f"mcp__{server}__{tool}" if server and tool else str(subject.get("tool") or ""),
            "tool_input_json": {"Arguments": content.get("arguments_preview") or ""},
        })
        # The annotations themselves were not kept, and inventing readOnlyHint would be exactly
        # the claim that authorizes an auto press: no annotation, no hint-driven lane.
        approximate = True
    elif kind == "eval":
        code = str(content.get("code_preview") or content.get("preview") or "").strip()
        if not code:
            return None, "skipped:no_code"
        meta.update({
            "tool": "eval", "call_id": "replay",
            "tool_input_json": {"code": code},
        })
        approximate = code.endswith("…")
    else:
        return None, f"skipped:{kind}"
    interaction = {
        "kind": "approval_request",
        "request_id": meta["call_id"],
        "engine": engine,
        "title": "replay",
        "prompt": "",
        "options": ["Approve once", "Deny"],
        "source": str(subject.get("source") or "transcript"),
        "metadata": meta,
    }
    return interaction, ("approximate" if approximate else "replayed")


def reconstruct(row: Dict[str, Any],
                inbox_interaction: Optional[Dict[str, Any]] = None) -> Tuple[Optional[Dict[str, Any]], str]:
    """`(interaction, state)` rebuilt from the inbox record first, else from the subject snapshot.

    state is `replayed` / `approximate`, `inbox:<reason>`-free `skipped:<why>` when nothing usable
    was stored. An inbox interaction is the original registered request, so it is replayed as it
    was (a copy, never the parsed original) with no approximation involved.
    """
    if isinstance(inbox_interaction, dict) and inbox_interaction:
        interaction = copy.deepcopy(inbox_interaction)
        interaction.setdefault("kind", "approval_request")
        interaction.setdefault("options", ["Approve once", "Deny"])
        metadata = interaction.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
            interaction["metadata"] = metadata
        metadata.setdefault("option_actions", ["approve_once", "deny"])
        return interaction, "replayed:inbox"
    return _interaction_from_subject(row)


def replay(interaction: Dict[str, Any], engine: str, cwd: str, extra_roots=(),
           forbidden=()):
    """Both gates on one reconstructed interaction; a gate that cannot be built yields None."""
    clipped = lambda text: str(text or "").endswith("…")  # noqa: E731 - shared by both calls
    try:
        legacy = check_request(engine, interaction, cwd, list(extra_roots), list(forbidden),
                               clipped, gate_mode="legacy")
        layered = check_request(engine, interaction, cwd, list(extra_roots), list(forbidden),
                                clipped, gate_mode="layered")
    except (ValueError, TypeError, RuntimeError, OSError):
        return None, None
    return legacy, layered


def gap_bucket(legacy, layered) -> str:
    """The one fact that made the layered gate stricter than legacy for this request."""
    tags = tuple(layered.risk_tags or ())
    reason = str(layered.reason or "")
    stage = str(layered.stage or "")
    evidence = str(layered.evidence_level or "E0")
    if reason in LEGACY_DENY_REASONS:
        return "l0_red_line"
    if "sandbox_bypass" in tags:
        return "sandbox_bypass_no_principle"
    if reason == "path_boundary" or "outside_roots" in tags:
        return "path_boundary"
    if reason == "special_prompt":
        return "special_prompt"
    if reason == "subject_unknown":
        return "structure"
    if reason == "insufficient_evidence" or "missing_approve_once" in reason:
        return "evidence_insufficient"
    if stage == "L4":
        return "no_principle"
    if stage in ("L1", "L2") and evidence in ("E0", "E1", "E2"):
        return "evidence_insufficient"
    return "other"


def recorded_lane(row: Dict[str, Any]) -> str:
    """Where the recorded approval actually went (auto, model, parent, deny)."""
    decision = str(row.get("decision") or "")
    reason = str(row.get("reason_code") or "")
    if decision in ("deny", "deny_feedback") or reason in REFUSAL_REASONS:
        return "deny_suggest"
    lane = str(row.get("lane") or "").strip()
    if lane in ("auto", "model", "parent", "deny_suggest"):
        return "auto" if lane == "auto" else ("deny_suggest" if lane == "deny_suggest" else lane)
    # A row written before lanes were recorded: the decision, the actor and the reason are all it
    # still says. `escalate` is not a lane of its own - it is a request that ended with the parent.
    if reason in LEGACY_DENY_REASONS:
        return "deny_suggest"
    if decision in ("approve_once", "approve_session"):
        return "model" if actor_of(row) == "approval_reviewer" else "parent"
    return "parent"


class Funnel:
    """Counts of the four outcomes, per channel."""

    KEYS = ("auto", "model", "parent", "deny_suggest")

    def __init__(self):
        self.counts = Counter()
        self.reasons = Counter()

    def add(self, lane: str, reason: str = "") -> None:
        self.counts[lane if lane in self.KEYS else "parent"] += 1
        if reason:
            self.reasons[reason] += 1

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def line(self) -> str:
        return " / ".join(f"{key} {self.counts.get(key, 0)}" for key in self.KEYS)


def _fmt_time(value: Any) -> str:
    try:
        return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return "?"


def _engine_of(row: Dict[str, Any], interaction: Optional[Dict[str, Any]], subject: Dict[str, Any]) -> str:
    if isinstance(interaction, dict) and interaction.get("engine"):
        return str(interaction.get("engine"))
    if isinstance(subject, dict) and subject.get("engine"):
        return str(subject.get("engine"))
    # Session ids are prefixed by the engine the hub launched: `agy-1a2b3c`, `doubao-...`.
    return str(row.get("session_id") or "").split("-", 1)[0]


def run(data_dir: Path, since_days: Optional[float], limit: Optional[int]) -> Dict[str, Any]:
    db_path = data_dir / STATE_DB
    inbox_path = data_dir / INBOX_DB
    conn = connect_readonly(db_path)
    if conn is None:
        raise SystemExit(f"没有找到 {db_path}（用 --data-dir 指向 hub 的数据目录）")
    try:
        rows = read_review_rows(conn)
        sessions = read_session_context(conn)
    finally:
        conn.close()
    interactions = read_inbox_interactions(inbox_path)
    cutoff = None
    if since_days:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=float(since_days))).timestamp()
    if cutoff is not None:
        rows = [row for row in rows if float(row.get("created_at") or 0) >= cutoff]
    if limit:
        rows = rows[-int(limit):]

    parent_rows = [row for row in rows if actor_of(row) == "parent"]
    reviewer_rows = [row for row in rows if actor_of(row) != "parent"]
    recorded: Dict[str, Funnel] = {}
    parent_outcomes = Counter()
    replay_channels: Dict[str, Funnel] = {"legacy": Funnel(), "layered": Funnel()}
    buckets = Counter()
    states = Counter()
    sources = Counter()
    unrebuilt = Counter()
    records: List[Dict[str, Any]] = []
    forbidden = (str(data_dir),)
    for row in reviewer_rows:
        channel = channel_of(row)
        funnel = recorded.setdefault(channel, Funnel())
        funnel.add(recorded_lane(row), str(row.get("reason_code") or ""))
    for row in parent_rows:
        parent_outcomes[recorded_lane(row)] += 1
        records.append({**_csv_row(row), "replay": "skipped", "detail": "parent_row"})

    for row in reviewer_rows:
        inbox_key = (str(row.get("request_id") or ""), str(row.get("session_id") or ""))
        inbox_interaction = interactions.get(inbox_key)
        subject = _json(row.get("subject_json"), {})
        interaction, state = reconstruct(row, inbox_interaction)
        if interaction is None:
            states["skipped"] += 1
            sources["none"] += 1
            unrebuilt[f"{_engine_of(row, None, subject if isinstance(subject, dict) else {})}"
                      f"/{state.split(':', 1)[-1]}"] += 1
            records.append({**_csv_row(row), "replay": "skipped", "detail": state})
            continue
        sources["inbox" if state.endswith(":inbox") else "subject_json"] += 1
        states["replayed:inbox" if state.endswith(":inbox") else state.split(":", 1)[0]] += 1
        engine = str(interaction.get("engine") or _engine_of(row, interaction, subject))
        session = sessions.get(str(row.get("session_id") or "")) or {}
        cwd = str(session.get("cwd") or (subject.get("cwd") if isinstance(subject, dict) else "") or "")
        extra_roots = tuple(session.get("extra_roots") or ())
        legacy, layered = replay(interaction, engine, cwd, extra_roots, forbidden)
        if legacy is None or layered is None:
            records.append({**_csv_row(row), "replay": "failed", "detail": "gate could not run"})
            states["failed"] += 1
            continue
        legacy_verdict_lane = legacy_lane(legacy)
        replay_channels["legacy"].add(legacy_verdict_lane, str(legacy.reason or ""))
        replay_channels["layered"].add(str(layered.lane or "parent"), str(layered.reason or ""))
        bucket = ""
        if legacy_verdict_lane in ("auto", "model") and str(layered.lane) in ("parent", "deny_suggest"):
            bucket = gap_bucket(legacy, layered)
            buckets[bucket] += 1
        records.append({
            **_csv_row(row),
            "engine": engine,
            "replay": state,
            "legacy_lane": legacy_verdict_lane,
            "legacy_reason": str(legacy.reason or ""),
            "layered_lane": str(layered.lane or ""),
            "layered_stage": str(layered.stage or ""),
            "layered_reason": str(layered.reason or ""),
            "layered_evidence": str(layered.evidence_level or ""),
            "gap_bucket": bucket,
            "layered_detail": str(layered.detail or "")[:180],
        })
    return {
        "data_dir": str(data_dir),
        "rows": len(rows),
        "reviewer_rows": len(reviewer_rows),
        "parent_rows": len(parent_rows),
        "recorded": recorded,
        "parent_outcomes": parent_outcomes,
        "replay": replay_channels,
        "buckets": buckets,
        "states": states,
        "sources": sources,
        "unrebuilt": unrebuilt,
        "records": records,
        "inbox": inbox_counts(inbox_path),
        "first": _fmt_time(rows[0]["created_at"]) if rows else "-",
        "last": _fmt_time(rows[-1]["created_at"]) if rows else "-",
    }


def _csv_row(row: Dict[str, Any]) -> Dict[str, Any]:
    subject = _json(row.get("subject_json"), {})
    return {
        "review_id": row.get("review_id"),
        "session_id": row.get("session_id"),
        "created_at": _fmt_time(row.get("created_at")),
        "engine": (subject.get("engine") if isinstance(subject, dict) else "") or "",
        "subject_kind": row.get("subject_kind") or "",
        "subject_family": row.get("subject_family") or "",
        "recorded_decision": row.get("decision") or "",
        "recorded_reason": row.get("reason_code") or "",
        "recorded_stage": row.get("gate_stage") or "",
        "recorded_lane": row.get("lane") or "",
        "recorded_evidence": row.get("evidence_level") or "",
    }


CSV_FIELDS = (
    "review_id", "session_id", "created_at", "engine", "subject_kind", "subject_family",
    "recorded_decision", "recorded_reason", "recorded_stage", "recorded_lane", "recorded_evidence",
    "replay", "legacy_lane", "legacy_reason", "layered_lane", "layered_stage", "layered_reason",
    "layered_evidence", "gap_bucket", "layered_detail", "detail",
)


def write_csv(path: Path, records: Iterable[Dict[str, Any]]) -> int:
    written = 0
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for record in records:
            writer.writerow({key: record.get(key, "") for key in CSV_FIELDS})
            written += 1
    return written


def report(summary: Dict[str, Any]) -> str:
    lines = [
        f"数据目录：{summary['data_dir']}（只读打开，未写入）",
        f"审批记录：{summary['rows']} 条（{summary['first']} ~ {summary['last']}）",
        f"  其中审批代理（approval_reviewer）{summary['reviewer_rows']} 条 / "
        f"父级直接回答（parent）{summary['parent_rows']} 条",
    ]
    inbox = summary["inbox"]
    if inbox.get("available"):
        counts = inbox["events"]
        lines.append(
            f"等待收件箱：审批 ask {counts.get('approval_request', 0)} / 提问 {counts.get('question', 0)}"
            f" / 回合完成 {counts.get('turn_completed', 0)}"
        )
    else:
        lines.append("等待收件箱：未找到（该 hub 没写过 wait_inbox.db）")
    lines.append("")
    if not summary["rows"]:
        lines.append("注意：approval_reviews 表为空 - 这个数据目录上的审批代理没有留下记录（未开启、"
                     "未跑过，或表被清空）。下面的漏斗只能说明「没有可重放的输入」；等待收件箱里的 ask 数"
                     "是当时真实发生过、由父级直接回答的审批，不经过门禁。")
        lines.append("")
    outcomes = summary["parent_outcomes"]
    if summary["parent_rows"]:
        lines.append(f"父级直接回答（{summary['parent_rows']} 条）：" + " / ".join(
            f"{key} {outcomes.get(key, 0)}" for key in Funnel.KEYS))
        lines.append("  这些行是父级自己的回答，不是门禁的决定，只按行计数，不进重放。")
        lines.append("")
    lines.append("漏斗 A（审批代理的行，按当时生效的门禁）")
    if not summary["recorded"]:
        lines.append("  （无记录）")
    for channel in ("legacy", "layered"):
        funnel = summary["recorded"].get(channel)
        if funnel is None:
            lines.append(f"  {channel}: 0 条")
            continue
        lines.append(f"  {channel}（{funnel.total} 条）：auto {funnel.counts.get('auto', 0)} / "
                     f"model {funnel.counts.get('model', 0)} / parent {funnel.counts.get('parent', 0)} / "
                     f"deny {funnel.counts.get('deny_suggest', 0)}")
        top = ", ".join(f"{reason}×{n}" for reason, n in funnel.reasons.most_common(5))
        if top:
            lines.append(f"    原因分布：{top}")
    lines.append("")
    states = summary["states"]
    sources = summary["sources"]
    replayed = int(states.get("replayed", 0)) + int(states.get("approximate", 0)) + int(
        states.get("replayed:inbox", 0))
    skipped = int(states.get("skipped", 0))
    lines.append(f"漏斗 B（审批代理的 subject 重放：可重放 {replayed} 条"
                 f"（subject_json {int(sources.get('subject_json', 0))} / "
                 f"wait_inbox {int(sources.get('inbox', 0))}），"
                 f"其中近似 {int(states.get('approximate', 0))} 条，不可重建 {skipped} 条）")
    unrebuilt = summary["unrebuilt"]
    if unrebuilt:
        lines.append("  不可重建（按引擎+原因）：" + ", ".join(
            f"{reason}×{count}" for reason, count in unrebuilt.most_common(12)))
    for channel in ("legacy", "layered"):
        funnel = summary["replay"][channel]
        lines.append(f"  {channel}（{funnel.total} 条）：{funnel.line()}")
        top = ", ".join(f"{reason}×{n}" for reason, n in funnel.reasons.most_common(5))
        if top:
            lines.append(f"    原因分布：{top}")
    layered_inc = summary["replay"]["layered"].reasons.get("incomplete_command", 0)
    legacy_inc = summary["replay"]["legacy"].reasons.get("incomplete_command", 0)
    if layered_inc:
        lines.append(
            f"  其中两层都判为 incomplete_command 的 {layered_inc} 条（legacy {legacy_inc} 条）："
            "门禁只看到残缺或缺失的命令文本。这不是重放失真 - 这批请求当时就没有可判的文本，"
            "所以它们本来就该回到父级。"
        )
    legacy_funnel = summary["replay"]["legacy"]
    layered_funnel = summary["replay"]["layered"]
    legacy_unmanned = legacy_funnel.counts.get("auto", 0) + legacy_funnel.counts.get("model", 0)
    layered_unmanned = layered_funnel.counts.get("auto", 0) + layered_funnel.counts.get("model", 0)
    lines.append("")
    lines.append("落差")
    lines.append(f"  不经人（auto+model）：legacy {legacy_unmanned} → 分层 {layered_unmanned}"
                 f"（差 {layered_unmanned - legacy_unmanned:+d}）")
    lines.append(f"  仅自动放行：legacy {legacy_funnel.counts.get('auto', 0)}"
                 f" → 分层 {layered_funnel.counts.get('auto', 0)}")
    fewer_parent = legacy_funnel.counts.get("parent", 0) - layered_funnel.counts.get("parent", 0)
    if fewer_parent > 0:
        lines.append(
            f"  分层比 legacy 少交父级 {fewer_parent} 条：其中改判 deny "
            f"{layered_funnel.counts.get('deny_suggest', 0) - legacy_funnel.counts.get('deny_suggest', 0)}"
            f" 条、交给模型 "
            f"{layered_funnel.counts.get('model', 0) - legacy_funnel.counts.get('model', 0)} 条"
        )
    buckets = summary["buckets"]
    gap_total = sum(buckets.values())
    lines.append(f"  legacy 当时放行、分层改判更严的 {gap_total} 条，归因：")
    if not gap_total:
        lines.append("    （无：legacy 在这批数据上从不自行放行，没有可收紧的落差）")
    for bucket, count in buckets.most_common():
        lines.append(f"    {BUCKET_LABELS.get(bucket, bucket)}：{count}")
    lines.append("")
    lines.append("口径：重放只重跑门禁本身（E0-E3 证据、路径范围、原则、L0 红线）；配额、重复哈希、"
                 "屏幕稳定、模型延迟与后端故障是流水线事实，只体现在漏斗 A。")
    return "\n".join(lines)


def default_data_dir() -> Path:
    """The hub's data folder: `HUB_DATA_DIR`, else the folder holding this checkout's databases."""
    import os
    env = (os.environ.get("HUB_DATA_DIR") or "").strip()
    return Path(env) if env else HUB_ROOT


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Replay recorded approvals through the legacy and layered gates (read-only).")
    parser.add_argument("--data-dir", default=None,
                        help="hub data folder holding hub_state.db / wait_inbox.db "
                             "(default: HUB_DATA_DIR or the hub checkout)")
    parser.add_argument("--since-days", type=float, default=None,
                        help="only rows created in the last N days")
    parser.add_argument("--limit", type=int, default=None, help="only the newest N rows")
    parser.add_argument("--csv", default=None, help="write one row per approval to this CSV file")
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir) if args.data_dir else default_data_dir()
    summary = run(data_dir, args.since_days, args.limit)
    print(report(summary))
    if args.csv:
        written = write_csv(Path(args.csv), summary["records"])
        print(f"\nCSV：{args.csv}（{written} 行）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
