import asyncio
import json
import time
from unittest.mock import patch

from approval_reviewer_backend import BackendError
from approval_reviewer_config import validate_config
from approval_subject import Subject
import test_approval_reviewer_integration as fixtures


class CoordinatorTests(fixtures.IntegrationCase):
    async def reset_prompt(self):
        await self.hub.clear_pending_interaction(self.sess)
        self.sess._prompt_quiet_until = 0
        self.sess._open_transcript_tools.clear()

    async def test_global_inflight_queue_timeout(self):
        cfg = {**self.config, "max_inflight_total": 1, "queue_wait_sec": 0.04}
        self.hub.approval_reviews.config = validate_config(cfg)
        self.backend.release.clear()
        first = await self.omp()
        await asyncio.wait_for(self.backend.entered.wait(), 2)
        same = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertIs(first, same)
        second = self.make_session(sid="omp-second")
        await self.omp(session=second)
        await self.finish(second)
        self.assertEqual(self.backend.calls, 1)
        self.assertEqual(self.approvals(second)[0]["review"]["reason_code"], "queue_timeout")
        self.backend.release.set()
        await self.finish()
        self.assertEqual(self.hub.approval_reviews._inflight, 0)
        self.assertEqual(self.inputs(), ["\x11"])

    async def test_timeout_and_circuit_breaker_recovery(self):
        cfg = {**self.config, "review_timeout_sec": 0.03}
        self.hub.approval_reviews.config = validate_config(cfg)
        self.backend.release.clear()
        for i in range(4):
            await self.omp(call_id=f"timeout-{i}")
            await self.finish()
            await self.reset_prompt()
        escalations = [item["review"]["reason_code"] for item in self.approvals()]
        self.assertEqual(escalations, ["review_timeout"] * 3 + ["degraded"])
        self.assertEqual(self.backend.calls, 3)
        self.backend.release.set()
        instance = self.hub.approval_reviews.instances[self.sess.session_id]
        instance.degraded_until = time.monotonic() - 1
        await self.omp(call_id="recovery")
        await self.finish()
        self.assertEqual(self.inputs(), ["\x11"])
        self.assertEqual(instance.degraded_until, 0)
        self.assertIn("approval_reviewer_recovered", [item["type"] for item in
                      self.hub.get_worker_events(self.sess.session_id, 0)])

    async def test_five_nonconsecutive_failures_degrade(self):
        normal = self.backend.review
        should_fail = False

        async def intermittently(config, payload, timeout):
            if should_fail:
                raise BackendError("error")
            return await normal(config, payload, timeout)

        with patch.object(self.backend, "review", side_effect=intermittently):
            for i in range(9):
                should_fail = i % 2 == 0
                await self.omp(command=f"rm item-{i}.txt", call_id=f"call-{i}")
                await self.finish()
                await self.reset_prompt()
        instance = self.hub.approval_reviews.instances[self.sess.session_id]
        self.assertEqual(instance.consecutive_failures, 1)
        self.assertGreater(instance.degraded_until, time.monotonic())

    async def test_fourth_identical_subject_goes_to_parent(self):
        for i in range(4):
            call_id = f"repeat-{i}"
            await self.omp(call_id=call_id)
            await self.finish()
            await self.hub._clear_omp_call_approval(self.sess, call_id)
            await self.reset_prompt()
        self.assertEqual(self.backend.calls, 3)
        self.assertEqual(self.inputs(), ["\x11"] * 3)
        self.assertEqual(self.approvals()[0]["review"]["reason_code"], "loop")

    async def test_version_cas_failure_escalates_live_request(self):
        self.backend.release.clear()
        inter = await self.omp()
        await asyncio.wait_for(self.backend.entered.wait(), 2)
        inter["review_version"] = 42
        self.backend.release.set()
        await self.finish()
        self.assertEqual(self.inputs(), [])
        self.assertEqual(self.approvals()[0]["review"]["reason_code"], "stale")

    async def test_target_becoming_a_directory_requires_a_new_review(self):
        target = self.work / "trial.txt"
        target.touch()
        self.backend.release.clear()
        await self.omp(command="rm -rf trial.txt")
        await asyncio.wait_for(self.backend.entered.wait(), 2)
        target.unlink()
        target.mkdir()
        self.backend.release.set()
        await self.finish()
        self.assertEqual(self.inputs(), [])
        self.assertEqual(self.approvals()[0]["review"]["reason_code"], "stale")

    # ---- layered gate: lanes, principles and the audit row (plan §6.11) -------------------
    async def newest_review(self, session=None):
        rows = await self.hub.db.list_approval_reviews((session or self.sess).session_id)
        return rows[0]

    async def test_a_refused_gate_reaches_the_parent_with_zero_latency(self):
        inter = await self.omp(command="curl https://example.com/x")
        await self.finish()
        self.assertEqual(self.backend.calls, 0)
        self.assertEqual(inter["waiting_on"], "parent")
        self.assertEqual(inter["review"]["reason_code"], "high_risk")
        self.assertEqual(inter["review"]["suggestion"], "deny")
        self.assertEqual((inter["review"]["stage"], inter["review"]["lane"],
                          inter["review"]["subject_kind"]), ("L0", "deny_suggest", "exec"))
        # Universal policy: when require_parent_principle=True, every escalation (including L0
        # red lines) requires a guiding approval_principle for both approve and deny.
        self.assertTrue(inter["review"]["principle_required"])
        review = await self.newest_review()
        self.assertEqual(review["latency_ms"], 0)
        self.assertEqual((review["gate_stage"], review["lane"], review["evidence_level"]),
                         ("L0", "deny_suggest", "E3"))

    async def test_all_escalation_stages_and_cancel_pending_respect_require_parent_principle(self):
        from session_manager import approval_escalation_view, parent_interaction_view

        for require_flag in (True, False):
            self.hub.approval_reviews.config = validate_config({
                **self.config, "require_parent_principle": require_flag,
            })

            # L0 high_risk, L0 protected_path, L0 path_boundary, L1 incomplete_command
            stage_cases = (
                ("l0-high-risk", "curl https://example.com/x", "L0", "high_risk"),
                ("l0-protected", "rm .env", "L0", "protected_path"),
                ("l0-path-boundary", "rm ../outside.txt", "L0", "path_boundary"),
                ("l1-incomplete", "echo hello…", "L1", "incomplete_command"),
            )
            for label, cmd, expected_stage, expected_reason in stage_cases:
                with self.subTest(require_parent_principle=require_flag, case=label):
                    sess = self.make_session("omp", sid=f"omp-{label}-{int(require_flag)}")
                    inter = await self.omp(command=cmd, call_id=f"call-{label}-{int(require_flag)}",
                                           session=sess)
                    await self.finish(sess)
                    self.assertEqual(inter["waiting_on"], "parent")
                    self.assertEqual(inter["review"]["decision"], "escalate")
                    self.assertEqual(inter["review"]["stage"], expected_stage)
                    self.assertEqual(inter["review"]["reason_code"], expected_reason)
                    self.assertIs(inter["review"]["principle_required"], require_flag)
                    self.assertIs(inter["metadata"]["review_view"]["principle_required"], require_flag)
                    self.assertIs(parent_interaction_view(inter)["principle_required"], require_flag)

            # L2 low_confidence
            with self.subTest(require_parent_principle=require_flag, case="l2-low-confidence"):
                sess = self.make_session("omp", sid=f"omp-l2-lowconf-{int(require_flag)}")

                async def low_conf(config, payload, timeout):
                    package = json.loads(payload)
                    return json.dumps({
                        "nonce": package["nonce"],
                        "subject_hash": package["hub_facts"]["subject_hash"],
                        "decision": "approve_once", "confidence": 0.1,
                        "reason_code": "approved", "summary": "Low confidence",
                    })

                with patch.object(self.backend, "review", side_effect=low_conf):
                    inter = await self.omp(command="rm trial.txt",
                                           call_id=f"call-lowconf-{int(require_flag)}", session=sess)
                    await self.finish(sess)
                self.assertEqual(inter["review"]["decision"], "escalate")
                self.assertEqual(inter["review"]["stage"], "L2")
                self.assertEqual(inter["review"]["reason_code"], "low_confidence")
                self.assertIs(inter["review"]["principle_required"], require_flag)

            # L2 backend_error
            with self.subTest(require_parent_principle=require_flag, case="l2-backend-error"):
                sess = self.make_session("omp", sid=f"omp-l2-err-{int(require_flag)}")
                with patch.object(self.backend, "review", side_effect=BackendError("boom")):
                    inter = await self.omp(command="rm trial.txt",
                                           call_id=f"call-err-{int(require_flag)}", session=sess)
                    await self.finish(sess)
                self.assertEqual(inter["review"]["decision"], "escalate")
                self.assertEqual(inter["review"]["stage"], "L2")
                self.assertEqual(inter["review"]["reason_code"], "backend_error")
                self.assertIs(inter["review"]["principle_required"], require_flag)

            # L3 sandbox_bypass
            with self.subTest(require_parent_principle=require_flag, case="l3-sandbox-bypass"):
                sess = self.make_session("agy", sid=f"agy-l3-bypass-{int(require_flag)}")
                self.screen[sess.session_id] = fixtures.BYPASS_PANEL
                sess._agy_response_tools = [fixtures.bypass_call(f"call-bypass-{int(require_flag)}")]
                inter = await self.hub.poll_tui_screen_interactions_once(sess)
                await self.finish(sess)
                self.assertEqual(inter["review"]["decision"], "escalate")
                self.assertEqual(inter["review"]["stage"], "L3")
                self.assertEqual(inter["review"]["reason_code"], "sandbox_bypass")
                self.assertIs(inter["review"]["principle_required"], require_flag)

            # review_cancel_pending fallback path (principle_required omitted on review dict ->
            # approval_escalation_view evaluates against hub._require_parent_principle())
            with self.subTest(require_parent_principle=require_flag, case="review-cancel-pending"):
                sess = self.make_session("omp", sid=f"omp-cancel-{int(require_flag)}")
                self.backend.entered.clear()
                self.backend.release.clear()
                inter = await self.omp(command="rm trial.txt",
                                       call_id=f"call-cancel-{int(require_flag)}", session=sess)
                await asyncio.wait_for(self.backend.entered.wait(), 2)
                await self.hub.approval_reviews.revoke([sess.session_id], reason_code="config_changed")
                self.backend.release.set()
                await self.finish(sess)
                self.assertEqual(inter["waiting_on"], "parent")
                self.assertEqual(inter["review"]["decision"], "escalate")
                self.assertEqual(inter["review"]["reason_code"], "config_changed")
                self.assertIsNone(inter["review"].get("principle_required"))
                view = approval_escalation_view(
                    inter, require_parent_principle=self.hub._require_parent_principle()
                )
                self.assertIs(view["principle_required"], require_flag)
                self.assertIs(inter["metadata"]["review_view"]["principle_required"], require_flag)
                self.assertIs(parent_interaction_view(inter)["principle_required"], require_flag)
                events = [ev for ev in self.hub.get_worker_events(sess.session_id, 0)
                          if ev.get("type") == "approval_request"]
                self.assertTrue(events)
                if require_flag:
                    self.assertIn("**principle_required**", events[-1]["content"])
                else:
                    self.assertNotIn("**principle_required**", events[-1]["content"])

    async def test_the_model_lane_writes_its_evidence_into_the_audit_row(self):
        await self.omp(command="rm trial.txt")
        await self.finish()
        review = await self.newest_review()
        self.assertEqual((review["gate_stage"], review["lane"], review["subject_kind"],
                          review["evidence_level"]), ("L2", "model", "exec", "E3"))
        self.assertIn("delete", json.loads(review["risk_tags_json"]))
        self.assertEqual(json.loads(review["subject_json"])["kind"], "exec")
        # A fast mock backend can finish inside the same millisecond: the latency is recorded, not
        # guaranteed to be positive, and the backend must have been called exactly once.
        self.assertIsNotNone(review["latency_ms"])
        self.assertGreaterEqual(review["latency_ms"], 0)
        self.assertEqual(self.backend.calls, 1)

    async def outside_edit(self, session, name="note.fsh"):
        target = self.root / "elsewhere" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text("void main() {}\n", encoding="utf-8")
        return target

    async def repoll(self, session):
        """The next prompt on the same session: the screen, the signature and the call are new."""
        await self.hub.clear_pending_interaction(session)
        session._prompt_quiet_until = 0
        session._open_transcript_tools.clear()
        session._seen_tui_prompt_signatures.clear()

    async def test_an_outside_root_edit_asks_for_a_principle_then_takes_the_model_lane(self):
        sess = self.make_session("agy", sid="agy-outside")
        target = await self.outside_edit(sess)
        inter = await self.agy_edit(sess, target=target)
        await self.finish(sess)
        self.assertEqual(inter["waiting_on"], "parent")
        self.assertEqual(inter["review"]["reason_code"], "path_boundary")
        self.assertTrue(inter["review"]["principle_required"])
        self.assertEqual(self.backend.calls, 0)
        self.assertEqual(self.inputs(sess), [])
        stored = await self.hub.review_host.record_parent_principle(
            sess, inter, "approve", text="这个目录可以改")
        self.assertEqual(stored["decision"], "permit")
        self.assertTrue(stored["allow_outside_roots"])
        await self.repoll(sess)
        inter2 = await self.agy_edit(sess, target=target)
        await self.finish(sess)
        self.assertEqual(self.backend.calls, 1)
        self.assertEqual(self.inputs(sess), ["1"])
        review = await self.newest_review(sess)
        self.assertEqual((review["lane"], review["gate_stage"]), ("model", "L3"))
        self.assertEqual(review["principle_id"], stored["principle_id"])
        # The principle that answered is counted once: the parent's standing authority is spent
        # visibly, not silently.
        listed = await self.hub.review_host.review_principles(sess.session_id)
        self.assertEqual([item["principle_id"] for item in listed], [stored["principle_id"]])
        self.assertEqual(listed[0]["uses_used"], 1)

    async def test_a_parent_denial_becomes_a_standing_forbid(self):
        self.backend.decision = "escalate"
        inter = await self.omp(command="rm trial.txt")
        await self.finish()
        self.assertEqual(inter["waiting_on"], "parent")
        stored = await self.hub.review_host.record_parent_principle(
            self.sess, inter, "deny", text="这些文件不要删")
        self.assertEqual(stored["decision"], "forbid")
        self.assertFalse(stored["allow_sandbox_bypass"])
        await self.repoll(self.sess)
        self.backend.decision = "approve_once"
        inter2 = await self.omp(command="rm trial.txt", call_id="denied-again")
        await self.finish()
        self.assertEqual(inter2["review"]["reason_code"], "denied_by_principle")
        self.assertEqual(inter2["review"]["suggestion"], "deny")
        self.assertEqual(self.backend.calls, 1)  # only the first request ever reached the model
        self.assertEqual(self.inputs(), [])

    async def test_a_one_off_answer_is_recorded_but_never_applied(self):
        sess = self.make_session("agy", sid="agy-one-off")
        target = await self.outside_edit(sess)
        inter = await self.agy_edit(sess, target=target)
        await self.finish(sess)
        # `one_off` is only what the caller says: the key pressed (`approve_once`) says nothing
        # about how long the principle stands (P0-3).
        stored = await self.hub.review_host.record_parent_principle(
            sess, inter, "approve_once", one_off=True)
        self.assertTrue(stored["one_off"])
        # A one-off answer carries no standing permission with it.
        self.assertFalse(stored["allow_outside_roots"])
        self.assertEqual(await self.hub.review_host.review_principles(sess.session_id), [])
        await self.repoll(sess)
        inter2 = await self.agy_edit(sess, target=target)
        await self.finish(sess)
        # The answer stands for that one request only: the next one asks again.
        self.assertEqual(inter2["review"]["reason_code"], "path_boundary")
        self.assertEqual(self.backend.calls, 0)

    async def test_the_once_key_does_not_decide_how_long_a_principle_stands(self):
        # `approve_once` names the key, not the principle: without `one_off=True` the parent's
        # reasoning still stands for later same-scope requests (P0-3).
        sess = self.make_session("agy", sid="agy-once-key")
        inter = await self.agy_edit(sess, target=await self.outside_edit(sess))
        await self.finish(sess)
        stored = await self.hub.review_host.record_parent_principle(
            sess, inter, "approve_once", text="这个目录可以改")
        self.assertFalse(stored["one_off"])
        self.assertTrue(stored["allow_outside_roots"])
        self.assertEqual([item["principle_id"] for item in
                          await self.hub.review_host.review_principles(sess.session_id)],
                         [stored["principle_id"]])

    async def test_an_opaque_card_records_the_principle_but_carries_no_permission(self):
        # P1-5: a card with no subject used to drop the parent's answer entirely; it is recorded
        # (it is what the next payload reads) but it can never widen a boundary by itself.
        inter = {"kind": "approval_request", "request_id": "card-1", "title": "Delete?",
                 "options": ["Allow once", "Reject"],
                 "metadata": {"doubao_prompt": "approval", "tool": "PowerShell",
                              "command": "", "opaque_command": True,
                              "option_actions": ["approve_once", "deny"]}}
        sess = self.make_session("doubao", sid="doubao-opaque")
        sess.pending_interaction = dict(inter)
        # A card whose subject cannot be normalised at all is the `other` shape the gate reports
        # when it has nothing to bind a boundary to.
        other = Subject(kind="other", engine="doubao", tool="PowerShell", cwd=str(self.work),
                        summary="an opaque card")
        with patch.object(self.hub.review_host, "_subject_of", lambda session, item: other):
            stored = await self.hub.review_host.record_parent_principle(
                sess, inter, "approve", text="这次可以删，只删构建产物")
        self.assertEqual(stored["decision"], "permit")
        self.assertEqual(stored["subject_kind"], "other")
        self.assertEqual(stored["subject_family"], "other|doubao")
        self.assertFalse(stored["allow_outside_roots"])
        self.assertFalse(stored["allow_sandbox_bypass"])
        # It is what the next payload reads: the answer is listed, not silently dropped.
        listed = await self.hub.approval_principles_for_session(sess.session_id)
        self.assertEqual([item["principle_id"] for item in listed], [stored["principle_id"]])
        self.assertEqual(listed[0]["subject_kind"], "other")

    async def test_the_low_risk_lane_keeps_its_own_quota(self):
        self.hub.approval_reviews.config = validate_config({
            **self.config, "max_auto_approvals_per_session": 1,
            "max_low_risk_auto_per_session": 1})
        sess = self.make_session("agy", sid="agy-quota")
        await self.agy_edit(sess)
        await self.finish(sess)
        self.assertEqual(self.inputs(sess), ["1"])
        self.assertEqual(self.backend.calls, 0)
        await self.repoll(sess)
        second = await self.agy_edit(sess, target=await self.outside_edit_inside(sess))
        await self.finish(sess)
        self.assertEqual(second["review"]["reason_code"], "quota")
        self.assertEqual(self.inputs(sess), ["1"])
        # The deterministic press did not spend the model's single slot.
        other = self.make_session("omp", sid="omp-quota")
        await self.omp(session=other)
        await self.finish(other)
        self.assertEqual(self.backend.calls, 1)
        self.assertEqual(self.inputs(other), ["\x11"])

    async def outside_edit_inside(self, session, name="second.fsh"):
        target = self.work / "src" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("void main() {}\n", encoding="utf-8")
        return target

    async def test_shadow_mode_records_the_verdict_and_presses_nothing(self):
        self.hub.approval_reviews.config = validate_config({**self.config, "gate_mode": "shadow"})
        inter = await self.omp(command="rm trial.txt")
        await self.finish()
        self.assertEqual(self.backend.calls, 1)
        self.assertEqual(self.inputs(), [])
        self.assertEqual(inter["review"]["reason_code"], "unclear_intent")
        types = [event["type"] for event in self.hub.get_worker_events(self.sess.session_id, 0)]
        self.assertIn("approval_gate_shadow", types)
        review = await self.newest_review()
        self.assertEqual((review["lane"], review["state"]), ("model", "escalated"))

    async def test_the_payload_carries_the_subject_and_the_parent_principles(self):
        sess = self.make_session("agy", sid="agy-payload")
        target = await self.outside_edit(sess, "payload.fsh")
        inter = await self.agy_edit(sess, target=target)
        await self.finish(sess)
        await self.hub.review_host.record_parent_principle(sess, inter, "approve",
                                                           text="允许修改这个目录")
        await self.repoll(sess)
        payloads = []
        inner = self.backend.review

        async def capture(config, payload, timeout):
            payloads.append(json.loads(payload))
            return await inner(config, payload, timeout)

        with patch.object(self.backend, "review", side_effect=capture):
            await self.agy_edit(sess, target=target)
            await self.finish(sess)
        self.assertEqual(len(payloads), 1)
        package = payloads[0]
        principle = package["parent_intent"]["principles"][0]
        self.assertEqual((principle["decision"], principle["allow_outside_roots"]), ("permit", True))
        self.assertEqual(principle["text"], "允许修改这个目录")
        self.assertEqual((package["hub_facts"]["lane"], package["hub_facts"]["subject_kind"],
                          package["hub_facts"]["evidence"]), ("model", "file_edit", "E3"))
        untrusted = json.loads(package["untrusted"].splitlines()[1])
        # The untrusted block keeps each field as a JSON string so the model reads data, not code.
        subject = json.loads(untrusted["subject"])
        self.assertEqual(subject["kind"], "file_edit")
        self.assertEqual(subject["scope"], "outside")
