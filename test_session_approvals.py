"""Session policy and real Codex MCP modal regressions; no model calls."""
import asyncio
import importlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx
from fastmcp import Client
from approval_subject import subject_from_interaction
from session_manager import (AgentSession, HubSessionManager, APPROVAL_ENGINES, ScreenRead,
                             classify_approval_label, parse_codex_approval_prompt, resolve_session_approval,
                             bypass_launch_flags, normalize_auto_approval_rules,
                             apply_approval_flags, resolve_session_approval_fields,
                             AUTO_ON_NOTE, AUTO_UNSUPPORTED_NOTE, CLAUDE_AUTO_SETTINGS_NAME,
                             CLIPPED_COMMAND_NOTE, screen_command_clipped, tool_call_for_approval_box,
                             OMP_APPROVAL_EXTENSION_NAME, OMP_APPROVAL_LOG_ENV, UNREAD_OMP_BOX_NOTE,
                             omp_approval_request_id, parse_omp_approval_prompt, approval_escalation_view)
from fake_terminal_core import FakeTerminal

MODAL = '''Field 1/1
Allow the approval_probe MCP server to run tool "emit_marker"?

token: codex-mcp-approval-phase-one

› 1. Allow   Run the tool and continue
  2. Cancel  Cancel this tool call
enter to submit | esc to cancel'''

APP_MODAL = '''  Field 1/1
  Server: cua_repl (environment local)

  Allow Codex to use java?

  App: java
  › 1. Allow                   Run the tool and continue
    2. Allow for this session  Run the tool and remember this choice for this session
    3. Always allow            Run the tool and remember this choice for future tool calls
    4. Cancel                  Cancel this tool call
  enter to submit | esc to cancel'''

# Codex 0.172.0's approval_overlay.rs draws these three besides the command/edit pair. The option
# rows carry the shortcut each key means (y approve, a for this session, r strict auto review,
# d deny, n decline, esc cancel) and the list view ends them with its confirm/cancel footer.
WRITE_STDIN_MODAL = '''Would you like to send input to terminal 2?

Input: "npm test"

› 1. Yes, proceed (y)
  2. No, and tell Codex what to do differently (esc)

Press Enter to confirm or Esc to cancel'''

PERMISSIONS_MODAL = '''Would you like to grant these permissions?

Permission rule: write `C:\\repo\\out`

› 1. Yes, grant these permissions for this turn (y)
  2. Yes, grant for this turn with strict auto review (r)
  3. Yes, grant these permissions for this session (a)
  4. No, continue without permissions (d)

Press Enter to confirm or Esc to cancel'''

ELICITATION_MODAL = '''my-mcp needs your approval.

Server: my-mcp

Allow reading the calendar for this task.

› 1. Yes, provide the requested info (y)
  2. No, but continue without it (n)
  3. Cancel this request (esc)

Press Enter to confirm or Esc to cancel'''

# 0.172.0's list view draws the same rows without the `(y)`/`(r)`/`(a)`/`(d)`/`(esc)` suffixes; the
# action has to come from the label alone, and the session grant is still the keymap's `a`.
REAL_PERMISSIONS_MODAL = '''Would you like to grant these permissions?

Permission rule: write `C:\\repo\\out`

› 1. Yes, grant these permissions for this turn
  2. Yes, grant for this turn with strict auto review
  3. Yes, grant these permissions for this session
  4. No, continue without permissions

Press Enter to confirm or Esc to cancel'''

NETWORK_MODAL = '''Do you want to approve network access to "example.com"?

Host: example.com

› 1. Yes, just this once
  2. Yes, and don't ask again for this host in this session
  3. No, and tell Codex what to do differently

Press Enter to confirm or Esc to cancel'''

PERSISTING_PERMISSIONS_MODAL = '''Would you like to grant these permissions?

Permission rule: write `C:\\repo\\out`

› 1. Yes, grant these permissions for this turn
  2. Yes, always allow these permissions
  3. No, continue without permissions

Press Enter to confirm or Esc to cancel'''


class ApprovalParserTests(unittest.TestCase):
    def test_auto_approval_rules_are_bounded_and_structured(self):
        rule = {
            "id": "readonly",
            "effect": "approve_once",
            "match": {"tool": ["Bash"], "command_argv": [["git", "status"]]},
            "constraints": {"network": False, "outside_workspace": False, "shell_composition": False},
            "max_uses": 2,
            "expires_in_seconds": 60,
        }
        normalized = normalize_auto_approval_rules([rule])
        self.assertEqual(normalized[0]["match"]["command_argv"], [["git", "status"]])
        self.assertEqual(normalized[0]["max_uses"], 2)
        with self.assertRaises(ValueError):
            normalize_auto_approval_rules([dict(rule, effect="approve_always")])
        with self.assertRaises(ValueError):
            normalize_auto_approval_rules([dict(rule, expires_in_seconds=8 * 24 * 60 * 60)])

    def test_real_mcp_modal_and_wrapped_arguments(self):
        parsed = parse_codex_approval_prompt(MODAL.replace("phase-one", "phase-\none"))
        self.assertEqual(parsed["prompt_kind"], "mcp")
        self.assertEqual(parsed["server"], "approval_probe")
        self.assertEqual(parsed["tool"], "emit_marker")
        self.assertIn("phase-\none", parsed["arguments"])
        self.assertEqual([o["action"] for o in parsed["options"]], ["approve_once", "deny"])

    def test_incomplete_mcp_modal_is_not_an_approval(self):
        self.assertIsNone(parse_codex_approval_prompt(MODAL.split("›")[0]))

    def test_wrapped_mcp_title_keeps_the_tool_identity(self):
        wrapped = MODAL.replace('approval_probe MCP server to run tool "emit_marker"',
                                'approval_\n   probe MCP server to run\n   tool "emit_\n   marker"')
        parsed = parse_codex_approval_prompt(wrapped)
        self.assertEqual((parsed["server"], parsed["tool"]), ("approval_probe", "emit_marker"))

    def test_cancel_labels_with_descriptions_are_denials(self):
        for label in ("Cancel", "Cancel   Cancel this tool call", "Cancel: stop the operation"):
            self.assertEqual(classify_approval_label(label), "deny")

    def test_app_permission_keeps_all_four_physical_rows(self):
        parsed = parse_codex_approval_prompt(APP_MODAL)
        self.assertEqual(parsed["prompt_kind"], "mcp")
        self.assertEqual(parsed["server"], "cua_repl")
        self.assertIsNone(parsed["tool"])
        self.assertEqual(parsed["arguments"], "App: java")
        self.assertEqual([o["action"] for o in parsed["options"]],
                         ["approve_once", "approve_session", "persist", "deny"])

    def test_selector_parses_only_the_current_field(self):
        previous = APP_MODAL.replace("Field 1/1", "Field 1/2").replace("cua_repl", "old_server")
        current = MODAL.replace('Field 1/1', '  Field 2/2\n  Server: current (environment container)')
        block = previous + "\n" + current
        parsed = parse_codex_approval_prompt(block.replace("\n", "\r\n"))
        self.assertEqual(parsed["tool"], "emit_marker")
        self.assertEqual(parsed["server"], "current")
        self.assertEqual(parsed["arguments"], "token: codex-mcp-approval-phase-one")
        # A redrawing field must not lend the previous field its options or server.
        self.assertIsNone(parse_codex_approval_prompt(previous + "\n  Field 2/2\n  Allow Codex to use editor?"))

    def test_selector_requires_an_anchored_title_options_and_footer(self):
        for screen in ("  Allow Codex to use java?",
                       APP_MODAL.split("›")[0] + "\n  enter to submit | esc to cancel",
                       APP_MODAL.rsplit("\n", 1)[0],
                       APP_MODAL + "\n› Ask Codex to do anything",
                       APP_MODAL.replace("  enter to submit", "\n  enter to submit"),
                       APP_MODAL.replace("  Allow Codex", "Echo: Allow Codex"),
                       APP_MODAL.replace("3. Always", "5. Always")):
            with self.subTest(screen=screen):
                self.assertIsNone(parse_codex_approval_prompt(screen))

    def test_app_selector_rejects_truncated_options_with_or_without_a_footer(self):
        prefix = APP_MODAL.split("\n    3. Always", 1)[0]
        self.assertIsNone(parse_codex_approval_prompt(prefix))
        self.assertIsNone(parse_codex_approval_prompt(prefix + "\n  enter to submit | esc to cancel"))
        self.assertIsNone(parse_codex_approval_prompt(APP_MODAL.replace("    3. Always", "\n    3. Always")))

    def test_command_and_edit_shortcuts_survive(self):
        for kind, header, key in (("command", "run the following command", "p"),
                                  ("edit", "make the following edits", "a")):
            parsed = parse_codex_approval_prompt(
                f"Would you like to {header}?\n$ echo test\n1. Yes (y)\n2. Don't ask again ({key})\n3. No (esc)")
            self.assertEqual(parsed["prompt_kind"], kind)
            self.assertEqual(parsed["session_key"], key)

    def test_172_terminal_input_modal(self):
        parsed = parse_codex_approval_prompt(WRITE_STDIN_MODAL)
        self.assertEqual(parsed["prompt_kind"], "write_stdin")
        self.assertEqual(parsed["header"], "Would you like to send input to terminal 2?")
        self.assertEqual([o["action"] for o in parsed["options"]], ["approve_once", "deny"])
        self.assertEqual(parsed["session_key"], "")
        self.assertTrue(any("Input:" in detail for detail in parsed["details"]))
        existing = parse_codex_approval_prompt(
            WRITE_STDIN_MODAL.replace("terminal 2", "the existing terminal"))
        self.assertEqual(existing["header"], "Would you like to send input to the existing terminal?")

    def test_172_permissions_modal(self):
        parsed = parse_codex_approval_prompt(PERMISSIONS_MODAL)
        self.assertEqual(parsed["prompt_kind"], "permissions")
        self.assertEqual(parsed["header"], "Would you like to grant these permissions?")
        self.assertEqual([o["action"] for o in parsed["options"]],
                         ["approve_once", "approve_once", "approve_session", "deny"])
        # `a` is the row that grants for the session; `y` approves this turn only.
        self.assertEqual(parsed["session_key"], "a")
        self.assertTrue(any("Permission rule:" in detail for detail in parsed["details"]))

    def test_172_elicitation_modal_requires_a_complete_modal(self):
        parsed = parse_codex_approval_prompt(ELICITATION_MODAL)
        self.assertEqual(parsed["prompt_kind"], "elicitation")
        self.assertEqual(parsed["server"], "my-mcp")
        self.assertEqual(parsed["header"], "my-mcp needs your approval.")
        self.assertEqual([o["action"] for o in parsed["options"]],
                         ["approve_once", "deny", "deny"])
        # Ordinary assistant prose never registers, with or without a numbered list.
        for prose in (
            "This change needs your approval.\n\nLet me know if you want me to proceed.",
            "my-mcp needs your approval.\n1. Yes, provide the requested info (y)\n"
            "2. No, but continue without it (n)",
            "my-mcp needs your approval.\nPress Enter to confirm or Esc to cancel",
        ):
            with self.subTest(prose=prose.splitlines()[0]):
                self.assertIsNone(parse_codex_approval_prompt(prose))

    def test_172_incomplete_overlay_frame_is_not_a_modal(self):
        # The title alone (the options have not been drawn yet) waits for the next poll.
        self.assertIsNone(parse_codex_approval_prompt(PERMISSIONS_MODAL.split("›")[0]))

    def test_172_real_labels_without_shortcut_suffixes(self):
        parsed = parse_codex_approval_prompt(REAL_PERMISSIONS_MODAL)
        self.assertEqual(parsed["prompt_kind"], "permissions")
        self.assertEqual([o["action"] for o in parsed["options"]],
                         ["approve_once", "approve_once", "approve_session", "deny"])
        # No `(a)` is printed; the label still proves a session row exists and `a` is its key.
        self.assertEqual(parsed["session_key"], "a")

    def test_172_command_session_row_without_suffix(self):
        parsed = parse_codex_approval_prompt(
            "Would you like to run the following command?\n$ echo test\n"
            "› 1. Yes, proceed\n"
            "  2. Yes, and don't ask again for this command in this session\n"
            "  3. No, and tell Codex what to do differently\n\n"
            "Press Enter to confirm or Esc to cancel")
        self.assertEqual(parsed["prompt_kind"], "command")
        self.assertEqual([o["action"] for o in parsed["options"]],
                         ["approve_once", "approve_session", "deny"])
        # `a` grants for the session; `p` would write a permanent rule the label never offered.
        self.assertEqual(parsed["session_key"], "a")

    def test_172_network_access_modal(self):
        parsed = parse_codex_approval_prompt(NETWORK_MODAL)
        self.assertEqual(parsed["prompt_kind"], "network")
        self.assertEqual(parsed["header"],
                         'Do you want to approve network access to "example.com"?')
        self.assertEqual([o["action"] for o in parsed["options"]],
                         ["approve_once", "approve_session", "deny"])
        self.assertEqual(parsed["session_key"], "a")
        # A title without its option rows waits for the next poll; prose never registers.
        self.assertIsNone(parse_codex_approval_prompt(NETWORK_MODAL.split("›")[0]))
        self.assertIsNone(parse_codex_approval_prompt(
            'Do you want to approve network access to "example.com"?\n\nLet me know.'))

    def test_strict_policy_types_and_inapplicable_engine(self):
        for value in (0, 1, "false", [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                resolve_session_approval("codex", {}, value)
        policy = resolve_session_approval("pwsh", {}, True)
        self.assertEqual(policy["approval_source"], "not_applicable")
        self.assertFalse(policy["bypass_approvals"])

    def test_d13_mode_defaults_overrides_and_conflicts(self):
        mode = lambda engine, profile=None, bypass=None, requested=None: resolve_session_approval(
            engine, profile or {}, bypass, requested)["approval_mode"]
        for engine in ("codex", "claude"):
            self.assertEqual(mode(engine), "auto")
            self.assertEqual(mode(engine, bypass=False), "auto")  # false = not bypassed, not ask
            self.assertEqual(mode(engine, requested="ask"), "ask")
        for engine in ("kimi", "omp", "agy"):
            self.assertEqual(mode(engine), "ask")
            self.assertEqual(mode(engine, requested="auto"), "ask")
        self.assertEqual(mode("codex", {"bypass_approvals": True}), "bypass")
        self.assertEqual(mode("codex", {"bypass_approvals": True}, False), "auto")
        self.assertEqual(mode("codex", {"bypass_approvals": True}, requested="ask"), "ask")
        self.assertEqual(mode("claude", bypass=True), "bypass")
        self.assertEqual(mode("claude", requested=" Bypass "), "bypass")
        self.assertIsNone(mode("no-such-engine", requested="ask"))
        policy = resolve_session_approval("codex", {}, None, "ask")
        self.assertEqual((policy["approval_source"], policy["bypass_approvals"]), ("session", False))
        for bypass, requested in ((True, "ask"), (True, "auto"), (False, "bypass")):
            with self.subTest(bypass=bypass, requested=requested), self.assertRaises(ValueError):
                resolve_session_approval("codex", {}, bypass, requested)
        for bad in ("manual", "", True, 1):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                resolve_session_approval("codex", {}, None, bad)

    def test_deny_session_and_persistent_deny_rows_follow_the_decision(self):
        resolve = HubSessionManager._resolve_approval_choice
        labels = ["Allow once", "No, always deny", "Reject always"]
        actions = ["approve_once", "deny_session", "persist"]
        for index in (2, 3):
            with self.subTest(index=index):
                # An allowing decision naming a deny-shaped row would deny the call: conflict.
                with self.assertRaisesRegex(ValueError, "冲突"):
                    resolve("approve", index, None, labels, actions)
                # The same rows under a deny decision are a plain deny, not a false conflict.
                self.assertEqual(
                    resolve("deny", index, None, labels, actions),
                    ("deny", labels[index - 1], index),
                )
        # The detector's own classification of `No, always deny` is `deny_session` too.
        with self.assertRaisesRegex(ValueError, "冲突"):
            resolve("approve", 2, None, ["Allow once", "No, always deny"], None)
        self.assertEqual(
            resolve("deny", 2, None, ["Allow once", "No, always deny"], None)[0], "deny"
        )
        # A persisting ALLOW still never conflicts and still falls back to approve_once.
        self.assertEqual(
            resolve("approve", 2, None, ["Allow once", "Always allow"], None)[0], "approve_once"
        )

    def test_d13_flags_replace_profile_modes(self):
        self.assertEqual(apply_approval_flags("codex", ["-a", "never", "--full-auto", "--x"], mode="auto"),
                         ["--approve-for-me", "--x"])
        claude = apply_approval_flags("claude", ["--permission-mode", "plan", "--x"], mode="auto")
        self.assertEqual(claude[:2], ["--permission-mode", "auto"])
        self.assertTrue(claude[2].startswith("--settings=") and claude[2].endswith(CLAUDE_AUTO_SETTINGS_NAME))
        self.assertEqual(claude[3:], ["--x"])
        # The hub's own overlays (either mode) are recognized and replaced on the next launch.
        self.assertEqual(apply_approval_flags("claude", claude, mode="ask")[:2], ["--permission-mode", "acceptEdits"])
        self.assertEqual(apply_approval_flags("claude", claude, mode="bypass"), ["--dangerously-skip-permissions", "--x"])
        self.assertEqual(apply_approval_flags("kimi", ["--yolo"], mode="auto"), ["-y"])

    def test_d13_legacy_fields_report_the_mode_they_ran(self):
        self.assertEqual(resolve_session_approval_fields({"engine": "codex"})["approval_mode"], "ask")
        self.assertEqual(resolve_session_approval_fields({"engine": "codex", "bypass_approvals": True})["approval_mode"], "bypass")
        self.assertIsNone(resolve_session_approval_fields({"engine": "pwsh"})["approval_mode"])
        self.assertEqual(resolve_session_approval_fields({"engine": "claude", "approval_mode": "auto"})["approval_mode"], "auto")


class SessionApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="hub-approval-")
        self.root = Path(self.temp.name)
        profiles = self.root / "profiles.json"
        profiles.write_text('{"profiles":{}}', encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        self.fake = FakeTerminal()
        self.hub.core = self.fake
        await self.hub.start()
        with patch("session_manager.HubSessionManager", return_value=self.hub):
            self.server = importlib.import_module("server")
        self.hub_patch = patch.object(self.server, "hub", self.hub)
        self.hub_patch.start()
        self.screen = MODAL
        self.sess = AgentSession("codex-test", "codex", "Codex", "tui", "Test", str(self.root), "unused", [],
                                 core=self.fake)
        self.sess.engine = "codex"
        self.sess.status = "running"
        self.sess._loop = asyncio.get_running_loop()
        self.hub.sessions[self.sess.session_id] = self.sess
        self.fake.spawn(self.sess.session_id, ["fixture"])
        self.hub._on_core_tick()
        # The keystrokes the seam's `write` queued, in order (what the old FakePty recorded).
        self.pty_inputs = self.fake.inputs_of(self.sess.session_id)
        # §10: the screen is the core's `screen` reply; the approval parsers read text only.
        self.sess.read_screen = lambda **kw: ScreenRead(self.screen, 0, 0, 120, 36, 0)

    async def asyncTearDown(self):
        self.hub_patch.stop()
        await self.hub.archive_all_sessions_on_shutdown()
        self.temp.cleanup()

    async def pending(self):
        return await self.hub.poll_tui_screen_interactions_once(self.sess)

    async def test_session_auto_rule_resolves_structured_request_once(self):
        self.sess.engine = "pwsh"
        self.sess.profile_snapshot = {
            "auto_approval_rules": normalize_auto_approval_rules([{
                "id": "workspace-readonly",
                "effect": "approve_once",
                "match": {"tool": ["Bash"], "command_argv": [["git", "status"]]},
                "constraints": {"network": False, "outside_workspace": False, "shell_composition": False},
                "max_uses": 1,
                "expires_in_seconds": 900,
            }]),
        }
        with patch.object(self.sess, "write_input", return_value=True):
            interaction = await self.hub.register_pending_interaction(
                self.sess,
                kind="approval_request",
                title="read-only command",
                prompt="git status",
                options=["Approve", "Deny"],
                source="test",
                metadata={"tool": "Bash", "command": "git status", "argv": ["git", "status"], "cwd": str(self.root)},
            )
        self.assertEqual(interaction["auto_approval"]["rule_id"], "workspace-readonly")
        self.assertEqual(interaction["auto_approval"]["remaining_uses"], 0)
        self.assertIsNone(self.sess.pending_interaction)
        self.assertTrue(any(e["type"] == "approval_auto_resolved" for e in self.hub.get_worker_events(self.sess.session_id)))

    async def test_auto_rule_rejects_shell_and_outside_workspace(self):
        rule = normalize_auto_approval_rules([{
            "id": "readonly",
            "effect": "approve_once",
            "match": {"tool": ["Bash"], "command_argv": [["rg", "*"]]},
            "constraints": {"network": False, "outside_workspace": False, "shell_composition": False},
        }])[0]
        self.assertFalse(self.hub._auto_approval_rule_matches(
            self.sess,
            {"metadata": {"tool": "Bash", "command": "rg foo && rm -rf x", "argv": ["rg", "foo", "&&", "rm", "-rf", "x"]}},
            rule,
        ))
        self.assertFalse(self.hub._auto_approval_rule_matches(
            self.sess,
            {"metadata": {"tool": "Bash", "command": "rg foo", "argv": ["rg", "foo"], "path": str(self.root.parent / "outside")}},
            rule,
        ))

    async def test_detection_wakes_parent_and_deduplicates(self):
        pending = await self.pending()
        info = await self.hub.wait_inbox.ensure_for_sessions([self.sess.session_id], {self.sess.session_id: self.sess.turn_id})
        result = await self.hub.wait_inbox.wait(info["wait_handle"], 1)
        self.assertEqual(self.sess.status, "waiting_parent")
        self.assertEqual(result["state"], "ask")
        self.assertEqual(result["requests"][0]["request_id"], pending["request_id"])
        await self.pending()
        self.assertEqual(len([e for e in self.hub.get_worker_events(self.sess.session_id, 0)
                              if e["type"] == "approval_request"]), 1)

    async def answer(self, decision="approve", deny_reason=None):
        pending = await self.pending()
        def write(text):
            self.pty_inputs.append(text)
            self.screen = "Working..."
        with patch.object(self.sess, "write_input", write):
            return await self.hub.respond_to_interaction(self.sess.session_id, decision=decision,
                                                        deny_reason=deny_reason,
                                                        request_id=pending["request_id"])

    async def answer_screen(self, screen, decision, deny_reason=None):
        """Register `screen` as the live modal and answer it like the parent would."""
        self.screen = screen
        pending = await self.pending()
        def write(text):
            self.pty_inputs.append(text)
            self.screen = "Working..."
        with patch.object(self.sess, "write_input", write):
            return await self.hub.respond_to_interaction(self.sess.session_id, decision=decision,
                                                        deny_reason=deny_reason,
                                                        request_id=pending["request_id"])

    async def test_172_permission_modal_approves_once_with_y(self):
        result = await self.answer_screen(PERMISSIONS_MODAL, "approve")
        self.assertEqual(self.pty_inputs, ["y"])
        self.assertEqual(result["approval_action"], "approve_once")

    async def test_172_permission_modal_session_grant_uses_a(self):
        result = await self.answer_screen(PERMISSIONS_MODAL, "approve_session")
        self.assertEqual(self.pty_inputs, ["a"])
        self.assertEqual(result["approval_action"], "approve_session")

    async def test_172_permission_modal_deny_sends_escape(self):
        # The permission prompt binds deny to d and never to n; Esc cancels it on every overlay.
        result = await self.answer_screen(PERMISSIONS_MODAL, "deny", deny_reason="暂不授予写入权限，改用只读排查")
        self.assertEqual(self.pty_inputs, ["\x1b"])
        self.assertEqual(result["approval_action"], "deny_feedback")
        self.assertEqual(result["deny_reason_delivery"], "scheduled")

    async def test_172_terminal_input_modal_approves_with_y(self):
        result = await self.answer_screen(WRITE_STDIN_MODAL, "approve")
        self.assertEqual(self.pty_inputs, ["y"])
        self.assertEqual(result["approval_action"], "approve_once")

    async def test_172_elicitation_modal_denies_with_escape(self):
        result = await self.answer_screen(ELICITATION_MODAL, "deny", deny_reason="不要访问日历，改用本地信息")
        self.assertEqual(self.pty_inputs, ["\x1b"])
        self.assertEqual(result["approval_action"], "deny_feedback")
        self.assertEqual(result["deny_reason_delivery"], "scheduled")

    async def test_172_real_labels_session_grant_uses_a(self):
        result = await self.answer_screen(REAL_PERMISSIONS_MODAL, "approve_session")
        self.assertEqual(self.pty_inputs, ["a"])
        self.assertEqual(result["approval_action"], "approve_session")

    async def test_172_network_modal_approves_with_y(self):
        result = await self.answer_screen(NETWORK_MODAL, "approve")
        self.assertEqual(self.pty_inputs, ["y"])
        self.assertEqual(result["approval_action"], "approve_once")

    async def test_172_network_modal_denies_with_escape(self):
        result = await self.answer_screen(NETWORK_MODAL, "deny", deny_reason="不要访问外网，仅使用本地文档")
        self.assertEqual(self.pty_inputs, ["\x1b"])
        self.assertEqual(result["approval_action"], "deny_feedback")
        self.assertEqual(result["deny_reason_delivery"], "scheduled")

    async def test_overlay_registration_never_offers_a_persisting_row(self):
        self.screen = PERSISTING_PERMISSIONS_MODAL
        pending = await self.pending()
        self.assertEqual(pending["metadata"]["option_actions"], ["approve_once", "deny"])
        self.assertNotIn("always", json.dumps(pending, ensure_ascii=False).lower())

        def write(text):
            self.pty_inputs.append(text)
            self.screen = "Working..."

        with patch.object(self.sess, "write_input", write):
            result = await self.hub.respond_to_interaction(
                self.sess.session_id, decision="approve", request_id=pending["request_id"])
        self.assertEqual(self.pty_inputs, ["y"])
        self.assertEqual(result["approval_action"], "approve_once")

    async def test_overlay_answer_normalizes_an_unknown_row_to_approve_once(self):
        # A record registered before the labels were understood carries `unknown` for row 1.
        self.screen = REAL_PERMISSIONS_MODAL
        pending = await self.pending()
        pending["metadata"]["option_actions"][0] = "unknown"

        def write(text):
            self.pty_inputs.append(text)
            self.screen = "Working..."

        with patch.object(self.sess, "write_input", write):
            result = await self.hub.respond_to_interaction(
                self.sess.session_id, option_index=1, request_id=pending["request_id"])
        self.assertEqual(self.pty_inputs, ["y"])
        self.assertEqual(result["approval_action"], "approve_once")

    async def test_allow_and_identical_following_call(self):
        result = await self.answer()
        self.assertEqual(result["response_state"], "unconfirmed")
        self.assertEqual(self.pty_inputs, ["\x1b[A\x1b[A\r"])
        self.assertIsNotNone(self.sess.pending_interaction)
        await asyncio.sleep(.12)
        self.assertEqual(await self.hub.get_pending_interactions(self.sess.session_id), [])
        self.screen = MODAL
        again = await self.pending()
        self.assertIsNotNone(again)
        self.assertNotEqual(result["resolved_request_id"], again["request_id"])

    async def test_cancel_and_session_downgrade(self):
        result = await self.answer("deny", deny_reason="暂不调用该 MCP 工具，改为只读检查")
        self.assertEqual(result["approval_action"], "deny")
        self.assertEqual(result["deny_reason_delivery"], "pending_confirmation")
        self.assertEqual(self.pty_inputs[-1], "\x1b[A\x1b[A\x1b[B\r")
        await asyncio.sleep(.12)
        self.assertEqual(await self.hub.get_pending_interactions(self.sess.session_id), [])
        self.screen = MODAL
        result = await self.answer("approve_session")
        self.assertEqual(result["approval_action"], "approve_once")
        self.assertTrue(result["notes"])

    async def test_app_session_approval_uses_second_row(self):
        result = await self.answer_screen(APP_MODAL, "approve_session")
        self.assertEqual(result["approval_action"], "approve_session")
        self.assertEqual(result["chosen_option_index"], 2)
        self.assertEqual(self.pty_inputs, ["\x1b[A" * 4 + "\x1b[B\r"])
        self.assertFalse(any("仅批准一次" in note for note in result["notes"]))

    async def test_app_cancel_skips_persistent_row(self):
        result = await self.answer_screen(APP_MODAL, "deny", deny_reason="不要调用 java，改用本地静态检查")
        self.assertEqual(result["chosen_option_index"], 4)
        self.assertEqual(result["deny_reason_delivery"], "pending_confirmation")
        self.assertEqual(self.pty_inputs, ["\x1b[A" * 4 + "\x1b[B" * 3 + "\r"])

    async def test_app_persistence_row_is_never_selected(self):
        self.screen = APP_MODAL
        pending = await self.pending()
        result = await self.hub.respond_to_interaction(
            self.sess.session_id, option_index=3, request_id=pending["request_id"])
        self.assertEqual(result["approval_action"], "approve_once")
        self.assertEqual(result["chosen_option_index"], 1)
        self.assertEqual(self.pty_inputs, ["\x1b[A" * 4 + "\r"])

    async def test_app_approval_subject_has_server_and_app_without_a_tool(self):
        self.screen = APP_MODAL
        pending = await self.pending()
        self.assertEqual(pending["metadata"]["option_actions"],
                         ["approve_once", "approve_session", "persist", "deny"])
        subject = subject_from_interaction("codex", pending, str(self.root))
        self.assertEqual(subject.kind, "mcp_call")
        self.assertEqual(subject.content["mcp_server"], "cua_repl")
        self.assertEqual(subject.content["mcp_tool"], "")
        self.assertEqual(subject.content["arguments_preview"], "App: java")

    async def test_app_redraw_preserves_pending_until_the_selector_disappears(self):
        self.screen = APP_MODAL
        pending = await self.pending()
        await self.hub.respond_to_interaction(
            self.sess.session_id, decision="deny", deny_reason="暂不调用 java，请先检查本地文件",
            request_id=pending["request_id"],
        )
        self.screen = APP_MODAL.split("›")[0]
        await self.hub.get_pending_interactions(self.sess.session_id)
        self.assertIs(self.sess.pending_interaction, pending)
        self.assertNotIn("absent_since", pending["metadata"])
        self.screen = "Working..."
        await self.hub.get_pending_interactions(self.sess.session_id)
        await asyncio.sleep(.12)
        self.assertEqual(await self.hub.get_pending_interactions(self.sess.session_id), [])
        self.assertEqual(pending["metadata"]["response_state"], "confirmed")

    async def test_missing_stale_and_empty_requests_never_write(self):
        self.screen = "Idle"
        with self.assertRaises(ValueError):
            await self.hub.respond_to_interaction(self.sess.session_id, decision="approve")
        self.screen = MODAL
        await self.pending()
        for kwargs in ({"decision": "approve", "request_id": "stale"}, {}):
            with self.assertRaises(ValueError):
                await self.hub.respond_to_interaction(self.sess.session_id, **kwargs)
        self.assertEqual(self.pty_inputs, [])

    async def test_changed_modal_never_uses_old_request(self):
        pending = await self.pending()
        self.screen = MODAL.replace("phase-one", "different")
        with self.assertRaises(ValueError):
            await self.hub.respond_to_interaction(self.sess.session_id, decision="approve", request_id=pending["request_id"])
        self.assertEqual(self.pty_inputs, [])

    async def test_changed_mcp_option_actions_never_send_keys(self):
        self.screen = APP_MODAL
        pending = await self.pending()
        self.screen = APP_MODAL.replace("Allow for this session", "Allow for this turn").replace(
            "remember this choice for this session", "remember this choice for this turn")
        parsed = parse_codex_approval_prompt(self.screen)
        self.assertEqual(self.hub._codex_mcp_identity(parsed), tuple(pending["metadata"]["prompt_identity"]))
        self.assertNotEqual([option["action"] for option in parsed["options"]],
                            pending["metadata"]["option_actions"])
        with self.assertRaises(ValueError):
            await self.hub.respond_to_interaction(
                self.sess.session_id, decision="deny", deny_reason="弹窗选项已变化，取消执行",
                request_id=pending["request_id"])
        self.assertEqual(self.pty_inputs, [])

    async def test_echoed_selector_title_does_not_wedge_response(self):
        for suffix in ("\n› Ask Codex to do anything", ""):
            with self.subTest(suffix=suffix):
                self.screen = APP_MODAL
                pending = await self.pending()
                await self.hub.respond_to_interaction(
                    self.sess.session_id, decision="deny", deny_reason="不要调用 java，请用只读方案",
                    request_id=pending["request_id"])
                self.screen = "  Allow Codex to use java?" + suffix
                with patch("session_manager.time", wraps=time) as clock:
                    clock.monotonic.return_value = 100.0
                    await self.hub._refresh_codex_mcp_response(self.sess)
                    self.assertEqual("absent_since" in pending["metadata"], bool(suffix))
                    clock.monotonic.return_value = 101.1
                    await self.hub._refresh_codex_mcp_response(self.sess)
                    clock.monotonic.return_value = 101.3
                    await self.hub._refresh_codex_mcp_response(self.sess)
                self.assertIsNone(self.sess.pending_interaction)
                self.assertEqual(pending["metadata"]["response_state"], "confirmed")
                self.sess._seen_tui_prompt_signatures.clear()

    async def test_unconfirmed_keeps_pending_and_refuses_duplicate(self):
        pending = await self.pending()
        result = await self.hub.respond_to_interaction(self.sess.session_id, decision="approve")
        self.assertTrue(result["delivered"])
        self.assertEqual(result["response_state"], "unconfirmed")
        self.assertIs(self.sess.pending_interaction, pending)
        with self.assertRaises(ValueError):
            await self.hub.respond_to_interaction(self.sess.session_id, decision="approve")
        self.assertEqual(len(self.pty_inputs), 1)
        self.screen = "Working..."
        await self.hub.get_pending_interactions(self.sess.session_id)
        await asyncio.sleep(.12)
        self.assertEqual(await self.hub.get_pending_interactions(self.sess.session_id), [])
        self.assertEqual(pending["metadata"]["response_state"], "confirmed")

    async def test_wait_url_follows_answers_from_send_and_console(self):
        # 2026-11-12 regression (codex-97e45358): an approval answered with send_to_subagent(text="y")
        # stayed on the wait URL, which then hid the second approval and the turn's end.
        def write(text):
            self.pty_inputs.append(text)
            self.screen = "Working..."
        # The handle exists before the first approval, as after a spawn, so every ask enters its inbox.
        info = await self.hub.wait_inbox.ensure_for_sessions([self.sess.session_id], {self.sess.session_id: self.sess.turn_id})
        handle = self.sess.wait_handle = info["wait_handle"]
        first = await self.pending()
        self.assertEqual((await self.hub.wait_inbox.wait(handle, 0.1))["requests"][0]["request_id"], first["request_id"])
        with patch.object(self.sess, "write_input", write):
            async with Client(self.server.mcp) as client:
                sent = await client.call_tool("send_to_subagent", {"session_id": self.sess.session_id, "text": "y"})
        data = sent.data if sent.data is not None else json.loads(sent.content[0].text)
        self.assertEqual(data["wait_handle"], handle)
        self.assertEqual(data["delivery"]["resolved_question_id"], first["request_id"])
        # Sent but not natively confirmed yet: answered all the same, so the URL never repeats it.
        self.assertEqual((await self.hub.wait_inbox.wait(handle, 0.1))["state"], "waiting")
        await asyncio.sleep(.12)
        self.assertEqual(await self.hub.get_pending_interactions(self.sess.session_id), [])
        self.screen = MODAL
        second = await self.pending()
        self.assertNotEqual(second["request_id"], first["request_id"])
        result = await self.hub.wait_inbox.wait(handle, 0.1)
        self.assertEqual((result["state"], result["requests"][0]["request_id"]), ("ask", second["request_id"]))
        with patch.object(self.sess, "write_input", write):
            await self.hub.deliver_parent_message(self.sess.session_id, "approve", source="console")
        await asyncio.sleep(.12)
        self.assertEqual(await self.hub.get_pending_interactions(self.sess.session_id), [])
        await self.hub.record_worker_event(self.sess.session_id, {"type": "turn_completed", "content": "finished"})
        done = await self.hub.wait_inbox.wait(handle, 0.1)
        self.assertEqual((done["state"], done["final_response"]), ("done", "finished"))

    async def test_ask_of_an_ended_session_leaves_the_wait_url(self):
        info = await self.hub.wait_inbox.ensure_for_sessions([self.sess.session_id], {self.sess.session_id: self.sess.turn_id})
        await self.pending()
        self.assertEqual((await self.hub.wait_inbox.wait(info["wait_handle"], 0.1))["state"], "ask")
        self.hub.sessions.pop(self.sess.session_id)
        await self.hub.wait_inbox.publish_event({"session_id": self.sess.session_id, "type": "exited", "content": "gone"})
        self.assertEqual((await self.hub.wait_inbox.wait(info["wait_handle"], 0.1))["state"], "failed")
        self.hub.sessions[self.sess.session_id] = self.sess

    async def test_retired_tool_names_answer_with_their_replacement(self):
        async with Client(self.server.mcp) as client:
            names = {t.name for t in await client.list_tools()}
            for old in self.server.RETIRED_TOOL_HINTS:
                self.assertNotIn(old, names)
            result = await client.call_tool(
                "respond_to_subagent_approval_or_choice",
                {"session_id": self.sess.session_id, "request_id": "int-1", "decision": "approve"},
                raise_on_error=False,
            )
        self.assertTrue(result.is_error)
        text = result.content[0].text
        self.assertIn("respond_to_subagent", text)
        self.assertIn("send_to_subagent", text)
        self.assertIn("reconnect", text)

    def profile(self, engine, bypass):
        self.hub.profiles[engine] = {"name": engine, "engine": engine, "enabled": True, "kind": "tui",
                                     "command": "unused", "args": [], "bypass_approvals": bypass}

    async def test_all_engines_policy_preview_and_resume_matrix(self):
        for engine in APPROVAL_ENGINES:
            for default in (False, True):
                for override in (None, False, True):
                    with self.subTest(engine=engine, default=default, override=override):
                        self.profile(engine, default)
                        launch = self.hub.resolve_launch(engine, cwd=str(self.root), bypass_approvals=override)
                        expected = default if override is None else override
                        self.assertEqual(launch["high_risk_approval"], not expected)
                        self.assertEqual(launch["approval_source"], "profile" if override is None else "session")
                        for flag in bypass_launch_flags(engine):
                            if flag.startswith("--dangerously") or flag in ("--auto", "--auto-approve"):
                                self.assertEqual(flag in launch["args"], expected)
                        snapshot = dict(launch, bypass_approvals_override=override, task_mode="codex_positional")
                        record = {"engine": engine, "profile_id": engine, "profile_snapshot": snapshot,
                                  "conversation_ref": {"session_id": "fixture", "session_file": "fixture",
                                                       "session_dir": str(self.root), "brain_dir": str(self.root)}}
                        self.hub.profiles[engine]["bypass_approvals"] = not default
                        resumed = self.hub.build_resume_launch(record)
                        self.assertEqual(resumed["bypass_approvals"], (not default) if override is None else override)

    async def test_policy_persistence_and_legacy_resume(self):
        self.profile("codex", False)
        self.sess.profile_snapshot = dict(self.hub.resolve_launch("codex", cwd=str(self.root), bypass_approvals=True))
        await self.hub.persist_session(self.sess)
        await self.hub.db.flush()
        record = await self.hub.db.get_session_record(self.sess.session_id)
        self.assertIs(record["profile_snapshot"]["bypass_approvals_override"], True)
        self.assertEqual(self.sess.to_dict()["approval_source"], "session")
        record["conversation_ref"] = {"session_id": "fixture"}
        record["profile_snapshot"].pop("bypass_approvals_override")
        self.assertFalse(self.hub.build_resume_launch(record)["bypass_approvals"])

    async def test_http_preview_create_and_invalid_values(self):
        self.profile("codex", True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app), base_url="http://127.0.0.1:4444") as client:
            preview = await client.post("/api/launch-preview", json={"profile_id": "codex", "cwd": str(self.root), "bypass_approvals": False})
            self.assertTrue(preview.json()["high_risk_approval"])
            self.assertEqual(preview.json()["approval_source"], "session")
            bad = await client.post("/api/sessions", json={"profile_id": "codex", "bypass_approvals": "false"})
            self.assertEqual(bad.status_code, 400)
            async def create(**kw):
                self.assertIs(kw["bypass_approvals"], False)
                return self.sess
            with patch.object(self.hub, "create_session", create):
                response = await client.post("/api/sessions", json={"profile_id": "codex", "bypass_approvals": False})
                self.assertEqual(response.status_code, 200)

    async def test_d13_launch_notes_and_resume_keep_an_explicit_mode(self):
        for engine in ("codex", "claude", "kimi"):
            self.profile(engine, False)
        codex = self.hub.resolve_launch("codex", cwd=str(self.root))
        self.assertEqual((codex["approval_mode"], codex["approval_source"]), ("auto", "profile"))
        self.assertEqual(codex["args"][0], "--approve-for-me")
        self.assertIn(AUTO_ON_NOTE, codex["notes"])
        kimi = self.hub.resolve_launch("kimi", cwd=str(self.root), approval_mode="auto")
        self.assertEqual(kimi["approval_mode"], "ask")
        self.assertIn(AUTO_UNSUPPORTED_NOTE.format(engine="kimi"), kimi["notes"])
        self.assertNotIn(AUTO_UNSUPPORTED_NOTE.format(engine="kimi"),
                         self.hub.resolve_launch("kimi", cwd=str(self.root))["notes"])
        for requested, resumed_mode in ((None, "auto"), ("ask", "ask")):
            with self.subTest(requested=requested):
                launch = self.hub.resolve_launch("claude", cwd=str(self.root), approval_mode=requested)
                snapshot = dict(launch, task_mode="pty_input")
                record = {"engine": "claude", "profile_id": "claude", "profile_snapshot": snapshot,
                          "conversation_ref": {"session_id": "fixture"}}
                resumed = self.hub.build_resume_launch(record)
                self.assertEqual(resumed["approval_mode"], resumed_mode)
                flag = resumed["args"][resumed["args"].index("--permission-mode") + 1]
                self.assertEqual(flag, "auto" if resumed_mode == "auto" else "acceptEdits")

    async def test_d13_http_and_mcp_forward_approval_mode(self):
        self.profile("codex", False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app), base_url="http://127.0.0.1:4444") as client:
            preview = (await client.post("/api/launch-preview", json={
                "profile_id": "codex", "cwd": str(self.root), "approval_mode": "ask"})).json()
            self.assertEqual((preview["approval_mode"], preview["approval_source"]), ("ask", "session"))
            bad = await client.post("/api/launch-preview", json={"profile_id": "codex", "approval_mode": "manual"})
            self.assertFalse(bad.json()["ok"])  # the preview reports invalid input in-band
            self.assertIn("approval_mode", bad.json()["error"])
            clash = await client.post("/api/sessions", json={
                "profile_id": "codex", "approval_mode": "ask", "bypass_approvals": True})
            self.assertEqual(clash.status_code, 400)
        async def create(**kw):
            self.assertEqual(kw["approval_mode"], "ask")
            self.sess.profile_snapshot = {"engine": "codex", "approval_mode": "ask", "approval_mode_override": "ask",
                                          "bypass_approvals": False, "approval_source": "session"}
            return self.sess
        with patch.object(self.hub, "create_session", create):
            async with Client(self.server.mcp) as client:
                tools = {t.name: t for t in await client.list_tools()}
                tool = tools["spawn_subagent"]
                schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
                self.assertIn("approval_mode", schema["properties"])
                result = await client.call_tool("spawn_subagent", {"agent_type": "codex", "leaf_worker": False, "approval_mode": "ask"})
                data = result.data if result.data is not None else json.loads(result.content[0].text)
                self.assertEqual(data["approval"]["approval_mode"], "ask")

    async def test_mcp_spawn_schema_and_override(self):
        async def create(**kw):
            self.assertIs(kw["bypass_approvals"], False)
            self.sess.profile_snapshot = {"engine": "codex", "bypass_approvals": False,
                                          "bypass_approvals_override": False, "approval_source": "session"}
            return self.sess
        with patch.object(self.hub, "create_session", create):
            async with Client(self.server.mcp) as client:
                result = await client.call_tool("spawn_subagent", {"agent_type": "codex", "leaf_worker": False, "bypass_approvals": False, "wait_seconds": 0})
                data = result.data if result.data is not None else json.loads(result.content[0].text)
                self.assertEqual(data["approval"]["approval_source"], "session")


# A real cut-off delete of 2026-11-13 (docs/omp-approval-prompts-handoff.md): the box shows the start of
# the command, the transcript's tool call has all of it.
FULL_DELETE = ("cd wt && rm -rf ../scratch/bitetest && mkdir -p ../scratch/bitetest && cp *.py ../scratch/bitetest/ "
               "&& cp -r tools ../scratch/bitetest/ && cd ../scratch/bitetest && py -3.15 -B -m unittest "
               "test_terminal_fixtures 2>&1 | tail -5")


def omp_box(*command_rows, reason="Prompt required by bash pattern: * rm -r*"):
    rows = [f"│ Reason: {reason}"] + [f"│ {row}" for row in command_rows] + ["│ ❯ Approve", "│   Deny"]
    return "\n".join(["Working...", "╭─ Allow tool: bash ─────────────╮", *rows, "╰─────────────────────────────────╯"])


def omp_eval_box(*details, tool="eval", options=("Approve", "Approve eval for this session", "Deny")):
    return "\n".join([f"╭─ Allow tool: {tool} ─────────────╮", *(f"│ {row}" for row in details),
                      *(f"│ {'❯ ' if i == 0 else '  '}{row}" for i, row in enumerate(options)),
                      "╰─────────────────────────────────╯"])


class _OmpSessionCase(unittest.IsolatedAsyncioTestCase):
    """A live omp session whose screen is self.screen and whose open tool calls are set by hand."""

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="hub-omp-box-")
        self.root = Path(self.temp.name)
        profiles = self.root / "profiles.json"
        profiles.write_text('{"profiles":{}}', encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        self.fake = FakeTerminal()
        self.hub.core = self.fake
        await self.hub.start()
        self.sess = AgentSession("omp-box", "omp", "OMP", "tui", "Test", str(self.root), "unused", [],
                                 core=self.fake)
        self.sess.engine = "omp"
        self.sess.status = "running"
        self.sess._loop = asyncio.get_running_loop()
        self.screen = omp_box("Command: cd wt && rm -rf ../scratch/bitetest && mkdir -p ../scratch/bitetest && cp *.p…")
        self.sess.read_screen = lambda **kw: ScreenRead(self.screen, 0, 0, 120, 36, 0)
        self.hub.sessions[self.sess.session_id] = self.sess
        self.fake.spawn(self.sess.session_id, ["fixture"])
        self.hub._on_core_tick()
        self.pty_inputs = self.fake.inputs_of(self.sess.session_id)

    async def asyncTearDown(self):
        await self.hub.archive_all_sessions_on_shutdown()
        self.temp.cleanup()

    def open_call(self, call_id, command, tool="bash"):
        record = {"tool_name": tool, "command": command, "args": {"command": command}, "call_id": call_id}
        self.sess._open_transcript_tools[call_id] = record
        self.sess._inflight_transcript_tool = record
        return record

    def approval_events(self):
        return [e for e in self.hub.get_worker_events(self.sess.session_id, 0) if e["type"] == "approval_request"]


class OmpApprovalBoxTests(_OmpSessionCase):
    """An omp approval box always reaches the parent with the full command, or says it is cut."""

    async def test_the_full_command_comes_from_the_transcript(self):
        self.open_call("c1", FULL_DELETE)
        pending = await self.hub.poll_tui_screen_interactions_once(self.sess)
        meta = pending["metadata"]
        self.assertEqual(meta["command"], FULL_DELETE)
        self.assertEqual(meta["command_source"], "transcript")
        self.assertFalse(meta["command_truncated"])
        self.assertEqual(meta["call_id"], "c1")
        self.assertIn(f"Command: {FULL_DELETE}", pending["prompt"])
        self.assertIn("Reason: Prompt required by bash pattern: * rm -r*", pending["prompt"])
        self.assertNotIn("…", pending["prompt"])  # the box's cut copy is not repeated

    async def test_a_call_read_after_the_box_is_still_used(self):
        async def late():
            await asyncio.sleep(0.2)
            self.open_call("c1", FULL_DELETE)
        task = asyncio.ensure_future(late())
        pending = await self.hub.poll_tui_screen_interactions_once(self.sess)
        await task
        self.assertEqual(pending["metadata"]["command"], FULL_DELETE)
        self.assertEqual(pending["metadata"]["command_source"], "transcript")

    async def test_side_by_side_calls_pair_by_command(self):
        self.open_call("c1", FULL_DELETE)
        self.open_call("c2", "cd wt && git status --short")
        pending = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertEqual(pending["metadata"]["call_id"], "c1")
        self.assertEqual(pending["metadata"]["command"], FULL_DELETE)

    async def test_a_cut_command_without_its_call_says_so(self):
        self.open_call("c9", "cd elsewhere && rm -rf build")  # another command: never borrowed
        with patch("session_manager.OMP_BOX_CALL_WAIT_SEC", 0.1):
            pending = await self.hub.poll_tui_screen_interactions_once(self.sess)
        meta = pending["metadata"]
        self.assertEqual(meta["command_source"], "screen")
        self.assertTrue(meta["command_truncated"])
        self.assertTrue(meta["command"].endswith("…"))
        self.assertIsNone(meta["call_id"])
        self.assertIn(CLIPPED_COMMAND_NOTE, pending["prompt"])
        event = next(e for e in self.hub.get_worker_events(self.sess.session_id, 0) if e["type"] == "approval_request")
        self.assertIn(CLIPPED_COMMAND_NOTE, event["content"])
        info = await self.hub.wait_inbox.ensure_for_sessions([self.sess.session_id], {self.sess.session_id: self.sess.turn_id})
        result = await self.hub.wait_inbox.wait(info["wait_handle"], 1)
        self.assertEqual(result["state"], "ask")
        self.assertIn(CLIPPED_COMMAND_NOTE, json.dumps(result["requests"][0], ensure_ascii=False))

    async def test_a_whole_short_command_needs_no_transcript(self):
        self.screen = omp_box("Command: rm -rf scratch/x")
        pending = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertEqual(pending["metadata"]["command"], "rm -rf scratch/x")
        self.assertEqual(pending["metadata"]["command_source"], "screen")
        self.assertFalse(pending["metadata"]["command_truncated"])
        self.assertNotIn(CLIPPED_COMMAND_NOTE, pending["prompt"])


class OmpEvalBoxTests(_OmpSessionCase):
    """An `eval` box draws a code block: the record's code is the command it is asking about."""

    CODE = "import shutil\nshutil.rmtree('build')\nprint('done')"

    def eval_box(self):
        rows = ["│ " + line for line in self.CODE.splitlines()]
        return "\n".join(["Working...", "╭─ Allow tool: eval ─────────────╮",
                          "│ Reason: Prompt required by eval pattern: shutil.rmtree",
                          *rows, "│ ❯ Approve", "│   Deny",
                          "╰─────────────────────────────────╯"])

    def open_eval(self, call_id="e1"):
        record = {"tool_name": "eval", "command": "", "args": {"code": self.CODE}, "call_id": call_id}
        self.sess._open_transcript_tools[call_id] = record
        self.sess._inflight_transcript_tool = record
        return record

    async def test_the_code_comes_from_the_record(self):
        self.open_eval()
        self.screen = self.eval_box()
        pending = await self.hub.poll_tui_screen_interactions_once(self.sess)
        meta = pending["metadata"]
        self.assertEqual(meta["tool"], "eval")
        self.assertEqual(meta["command"], self.CODE)
        self.assertEqual(meta["command_source"], "transcript")
        self.assertFalse(meta["command_truncated"])
        self.assertEqual(meta["call_id"], "e1")
        self.assertEqual(meta["tool_input_json"], {"code": self.CODE})
        self.assertEqual(pending["prompt"].count(self.CODE), 1)

    async def test_an_eval_without_a_record_still_asks_the_parent(self):
        self.screen = self.eval_box()
        pending = await self.hub.poll_tui_screen_interactions_once(self.sess)
        meta = pending["metadata"]
        self.assertEqual(meta["tool"], "eval")
        # No record proves the block is whole, so it is never promoted to a complete command: the
        # parent sees the drawn rows and the gate treats the request as unproven.
        self.assertFalse(meta["screen_matched"])
        self.assertIsNone(meta["tool_input_json"])
        self.assertEqual(meta["command"], "")
        self.assertFalse(meta["command_truncated"])
        self.assertIn("shutil.rmtree('build')", pending["prompt"])

    async def test_a_compact_eval_preview_without_a_record_is_flagged_as_clipped(self):
        # The compact row shows one line of the code; with no record to prove the rest, the parent
        # must be told it is cut instead of reading the preview as the whole block (P2-4).
        self.screen = omp_eval_box("Reason: Prompt required by eval pattern",
                                   "Language: python · Code: import shutil …")
        pending = await self.hub.poll_tui_screen_interactions_once(self.sess)
        meta = pending["metadata"]
        self.assertFalse(meta["screen_matched"])
        self.assertEqual((meta["command"], meta["command_source"]), ("", "screen"))
        self.assertTrue(meta["command_truncated"])
        self.assertIn(CLIPPED_COMMAND_NOTE, pending["prompt"])
        self.assertNotIn(UNREAD_OMP_BOX_NOTE, pending["prompt"])

    async def test_compact_screen_registration_keeps_only_the_full_code_and_reason(self):
        record = self.open_eval()
        record["args"]["language"] = "py"
        self.screen = omp_eval_box("Reason: Prompt required by eval pattern",
                                   "Language: python · Code: import shutil …")
        pending = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertTrue(pending["metadata"]["screen_matched"])
        self.assertEqual(pending["metadata"]["review_screen_command"], "")
        self.assertEqual(pending["metadata"]["tool_input_json"], record["args"])
        self.assertEqual(pending["prompt"],
                         f"Allow tool: eval\nReason: Prompt required by eval pattern\nLanguage: py\nCode: {self.CODE}")

    async def test_event_does_not_borrow_an_earlier_eval_box(self):
        self.open_eval()
        self.screen = omp_eval_box("Language: javascript (default) · Code: import something_else …")
        with patch("session_manager.OMP_EVENT_BOX_WAIT_SEC", 0):
            pending = await self.hub._register_omp_event_approval(
                self.sess, {"call_id": "e1", "tool_name": "eval"})
        self.assertEqual(pending["metadata"]["command"], self.CODE)
        self.assertFalse(pending["metadata"]["screen_matched"])
        self.assertEqual(pending["metadata"]["omp_options"], [])
        self.assertNotIn("something_else", pending["prompt"])


class OmpApprovalEventTests(_OmpSessionCase):
    """omp's own approval events (engine_policies/omp_approval_event_log.ts) open and close a box."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.log_path = self.hub._omp_approval_log_path(self.sess)
        self.env = {}
        self.hub._prime_omp_approval_log(self.sess, self.env)

    def log(self, *records):
        with open(self.log_path, "a", encoding="utf-8") as fh:
            for record in records:
                fh.write(json.dumps(record) + "\n")

    @staticmethod
    def requested(call_id, reason="Prompt required by bash pattern: rm -r*"):
        return {"event": "tool_approval_requested", "call_id": call_id, "tool_name": "bash",
                "reason": reason, "approval_mode": "write"}

    @staticmethod
    def resolved(call_id, approved=True):
        return {"event": "tool_approval_resolved", "call_id": call_id, "tool_name": "bash", "approved": approved}

    def test_the_session_points_omp_at_its_log(self):
        self.assertEqual(self.env[OMP_APPROVAL_LOG_ENV], str(self.log_path))

    async def test_a_request_registers_its_box_with_the_full_command(self):
        self.open_call("c1", FULL_DELETE)
        self.log({"event": "extension_loaded"}, self.requested("c1"))
        pending = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertEqual(pending["request_id"], omp_approval_request_id("c1"))
        self.assertEqual(pending["source"], "omp_approval_event")
        meta = pending["metadata"]
        self.assertEqual((meta["call_id"], meta["command"], meta["command_source"]), ("c1", FULL_DELETE, "transcript"))
        self.assertEqual(meta["omp_options"], ["Approve", "Deny"])  # read off the box, for the answer keys
        self.assertEqual(meta["detected_by"], "omp_event")
        self.assertIn(f"Command: {FULL_DELETE}", pending["prompt"])
        await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertEqual(len(self.approval_events()), 1)

    async def test_a_box_that_cannot_be_read_still_asks(self):
        self.screen = "Working...\n(omp drew a box this hub cannot read)"
        self.open_call("c1", FULL_DELETE)
        self.log(self.requested("c1"))
        with patch("session_manager.OMP_EVENT_BOX_WAIT_SEC", 0.1):
            pending = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertEqual(pending["options"], ["Approve", "Deny"])
        self.assertEqual(pending["metadata"]["command"], FULL_DELETE)
        self.assertEqual(pending["metadata"]["omp_options"], [])

    async def test_a_request_without_box_or_call_says_so(self):
        self.screen = "Working..."
        self.log(self.requested("c1"))
        with patch("session_manager.OMP_EVENT_BOX_WAIT_SEC", 0.1):
            pending = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertEqual(pending["metadata"]["command_source"], "none")
        self.assertIn("Reason: Prompt required by bash pattern: rm -r*", pending["prompt"])
        self.assertIn(UNREAD_OMP_BOX_NOTE, pending["prompt"])

    async def test_the_resolution_clears_the_request(self):
        self.open_call("c1", FULL_DELETE)
        self.log(self.requested("c1"))
        self.assertIsNotNone(await self.hub.poll_tui_screen_interactions_once(self.sess))
        self.log(self.resolved("c1"))
        self.screen = "Working..."
        self.assertIsNone(await self.hub.poll_tui_screen_interactions_once(self.sess))
        self.assertIsNone(self.sess.pending_interaction)

    async def test_a_box_answered_before_it_was_read_is_not_asked(self):
        self.open_call("c1", FULL_DELETE)
        self.log(self.requested("c1"), self.resolved("c1"))
        self.assertIsNone(await self.hub.poll_tui_screen_interactions_once(self.sess))
        self.assertEqual(self.approval_events(), [])

    async def test_side_by_side_requests_ask_one_at_a_time(self):
        self.open_call("c1", FULL_DELETE)
        self.open_call("c2", "rm -r scratch/other")
        self.log(self.requested("c1"), self.requested("c2"))
        first = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertEqual(first["metadata"]["call_id"], "c1")
        self.assertEqual(await self.hub.poll_tui_screen_interactions_once(self.sess), first)
        self.log(self.resolved("c1"))
        self.screen = omp_box("Command: rm -r scratch/other")
        second = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertEqual((second["metadata"]["call_id"], second["metadata"]["command"]), ("c2", "rm -r scratch/other"))
        self.assertEqual(len(self.approval_events()), 2)

    async def test_the_screen_stands_in_when_the_events_stop(self):
        self.open_call("c1", FULL_DELETE)
        self.log({"event": "extension_loaded"})
        with patch("session_manager.OMP_SCREEN_FALLBACK_GRACE_SEC", 0.2):
            self.assertIsNone(await self.hub.poll_tui_screen_interactions_once(self.sess))
            await asyncio.sleep(0.25)
            pending = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertEqual(pending["source"], "omp_tui_screen_detector")
        self.assertEqual(pending["metadata"]["command"], FULL_DELETE)

    async def test_old_records_are_not_asked_again(self):
        self.open_call("c1", FULL_DELETE)
        self.log(self.requested("c1"))
        self.hub._prime_omp_approval_log(self.sess, {})  # the session is resumed
        self.screen = "Working..."
        self.assertIsNone(await self.hub.poll_tui_screen_interactions_once(self.sess))

    async def test_a_box_the_screen_registered_first_is_adopted(self):
        self.open_call("c1", FULL_DELETE)
        by_screen = await self.hub.poll_tui_screen_interactions_once(self.sess)  # no events read yet
        self.log({"event": "extension_loaded"}, self.requested("c1"))
        adopted = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertIs(adopted, by_screen)
        self.assertEqual(adopted["request_id"], omp_approval_request_id("c1"))
        self.assertEqual(len(self.approval_events()), 1)


class OmpApprovalExtensionTests(unittest.TestCase):
    EXTENSION = Path(__file__).parent / "engine_policies" / OMP_APPROVAL_EXTENSION_NAME

    def test_omp_loads_the_extension_once(self):
        stale = f"--extension=C:/old/{OMP_APPROVAL_EXTENSION_NAME}"
        args = apply_approval_flags("omp", [stale, "--model=x"], mode="ask")
        self.assertEqual([a for a in args if a.startswith("--extension=")], [f"--extension={self.EXTENSION.resolve()}"])
        self.assertIn("--model=x", args)
        self.assertFalse(any("--extension" in a for a in apply_approval_flags("omp", [stale], mode="bypass")))

    def test_the_extension_only_observes(self):
        # A tool_call handler that throws blocks the call; the extension registers none.
        text = self.EXTENSION.read_text(encoding="utf-8")
        self.assertNotIn('"tool_call"', text)
        for event in ("tool_approval_requested", "tool_approval_resolved"):
            self.assertIn(f'api.on("{event}"', text)
        self.assertIn(OMP_APPROVAL_LOG_ENV, text)

    def test_the_portable_build_ships_the_extension(self):
        payload = (Path(__file__).parent / "desktop/portable/payload.txt").read_text(encoding="utf-8").splitlines()
        self.assertIn(f"engine_policies/{OMP_APPROVAL_EXTENSION_NAME}", payload)


class ApprovalBoxMatchingTests(unittest.TestCase):
    def call(self, command, tool="bash", call_id="c"):
        return {"tool_name": tool, "command": command, "call_id": call_id}

    def test_box_prefix_matches_across_wraps_and_elisions(self):
        full = self.call("cat > a.py <<'PY'\nprint('x')\nPY\npy -3 a.py && rm -rf build")
        self.assertIs(tool_call_for_approval_box("bash", "cat > a.py <<'PY' print('x') PY py -3 a.…", [full]), full)
        self.assertIs(tool_call_for_approval_box("bash", "cat > a.py <<'PY' pr[…40ch elided…]", [full]), full)
        self.assertIsNone(tool_call_for_approval_box("bash", "cat > b.py…", [full]))
        self.assertIsNone(tool_call_for_approval_box("edit", "cat > a.py…", [full]))

    def test_unclear_boxes_match_nothing(self):
        a, b = self.call("cd wt && rm -rf x", call_id="a"), self.call("cd wt && rm -rf y", call_id="b")
        self.assertIsNone(tool_call_for_approval_box("bash", "cd wt && rm -rf …", [a, b]))
        self.assertIs(tool_call_for_approval_box("bash", "cd wt && rm -rf y", [a, b]), b)
        edit = self.call("src/x.py", tool="edit")
        self.assertIs(tool_call_for_approval_box("edit", "", [a, edit]), edit)

    def test_clipped_detection(self):
        self.assertTrue(screen_command_clipped("rm -rf scratch/bi…"))
        self.assertTrue(screen_command_clipped("cat x […120ch elided…]"))
        self.assertFalse(screen_command_clipped("rm -rf scratch/bitetest"))

    def test_compact_eval_previews(self):
        long_first_line = "# tiny test: min -x1 - x2 s.t. x1 + x2 <= 1, x1 <= 1, x2 <= 1"
        long_array_item = '"' + "a" * 170 + '"'
        joined = f"[ {long_array_item} ]"
        cases = [
            ({"code": "import sys, time\nprint(1)", "language": "py"},
             "Language: python · Code: import sys, time …", 80),
            ({"code": long_first_line + "\nprint(1)", "language": "python"},
             "Language: python · Code: # tiny test: min -x1 - x2 s.t. x1 + x2 <= 1, x1 <=…", 80),
            ({"code": "print(1)", "language": "Python"}, "Language: py · Code: print(1)", 80),
            ({"code": 'print("Allow tool: bash")', "language": "py"},
             'Language: python · Code: print("Allow tool: bash")', 80),
            ({"code": "{\n  value: 1\n}", "language": "js"},
             "Language: javascript · Code: { value: 1 }", 80),
            ({"code": "[\n  1,\n  2\n]\n", "language": "javascript"},
             "Language: js · Code: [ 1, 2 ]", 80),
            ({"code": f"[\n  {long_array_item}\n]"},
             f"Language: javascript (default) · Code: {joined[:160]} …", 240),
            ({"code": "1 + 2"}, "Language: javascript (default) · Code: 1 + 2", 80),
        ]
        for args, row, cols in cases:
            with self.subTest(row=row):
                call = {**self.call("", tool="eval"), "args": args}
                parsed = parse_omp_approval_prompt(omp_eval_box("Reason: approval policy", row), cols=cols)
                self.assertEqual(parsed["command"], "")
                self.assertTrue(HubSessionManager._omp_box_shows_call(parsed, "eval", call))
                self.assertFalse(HubSessionManager._omp_box_shows_call(parsed, "eval", {**call, "args_complete": False}))
                self.assertIs(tool_call_for_approval_box("eval", "", [call], parsed=parsed), call)
                self.assertIsNone(tool_call_for_approval_box(
                    "eval", "", [call, {**call, "call_id": "competing"}], parsed=parsed))

    def test_eval_rejects_a_stale_or_unprovable_display(self):
        args = {"code": "import sys, time\nprint(1)", "language": "py"}
        cases = [
            (args, ("Language: python · Code: import os …",), "eval"),
            (args, ("Language: python · Code: import sys…",), "eval"),
            (args, ("Language: python · Code: import sys …",), "eval"),
            (args, ("Language: python · Code: import sys, time",), "eval"),
            (args, ("Language: javascript · Code: import sys, time …",), "eval"),
            (args, ("Language: python · Code: import sys, time …",), "bash"),
            (args, ("Language: python · Code:",), "eval"),
            (args, ("Language: python",), "eval"),
            (args, (), "eval"),
            ({**args, "code": "\nprint(1)"}, ("Language: python · Code:  …",), "eval"),
            ({"code": "1 + 2"}, ("Language: javascript · Code: 1 + 2",), "eval"),
            ({"code": "1 + 2", "language": "js"},
             ("Language: javascript (default) · Code: 1 + 2",), "eval"),
            ({"code": "a = 1\na = 2\na"}, ("a = 1", "a = 3", "a"), "eval"),
        ]
        for call_args, details, box_tool in cases:
            with self.subTest(details=details, box_tool=box_tool):
                call = {**self.call("", tool="eval"), "args": call_args}
                parsed = parse_omp_approval_prompt(omp_eval_box(*details, tool=box_tool), cols=80)
                self.assertFalse(HubSessionManager._omp_box_shows_call(parsed, "eval", call))


class EscalationViewTests(unittest.TestCase):
    """What a parent is told about an escalation (audit P1-4)."""

    def escalate(self, **review):
        inter = {"kind": "approval_request", "request_id": "r1",
                 "review": {"decision": "escalate", "stage": "L0", "lane": "deny_suggest",
                            "reason_code": "high_risk", "detail": "a red line",
                            "subject_summary": "exec curl", **review}}
        return approval_escalation_view(inter, require_parent_principle=True)

    def test_the_reviewers_own_verdict_wins_over_the_config_default(self):
        # An explicit boolean on `review["principle_required"]` (e.g. recorded when
        # require_parent_principle was False) wins over the fallback parameter.
        view = self.escalate(principle_required=False)
        self.assertTrue(view["escalated_by_reviewer"])
        self.assertFalse(view["principle_required"])
        self.assertEqual(view["gate_stage"], "L0")
        self.assertEqual(view["subject_summary"], "exec curl")

    def test_the_config_default_applies_only_when_the_review_said_nothing(self):
        self.assertTrue(self.escalate()["principle_required"])
        self.assertTrue(self.escalate(principle_required=None)["principle_required"])
        self.assertTrue(self.escalate(principle_required=True)["principle_required"])
        inter = {"kind": "approval_request", "request_id": "r-cancel",
                 "review": {"decision": "escalate", "reason_code": "config_changed"},
                 "metadata": {"review_view": {"principle_required": True}}}
        self.assertTrue(approval_escalation_view(inter)["principle_required"])
        self.assertFalse(approval_escalation_view(inter, require_parent_principle=False)["principle_required"])

    def test_a_normal_approval_has_no_escalation_view(self):
        self.assertEqual(approval_escalation_view({"kind": "approval_request"}), {})
        self.assertEqual(approval_escalation_view({"kind": "approval_request",
                                                   "review": {"decision": "approve_once"}}), {})


if __name__ == "__main__":
    unittest.main()
