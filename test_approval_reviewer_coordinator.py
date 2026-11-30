import asyncio
import time
from unittest.mock import patch

from approval_reviewer_backend import BackendError
from approval_reviewer_config import validate_config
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
