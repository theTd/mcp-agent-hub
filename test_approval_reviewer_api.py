import asyncio
import importlib
import json
import os
from unittest.mock import patch

from fastmcp import Client
import httpx

from approval_reviewer_backend import ReviewerBackend
from approval_reviewer_config import serialize_config
import test_approval_reviewer_integration as fixtures
from session_manager import AgentSession, HubSessionManager


class ReviewerApiTests(fixtures.IntegrationCase):
    endpoint = "/api/approval-reviewer"
    key = "fixture-review-key-a1b2"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch.dict(os.environ, {
            "HUB_DATA_DIR": str(self.hub.data_dir),
            "HUB_REVIEWER_API_KEY": "",
        }))
        with patch.object(HubSessionManager, "_initial_discovery", lambda _: None):
            self.server = importlib.import_module("server")
        self.enterContext(patch.object(self.server, "hub", self.hub))
        self.enterContext(patch("approval_reviewer_secrets.storage_supported", return_value=True))
        self.enterContext(patch("approval_reviewer_secrets._dpapi",
                                side_effect=lambda data, protect: bytes(value ^ 0xA5 for value in data)))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.server.app), base_url="http://127.0.0.1"
        ))

    def config_payload(self):
        return serialize_config(self.hub.approval_reviews.config)

    async def update(self, payload, expected=200):
        response = await self.client.put(self.endpoint, json=payload)
        self.assertEqual(response.status_code, expected, response.text)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response.json()

    async def test_key_mutations_require_a_direct_local_peer_and_same_origin_when_present(self):
        origin = "http://127.0.0.1"
        saved = await self.client.put(self.endpoint, headers={"Origin": origin},
                                      json={**self.config_payload(), "api_key": self.key})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.headers["Cache-Control"], "no-store")
        before = self.hub.reviewer_secrets.path.read_bytes()
        for peer, headers in (
            ("203.0.113.10", {}),
            ("127.0.0.1", {"Host": "example.invalid"}),
            ("127.0.0.1", {"Origin": "http://localhost"}),
            ("127.0.0.1", {"Origin": "http://127.0.0.1:4444"}),
            ("127.0.0.1", {"X-Forwarded-Host": "127.0.0.1"}),
            ("127.0.0.1", {"Forwarded": "for=127.0.0.1"}),
        ):
            for body in ({"api_key": "rotated-key"}, {"clear_saved_key": True}):
                with self.subTest(peer=peer, headers=headers, body=body):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=self.server.app, client=(peer, 12345)),
                        base_url=origin,
                    ) as client:
                        res = await client.put(self.endpoint, headers=headers, json=body)
                    self.assertEqual(res.status_code, 403, res.text)
                    self.assertEqual(res.headers["Cache-Control"], "no-store")
                    self.assertEqual(self.hub.reviewer_secrets.path.read_bytes(), before)
        cleared = await self.client.put(self.endpoint, headers={"Origin": origin},
                                        json={"clear_saved_key": True})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertFalse(cleared.json()["secret_status"]["has_saved_key"])

    async def test_reviewer_save_preserves_untouched_gate_fields(self):
        gates = {"gate_mode": "shadow", "require_parent_principle": False,
                 "max_low_risk_auto_per_session": 12}
        await self.update({**self.config_payload(), **gates, "api_key": self.key})
        draft = self.config_payload()
        for field in gates:
            del draft[field]
        saved = await self.update({**draft, "min_confidence": 0.7})
        self.assertEqual(saved["config"]["min_confidence"], 0.7)
        self.assertEqual({field: saved["config"][field] for field in gates}, gates)
        self.assertTrue(saved["secret_status"]["has_saved_key"])

    async def test_get_redacts_legacy_headers_and_put_validates_before_mutating(self):
        doc = json.loads(self.hub.profiles_path.read_text(encoding="utf-8"))
        legacy = "fixture-static-secret"
        doc["approval_reviewer"]["backend"]["extra_headers"] = {"X-Private": legacy}
        self.hub._write_profiles_file(doc)
        self.hub.load_profiles(discovery={})
        await asyncio.sleep(0)
        saved = await self.update({**self.config_payload(), "api_key": self.key})
        profile_before = self.hub.profiles_path.read_bytes()
        secret_before = self.hub.reviewer_secrets.path.read_bytes()
        response = await self.client.get(self.endpoint)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertNotIn(legacy, response.text)
        self.assertNotIn(self.key, response.text)
        self.assertNotIn(self.key.encode(), profile_before)
        self.assertEqual(saved["config"]["backend"]["extra_headers"], {"X-Private": {"redacted": True}})
        self.assertEqual(saved["secret_status"]["active_key_source"], "saved")
        self.assertEqual(json.loads(profile_before)["concurrency"], doc["concurrency"])
        meta = {entry["engine"]: entry["supported"] for entry in saved["engines_meta"]}
        self.assertEqual(meta, dict.fromkeys(("omp", "agy", "doubao", "codex", "claude", "kimi"), True))
        self.assertTrue(all(saved["config"]["engines"].values()))
        for entry in saved["engines_meta"]:
            if entry["engine"] in ("claude", "codex"):
                self.assertIn("approval_mode=ask", entry["reason"])

        for mutation in (
            {"max_inflight_total": 0, "clear_saved_key": True},
            {"engines": {"claude": "true"}, "api_key": "replacement"},
            {"api_key": None, "clear_saved_key": True},
            {"backend": {**saved["config"]["backend"], "extra_headers": {"X-Private": "raw"}}},
            {"backend": {**saved["config"]["backend"], "base_url": "https://other.invalid/v1"}},
        ):
            await self.update({**self.config_payload(), **mutation}, 400)
            self.assertEqual(self.hub.profiles_path.read_bytes(), profile_before)
            self.assertEqual(self.hub.reviewer_secrets.path.read_bytes(), secret_before)
            self.assertEqual(self.hub.approval_reviews.authority_revision, saved["authority_revision"])

        with patch.object(self.hub, "_write_profiles_file", side_effect=OSError("fixture")):
            await self.update({**self.config_payload(), "api_key": "replacement"}, 500)
        self.assertEqual(self.hub.reviewer_secrets.path.read_bytes(), secret_before)
        self.assertEqual(self.hub.profiles_path.read_bytes(), profile_before)
        self.assertEqual(self.hub.approval_reviews.authority_revision, saved["authority_revision"])

    async def test_probe_uses_only_saved_endpoint_and_returns_fixed_error_shape(self):
        saved = await self.update({**self.config_payload(), "api_key": self.key})
        calls = []

        def upstream(request):
            calls.append(request)
            return httpx.Response(401, text=f"arbitrary upstream error with {self.key}")

        self.hub.approval_reviews.backend = ReviewerBackend(
            secrets=self.hub.reviewer_secrets, transport=httpx.MockTransport(upstream)
        )
        expected_fields = {"ok", "latency_ms", "protocol", "model", "error_code"}
        for field, value in {"base_url": "https://other.invalid", "use_env_proxy": False,
                             "api_key_env": "OTHER_KEY", "extra_headers": {"X-Fake": "x"}}.items():
            response = await self.client.post(self.endpoint + "/test", json={field: value})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(set(response.json()), expected_fields)
            self.assertEqual(response.json()["error_code"], "invalid_request")
        self.assertEqual(calls, [])

        response = await self.client.post(self.endpoint + "/test", json={})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(set(response.json()), expected_fields)
        self.assertEqual(response.json()["error_code"], "auth_failed")
        self.assertNotIn(self.key, response.text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(str(calls[0].url), saved["config"]["backend"]["base_url"] + "/chat/completions")
        self.assertEqual(calls[0].headers["Authorization"], "Bearer " + self.key)
        self.assertEqual(set(json.loads(calls[0].content)), {"model", "messages"})

    async def test_global_engine_and_key_updates_revoke_inflight(self):
        initial = self.config_payload()
        for mutation in ({"enabled": False}, {"engines": {"omp": False}},
                         {"api_key": "second-fixture-key"}, {"clear_saved_key": True}):
            with self.subTest(mutation=set(mutation)):
                await self.update({**initial, "api_key": self.key})
                self.backend.entered.clear()
                self.backend.release.clear()
                interaction = await self.omp(call_id="call-" + next(iter(mutation)))
                await asyncio.wait_for(self.backend.entered.wait(), 2)
                old = self.hub.approval_reviews.authority_revision
                changed = await self.update({**initial, **mutation})
                self.assertGreater(changed["authority_revision"], old)
                self.assertEqual(interaction["waiting_on"], "parent")
                self.backend.release.set()
                await self.finish()
                self.assertEqual(self.inputs(), [])
                await self.hub.clear_pending_interaction(self.sess)
                self.sess._prompt_quiet_until = 0
                self.sess._open_transcript_tools.clear()

    async def test_engine_switch_and_key_rotation_revoke_each_adapter(self):
        initial = self.config_payload()
        for engine in initial["engines"]:
            for change in ("disable", "rotate"):
                with self.subTest(engine=engine, change=change):
                    sess = self.make_session(engine, f"{engine}-{change}")
                    await self.update({**initial, "api_key": self.key})
                    self.backend.entered.clear()
                    self.backend.release.clear()
                    inter = (await self.omp(session=sess, call_id=sess.session_id) if engine == "omp"
                             else await getattr(self, engine)(sess))
                    await asyncio.wait_for(self.backend.entered.wait(), 2)
                    revision = self.hub.approval_reviews.authority_revision
                    mutation = ({"engines": {**initial["engines"], engine: False}} if change == "disable"
                                else {"api_key": "rotated-fixture-key"})
                    updated = await self.update({**initial, **mutation})
                    self.assertGreater(updated["authority_revision"], revision)
                    self.backend.release.set()
                    await self.finish(sess)
                    self.assertEqual(inter["waiting_on"], "parent")
                    self.assertEqual(len(self.approvals(sess)), 1)
                    self.assertEqual(self.inputs(sess), [])

    async def test_session_reopen_cannot_revive_cancelled_review_and_mcp_controls_same_switch(self):
        entered, release = asyncio.Event(), asyncio.Event()
        review = self.backend.review

        async def late_verdict(*args):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return await review(*args)

        route = f"/api/sessions/{self.sess.session_id}/approval-reviewer"
        approvals_before = len(self.approvals())
        with patch.object(self.backend, "review", side_effect=late_verdict):
            interaction = await self.omp()
            await asyncio.wait_for(entered.wait(), 2)
            task = self.hub.approval_reviews.instances[self.sess.session_id].task
            before = self.hub.approval_reviews.authority_revision
            response = await self.client.put(route, json={"enabled": False})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["approval_reviewer_status"]["reason"], "not_opted_in")
            self.assertGreater(self.hub.approval_reviews.authority_revision, before)
            async with Client(self.server.mcp) as mcp:
                result = await mcp.call_tool("set_subagent_approval_reviewer", {
                    "session_id": self.sess.session_id, "enabled": True, "notes": "fixture",
                })
            self.assertFalse(result.is_error)
            self.assertTrue(self.hub.approval_reviewer_status_view(self.sess)["active"])
            release.set()
            await asyncio.wait_for(task, 2)
        self.assertEqual(self.inputs(), [])
        self.assertEqual(interaction["waiting_on"], "parent")
        self.assertEqual(len(self.approvals()), approvals_before + 1)

    async def test_default_enabled_survives_get_put_and_key_only_saves(self):
        saved = await self.update({**self.config_payload(), "default_enabled": True, "api_key": self.key})
        self.assertIs(saved["config"]["default_enabled"], True)
        stored = json.loads(self.hub.profiles_path.read_text(encoding="utf-8"))["approval_reviewer"]
        self.assertIs(stored["default_enabled"], True)
        response = await self.client.get(self.endpoint)
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json()["config"]["default_enabled"], True)

        # A key-only save rebuilds the document from the current configuration, so the flag stays.
        cleared = await self.update({"clear_saved_key": True})
        self.assertIs(cleared["config"]["default_enabled"], True)
        self.assertFalse(cleared["secret_status"]["has_saved_key"])
        stored = json.loads(self.hub.profiles_path.read_text(encoding="utf-8"))["approval_reviewer"]
        self.assertIs(stored["default_enabled"], True)

        before = self.hub.profiles_path.read_bytes()
        for value in (0, 1, "true", None, []):
            with self.subTest(value=value):
                await self.update({**self.config_payload(), "default_enabled": value}, 400)
                self.assertEqual(self.hub.profiles_path.read_bytes(), before)

    async def test_default_enabled_reaches_console_preview_and_mcp_spawns(self):
        await self.update({**self.config_payload(), "default_enabled": True, "api_key": self.key})
        preview = await self.client.post("/api/launch-preview", json={"profile_id": "omp"})
        body = preview.json()
        self.assertTrue(body["ok"], preview.text)
        self.assertIs(body["approval_reviewer"]["enabled"], True)
        optout = await self.client.post("/api/launch-preview", json={
            "profile_id": "omp", "approval_reviewer": {"enabled": False},
        })
        self.assertIs(optout.json()["approval_reviewer"]["enabled"], False)

        with patch.object(AgentSession, "start_pty"), patch.object(self.hub, "_schedule", lambda coro: coro.close()):
            response = await self.client.post("/api/sessions", json={"profile_id": "kimi"})
            self.assertEqual(response.status_code, 200, response.text)
            session = self.hub.sessions[response.json()["session"]["session_id"]]
            self.assertIs(session.profile_snapshot["approval_reviewer"]["enabled"], True)

            # An engine the reviewer does not support stays closed and the launch still succeeds.
            response = await self.client.post("/api/sessions", json={"profile_id": "pwsh"})
            self.assertEqual(response.status_code, 200, response.text)
            session = self.hub.sessions[response.json()["session"]["session_id"]]
            self.assertIs(session.profile_snapshot["approval_reviewer"]["enabled"], False)

            async with Client(self.server.mcp) as mcp:
                result = await mcp.call_tool("spawn_subagent", {
                    "agent_type": "kimi", "leaf_worker": True, "task": "fixture default opt-in",
                })
            data = result.data if result.data is not None else json.loads(result.content[0].text)
            spawned = self.hub.sessions[data["session_id"]]
            self.assertIs(spawned.profile_snapshot["approval_reviewer"]["enabled"], True)
            self.assertFalse(result.is_error)

    async def test_actual_state_and_reasons(self):
        cfg = self.config_payload()
        status = self.hub.approval_reviewer_status_view
        self.assertEqual(status(self.sess), {"requested": True, "active": True, "reason": "active"})
        for mode, reason in (("bypass", "bypass_mode"), ("auto", "native_auto")):
            self.sess.profile_snapshot["approval_mode"] = mode
            self.assertEqual(status(self.sess)["reason"], reason)
            self.assertFalse(self.hub.approval_reviews.supports(self.sess))
        self.sess.profile_snapshot["approval_mode"] = "ask"
        await self.update({**cfg, "engines": {"omp": False}})
        self.assertEqual(status(self.sess)["reason"], "engine_disabled")
        await self.update({**cfg, "enabled": False})
        self.assertEqual(status(self.sess)["reason"], "global_disabled")
        self.assertEqual(status(self.make_session("claude"))["reason"], "global_disabled")
        await self.update(cfg)
        self.hub.approval_reviews.backend = ReviewerBackend(secrets=self.hub.reviewer_secrets)
        self.assertEqual(status(self.sess)["reason"], "missing_credentials")


class PrincipleApiTests(fixtures.IntegrationCase):
    """The forced principle over HTTP, the two audiences of one endpoint and the principle routes."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch.dict(os.environ, {
            "HUB_DATA_DIR": str(self.hub.data_dir),
            "HUB_REVIEWER_API_KEY": "",
        }))
        with patch.object(HubSessionManager, "_initial_discovery", lambda _: None):
            self.server = importlib.import_module("server")
        self.enterContext(patch.object(self.server, "hub", self.hub))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.server.app), base_url="http://127.0.0.1"
        ))
        self.principle = "只放行本仓库内绕过沙箱的临时清理，删除仓库和推送一律问我"

    async def escalated(self, sid):
        sess = self.make_session("agy", sid=sid)
        self.screen[sess.session_id] = fixtures.BYPASS_PANEL
        sess._agy_response_tools = [fixtures.bypass_call("call-bypass-1")]
        inter = await self.hub.poll_tui_screen_interactions_once(sess)
        await self.finish(sess)
        self.assertEqual(inter["waiting_on"], "parent")
        return sess, inter

    def respond_url(self, sess):
        return f"/api/sessions/{sess.session_id}/respond"

    async def test_an_agent_entry_without_a_principle_is_a_400_and_presses_nothing(self):
        sess, inter = await self.escalated("agy-api-principle-required")
        response = await self.client.post(self.respond_url(sess), json={
            "decision": "approve", "request_id": inter["request_id"], "agent_entry": True,
        })
        self.assertEqual(response.status_code, 400, response.text)
        body = response.json()
        self.assertEqual(body["error"], "principle_required")
        self.assertIn("approval_principle", body["message"])
        self.assertEqual(self.inputs(sess), [])
        self.assertIn("pending_interaction", sess.to_dict())

        header_only = await self.client.post(
            self.respond_url(sess),
            json={"decision": "approve", "request_id": inter["request_id"]},
            headers={"X-Hub-Agent-Entry": "1"},
        )
        self.assertEqual(header_only.status_code, 400, header_only.text)
        self.assertEqual(header_only.json()["error"], "principle_required")
        self.assertEqual(self.inputs(sess), [])

    async def test_a_console_answer_is_never_blocked(self):
        sess, inter = await self.escalated("agy-api-console")
        self.assertTrue(inter["metadata"]["review_view"]["principle_required"])
        response = await self.client.post(self.respond_url(sess), json={
            "decision": "approve", "request_id": inter["request_id"],
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.inputs(sess), ["1"])

    async def test_unmarked_console_principle_is_recorded_and_revocable_by_its_group(self):
        sess, inter = await self.escalated("agy-api-human-principle")
        sess.profile_snapshot["spawn_group"] = " project-a "
        sibling = self.make_session("agy", sid="agy-api-human-sibling")
        sibling.profile_snapshot["group_name"] = "project-a"
        outsider = self.make_session("agy", sid="agy-api-human-outsider")
        response = await self.client.post(self.respond_url(sess), json={
            "decision": "approve", "request_id": inter["request_id"],
            "approval_principle": self.principle, "principle_group_scope": True,
        })
        self.assertEqual(response.status_code, 200, response.text)
        recorded = response.json()["response"]["principle_recorded"]
        self.assertEqual((recorded["decision"], recorded["text"], recorded["group_name"]),
                         ("permit", self.principle, "project-a"))
        self.assertTrue(recorded["allow_sandbox_bypass"])
        self.assertFalse(recorded["one_off"])
        self.assertEqual(self.inputs(sess), ["1"])

        def url(session, *, item=False):
            base = f"/api/sessions/{session.session_id}/approval-principles"
            return f"{base}/{recorded['principle_id']}" if item else base

        for member in (sess, sibling):
            listed = await self.client.get(url(member))
            self.assertEqual([row["principle_id"] for row in listed.json()["principles"]],
                             [recorded["principle_id"]])
        self.assertEqual((await self.client.get(url(outsider))).json()["principles"], [])
        self.assertEqual((await self.client.delete(url(outsider, item=True))).status_code, 404)
        self.assertEqual((await self.client.delete(url(sibling, item=True))).status_code, 200)
        self.assertEqual((await self.client.get(url(sess))).json()["principles"], [])

    async def test_unmarked_console_one_off_principle_is_recorded_without_standing_permission(self):
        sess, inter = await self.escalated("agy-api-human-one-off")
        response = await self.client.post(self.respond_url(sess), json={
            "decision": "approve", "request_id": inter["request_id"],
            "approval_principle": self.principle, "principle_one_off": True,
        })
        self.assertEqual(response.status_code, 200, response.text)
        recorded = response.json()["response"]["principle_recorded"]
        self.assertEqual((recorded["decision"], recorded["text"]), ("permit", self.principle))
        self.assertTrue(recorded["one_off"])
        self.assertFalse(recorded["allow_sandbox_bypass"])
        url = f"/api/sessions/{sess.session_id}/approval-principles"
        self.assertEqual((await self.client.get(url)).json()["principles"], [])
        self.assertEqual((await self.client.delete(f"{url}/{recorded['principle_id']}")).status_code, 200)

    async def test_a_principle_from_http_is_recorded_then_listed_then_revoked(self):
        sess, inter = await self.escalated("agy-api-principle")
        response = await self.client.post(
            self.respond_url(sess),
            json={"decision": "approve", "request_id": inter["request_id"],
                  "approval_principle": self.principle, "agent_entry": True},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()["response"]
        self.assertEqual(body["principle_recorded"]["decision"], "permit")
        self.assertEqual(self.inputs(sess), ["1"])

        listed = await self.client.get(f"/api/sessions/{sess.session_id}/approval-principles")
        self.assertEqual(listed.status_code, 200)
        principles = listed.json()["principles"]
        self.assertEqual(len(principles), 1)
        self.assertEqual(principles[0]["text"], self.principle)
        self.assertTrue(principles[0]["allow_sandbox_bypass"])

        revoked = await self.client.delete(
            f"/api/sessions/{sess.session_id}/approval-principles/{principles[0]['principle_id']}")
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual((await self.client.get(
            f"/api/sessions/{sess.session_id}/approval-principles")).json()["principles"], [])

    async def test_unknown_sessions_and_ids_read_as_empty_or_404(self):
        missing = await self.client.get("/api/sessions/no-such-session/approval-principles")
        self.assertEqual(missing.status_code, 200)
        self.assertEqual(missing.json()["principles"], [])
        gone = await self.client.delete(
            "/api/sessions/no-such-session/approval-principles/pr_none")
        self.assertEqual(gone.status_code, 404)

    async def test_an_agent_deny_requires_a_principle_while_console_deny_stays_ungated(self):
        sess, inter = await self.escalated("agy-api-deny")
        refused = await self.client.post(self.respond_url(sess), json={
            "decision": "deny", "request_id": inter["request_id"], "agent_entry": True,
        })
        self.assertEqual(refused.status_code, 400, refused.text)
        self.assertEqual(refused.json()["error"], "principle_required")
        self.assertEqual(self.inputs(sess), [])

        refused_answer = await self.client.post(self.respond_url(sess), json={
            "answer": "deny", "request_id": inter["request_id"], "agent_entry": True,
        })
        self.assertEqual(refused_answer.status_code, 400, refused_answer.text)
        self.assertEqual(refused_answer.json()["error"], "principle_required")
        self.assertEqual(self.inputs(sess), [])

        forbid_principle = "禁止绕过沙箱执行删除命令，此类请求一律拒绝"
        # Principle alone without deny_reason is still refused by the universal deny-reason gate.
        missing_reason = await self.client.post(self.respond_url(sess), json={
            "decision": "deny", "request_id": inter["request_id"], "agent_entry": True,
            "approval_principle": forbid_principle,
        })
        self.assertEqual(missing_reason.status_code, 400, missing_reason.text)
        self.assertEqual(missing_reason.json()["error"], "deny_reason_required")
        self.assertEqual(missing_reason.json()["code"], "deny_reason_required")
        self.assertEqual(missing_reason.json()["reason_code"], "deny_reason_required")
        self.assertEqual(self.inputs(sess), [])

        response = await self.client.post(self.respond_url(sess), json={
            "decision": "deny", "request_id": inter["request_id"], "agent_entry": True,
            "deny_reason": "不要删除这个目录，改为先列出内容",
            "approval_principle": forbid_principle,
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(self.inputs(sess)), 1)
        body = response.json()["response"]
        self.assertEqual(body["deny_reason_delivery"], "scheduled")
        self.assertEqual(body["principle_recorded"]["decision"], "forbid")
        self.assertEqual(body["principle_recorded"]["text"], forbid_principle)

        # Human console (no agent_entry mark): optional for BOTH approval_principle and deny_reason.
        # A bare deny succeeds without deny_reason_delivery and records the fallback forbid;
        # supplying an optional deny_reason still auto-sends it and records it as the forbid text.
        sess_human_bare, inter_human_bare = await self.escalated("agy-api-console-deny-bare")
        human_bare = await self.client.post(self.respond_url(sess_human_bare), json={
            "decision": "deny", "request_id": inter_human_bare["request_id"],
        })
        self.assertEqual(human_bare.status_code, 200, human_bare.text)
        self.assertEqual(len(self.inputs(sess_human_bare)), 1)
        bare_body = human_bare.json()["response"]
        self.assertNotIn("deny_reason_delivery", bare_body)
        self.assertEqual(bare_body["principle_recorded"]["decision"], "forbid")

        sess_human, inter_human = await self.escalated("agy-api-console-deny")
        human = await self.client.post(self.respond_url(sess_human), json={
            "decision": "deny", "deny_reason": "不要删除工作区外文件，先只读排查",
            "request_id": inter_human["request_id"],
        })
        self.assertEqual(human.status_code, 200, human.text)
        self.assertEqual(len(self.inputs(sess_human)), 1)
        human_body = human.json()["response"]
        self.assertEqual(human_body["deny_reason_delivery"], "scheduled")
        self.assertEqual(human_body["principle_recorded"]["decision"], "forbid")
        self.assertEqual(human_body["principle_recorded"]["text"],
                         "不要删除工作区外文件，先只读排查")

    async def test_the_free_text_answer_is_gated_exactly_like_a_decision(self):
        # `answer="approve"` is routed through the same responder as `decision="approve"`; before
        # the fix it skipped the principle gate and pressed the key (P0-1).
        sess, inter = await self.escalated("agy-api-answer-gate")
        refused = await self.client.post(self.respond_url(sess), json={
            "answer": "approve", "request_id": inter["request_id"], "agent_entry": True,
        })
        self.assertEqual(refused.status_code, 400, refused.text)
        self.assertEqual(refused.json()["error"], "principle_required")
        self.assertEqual(self.inputs(sess), [])

        answered = await self.client.post(self.respond_url(sess), json={
            "answer": "approve", "request_id": inter["request_id"],
            "approval_principle": self.principle, "agent_entry": True,
        })
        self.assertEqual(answered.status_code, 200, answered.text)
        self.assertEqual(self.inputs(sess), ["1"])
        self.assertEqual(answered.json()["response"]["principle_recorded"]["decision"], "permit")
