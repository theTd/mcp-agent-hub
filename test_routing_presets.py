import json
import unittest
from unittest.mock import patch

import httpx

from routing_presets import read_presets, update_presets, PresetConflict
import test_subagent_cleanup as cleanup


class PresetTests(unittest.TestCase):
    def test_order_delete_and_legacy_save(self):
        doc = {"global_routing_instructions": "  original\n"}
        self.assertEqual(read_presets(doc)["items"][0]["instructions"], "  original\n")
        update_presets(doc, "B", dict(op="save", id="", name="B", description="", expected=0, activate=False))
        state = read_presets(doc)
        key = state["items"][1]["id"]
        self.assertEqual(state["revision"], 0)
        for ids in ([key], [key, key], [key, {}]):
            with self.assertRaises(ValueError):
                update_presets(doc, "", dict(op="order", ids=ids, version=1))
        update_presets(doc, "", dict(op="order", ids=[key, "default"], version=1))
        self.assertEqual(state["items"][0]["id"], key)
        with self.assertRaises(PresetConflict):
            update_presets(doc, "", dict(op="activate", id=key, version=1))
        update_presets(doc, "", dict(op="activate", id=key, version=2))
        self.assertEqual(state["previous"], "default")
        update_presets(doc, "legacy", None)
        self.assertEqual(state["items"][0]["instructions"], "legacy")
        self.assertEqual(state["revision"], 2)
        with self.assertRaises(ValueError):
            update_presets(doc, "", dict(op="delete", id=key, version=4))
        update_presets(doc, "", dict(op="delete", id="default", version=4))
        self.assertIsNone(state["previous"])


class PresetApiTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = cleanup.SubagentCleanupTests.asyncSetUp
    asyncTearDown = cleanup.SubagentCleanupTests.asyncTearDown

    async def test_every_view_exposes_routing_preset_stamp(self):
        caller = {"hub_session_id": "stamp-reader"}
        expected = self.server.snapshot_route(
            {"routing_preset": self.server._caller_route(caller, None)})
        for view in ("routing", "compact", "full"):
            with self.subTest(view=view):
                with patch.object(self.server, "_mcp_caller", return_value=caller), \
                        patch.dict(self.server._routing_reads):
                    result = await self.server.list_agent_profiles(view=view)
                self.assertEqual(result["routing_preset"], expected)
                self.assertEqual(set(result["routing_preset"]),
                                 {"id", "name", "source", "revision"})
                self.assertTrue(result["routing_preset"]["id"])

    async def test_switch_then_save_old_draft(self):
        caller = {"hub_session_id": "reader"}
        with patch.object(self.server, "_mcp_caller", return_value=caller), patch.dict(self.server._routing_reads):
            await self.server.list_agent_profiles(view="routing")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app),
                                         base_url="http://127.0.0.1:4444") as client:
                async def post(action, text="", timeout=60):
                    return await client.post("/api/routing-guide", json=dict(
                        global_routing_instructions=text, preset_action=action,
                        subagent_idle_timeout_minutes=timeout))

                draft = dict(op="save", id="", name="B", description="", expected=0,
                             activate=False, revision=0, expected_timeout=60)
                saved = await post(draft, "new rules")
                self.assertEqual(saved.status_code, 200, saved.text)
                key = saved.json()["presets"]["items"][1]["id"]
                switch = dict(op="activate", id=key, version=1)
                result = (await client.post("/api/routing-guide", json={"preset_action": switch})).json()
                context = json.loads(self.hub._build_routing_context().canonical_json)
                self.assertEqual(context["global_routing_instructions"], "new rules")
                self.assertEqual(result["subagent_idle_timeout_minutes"], 60)
                self.assertIn("new rules", result["routing_guide_markdown"])
                self.assertEqual(self.server._routing_notice(caller)["routing_revision"], 1)
                self.assertEqual(self.server._routing_notice(None), {})
                await self.server.list_agent_profiles()
                self.assertFalse(self.server._routing_notice(caller))
                draft.update(id="default", name="A")
                self.assertEqual((await post(dict(draft, activate=True))).status_code, 409)
                result = (await post(draft, "updated A")).json()
                self.assertEqual(result["global_routing_instructions"], "new rules")
                self.assertEqual(result["presets"]["revision"], 1)
                written = self.profiles.read_bytes()
                self.assertEqual((await post(draft, "stale")).status_code, 409)
                self.assertEqual((await post(switch)).status_code, 409)
                self.assertEqual(self.profiles.read_bytes(), written)
                self.assertEqual(read_presets(json.loads(written)), {k: v for k, v in result["presets"].items() if k != "effective"})
                back = await post(dict(op="activate", id="default", version=3))
                self.assertEqual(back.json()["global_routing_instructions"], "updated A")
                self.assertEqual(back.json()["presets"]["previous"], key)
