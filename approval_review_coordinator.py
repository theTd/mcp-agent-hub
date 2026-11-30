"""Per-session review lifecycle, independent of worker launch and engine capacity."""
import asyncio
from collections import deque
from dataclasses import dataclass, field, replace
import json
import secrets
import time
from typing import Protocol

from approval_review_payload import POLICY_VERSION, Verdict, build_payload, parse_verdict
from approval_review_policy import check_request, subject_hash
from approval_reviewer_backend import BackendError, BackendTimeout, ReviewerBackend
from approval_reviewer_config import ENGINES, ReviewerConfig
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


@dataclass
class ReviewerInstance:
    session_obj_id: int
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
    async def review_stable_screen(self, snapshot: ReviewRequestSnapshot) -> bool: ...
    async def review_approve_once(self, snapshot: ReviewRequestSnapshot, review_id: str, recheck) -> str: ...
    async def review_escalate(self, snapshot: ReviewRequestSnapshot, review: dict): ...
    async def review_event(self, session_id: str, event_type: str, data: dict): ...
    async def review_save(self, row: dict, *, durable: bool = False): ...
    async def record_answer(self, session_id: str, snapshot: ReviewRequestSnapshot, review_id: str): ...
    async def review_history(self, session_id: str): ...


class ApprovalReviewCoordinator:
    def __init__(self, host: ReviewHost, backend=None):
        self.host = host
        self.backend = backend if backend is not None else ReviewerBackend()
        self.config = ReviewerConfig()
        self.instances = {}
        self._inflight = 0
        self._capacity = asyncio.Event()
        self._background = set()
        self._finalizing = set()

    def _launch(self, coro):
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    def supports(self, session):
        profile = session.profile_snapshot
        return (self.config.enabled and session.engine in ENGINES and session.kind == "tui"
                and (profile.get("approval_reviewer") or {}).get("enabled") is True
                and profile.get("approval_mode") != "bypass" and not profile.get("bypass_approvals"))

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
        instance.config = self.config
        if instance.turn_id != session.turn_id:
            instance.turn_id = session.turn_id
            instance.digest.clear()
        snapshot = ReviewRequestSnapshot(
            session.session_id, id(session), session.turn_id, interaction["request_id"],
            frozenset(request_ids), subject_hash(session.engine, session.cwd, interaction["metadata"]),
            interaction.get("review_version", 0), instance.generation,
        )
        interaction["waiting_on"] = "reviewer"
        review_id = "rv_" + secrets.token_hex(12)
        instance.review_id = review_id
        instance.task = self._launch(self._run(instance, snapshot, review_id, created))
        return True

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
                    and instance.task is asyncio.current_task())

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
        return await asyncio.to_thread(
            check_request, session.engine, {**inter, "metadata": dict(inter["metadata"])},
            session.cwd, context["extra_roots"], context["forbidden"], context["clipped"],
        )

    def _row(self, snapshot, review_id, config):
        return {
            "review_id": review_id, "session_id": snapshot.session_id, "turn_id": snapshot.turn_id,
            "request_id": snapshot.request_id, "subject_hash": snapshot.subject_hash,
            "state": "queued", "executed_state": "decided", "actor": "approval_reviewer",
            "risk_tags_json": "[]", "created_at": time.time(), "policy_version": POLICY_VERSION,
            "backend_protocol": config.backend.protocol, "model": config.backend.model,
        }

    async def _run(self, instance, snapshot, review_id, created):
        sid = snapshot.session_id
        config = instance.config
        row = self._row(snapshot, review_id, config)
        try:
            if created:
                await self._event(sid, "approval_reviewer_created", generation=snapshot.generation)
            await self.host.review_save(row)
            await self._event(sid, "approval_review_queued", review_id=review_id)
            reviewed_gate = await self._gate(snapshot)
            verdict = await self._evaluate(instance, snapshot, row, reviewed_gate)
            if not self.host.review_target(snapshot):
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

    async def _evaluate(self, instance, snapshot, row, gate):
        target = self.host.review_target(snapshot)
        if target is None or gate is None:
            return Verdict("escalate", "stale")
        row["risk_tags_json"] = json.dumps(gate.risk_tags)
        if gate.reason:
            row["risk_tags_json"] = json.dumps([gate.reason])
            suggestion = "deny" if gate.reason in ("prompt_injection", "high_risk", "protected_path") else None
            return Verdict("escalate", gate.reason, suggestion=suggestion)
        session, inter = target
        if instance.degraded_until > time.monotonic():
            return Verdict("escalate", "degraded")
        if not await self.host.review_stable_screen(snapshot):
            return Verdict("escalate", "screen_changed")
        used, repeats, recent = await self.host.review_history(snapshot.session_id)
        config = instance.config
        context = self.host.review_context(session)
        per_session = context["max_auto_approvals"]
        cap = config.max_auto_approvals_per_session
        if per_session is not None:
            cap = min(cap, per_session)
        if used >= cap:
            return Verdict("escalate", "quota")
        same = [item for item in repeats if item["subject_hash"] == snapshot.subject_hash]
        if session.engine == "doubao" and any(item["executed_state"] != "confirmed" for item in same):
            return Verdict("escalate", "unconfirmed_repeat")
        if sum(time.time() - (item["decided_at"] or 0) <= WINDOW_SEC for item in same) >= 3:
            return Verdict("escalate", "loop")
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
            if self.config != config or not self.host.review_target(snapshot):
                return Verdict("escalate", "stale")
            row["state"] = "reviewing"
            await self.host.review_save(row)
            await self._event(snapshot.session_id, "approval_review_started", review_id=row["review_id"])
            return await self._call_model(instance, snapshot, row, inter, context, gate, used, cap)
        finally:
            self._inflight -= 1
            self._capacity.set()

    async def _call_model(self, instance, snapshot, row, inter, context, gate, used, cap):
        meta = inter["metadata"]
        facts = {
            "engine": inter["engine"], "source": inter["source"], "prompt_type": inter["kind"],
            "tool": meta.get("tool") or meta.get("transcript_tool"), "command_complete": True,
            "cwd": context["cwd"], "extra_roots": context["extra_roots"], "paths": gate.paths,
            "subject_hash": snapshot.subject_hash, "risk_tags": gate.risk_tags,
            "quota": {"used": used, "limit": cap}, "recent_decisions": list(instance.recent),
        }
        nonce, payload = build_payload(facts, context["intent"], {
            "command": meta["command"], "tool_input_json": meta.get("tool_input_json"),
            "worker_stated_reason": meta.get("approval_reason"),
        })
        config = instance.config
        started = time.monotonic()
        try:
            text = await asyncio.wait_for(
                self.backend.review(config.backend, payload, config.review_timeout_sec),
                config.review_timeout_sec,
            )
            verdict = parse_verdict(text, nonce, snapshot.subject_hash, config.min_confidence)
            verdict = replace(verdict, summary=ReviewerBackend.redact(config.backend, verdict.summary))
        except (asyncio.TimeoutError, BackendTimeout):
            verdict = await self._failure(instance, snapshot, "review_timeout")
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
                        and gate == reviewed_gate and not gate.reason)

        self._decide(row, verdict)
        row["state"] = "approving"
        await self.host.review_save(row, durable=True)
        if not await recheck():
            return Verdict("escalate", "stale")
        state = await self.host.review_approve_once(snapshot, row["review_id"], recheck)
        if state == "blocked":
            return Verdict("escalate", "screen_changed")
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
        await self.host.review_escalate(snapshot, {
            "review_id": row["review_id"], "decision": "escalate", "reason_code": verdict.reason_code,
            "summary": verdict.summary, "suggestion": verdict.suggestion,
            **({"summary_label": "模型生成，请以原始命令为准"} if verdict.summary else {}),
        })
        instance.digest.append((row["review_id"], False))
        await self._event(snapshot.session_id, "approval_review_escalated",
                          review_id=row["review_id"], reason_code=verdict.reason_code)
