"""Bounded, stateless model input and strict validation of the reviewer verdict."""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import secrets
import unicodedata

from approval_review_policy import REASONS, bound_model_text

SYSTEM_PROMPT = (Path(__file__).parent / "engine_policies" / "approval-reviewer-system.md").read_text(
    encoding="utf-8-sig"
).strip()
POLICY_VERSION = hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest()
SYSTEM_PROMPT = f"{SYSTEM_PROMPT}\nPolicy SHA256: {POLICY_VERSION}"

VERDICT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "nonce": {"type": "string"},
        "subject_hash": {"type": "string"},
        "decision": {"enum": ["approve_once", "escalate"]},
        "reason_code": {"enum": list(REASONS)},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "summary": {"type": "string", "maxLength": 300},
        "suggestion": {"enum": [None, "deny"]},
    },
    "required": ["nonce", "subject_hash", "decision", "reason_code", "confidence", "summary"],
}


@dataclass(frozen=True)
class Verdict:
    decision: str
    reason_code: str
    summary: str = ""
    suggestion: str | None = None


def _encoded(data):
    return json.dumps(data, ensure_ascii=True, sort_keys=True).replace("<", "\\u003c").replace(">", "\\u003e")


def _principles(intent):
    """The parent's standing guidance, as the reviewer reads it (trusted, never worker data).

    Empty strings and unknown decisions are dropped rather than passed on: a principle the model
    cannot apply is noise, and a principle that names no permit or forbid would read as a licence.
    """
    raw = intent.get("principles") if isinstance(intent, dict) else None
    if not isinstance(raw, (list, tuple)):
        return []
    items = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        decision = str(entry.get("decision") or "").strip().lower()
        if decision not in ("permit", "forbid"):
            continue
        text = str(entry.get("text") or "").strip()[:300]
        scope = entry.get("scope") if isinstance(entry.get("scope"), dict) else (
            entry.get("scope_json") if isinstance(entry.get("scope_json"), dict) else {})
        items.append({
            "id": str(entry.get("principle_id") or entry.get("id") or "")[:64],
            "decision": decision,
            "subject_kind": str(entry.get("subject_kind") or "unknown")[:32],
            "subject_family": str(entry.get("subject_family") or "unknown")[:240],
            # The class a permit was written for (never a path spelling): the model reads what the
            # principle covers, not just where it happened to be granted.
            "class_key": str(scope.get("class_key") or "")[:120] or None,
            "text": text,
            "allow_sandbox_bypass": entry.get("allow_sandbox_bypass") is True,
            "allow_outside_roots": entry.get("allow_outside_roots") is True,
        })
        if len(items) == 12:
            break
    return items


def build_payload(facts, intent, untrusted):
    nonce = secrets.token_hex(16)
    bounded = {name: bound_model_text(value) for name, value in untrusted.items()}
    data = _encoded(bounded)
    while nonce in data:
        nonce = secrets.token_hex(16)
    document = {
        "hub_facts": facts,
        "parent_intent": {
            "task_title": str(intent.get("task_title") or "")[:300],
            "task_excerpt": str(intent.get("task_excerpt") or "")[:1500],
            "review_notes": str(intent.get("review_notes") or "")[:2000],
            "principles": _principles(intent),
        },
        "untrusted": f"<data-{nonce}>\n{data}\n</data-{nonce}>",
        "nonce": nonce,
    }
    return nonce, json.dumps(document, ensure_ascii=True)


def _unique_object(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate verdict field")
    return result


def parse_verdict(text, nonce, subject, min_confidence):
    if not isinstance(text, str) or len(text) > 8192:
        raise ValueError("Invalid verdict size")
    result = json.loads(text, object_pairs_hook=_unique_object)
    props = VERDICT_SCHEMA["properties"]
    if (not isinstance(result, dict) or set(result) - props.keys()
            or set(VERDICT_SCHEMA["required"]) - result.keys()):
        raise ValueError("Invalid verdict fields")
    for name, value in result.items():
        spec = props[name]
        if ("enum" in spec and value not in spec["enum"]
                or spec.get("type") == "string" and (
                    not isinstance(value, str) or len(value) > spec.get("maxLength", 8192))
                or spec.get("type") == "number" and (
                    type(value) not in (int, float) or not spec["minimum"] <= value <= spec["maximum"])):
            raise ValueError("Invalid verdict field value")
    if result["nonce"] != nonce or result["subject_hash"] != subject:
        raise ValueError("Verdict binding mismatch")
    decision, reason = result["decision"], result["reason_code"]
    suggestion = result.get("suggestion")
    if decision == "approve_once" and (reason != "approved" or suggestion is not None):
        raise ValueError("Inconsistent approval verdict")
    if result["confidence"] < min_confidence:
        decision, reason = "escalate", "low_confidence"
    summary = result["summary"]
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs") for ch in summary):
        raise ValueError("Verdict summary contains control characters")
    return Verdict(decision, reason, summary, suggestion)
