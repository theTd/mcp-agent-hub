"""Per-session review lifecycle, independent of worker launch and engine capacity."""
import asyncio
from collections import deque
from dataclasses import dataclass, field, replace
import json
import secrets
import time
from typing import Protocol

from approval_review_payload import POLICY_VERSION, Verdict, build_payload, parse_verdict
from approval_review_policy import check_request, model_untrusted, subject_hash
from approval_reviewer_backend import (
    BackendAuthError, BackendConnectionError, BackendError, BackendTimeout, MissingCredential,
    ReviewerBackend, redact_text,
)
from approval_reviewer_config import ENGINES, NATIVE_AUTO_ENGINES, ReviewerConfig
from hub_persistence import PersistenceUnavailable

COOLDOWN_SEC = 60
WINDOW_SEC = 600


@dataclass(frozen=True)
class ReviewRequestSnapshot:
    session_id: str
    session_obj_id: int
    turn_id: str
    request_id: str
    request_ids: frozenset
    subject_hash: str
    version: int
    generation: str
    authority_revision: int = 0


@dataclass
class ReviewerInstance:
    session_obj_id: int
    authority_revision: int = 0
    generation: str = field(default_factory=lambda: secrets.token_hex(8))
    config: ReviewerConfig = field(default_factory=ReviewerConfig)
    task: asyncio.Task | None = None
    review_id: str | None = None
    recent: deque = field(default_factory=lambda: deque(maxlen=8))
    failures: deque = field(default_factory=deque)
    consecutive_failures: int = 0
    degraded_until: float = 0
    turn_id: str = ""
    digest: list = field(default_factory=list)


class ReviewHost(Protocol):
    def review_target(self, snapshot: ReviewRequestSnapshot): ...
    def review_owned_interaction(self, snapshot: ReviewRequestSnapshot): ...
    def review_context(self, session): ...
    async def review_principles(self, session_id: str, group_name: str | None = None) -> list: ...
    async def review_stable_screen(self, snapshot: ReviewRequestSnapshot) -> bool: ...
    async def review_approve_once(self, snapshot: ReviewRequestSnapshot, review_id: str, recheck,
                                  *, principle_id: str = "") -> str: ...
    async def review_escalate(self, snapshot: ReviewRequestSnapshot, review: dict): ...
    def review_cancel_pending(self, session_id: str, reason_code: str): ...
    async def review_publish_pending(self, session, interaction): ...
    async def review_event(self, session_id: str, event_type: str, data: dict): ...
    async def review_save(self, row: dict, *, durable: bool = False): ...
    async def record_answer(self, session_id: str, snapshot: ReviewRequestSnapshot, review_id: str): ...
    async def review_history(self, session_id: str): ...


def _snapshot_approval_mode(engine, snapshot):
    """Fallback for a standalone coordinator; the Hub passes resolve_session_approval instead."""
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    mode = snapshot.get("approval_mode")
    if mode in ("auto", "ask", "bypass"):
        return mode
    if snapshot.get("bypass_approvals") is True:
        return "bypass"
    return "auto" if engine in NATIVE_AUTO_ENGINES else "ask"


class ApprovalReviewCoordinator:
    def __init__(self, host: ReviewHost, backend=None, secrets=None, resolve_approval=None):
        self.host = host
        self.secrets = secrets if secrets is not None else getattr(backend, "secrets", None)
        self.backend = backend if backend is not None else ReviewerBackend(secrets=self.secrets)
        self._resolve_approval = resolve_approval or _snapshot_approval_mode
        self.config = ReviewerConfig()
        self.instances = {}
        self.authority_revision = 0
        self._global_revision = 0
        self._inflight = 0
        self._capacity = asyncio.Event()
        self._background = set()
        self._finalizing = set()

    def bump_authority(self):
        self.authority_revision += 1
        return self.authority_revision

    def _approval_mode(self, session):
        snapshot = session.profile_snapshot if isinstance(session.profile_snapshot, dict) else {}
        try:
            return self._resolve_approval(session.engine, snapshot)
        except (TypeError, ValueError):
            return None

    def credentials_available(self):
        credential = getattr(self.backend, "credential", None)
        if credential is None:
            return True
        try:
            key, _ = credential(self.config.backend)
        except Exception:
            return False
        return bool(key)

    def supports(self, session):
        profile = session.profile_snapshot if isinstance(session.profile_snapshot, dict) else {}
        opt = profile.get("approval_reviewer") or {}
        return (self.config.enabled and session.engine in ENGINES and session.kind == "tui"
                and getattr(session, "ended_at", None) is None
                and not getattr(session, "terminated_by_user", False)
                and self.config.engines.get(session.engine) is True
                and isinstance(opt, dict) and opt.get("enabled") is True
                and self._approval_mode(session) == "ask"
                and self.credentials_available())

    def start(self, session, interaction, request_ids):
        """Check ownership and create the single flight in one event-loop step."""
        if not self.supports(session) or interaction.get("kind") != "approval_request":
            return False
        instance = self.instances.get(session.session_id)
        if instance is not None and instance.session_obj_id != id(session):
            self.retire(session.session_id)
            instance = None
        created = instance is None
        if created:
            instance = ReviewerInstance(id(session))
            self.instances[session.session_id] = instance
        self.cancel(session.session_id)
        instance.authority_revision = self.authority_revision
        instance.config = self.config
        if instance.turn_id != session.turn_id:
            instance.turn_id = session.turn_id
            instance.digest.clear()
        snapshot = ReviewRequestSnapshot(
            session.session_id, id(session), session.turn_id, interaction["request_id"],
            frozenset(request_ids), subject_hash(session.engine, session.cwd, interaction["metadata"]),
            interaction.get("review_version", 0), instance.generation, self.authority_revision,
        )
        interaction["waiting_on"] = "reviewer"
        review_id = "rv_" + secrets.token_hex(12)
        instance.review_id = review_id
        instance.task = self._launch(self._run(instance, snapshot, review_id, created))
        return True

    def _launch(self, coro):
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    def cancel(self, session_id):
        instance = self.instances.get(session_id)
        if instance and instance.task and instance.task is not asyncio.current_task():
            if instance.task not in self._finalizing:
                instance.task.cancel()
            instance.task = None
            instance.review_id = None

    def retire(self, session_id, session_obj_id=None):
        instance = self.instances.get(session_id)
        if instance and (session_obj_id is None or instance.session_obj_id == session_obj_id):
            self.cancel(session_id)
            del self.instances[session_id]
            self._launch(self._event(session_id, "approval_reviewer_retired"))

    def invalidate(self, session_ids=None, reason_code="stale"):
        """Invalidate affected flights and transfer ownership before yielding to the event loop."""
        self.bump_authority()
        if session_ids is None:
            self._global_revision = self.authority_revision
            lister = getattr(self.host, "review_reviewer_sessions", None)
            targets = list(lister()) if lister is not None else list(self.instances)
        else:
            targets = [str(session_id) for session_id in session_ids]
        for session_id in targets:
            instance = self.instances.get(session_id)
            if instance is not None:
                instance.authority_revision = self.authority_revision
            self.cancel(session_id)
        return [handoff for sid in targets
                if (handoff := self.host.review_cancel_pending(sid, reason_code)) is not None]

    async def publish_revocation(self, handoffs):
        for session, interaction in handoffs:
            await self.host.review_publish_pending(session, interaction)

    async def revoke(self, session_ids=None, reason_code="stale"):
        await self.publish_revocation(self.invalidate(session_ids, reason_code))

    async def probe(self):
        """One zero-tool request with the saved, effective configuration only."""
        cfg = self.config
        result = {"ok": False, "latency_ms": 0, "protocol": cfg.backend.protocol,
                  "model": cfg.backend.model, "error_code": "not_configured"}
        if not cfg.backend.base_url or not cfg.backend.model.strip():
            return result
        probe = getattr(self.backend, "probe", None)
        if probe is None:
            return {**result, "error_code": "unsupported"}
        timeout = min(float(cfg.review_timeout_sec), 20.0)
        started = time.monotonic()
        try:
            async with asyncio.timeout(timeout):
                await probe(cfg.backend, timeout)
        except MissingCredential:
            error = "missing_credentials"
        except BackendAuthError:
            error = "auth_failed"
        except BackendTimeout:
            error = "timeout"
        except BackendConnectionError:
            error = "connection_failed"
        except asyncio.TimeoutError:
            error = "timeout"
        except Exception:
            error = "upstream_error"
        else:
            error = "ok"
        return {"ok": error == "ok", "latency_ms": int((time.monotonic() - started) * 1000),
                "protocol": cfg.backend.protocol, "model": cfg.backend.model, "error_code": error}

    def _authority_ok(self, snapshot):
        instance = self.instances.get(snapshot.session_id)
        return (instance is not None and instance.authority_revision == snapshot.authority_revision
                and self._global_revision <= snapshot.authority_revision)

    async def close(self):
        for session_id in list(self.instances):
            self.retire(session_id)
        await asyncio.gather(*list(self._background), return_exceptions=True)

    def digest(self, session_id, turn_id):
        instance = self.instances.get(session_id)
        items = instance.digest if instance and instance.turn_id == turn_id else []
        return {"approved": sum(flag for _, flag in items),
                "escalated": sum(not flag for _, flag in items),
                "review_ids": [review_id for review_id, _ in items]}

    def owns(self, snapshot):
        instance = self.instances.get(snapshot.session_id)
        return bool(instance and instance.generation == snapshot.generation
                    and instance.task is asyncio.current_task() and self._authority_ok(snapshot))

    async def _event(self, session_id, event_type, **data):
        try:
            await self.host.review_event(session_id, event_type, data)
        except PersistenceUnavailable:
            pass

    async def _acquire(self):
        while self._inflight >= self.config.max_inflight_total:
            self._capacity.clear()
            await self._capacity.wait()
        self._inflight += 1

    async def _gate(self, snapshot):
        target = self.host.review_target(snapshot)
        if target is None:
            return None
        session, inter = target
        context = self.host.review_context(session)
        config = self._instance_config(snapshot)
        principles = await self._principles(session.session_id, context)
        return await asyncio.to_thread(
            check_request, session.engine, {**inter, "metadata": dict(inter["metadata"])},
            session.cwd, context["extra_roots"], context["forbidden"], context["clipped"],
            gate_mode=config.gate_mode if config else "layered", principles=principles,
            engine_private_roots=tuple(context.get("engine_private_roots") or ()),
        )

    async def _principles(self, session_id, context):
        """The parent's standing guidance for this session, or none if it cannot be read.

        A gate that cannot read the parent's principles must not invent them: it runs with none,
        so every boundary goes back to the parent as a first-time ask.
        """
        reader = getattr(self.host, "review_principles", None)
        if reader is None:
            return ()
        try:
            return tuple(await reader(session_id, group_name=context.get("group")) or ())
        except (PersistenceUnavailable, OSError, ValueError, TypeError, RuntimeError):
            return ()

    def _instance_config(self, snapshot):
        instance = self.instances.get(snapshot.session_id)
        return instance.config if instance is not None else self.config

    def _row(self, snapshot, review_id, config):
        return {
            "review_id": review_id, "session_id": snapshot.session_id, "turn_id": snapshot.turn_id,
            "request_id": snapshot.request_id, "subject_hash": snapshot.subject_hash,
            "state": "queued", "executed_state": "decided", "actor": "approval_reviewer",
            "risk_tags_json": "[]", "created_at": time.time(), "policy_version": POLICY_VERSION,
            "backend_protocol": config.backend.protocol, "model": config.backend.model,
            "gate_stage": None, "gate_detail": None, "subject_kind": None, "subject_family": None,
            "lane": None, "evidence_level": None, "subject_json": None, "principle_id": None,
            "latency_ms": None,
        }

    @staticmethod
    def _record_gate(row, gate):
        """Everything the gate proved, into the row the console and the audit read."""
        subject = gate.subject
        if subject and gate.stage == "L0":
            subject = {**subject, "content": {}, "summary": ""}
        row.update(
            gate_stage=gate.stage or "legacy", gate_detail=str(gate.detail or "")[:1000] or None,
            subject_kind=gate.subject_kind, subject_family=gate.subject_family or None,
            lane=gate.lane, evidence_level=gate.evidence_level,
            subject_json=json.dumps(subject, ensure_ascii=True, sort_keys=True) if subject else None,
            principle_id=gate.principle_id or None,
            risk_tags_json=json.dumps(list(gate.risk_tags)),
        )

    @staticmethod
    def _gate_verdict(gate):
        """The verdict a refused gate hands the parent, with its suggestion."""
        suggestion = "deny" if gate.lane == "deny_suggest" or gate.reason in (
            "prompt_injection", "high_risk", "protected_path", "denied_by_principle") else None
        return Verdict("escalate", gate.reason, suggestion=suggestion)

    async def _run(self, instance, snapshot, review_id, created):
        sid = snapshot.session_id
        config = instance.config
        row = self._row(snapshot, review_id, config)
        try:
            if created:
                await self._event(sid, "approval_reviewer_created", generation=snapshot.generation)
            await self.host.review_save(row)
            await self._event(sid, "approval_review_queued", review_id=review_id)
            if not self._authority_ok(snapshot):
                await self._escalate(instance, snapshot, row, Verdict("escalate", "stale"))
                return
            reviewed_gate = await self._gate(snapshot)
            verdict = await self._evaluate(instance, snapshot, row, reviewed_gate)
            if config.gate_mode == "shadow":
                verdict = await self._shadow(snapshot, row, verdict)
            if not self.host.review_target(snapshot) or not self._authority_ok(snapshot):
                verdict = Verdict("escalate", "stale")
            if verdict.decision == "approve_once":
                verdict = await self._approve(instance, snapshot, row, verdict, reviewed_gate)
                if verdict is None:
                    return
            await self._escalate(instance, snapshot, row, verdict)
        except asyncio.CancelledError:
            await self._superseded(row)
            raise
        except PersistenceUnavailable:
            await self._escalate(instance, snapshot, row, Verdict("escalate", "audit_failure"))
        except Exception:
            await self._escalate(instance, snapshot, row, Verdict("escalate", "backend_error"))
        finally:
            self._finalizing.discard(asyncio.current_task())
            if instance.task is asyncio.current_task():
                instance.task = None
                instance.review_id = None

    async def _superseded(self, row):
        if row["executed_state"] in ("sent", "confirmed", "unknown"):
            return
        row.update(state="abandoned", reason_code="superseded", executed_state="abandoned",
                   decided_at=time.time())
        try:
            await self.host.review_save(row)
        except PersistenceUnavailable:
            pass
        await self._event(row["session_id"], "approval_review_superseded", review_id=row["review_id"])

    async def _shadow(self, snapshot, row, verdict):
        """Shadow mode: the gate and the model run and are recorded, but no key is ever pressed."""
        await self._event(snapshot.session_id, "approval_gate_shadow",
                          review_id=row["review_id"], stage=row.get("gate_stage"),
                          detail=row.get("gate_detail"), subject_kind=row.get("subject_kind"),
                          lane=row.get("lane"), evidence_level=row.get("evidence_level"),
                          decision=verdict.decision, reason_code=verdict.reason_code)
        if verdict.decision != "approve_once":
            return verdict
        return Verdict("escalate", "unclear_intent",
                       summary=f"影子模式：本会批准（lane={row.get('lane') or '?'}），未发送按键")

    async def _evaluate(self, instance, snapshot, row, gate):
        target = self.host.review_target(snapshot)
        if target is None or gate is None or not self._authority_ok(snapshot):
            return Verdict("escalate", "stale")
        self._record_gate(row, gate)
        if gate.reason:
            # A gate that refuses never reaches a model, so its latency is a fact: zero.
            row["latency_ms"] = 0
            await self._event(snapshot.session_id, "approval_gate_decided",
                              review_id=row["review_id"], stage=gate.stage, detail=gate.detail,
                              subject_kind=gate.subject_kind, lane=gate.lane,
                              evidence_level=gate.evidence_level, decision="escalate",
                              reason_code=gate.reason)
            return self._gate_verdict(gate)
        session, inter = target
        if instance.degraded_until > time.monotonic():
            return Verdict("escalate", "degraded")
        lane = gate.lane or "model"
        stable = await self.host.review_stable_screen(snapshot)
        if stable and lane == "auto":
            # An auto press is the reviewer's own decision, so the screen has to settle twice:
            # one frame caught mid-redraw must never be the reason a key goes out.
            await asyncio.sleep(0.02)
            stable = await self.host.review_stable_screen(snapshot)
        if not stable:
            return Verdict("escalate", "screen_changed")
        used, low_risk, repeats, recent = await self.host.review_history(snapshot.session_id)
        config = instance.config
        context = self.host.review_context(session)
        per_session = context["max_auto_approvals"]
        cap = config.max_auto_approvals_per_session
        if per_session is not None:
            cap = min(cap, per_session)
        if lane == "auto":
            low_cap = config.max_low_risk_auto_per_session
            if low_risk >= low_cap:
                return Verdict("escalate", "quota")
        elif max(0, used - low_risk) >= cap:
            return Verdict("escalate", "quota")
        same = [item for item in repeats if item["subject_hash"] == snapshot.subject_hash]
        if any(item["executed_state"] != "confirmed" for item in same):
            return Verdict("escalate", "unconfirmed_repeat")
        if sum(time.time() - (item["decided_at"] or 0) <= WINDOW_SEC for item in same) >= 3:
            return Verdict("escalate", "loop")
        if gate.lane == "auto" or gate.auto_approve_once:
            # The gate proved the action itself: a write inside the session's own roots on the file
            # both the prompt and its record name, or an MCP read-only call bound to its record.
            # There is no judgement left for a model to make, and a review here would only spend
            # the model's quota on a filesystem fact. Quota, repeats, the stable-screen check and
            # the approval's own recheck still apply to it.
            await self._event(snapshot.session_id, "approval_gate_decided",
                              review_id=row["review_id"], stage=gate.stage, detail=gate.detail,
                              subject_kind=gate.subject_kind, lane="auto",
                              evidence_level=gate.evidence_level, decision="approve_once",
                              reason_code="approved")
            return Verdict("approve_once", "approved", summary=_auto_summary(gate))
        instance.recent.clear()
        remaining_bytes = 1500
        for item in recent[:8]:
            facts = {
                "subject": item["subject_hash"], "decision": str(item.get("decision") or "")[:32],
                "actor": item["actor"], "reason_code": str(item.get("reason_code") or "")[:32],
                "ago_s": max(0, int(time.time() - item["created_at"])),
            }
            remaining_bytes -= len(json.dumps(facts, ensure_ascii=True)) + 2
            if remaining_bytes < 0:
                break
            instance.recent.append(facts)
        if not self.host.review_target(snapshot):
            return Verdict("escalate", "stale")
        try:
            async with asyncio.timeout(config.queue_wait_sec):
                await self._acquire()
        except asyncio.TimeoutError:
            return Verdict("escalate", "queue_timeout")
        try:
            if (self.config != config or not self.host.review_target(snapshot)
                    or not self._authority_ok(snapshot)):
                return Verdict("escalate", "stale")
            row["state"] = "reviewing"
            await self.host.review_save(row)
            await self._event(snapshot.session_id, "approval_review_started", review_id=row["review_id"])
            if not self.host.review_target(snapshot) or not self._authority_ok(snapshot):
                return Verdict("escalate", "stale")
            return await self._call_model(instance, snapshot, row, inter, context, gate,
                                          max(0, used - low_risk), cap)
        finally:
            self._inflight -= 1
            self._capacity.set()

    async def _call_model(self, instance, snapshot, row, inter, context, gate, used, cap):
        meta = inter["metadata"]
        facts = {
            "engine": inter["engine"], "source": inter["source"], "prompt_type": inter["kind"],
            "tool": meta.get("tool") or meta.get("transcript_tool"),
            "command_complete": not bool(meta.get("command_truncated"))
            and not bool(meta.get("command_has_controls")),
            "cwd": context["cwd"], "extra_roots": context["extra_roots"], "paths": gate.paths,
            "subject_hash": snapshot.subject_hash, "risk_tags": gate.risk_tags,
            "stage": gate.stage, "lane": gate.lane, "evidence": gate.evidence_level,
            "subject_kind": gate.subject_kind, "gate_detail": gate.detail,
            "quota": {"used": used, "limit": cap}, "recent_decisions": list(instance.recent),
        }
        subject = gate.subject or {}
        principles = await self._principles(snapshot.session_id, context)
        if gate.stage != "legacy":
            permitted = gate.principle_id or gate.guidance_permit_id
            principles = [row for row in principles
                          if row.get("decision") == "forbid" or row.get("principle_id") == permitted]
        intent = {**context["intent"], "principles": principles}
        nonce, payload = build_payload(facts, intent, model_untrusted(meta, subject))
        config = instance.config
        started = time.monotonic()
        try:
            async with asyncio.timeout(config.review_timeout_sec):
                text = await self.backend.review(config.backend, payload, config.review_timeout_sec)
            if not self._authority_ok(snapshot) or not self.host.review_target(snapshot):
                return Verdict("escalate", "stale")
            verdict = parse_verdict(text, nonce, snapshot.subject_hash, config.min_confidence)
            redact = getattr(self.backend, "redact", None)
            summary = (redact(config.backend, verdict.summary) if redact is not None
                       else redact_text(config.backend, verdict.summary, self.secrets))
            verdict = replace(verdict, summary=summary)
        except (asyncio.TimeoutError, BackendTimeout):
            verdict = await self._failure(instance, snapshot, "review_timeout")
        except MissingCredential:
            verdict = Verdict("escalate", "missing_credentials")
        except BackendError:
            verdict = await self._failure(instance, snapshot, "backend_error")
        except (ValueError, TypeError, RecursionError):
            verdict = await self._failure(instance, snapshot, "invalid_output")
        else:
            instance.consecutive_failures = 0
            if instance.degraded_until:
                instance.degraded_until = 0
                instance.failures.clear()
                await self._event(snapshot.session_id, "approval_reviewer_recovered")
        row["latency_ms"] = int((time.monotonic() - started) * 1000)
        if not self._authority_ok(snapshot):
            return Verdict("escalate", "stale")
        return verdict

    async def _failure(self, instance, snapshot, reason):
        now = time.monotonic()
        while instance.failures and instance.failures[0] < now - WINDOW_SEC:
            instance.failures.popleft()
        instance.failures.append(now)
        instance.consecutive_failures += 1
        if instance.degraded_until or instance.consecutive_failures >= 3 or len(instance.failures) >= 5:
            instance.degraded_until = now + COOLDOWN_SEC
            await self._event(snapshot.session_id, "approval_reviewer_degraded", reason_code=reason)
        await self._event(snapshot.session_id, "approval_review_failed", reason_code=reason)
        return Verdict("escalate", reason)

    @staticmethod
    def _decide(row, verdict):
        row.update(decision=verdict.decision, reason_code=verdict.reason_code,
                   summary=verdict.summary, suggestion=verdict.suggestion, decided_at=time.time())

    async def _approve(self, instance, snapshot, row, verdict, reviewed_gate):
        async def recheck():
            gate = await self._gate(snapshot)
            target = self.host.review_target(snapshot)
            return bool(target and self.config == instance.config and self.supports(target[0])
                        and self._authority_ok(snapshot)
                        and gate == reviewed_gate and not gate.reason)

        self._decide(row, verdict)
        row["state"] = "approving"
        await self.host.review_save(row, durable=True)
        if not await recheck():
            return Verdict("escalate", "stale")
        state = await self.host.review_approve_once(
            snapshot, row["review_id"], recheck, principle_id=reviewed_gate.principle_id)
        if state == "blocked" or str(state).startswith("blocked:"):
            # The key was held back: which part of the prompt no longer matched is the fact the
            # parent needs (and the audit keeps), so `screen_changed` is never left bare.
            why = str(state).split(":", 1)[1].strip() if ":" in str(state) else "no_match"
            row["gate_detail"] = f"screen_changed: {why}"[:1000]
            return Verdict("escalate", "screen_changed",
                           summary=f"按批准键前重新核对失败（{why}），未发送按键")
        self._finalizing.add(asyncio.current_task())
        row.update(state="approved", executed_state=state)
        instance.digest.append((row["review_id"], True))
        try:
            await self.host.review_save(row)
            await self.host.record_answer(snapshot.session_id, snapshot, row["review_id"])
        except PersistenceUnavailable:
            # The durable intent remains as evidence and will be recovered as unknown.
            pass
        await self._event(snapshot.session_id, "approval_auto_resolved", rule="approval_reviewer",
                          decision="approve_once", request_id=snapshot.request_id,
                          review_id=row["review_id"], executed_state=state)
        return None

    async def _escalate(self, instance, snapshot, row, verdict):
        if not self.host.review_owned_interaction(snapshot):
            await self._superseded(row)
            return
        self._decide(row, verdict)
        row.update(state="escalated", executed_state="decided")
        try:
            await self.host.review_save(row)
        except PersistenceUnavailable:
            pass
        # A first-time boundary is the one escalation the parent can make reusable: answering it
        # with a principle is what lets the reviewer take the next one. A hard red line never is.
        needs_principle = (verdict.reason_code in ("sandbox_bypass", "path_boundary", "engine_code_write",
                                                   "outside_root_needs_principle")
                           and row.get("gate_stage") in ("L2", "L3"))
        await self.host.review_escalate(snapshot, {
            "review_id": row["review_id"], "decision": "escalate", "reason_code": verdict.reason_code,
            "summary": verdict.summary, "suggestion": verdict.suggestion,
            # Which stage and lane refused, so the parent sees why it is being asked.
            "stage": row.get("gate_stage"), "lane": row.get("lane"),
            "evidence": row.get("evidence_level"), "subject_kind": row.get("subject_kind"),
            "detail": row.get("gate_detail"), "principle_required": needs_principle,
            **({"summary_label": "模型生成，请以原始命令为准"} if verdict.summary else {}),
        })
        instance.digest.append((row["review_id"], False))
        await self._event(snapshot.session_id, "approval_review_escalated",
                          review_id=row["review_id"], reason_code=verdict.reason_code,
                          stage=row.get("gate_stage"), lane=row.get("lane"))


def _auto_summary(gate) -> str:
    """What a deterministic approval tells the parent: which fact allowed the key."""
    target = ""
    for item in gate.paths or ():
        if isinstance(item, dict) and item.get("path"):
            target = str(item["path"])
    if gate.subject_kind == "file_read":
        return f"工作区内的文件读取（Windows 大小写不敏感比对）：{target[:140]} 位于会话 cwd/extra_roots 内"
    if gate.subject_kind.startswith("file"):
        return f"工作区内的文件编辑（Windows 大小写不敏感比对）：{target[:140]} 位于会话 cwd/extra_roots 内"
    if gate.subject_kind == "mcp_call":
        return "MCP 只读调用（readOnlyHint=True）且已与原生记录一一对应"
    return f"门禁确定性放行（{gate.subject_kind or 'unknown'}）"
