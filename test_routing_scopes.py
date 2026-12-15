import json
import unittest
from unittest.mock import patch

import httpx

import test_subagent_cleanup as cleanup
from routing_presets import (effective_route, quota_fallback, read_presets, update_presets,
                             visible_presets, PresetConflict)


def example():
    state = read_presets({"global_routing_instructions": "base instructions"})
    for key in ("project", "nested", "session", "temp", "spare"):
        state["items"].append(dict(id=key, name=key, description="", instructions="use " + key, version=1))
    doc = dict(routing_presets=state)
    rules = dict(projects={"E:/Apps": "project", "e:/Apps/one": "nested"},
                 fallbacks={"project": "spare", "spare": "project"},
                 fallback_minutes=10)
    update_presets(doc, "", dict(op="policy", version=0, policy=rules))
    # Simulate a persisted policy from before parent bindings were retired.
    doc["routing_presets"]["policy"]["sessions"] = {"parent": "session"}
    return doc


class ScopeTests(unittest.TestCase):
    def test_priority_and_restart(self):
        doc = example()
        with patch("routing_presets.time.time", return_value=100):
            update_presets(doc, "", dict(op="temporary", id="temp", minutes=5, version=1))
        state = read_presets(json.loads(json.dumps(doc)))
        for path, expected in [
                ("E:/apps/one", "nested"), ("E:/apps/ONE/src", "nested"),
                ("e:/apps/one2", "project"), ("e:/apps/../app", "temp"),
                ("e:/appstore", "temp"), ("", "temp")]:
            self.assertEqual(effective_route(state, path, now=399)["id"], expected)
        self.assertEqual(visible_presets(state, 400)["effective"]["id"], "default")
        self.assertNotIn("temporary", visible_presets(state, 401))
        self.assertEqual(doc["global_routing_instructions"], "base instructions")

    def test_legacy_session_binding_is_ignored(self):
        doc = example()
        self.assertNotIn("sessions", read_presets(doc)["policy"])
        update_presets(doc, "", dict(op="delete", id="session", version=1))
        self.assertNotIn("session", [p["id"] for p in read_presets(doc)["items"]])

    def test_quota_only_changes_configured_source(self):
        doc = example()
        state = read_presets(doc)
        route = effective_route(state, "e:/Apps", now=1000)
        self.assertTrue(quota_fallback(doc, route, 1000))
        self.assertFalse(quota_fallback(doc, route, 1001))
        spare = effective_route(state, "e:/Apps", now=1200)
        self.assertEqual((spare["id"], spare["source"]), ("spare", "fallback"))
        self.assertFalse(quota_fallback(doc, spare, 1200))
        self.assertEqual(effective_route(state, now=1200)["id"], "default")
        self.assertEqual(effective_route(state, "e:/Apps", now=1600)["id"], "project")
        with patch("routing_presets.time.time", return_value=1201):
            update_presets(doc, "", dict(op="restore", version=2, id="project"))
        self.assertEqual(effective_route(state, "e:/Apps", now=1202)["source"], "project")

    def test_invalid_policy_and_stale_writes(self):
        doc = example()
        for change in [dict(projects={"relative": "project"}), dict(projects={"E:/a": "bad"}),
                       dict(fallbacks={"temp": "temp"}), dict(fallback_minutes=True)]:
            policy = dict(read_presets(doc)["policy"], **change)
            with self.assertRaises(ValueError):
                update_presets(doc, "", dict(op="policy", version=1, policy=policy))
        with self.assertRaises(PresetConflict):
            update_presets(doc, "", dict(op="temporary", version=0, id="temp", minutes=10))
        with self.assertRaises(ValueError):
            update_presets(doc, "", dict(op="delete", version=1, id="spare"))


class ScopeApiTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = cleanup.SubagentCleanupTests.asyncSetUp
    asyncTearDown = cleanup.SubagentCleanupTests.asyncTearDown

    async def test_parent_read_and_expiry(self):
        self.enterContext(patch.object(self.hub, "routing_presets", self.hub.routing_presets))
        self.enterContext(patch.object(self.hub, "global_routing_instructions", self.hub.global_routing_instructions))
        self.profiles.write_text(json.dumps(example()), encoding="utf-8")
        self.hub._reload_after_write(example())
        caller = {"pid": 1000}
        with patch.object(self.server, "_mcp_caller", return_value=caller), patch.dict(self.server._routing_reads):
            result = await self.server.list_agent_profiles(view="full", cwd="E:/apps/one")
            self.assertEqual(result["global_routing_instructions"], "use nested")
            self.assertFalse(self.server._routing_notice(caller, "E:/apps/one"))
            caller["hub_session_id"] = "parent"
            brief = await self.server.list_agent_profiles(view="routing", cwd="E:/apps/one")
            self.assertIn("use nested", brief["routing_guide_markdown"])
            caller.pop("hub_session_id")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app),
                                          base_url="http://127.0.0.1:4444") as client:
                action = dict(op="temporary", id="temp", minutes=1, version=1)
                resp = await client.post("/api/routing-guide", json={"preset_action": action})
                self.assertEqual(resp.status_code, 200, resp.text)
                state = resp.json()["presets"]
                self.assertEqual(state["effective"]["id"], "temp")
                self.assertIn("use temp", resp.json()["routing_guide_markdown"])
                await self.server.list_agent_profiles()
                with patch("routing_presets.time.time", return_value=state["temporary"]["until"]):
                    self.assertEqual((await self.server.routing_status())["source"], "global")
                    self.assertIn("routing_notice", self.server._routing_notice(caller))
