"""Engine-level enable switch: persistence, default-on, launch/MCP/archive filtering and HTTP validation."""
import asyncio
import importlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from session_manager import HubSessionManager

DISCOVERY = {
    "engines": {
        "codex": {
            "engine": "codex", "name": "Codex", "installed": True, "binary": "codex",
            "available_models": ["gpt-5", "gpt-4"], "default_model": "gpt-5",
            "available_thinking_levels": ["low", "high"],
        },
        "claude": {
            "engine": "claude", "name": "Claude Code", "installed": True, "binary": "claude",
            "available_models": ["claude-a"], "default_model": "claude-a",
            "available_thinking_levels": ["low", "high"],
        },
        "doubao": {
            "engine": "doubao", "name": "豆包 CLI", "installed": True, "binary": "doubao",
            "available_models": ["9", "seed-lite-7b"], "default_model": "9",
            "default_thinking_level": "high", "available_thinking_levels": ["low", "medium", "high"],
            "model_details": [
                {"id": "9", "display_name": "Auto", "supported_thinking_levels": ["low", "medium", "high"],
                 "default_thinking_level": "high"},
            ],
        },
    }
}


class EngineToggleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="hub-engine-toggle-")
        self.root = Path(self.temp.name)
        self.profiles = self.root / "agent_profiles.json"
        self._write_profiles({
            "profiles": {
                "codex": {"engine": "codex", "enabled": True, "default_model": "gpt-5"},
                "claude": {"engine": "claude", "enabled": True, "default_model": "claude-a"},
            },
            "engine_policies": {"codex": {"disabled_models": ["gpt-4"], "model_notes": {"gpt-5": "fast"}}},
            "global_routing_instructions": "keep me",
            "subagent_idle_timeout_minutes": 5,
        })
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(self.profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        self.hub.load_profiles(discovery=DISCOVERY)

        os.environ["HUB_DATA_DIR"] = str(self.root)
        with patch("session_manager.HubSessionManager", return_value=self.hub):
            self.server = importlib.import_module("server")
        self.hub_patch = patch.object(self.server, "hub", self.hub)
        self.hub_patch.start()

    async def asyncTearDown(self):
        self.hub_patch.stop()
        self.temp.cleanup()

    def _write_profiles(self, data):
        self.profiles.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def _read_profiles(self):
        return json.loads(self.profiles.read_text(encoding="utf-8"))

    def test_doubao_engine_toggles_and_persists(self):
        self.assertTrue(self.hub.engine_enabled("doubao"))
        self.assertIn("doubao", self.hub.get_enabled_profiles())
        self.hub.set_engine_enabled("doubao", False)
        self.assertFalse(self.hub.engine_enabled("doubao"))
        self.assertFalse(self.hub.engines_catalog["doubao"]["enabled"])
        self.assertNotIn("doubao", self.hub.get_enabled_profiles())
        self.hub.set_engine_enabled("doubao", True)
        self.assertTrue(self.hub.engine_enabled("doubao"))
        launch = self.hub.resolve_launch("doubao", cwd=str(self.root))
        self.assertEqual(launch["engine"], "doubao")

    def test_default_is_enabled_and_catalog_reports_it(self):
        self.assertTrue(self.hub.engine_enabled("codex"))
        self.assertTrue(self.hub.engines_catalog["codex"]["enabled"])
        self.assertIn("codex", self.hub.get_enabled_profiles())
        self.hub.load_profiles(discovery=DISCOVERY)
        self.assertTrue(self.hub.engine_enabled("codex"))

        self._write_profiles({"profiles": {"codex": {"engine": "codex", "enabled": True}}})
        self.hub.load_profiles(discovery=DISCOVERY)
        self.assertTrue(self.hub.engine_enabled("codex"))
        self.assertTrue(self.hub.engines_catalog["codex"]["enabled"])
        self.assertIn("codex", self.hub.get_enabled_profiles())

    def test_toggle_persists_and_preserves_model_policy(self):
        info = self.hub.set_engine_enabled("codex", False)
        self.assertFalse(info["enabled"])
        self.assertFalse(self.hub.engine_enabled("codex"))
        self.assertFalse(self.hub.engines_catalog["codex"]["enabled"])

        saved = self._read_profiles()
        policy = saved["engine_policies"]["codex"]
        self.assertIs(policy["enabled"], False)
        self.assertEqual(policy["disabled_models"], ["gpt-4"])
        self.assertEqual(policy["model_notes"], {"gpt-5": "fast"})
        self.assertEqual(saved["global_routing_instructions"], "keep me")
        self.assertEqual(saved["subagent_idle_timeout_minutes"], 5)

        with self.assertRaisesRegex(ValueError, "布尔值"):
            self.hub.set_engine_enabled("codex", 0)
        self.assertIs(self._read_profiles()["engine_policies"]["codex"]["enabled"], False)
        self.assertFalse(self.hub.engine_enabled("codex"))

        self.hub.set_engine_enabled("codex", True)
        self.assertTrue(self.hub.engine_enabled("codex"))
        self.assertIs(self._read_profiles()["engine_policies"]["codex"]["enabled"], True)
        self.assertEqual(self._read_profiles()["engine_policies"]["codex"]["disabled_models"], ["gpt-4"])

    def test_disabled_engine_is_filtered_from_mcp_routing_and_launch(self):
        self.hub.set_engine_enabled("codex", False)

        self.assertNotIn("codex", self.hub.get_enabled_profiles())
        self.assertIn("claude", self.hub.get_enabled_profiles())
        self.assertNotIn("codex", self.hub.get_mcp_engines_catalog())
        self.assertNotIn("codex", self.hub.get_mcp_enabled_profiles())

        guide = self.hub.build_routing_guide_markdown()
        self.assertNotIn("`codex`", guide)
        self.assertNotIn("### codex", guide)
        self.assertIn("`claude`", guide)
        self.assertNotIn("`codex`", self.hub.build_routing_only_markdown())

        with self.assertRaisesRegex(ValueError, "已停用"):
            self.hub.resolve_launch("codex", cwd=str(self.root))

    def test_disabled_engine_blocks_archive_resume_but_keeps_live_sessions(self):
        live = object()
        self.hub.sessions["codex-live"] = live
        record = {
            "session_id": "codex-old",
            "engine": "codex",
            "profile_snapshot": {"profile_id": "codex", "cwd": str(self.root)},
            "conversation_ref": {"session_id": "abc", "rollout_path": str(self.root / "rollout.jsonl")},
        }
        self.hub.set_engine_enabled("codex", False)

        ok, reason = self.hub.compute_resumable(record)
        self.assertFalse(ok)
        self.assertIn("已停用", reason)
        with self.assertRaisesRegex(ValueError, "已停用"):
            self.hub.build_resume_launch(record)
        self.assertIs(self.hub.sessions["codex-live"], live)

    def test_old_or_malformed_policy_shapes_default_to_enabled(self):
        profiles = {
            "profiles": {"codex": {"engine": "codex", "enabled": True}},
            "engine_policies": [],
        }
        self._write_profiles(profiles)
        self.hub.load_profiles(discovery=DISCOVERY)
        self.assertTrue(self.hub.engine_enabled("codex"))
        self.assertTrue(self.hub.engines_catalog["codex"]["enabled"])

        profiles["engine_policies"] = {"codex": {"enabled": "no", "disabled_models": ["gpt-4"]}}
        self._write_profiles(profiles)
        self.hub.load_profiles(discovery=DISCOVERY)
        self.assertTrue(self.hub.engine_enabled("codex"))
        self.assertEqual(self.hub.engines_catalog["codex"]["disabled_models"], ["gpt-4"])

        info = self.hub.set_engine_enabled("codex", False)
        self.assertIs(info["enabled"], False)
        self.assertEqual(self._read_profiles()["engine_policies"]["codex"]["disabled_models"], ["gpt-4"])

    async def test_local_account_boundary_and_binding(self):
        from test_engine_accounts import ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        key, _ = ready(store, "codex")
        endpoint = "/api/engine-accounts"
        url = "http://127.0.0.1:4444"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app), base_url=url) as cli:
            payload = dict(action="bind", engine="codex", model="gpt-5", account=key)
            self.assertEqual((await cli.post(endpoint, json=payload)).status_code, 403)
            cli.headers["Origin"] = url
            for invalid in (dict(token="bogus"), dict(model="missing"), dict(engine="agy"), dict(command="whoami")):
                self.assertEqual((await cli.post(endpoint, json={**payload, **invalid})).status_code, 400)
            saved = await cli.post(endpoint, json=payload)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["bindings"]["codex"]["gpt-5"], key)
            self.assertNotIn("local-test-marker", saved.text)
            self.assertEqual((await cli.get(endpoint)).headers["cache-control"], "no-store")
            cli.headers["X-Forwarded-For"] = "127.0.0.1"
            self.assertEqual((await cli.get(endpoint)).status_code, 403)

    async def test_local_account_pool_and_policy(self):
        from test_engine_accounts import ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        a, _ = ready(store, "codex", "A")
        b, _ = ready(store, "codex", "B")
        endpoint = "/api/engine-accounts"
        url = "http://127.0.0.1:4444"
        pool = dict(action="pool", engine="codex", members=[b, "default", a])
        policy = dict(action="policy", engine="codex", model="gpt-5", policy="round_robin")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app), base_url=url) as cli:
            for payload in (pool, policy):
                self.assertEqual((await cli.post(endpoint, json=payload)).status_code, 403)
            cli.headers["Origin"] = url
            # Nothing in the pool yet: a policy has no account to rotate over.
            empty = await cli.post(endpoint, json=policy)
            self.assertEqual(empty.status_code, 400)
            self.assertIn("账号池", empty.json()["detail"])
            for invalid in (dict(members=a), dict(members=[a, 1]), dict(members=None), dict(members=[a, a]),
                            dict(members=["f" * 20]), dict(policy="random")):
                with self.subTest(invalid=invalid):
                    response = await cli.post(endpoint, json={**pool, **invalid})
                    self.assertEqual(response.status_code, 400, response.text)
            for invalid in (dict(members=[a]), dict(model="missing"), dict(policy=1), dict(policy="random"),
                            dict(engine="claude")):
                with self.subTest(invalid=invalid):
                    response = await cli.post(endpoint, json={**policy, **invalid})
                    self.assertEqual(response.status_code, 400, response.text)
            self.assertEqual((await cli.post(endpoint, json=dict(action="policy", engine="codex",
                                                                 model="gpt-5"))).status_code, 400)
            # A policy key belongs to the policy action only, even when it is empty.
            before = store.index.read_bytes() if store.index.exists() else b""
            for stray in (dict(action="pool", engine="codex", members=["default"], policy=""),
                          dict(action="bind", engine="codex", model="gpt-5", account="", policy=""),
                          dict(action="add", engine="codex", name="Extra", policy=""),
                          dict(action="bind", engine="codex", model="gpt-5", account=a, policy="round_robin")):
                with self.subTest(stray=stray):
                    response = await cli.post(endpoint, json=stray)
                    self.assertEqual(response.status_code, 400, response.text)
            self.assertEqual(store.index.read_bytes() if store.index.exists() else b"", before)
            saved = await cli.post(endpoint, json=pool)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["pools"]["codex"], [b, "default", a])
            saved = await cli.post(endpoint, json=policy)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["policies"]["codex"], {"gpt-5": "round_robin"})
            self.assertNotIn("cursors", saved.json())
            self.assertNotIn("local-test-marker", saved.text)
            self.assertNotIn(str(store.root), saved.text)
            cleared = await cli.post(endpoint, json={**pool, "members": []})
            self.assertEqual(cleared.status_code, 400)
            # Clearing a policy needs no catalog entry, so a model that left the catalog can still go.
            saved = await cli.post(endpoint, json={**policy, "policy": ""})
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["policies"]["codex"], {})
            saved = await cli.post(endpoint, json={**pool, "members": []})
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["pools"]["codex"], [])

    async def test_local_account_weights_and_weighted_policy(self):
        from test_engine_accounts import ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        a, _ = ready(store, "codex", "A")
        b, _ = ready(store, "codex", "B")
        endpoint = "/api/engine-accounts"
        url = "http://127.0.0.1:4444"
        weight = dict(action="weight", engine="codex", member=b, weight=3)
        policy = dict(action="policy", engine="codex", model="gpt-5", policy="weighted_random")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app), base_url=url) as cli:
            self.assertEqual((await cli.post(endpoint, json=weight)).status_code, 403)
            cli.headers["Origin"] = url
            saved = await cli.post(endpoint, json=dict(action="pool", engine="codex", members=[a, b]))
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["weights"], {"agy": {}, "codex": {a: 1, b: 1}})
            before = store.index.read_bytes()
            for invalid in (dict(weight=True), dict(weight=False), dict(weight=3.0), dict(weight="3"),
                            dict(weight=None), dict(weight=-1), dict(weight=101), dict(member=1),
                            dict(member="f" * 20), dict(member="default"), dict(members=[a]),
                            dict(policy="round_robin"), dict(model="gpt-5"), dict(account=a), dict(name="x"),
                            dict(engine="claude")):
                with self.subTest(invalid=invalid):
                    response = await cli.post(endpoint, json={**weight, **invalid})
                    self.assertEqual(response.status_code, 400, response.text)
            for missing in ("member", "weight"):
                body = {k: v for k, v in weight.items() if k != missing}
                self.assertEqual((await cli.post(endpoint, json=body)).status_code, 400)
            # member and weight belong to the weight action only.
            for stray in (dict(action="pool", engine="codex", members=[a, b], weight=2),
                          dict(action="pool", engine="codex", members=[a, b], member=a),
                          dict(policy, weight=1), dict(policy, member=a),
                          dict(action="bind", engine="codex", model="gpt-5", account="", member=a, weight=1),
                          dict(action="rename", engine="codex", account=a, name="x", weight=0)):
                with self.subTest(stray=stray):
                    response = await cli.post(endpoint, json=stray)
                    self.assertEqual(response.status_code, 400, response.text)
            self.assertEqual(store.index.read_bytes(), before)
            for value in (0, 100, 3):
                saved = await cli.post(endpoint, json={**weight, "weight": value})
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertEqual(saved.json()["weights"]["codex"], {a: 1, b: value})
            # Weighted random needs a positive usable member; both weights at 0 refuse it.
            await cli.post(endpoint, json={**weight, "member": a, "weight": 0})
            await cli.post(endpoint, json={**weight, "weight": 0})
            refused = await cli.post(endpoint, json=policy)
            self.assertEqual(refused.status_code, 400)
            self.assertIn("权重大于 0", refused.json()["detail"])
            await cli.post(endpoint, json={**weight, "weight": 3})
            for invalid in (dict(model="missing"), dict(policy="weighted"), dict(members=[a])):
                with self.subTest(invalid=invalid):
                    response = await cli.post(endpoint, json={**policy, **invalid})
                    self.assertEqual(response.status_code, 400, response.text)
            saved = await cli.post(endpoint, json=policy)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["policies"]["codex"], {"gpt-5": "weighted_random"})
            self.assertEqual(saved.json()["weights"]["codex"], {a: 0, b: 3})
            self.assertNotIn("local-test-marker", saved.text)
            self.assertNotIn(str(store.root), saved.text)
            got = await cli.get(endpoint)
            self.assertEqual(got.json()["weights"]["codex"], {a: 0, b: 3})
            # Removing a member from the pool drops its weight from the reply and the index.
            saved = await cli.post(endpoint, json=dict(action="pool", engine="codex", members=[b]))
            self.assertEqual(saved.json()["weights"]["codex"], {b: 3})
            self.assertEqual(store._read()["weights"]["codex"], {b: 3})

    async def test_local_account_usage_balanced_and_clear_cooldown(self):
        from types import SimpleNamespace
        from test_engine_accounts import ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        usage = self.hub.account_usage
        self.assertIs(store.usage_store, usage)
        a, _ = ready(store, "codex", "A")
        b, _ = ready(store, "codex", "B")
        endpoint = "/api/engine-accounts"
        url = "http://127.0.0.1:4444"
        clear = dict(action="clear_cooldown", engine="codex", member=a)
        policy = dict(action="policy", engine="codex", model="gpt-5", policy="usage_balanced")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app), base_url=url) as cli:
            self.assertEqual((await cli.post(endpoint, json=clear)).status_code, 403)
            cli.headers["Origin"] = url
            refused = await cli.post(endpoint, json=policy)
            self.assertEqual(refused.status_code, 400)
            self.assertIn("可用账号", refused.json()["detail"])
            await cli.post(endpoint, json=dict(action="pool", engine="codex", members=[a, b]))
            saved = await cli.post(endpoint, json=policy)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["policies"]["codex"], {"gpt-5": "usage_balanced"})
            self.assertEqual(set(saved.json()["usage"]["codex"]), {"default", a, b})

            now = time.time()
            usage.record_cooldown("codex", a, until_ts=now + 3600)
            # In-flight sessions on a pool member are reported per account.
            self.hub.sessions["s-run"] = SimpleNamespace(
                engine="codex", turn_open=True, status="running", profile_snapshot={"account_id": b})
            try:
                got = await cli.get(endpoint)
            finally:
                self.hub.sessions.pop("s-run")
            self.assertEqual(got.status_code, 200, got.text)
            row = got.json()["usage"]["codex"]
            self.assertEqual((row[a]["cooldown_reason"], row[a]["cooldown_until"]), ("quota_exhausted", now + 3600))
            self.assertEqual((row[b]["inflight"], row[b]["cooldown_until"], row[b]["fresh"]), (1, None, False))
            self.assertNotIn(str(store.root), got.text)
            self.assertNotIn(str(self.root), got.text)

            before = store.index.read_bytes()
            for invalid in (dict(member="f" * 20), dict(member="Default"), dict(member=1), dict(member=None),
                            dict(engine="claude"), dict(weight=1), dict(model="gpt-5"), dict(account=a),
                            dict(name="x"), dict(members=[a]), dict(policy="usage_balanced"), dict(extra=True)):
                with self.subTest(invalid=invalid):
                    response = await cli.post(endpoint, json={**clear, **invalid})
                    self.assertEqual(response.status_code, 400, response.text)
            self.assertEqual((await cli.post(endpoint, json=dict(action="clear_cooldown", engine="codex"))).status_code,
                             400)
            self.assertIsNotNone(usage.active_cooldown("codex", a))
            saved = await cli.post(endpoint, json=clear)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertIsNone(saved.json()["usage"]["codex"][a]["cooldown_until"])
            self.assertIsNone(usage.active_cooldown("codex", a))
            self.assertEqual(store.index.read_bytes(), before)
            # Every pool member cooling refuses a pool launch check with the recovery time.
            usage.record_cooldown("codex", a)
            usage.record_cooldown("codex", b)
            with self.assertRaisesRegex(ValueError, "冷却"):
                store.validate_selection("codex", "gpt-5")

    async def test_account_renewal_respects_queued_and_running_sessions(self):
        from types import SimpleNamespace
        from test_engine_accounts import ready
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        key, _ = ready(store, "codex")
        url = "http://127.0.0.1:4444"
        payload = dict(action="login", engine="codex", account=key)
        item = SimpleNamespace(profile_snapshot={"account_id": key})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app),
                                     base_url=url, headers={"Origin": url}) as cli:
            with patch.object(store, "change", return_value=store.view()) as change:
                for queue in (self.hub.queued_launches, self.hub._launching_queued, self.hub.sessions):
                    with patch.dict(queue, {"test": item}):
                        response = await cli.post("/api/engine-accounts", json=payload)
                        self.assertEqual(response.status_code, 400, response.text)
                with patch.dict(self.hub._starting_accounts, {"launch": key}):
                    self.assertEqual((await cli.post("/api/engine-accounts", json=payload)).status_code, 400)
                self.hub._account_logins.add(key)
                with self.assertRaises(ValueError):
                    self.hub._begin_account_launch("other", key)
                self.hub._account_logins.clear()
                change.assert_not_called()
                response = await cli.post("/api/engine-accounts", json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                change.assert_called_once_with(**payload)

    async def test_toggle_api_rejects_bad_input_and_accepts_bool(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app),
                                     base_url="http://127.0.0.1:4444") as client:
            for body in ({}, {"enabled": "false"}, {"enabled": 1}, {"enabled": None}, []):
                response = await client.post("/api/engines/codex/toggle", json=body)
                self.assertEqual(response.status_code, 400, body)
                self.assertTrue(self.hub.engine_enabled("codex"))

            response = await client.post("/api/engines/nope/toggle", json={"enabled": False})
            self.assertEqual(response.status_code, 400)
            self.assertIn("未知引擎", response.json()["detail"])

            response = await client.post("/api/engines/codex/toggle", json={"enabled": False})
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertTrue(payload["ok"])
            self.assertIs(payload["engine_info"]["enabled"], False)
            self.assertFalse(payload["engines_catalog"]["codex"]["enabled"])
            self.assertEqual(self._read_profiles()["engine_policies"]["codex"]["disabled_models"], ["gpt-4"])

            response = await client.post("/api/engines/codex/toggle", json={"enabled": True})
            self.assertEqual(response.status_code, 200)
            self.assertIs(response.json()["engine_info"]["enabled"], True)
