"""Small helpers shared by console telemetry and the durable wait inbox."""

def session_targets(session_id):
    """Return explicit IDs, or None for the legacy all-sessions scope."""
    if session_id == "all":
        return None
    ids = list(dict.fromkeys(part.strip() for part in session_id.split(",") if part.strip()))
    if not ids or "all" in ids:
        raise ValueError("Use explicit comma-separated session IDs, or 'all' alone.")
    return ids


# What an ask entry says about a request the approval reviewer escalated instead of deciding. A
# parent reading `state=ask` has to see why a person is being asked (stage, reason, subject) and
# whether its answer must carry a principle - without digging into the hub's reviewer rows.
ESCALATION_FIELDS = (
    "escalated_by_reviewer", "escalation_reason", "gate_stage", "gate_detail",
    "principle_required", "subject_summary", "subject_kind", "subject_family",
)


def escalation_fields(event):
    """The escalation fields of one stored worker event, flattened for the parent's ask entry.

    Read from wherever the hub wrote them: the event's `data.escalation` (written at registration),
    the interaction view (which flattens them onto the top level), or the interaction metadata's
    stored `review_view`. An ordinary approval - or a question - yields nothing, so its ask entry
    keeps exactly the shape it had before.
    """
    if not isinstance(event, dict):
        return {}
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    interaction = event.get("interaction") if isinstance(event.get("interaction"), dict) else {}
    meta = interaction.get("metadata") if isinstance(interaction.get("metadata"), dict) else {}
    holders = [
        data.get("escalation") if isinstance(data.get("escalation"), dict) else {},
        interaction,
        meta.get("review_view") if isinstance(meta.get("review_view"), dict) else {},
    ]
    fields = {}
    for key in ESCALATION_FIELDS:
        for holder in holders:
            value = holder.get(key)
            if value not in (None, "", [], {}):
                fields[key] = value
                break
    if not fields:
        return {}
    fields.setdefault("escalated_by_reviewer", bool(holders[0] or holders[2]))
    fields.setdefault("principle_required", False)
    principles = meta.get("active_principles")
    if isinstance(principles, dict):
        fields["active_principles"] = principles
    return fields
