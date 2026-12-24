"""Kimi CLI "Cache expired" pure-TUI modal: parser, detection and arrow-key answers.

Captured live from kimi-5ff6a4b5: after ~42m idle the CLI intercepts the parent's Enter and
draws a 4-option picker that never reaches wire.jsonl. It is navigated with ↑/↓ + Enter only.
"""
import asyncio
import contextlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fake_terminal_core import FakeTerminal
from session_manager import (
    AgentSession,
    HubSessionManager,
    ScreenRead,
    parent_interaction_view,
    parse_kimi_cache_expired_prompt,
    resolve_kimi_cache_expired_option,
)

LABELS = ["Compact and continue", "Start a new session", "Continue as-is", "Don't ask me again"]
DESCRIPTIONS = [
    "one-time compact cost · cheapest way to keep this topic",
    "zero context cost · best for a new task",
    "full history kept · highest cost per turn",
    "",
]

CAPTURED_SCREEN = """ ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  This session has been idle for 42m and is ~297k tokens.
  ↑↓ navigate · Enter select · Esc cancel

  Cache expired — the next message re-sends the entire history at full price.
   ❯ Compact and continue    one-time compact cost · cheapest way to keep this topic
     Start a new session     zero context cost · best for a new task
     Continue as-is          full history kept · highest cost per turn
     Don't ask me again

 ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
 Ask When Needed  K3.2 Flash thinking: high  …/codex/lod-roam-1218/farview  codex/lod-roam-1218 [+839 -407]
                                                                                                                                                             context: 30% (297k/1M)"""

OPTION_ROWS = [
    "Compact and continue    one-time compact cost · cheapest way to keep this topic",
    "Start a new session     zero context cost · best for a new task",
    "Continue as-is          full history kept · highest cost per turn",
    "Don't ask me again",
]


def modal_screen(selected=0, marker="❯", *, idle=True, hint=True, rule=True, tail=True):
    lines = []
    if rule:
        lines.append(" " + "─" * 162)
    if idle:
        lines.append("  This session has been idle for 42m and is ~297k tokens.")
    if hint:
        lines.append("  ↑↓ navigate · Enter select · Esc cancel")
    lines.append("")
    lines.append("  Cache expired — the next message re-sends the entire history at full price.")
    for index, row in enumerate(OPTION_ROWS):
        prefix = "   " + (marker + " " if index == selected else "  ")
        lines.append(prefix + row)
    lines.append("")
    if rule:
        lines.append(" " + "─" * 162)
    if tail:
        lines.append(" Ask When Needed  K3.2 Flash thinking: high  …/codex/lod-roam-1218/farview  "
                     "codex/lod-roam-1218 [+839 -407]")
        lines.append(" " * 150 + "context: 30% (297k/1M)")
    return "\n".join(lines)


class ParserTests(unittest.TestCase):
    def test_parses_the_exact_captured_kimi_screen(self):
        parsed = parse_kimi_cache_expired_prompt(CAPTURED_SCREEN)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["idle_line"], "This session has been idle for 42m and is ~297k tokens.")
        self.assertEqual(
            parsed["header"],
            "Cache expired — the next message re-sends the entire history at full price.",
        )
        self.assertEqual(parsed["options"], LABELS)
        self.assertEqual(parsed["option_descriptions"], DESCRIPTIONS)
        self.assertEqual(parsed["selected_index"], 0)
        self.assertEqual(parsed["signature"], parse_kimi_cache_expired_prompt(CAPTURED_SCREEN)["signature"])
        self.assertTrue(parsed["signature"])

    def test_cursor_positions_and_glyphs_change_only_selected_index(self):
        signatures = set()
        for marker in ("❯", ">", "›"):
            for position in range(len(LABELS)):
                with self.subTest(marker=marker, position=position):
                    parsed = parse_kimi_cache_expired_prompt(modal_screen(position, marker))
                    self.assertIsNotNone(parsed)
                    self.assertEqual(parsed["selected_index"], position)
                    self.assertEqual(parsed["options"], LABELS)
                    self.assertEqual(parsed["option_descriptions"], DESCRIPTIONS)
                    signatures.add(parsed["signature"])
        self.assertEqual(len(signatures), 1, "cursor movement must not change the modal signature")

    def test_cursor_stripped_defaults_to_zero(self):
        stripped = "\n".join(
            line.replace("   ❯ ", "     ") for line in CAPTURED_SCREEN.splitlines()
        )
        parsed = parse_kimi_cache_expired_prompt(stripped)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["selected_index"], 0)
        self.assertEqual(parsed["options"], LABELS)

    def test_idle_line_is_optional_when_the_header_carries_the_detail(self):
        parsed = parse_kimi_cache_expired_prompt(modal_screen(0, idle=False))
        self.assertIsNotNone(parsed)
        self.assertIsNone(parsed["idle_line"])
        self.assertIn("re-sends the entire history", parsed["header"])

    def test_narrow_width_wrapped_header_and_descriptions_still_parse(self):
        narrow = """──────────────────────────────
  This session has been idle for 42m and is ~297k tokens.
  ↑↓ navigate · Enter select · Esc cancel

  Cache expired — the next message
re-sends the entire history at
full price.
  › Compact and continue
    one-time compact cost · cheapest
    way to keep this topic
    Start a new session  zero
    context cost · best for a new
    task
    Continue as-is  full history
    kept · highest cost per turn
    Don't ask me again
──────────────────────────────"""
        parsed = parse_kimi_cache_expired_prompt(narrow)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["selected_index"], 0)
        self.assertEqual(parsed["options"], LABELS)
        self.assertEqual(parsed["option_descriptions"], DESCRIPTIONS)
        self.assertEqual(
            parsed["header"],
            "Cache expired — the next message re-sends the entire history at full price.",
        )

    def test_prose_and_code_mentions_of_cache_expired_return_none(self):
        negatives = (
            "The assistant said: Cache expired. Please retry the request.",
            "Note: the modal says:\n  Cache expired — the next message re-sends the entire history at full price.\n\nWe should tell the parent.",
            "def f():\n    return 'Cache expired'\n",
            "Cache expired — the next message re-sends the entire history at full price.\n"
            "Compact and continue is usually the cheapest choice, but Start a new session is cleaner.",
            "I saw 'Cache expired' in the logs. 1. Compact and continue  2. Start a new session",
            "",
            "   \n\t\n",
        )
        for screen in negatives:
            with self.subTest(screen=screen[:60]):
                self.assertIsNone(parse_kimi_cache_expired_prompt(screen))

    def test_header_without_interactive_options_is_rejected(self):
        header_only = (
            "  Cache expired — the next message re-sends the entire history at full price.\n"
            "  This session has been idle for 42m and is ~297k tokens.\n"
        )
        self.assertIsNone(parse_kimi_cache_expired_prompt(header_only))
        # One option row is not an interactive picker either.
        one_option = header_only + "  ❯ Compact and continue    one-time compact cost\n"
        self.assertIsNone(parse_kimi_cache_expired_prompt(one_option))

    def test_option_labels_without_cache_expired_header_are_rejected(self):
        options_only = "\n".join("   ❯ " + row if i == 0 else "     " + row
                                 for i, row in enumerate(OPTION_ROWS))
        self.assertIsNone(parse_kimi_cache_expired_prompt(options_only))

    def test_quoted_modal_followed_by_prose_code_or_composer_returns_none(self):
        quoted_cases = (
            # Code lines right below a verbatim modal (e.g. a Kimi worker reading this test file).
            modal_screen(0) + "\nOPTION_ROWS = [\n    'Compact and continue',\n]",
            # Triple-quoted Python string literal ending right after the status bar.
            CAPTURED_SCREEN + '"""',
            # Normal assistant prose below the quoted modal.
            modal_screen(0, rule=False, tail=False) + "\n\nThe user dismissed this modal and resumed work.",
            # A live Kimi composer prompt drawn below a quoted modal in scrollback.
            CAPTURED_SCREEN + "\n" + "─" * 60 + "\n❯ fix the bug\n" + "─" * 60,
        )
        for screen in quoted_cases:
            with self.subTest(screen=screen[-80:]):
                self.assertIsNone(parse_kimi_cache_expired_prompt(screen))

        # A quoted modal in scrollback ABOVE a real live modal at the bottom still parses the live one.
        scrollback_plus_live = (
            modal_screen(1, rule=False, tail=False)
            + "\nEarlier we saw that modal.\n\n"
            + modal_screen(2)
        )
        parsed = parse_kimi_cache_expired_prompt(scrollback_plus_live)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["selected_index"], 2)

    def test_kimi_footer_tip_ending_with_period_at_120_columns_still_parses(self):
        rule_120 = " " + "─" * 118
        tip_line = " shift-tab to Plan mode to inspect and review a plan before Kimi edits files."
        tip_ellipsis = " shift-tab to Plan mode ... before Kimi edits files."
        base_modal = "\n".join([
            rule_120,
            "  This session has been idle for 42m and is ~297k tokens.",
            "  ↑↓ navigate · Enter select · Esc cancel",
            "",
            "  Cache expired — the next message re-sends the entire history at full price.",
            "   ❯ Compact and continue    one-time compact cost · cheapest way to keep this topic",
            "     Start a new session     zero context cost · best for a new task",
            "     Continue as-is          full history kept · highest cost per turn",
            "     Don't ask me again",
            "",
            rule_120,
        ])
        valid_screens = (
            base_modal
            + "\n Ask When Needed  K3.2 Flash thinking: high  …/project  main                  context: 30% (297k/1M)"
            + "\n" + tip_line,
            base_modal
            + "\n Ask When Needed  K3.2 Flash thinking: high  …/project  main"
            + "\n" + " " * 94 + "context: 30% (297k/1M)"
            + "\n" + tip_ellipsis,
        )
        for screen in valid_screens:
            with self.subTest(screen=screen.splitlines()[-1]):
                parsed = parse_kimi_cache_expired_prompt(screen)
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed["options"], LABELS)
                self.assertEqual(parsed["selected_index"], 0)
        # Ordinary prose or code ending with "." below a quoted modal is still rejected.
        for rejected in (
            base_modal + "\nThe user dismissed this modal before editing files.",
            base_modal + "\nresult = parse_kimi_cache_expired_prompt(screen)",
        ):
            with self.subTest(rejected=rejected.splitlines()[-1]):
                self.assertIsNone(parse_kimi_cache_expired_prompt(rejected))

    def test_resolver_matches_labels_shorthands_and_rejects_garbage(self):
        self.assertEqual(resolve_kimi_cache_expired_option(LABELS, option_index=1), 0)
        self.assertEqual(resolve_kimi_cache_expired_option(LABELS, option_index=4), 3)
        self.assertEqual(resolve_kimi_cache_expired_option(LABELS, decision="2"), 1)
        self.assertEqual(resolve_kimi_cache_expired_option(LABELS, decision="Continue as-is"), 2)
        self.assertEqual(resolve_kimi_cache_expired_option(LABELS, custom_input="continue"), 2)
        self.assertEqual(resolve_kimi_cache_expired_option(LABELS, custom_input="compact"), 0)
        self.assertEqual(resolve_kimi_cache_expired_option(LABELS, custom_input="new"), 1)
        self.assertEqual(resolve_kimi_cache_expired_option(LABELS, decision="dont_ask"), 3)
        self.assertEqual(resolve_kimi_cache_expired_option(LABELS, decision="DON'T ASK"), 3)
        self.assertEqual(resolve_kimi_cache_expired_option(LABELS, custom_input="as is"), 2)
        # An unambiguous substring of exactly one label.
        self.assertEqual(resolve_kimi_cache_expired_option(LABELS, custom_input="session"), 1)
        self.assertEqual(resolve_kimi_cache_expired_option(LABELS, custom_input="ask me"), 3)
        for kwargs in (
            {},
            {"option_index": 9},
            {"option_index": 0},
            {"option_index": "banana"},
            {"decision": "approve"},
            {"decision": "banana"},
            {"decision": "3", "custom_input": "compact"},
            {"custom_input": "a"},
            {"custom_input": "   "},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    resolve_kimi_cache_expired_option(LABELS, **kwargs)


class KimiCacheExpiredCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # System temp dir (not the worktree): a finished run leaves zero scratch files behind.
        self.temp = tempfile.TemporaryDirectory(prefix="kimi-cache-expired-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        data = self.root / "data"
        data.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        profiles = data / "agent_profiles.json"
        profiles.write_text(
            json.dumps({"approval_reviewer": {"enabled": True},
                        "concurrency": {"engines": {"kimi": 1}}}),
            encoding="utf-8",
        )
        with patch.object(HubSessionManager, "_initial_discovery", lambda hub: hub._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=data)
        self.fake = self.hub.core = FakeTerminal()
        self.hub.review_host.key_guards = {}
        await self.hub.start()
        self.addAsyncCleanup(self.hub.archive_all_sessions_on_shutdown)
        self.screen = {}
        self.sess = self.make_session()

    def make_session(self, sid="kimi-cache-test"):
        sess = AgentSession(sid, "kimi", "kimi", "tui", "Test", str(self.work), "unused", [],
                            core=self.fake)
        sess.engine = "kimi"
        sess.status = "running"
        sess.turn_open = True
        sess.profile_snapshot = {"approval_reviewer": {"enabled": True}, "approval_mode": "ask"}
        sess._loop = asyncio.get_running_loop()
        sess.read_screen = lambda **_: ScreenRead(self.screen.get(sid, ""), 0, 0, 120, 36, 0)
        if sid not in self.hub.sessions:
            self.fake.spawn(sid, ["fixture"])
        self.hub.sessions[sid] = sess
        self.hub._on_core_tick()
        return sess

    def inputs(self, sess=None):
        return list(self.fake.inputs_of((sess or self.sess).session_id))

    async def register(self, screen=None, *, transcript_bound=False):
        self.screen[self.sess.session_id] = screen if screen is not None else CAPTURED_SCREEN
        if transcript_bound:
            wire = self.root / "kimi-wire.jsonl"
            wire.write_text(json.dumps({"type": "metadata", "session": "s"}) + "\n", encoding="utf-8")
            self.sess.transcript_path = wire
        inter = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertIsNotNone(inter)
        return inter

    async def respond_and_collect(self, **kwargs):
        before = len(self.inputs())
        result = await self.hub.respond_to_interaction(self.sess.session_id, **kwargs)
        await asyncio.sleep(0.45)
        return result, self.inputs()[before:]


class DetectionTests(KimiCacheExpiredCase):
    async def test_detects_modal_even_with_transcript_path_bound(self):
        inter = await self.register(transcript_bound=True)
        self.assertEqual(inter["kind"], "question")
        self.assertEqual(inter["title"], "Kimi Cache Expired")
        self.assertEqual(inter["source"], "kimi_tui_screen_detector")
        self.assertEqual(inter["options"], LABELS)
        self.assertEqual(inter["waiting_on"], "parent")
        self.assertEqual(self.sess.status, "waiting_parent")
        meta = inter["metadata"]
        self.assertEqual(meta["kimi_prompt"], "cache_expired")
        self.assertEqual(meta["selected_index"], 0)
        self.assertEqual(meta["raw_options_count"], 4)
        self.assertFalse(meta["custom_allowed"])
        parsed = parse_kimi_cache_expired_prompt(CAPTURED_SCREEN)
        self.assertEqual(meta["prompt_signature"], parsed["signature"])
        self.assertEqual(meta["tui_signature"], f"kimi_cache_expired:{parsed['signature']}")
        self.assertIn(meta["tui_signature"], self.sess._seen_tui_prompt_signatures)
        # Not routed through the approval reviewer.
        self.assertNotIn("review_id", meta)
        self.assertNotIn("review_version", inter)
        # The parent-facing view strips metadata.selected_index.
        view = parent_interaction_view(inter)
        self.assertNotIn("selected_index", view["metadata"])
        self.assertEqual(view["options"], LABELS)
        self.assertEqual(view["kind"], "question")
        # No key was written by detection alone.
        self.assertEqual(self.inputs(), [])

    async def test_prompt_text_lists_options_and_new_session_warning(self):
        inter = await self.register()
        prompt = inter["prompt"]
        self.assertIn("This session has been idle for 42m and is ~297k tokens.", prompt)
        self.assertIn("Cache expired — the next message re-sends the entire history at full price.", prompt)
        self.assertIn("[1] Compact and continue — one-time compact cost · cheapest way to keep this topic", prompt)
        self.assertIn("[2] Start a new session — zero context cost · best for a new task", prompt)
        self.assertIn("[3] Continue as-is — full history kept · highest cost per turn", prompt)
        self.assertIn("[4] Don't ask me again", prompt)
        self.assertIn("Start a new session", prompt)
        self.assertIn("clears the session context", prompt)
        self.assertIn("re-sending the pending message", prompt)

    async def test_deduplicates_while_the_modal_stays_on_screen(self):
        first = await self.register()
        second = await self.hub.poll_tui_screen_interactions_once(self.sess)
        third = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertIs(second, first)
        self.assertIs(third, first)
        self.assertEqual(first["request_id"], third["request_id"])
        self.assertEqual(len([i for i in self.hub.pending_questions.values()
                              if i.get("request_id") == first["request_id"]]), 1)
        asks = [e for e in self.hub.get_worker_events(self.sess.session_id, 0)
                if e.get("type") == "question"]
        self.assertEqual(len(asks), 1)

    async def test_modal_gone_externally_clears_stale_question_and_allows_redetection(self):
        first = await self.register()
        # The modal vanished from the live screen (answered in the terminal or Esc). The first
        # absent poll only starts the grace; after the grace the stale question is cleared.
        self.screen[self.sess.session_id] = "Kimi CLI ready\n❯ "
        self.sess._kimi_cache_absent_since = time.monotonic() - 5.0
        self.assertIsNone(await self.hub.poll_tui_screen_interactions_once(self.sess))
        self.assertIsNone(self.sess.pending_interaction)
        self.assertNotIn(first["metadata"]["tui_signature"], self.sess._seen_tui_prompt_signatures)
        # The same cache-expired popup later in the same long-lived session is detected again.
        self.sess._prompt_quiet_until = 0.0
        self.screen[self.sess.session_id] = modal_screen(0)
        again = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertIsNotNone(again)
        self.assertNotEqual(again["request_id"], first["request_id"])
        self.assertEqual(again["metadata"]["kimi_prompt"], "cache_expired")

    async def test_short_flicker_does_not_clear_the_registered_modal(self):
        first = await self.register()
        self.screen[self.sess.session_id] = "Kimi CLI redrawing\n❯ "
        self.assertIs(await self.hub.poll_tui_screen_interactions_once(self.sess), first)
        self.assertIsNotNone(self.sess.pending_interaction)
        self.assertIn(first["metadata"]["tui_signature"], self.sess._seen_tui_prompt_signatures)

    async def test_cursor_mirrored_into_metadata_while_pending(self):
        first = await self.register()
        self.screen[self.sess.session_id] = modal_screen(2)
        again = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertIs(again, first)
        self.assertEqual(first["metadata"]["selected_index"], 2)


class ResponseTests(KimiCacheExpiredCase):
    async def test_option_1_at_cursor_0_sends_enter_only(self):
        await self.register()
        result, keys = await self.respond_and_collect(option_index=1)
        self.assertEqual(keys, ["\r"])
        self.assertFalse(any(k in ("1", "2", "3", "4") for k in keys))
        self.assertTrue(result["delivered"])
        self.assertEqual(result["response_state"], "sent")
        self.assertEqual(result["chosen_option_index"], 1)
        self.assertEqual(result["chosen_label"], "Compact and continue")
        self.assertEqual(result["interaction_kind"], "question")
        self.assertNotIn("Start a new session", " ".join(result["notes"]))
        self.assertIsNone(self.sess.pending_interaction)
        self.assertEqual(self.sess.status, "running")

    async def test_option_3_at_cursor_0_sends_two_downs_then_enter(self):
        await self.register()
        result, keys = await self.respond_and_collect(option_index=3)
        self.assertEqual(keys, ["\x1b[B", "\x1b[B", "\r"])
        self.assertEqual(result["chosen_option_index"], 3)
        self.assertEqual(result["chosen_label"], "Continue as-is")
        self.assertIn("2xDown (0->2)", result["action_trace"])

    async def test_option_1_when_live_cursor_is_at_2_sends_two_ups_then_enter(self):
        await self.register()
        # The cursor moved on the live screen after registration.
        self.screen[self.sess.session_id] = modal_screen(2)
        result, keys = await self.respond_and_collect(option_index=1)
        self.assertEqual(keys, ["\x1b[A", "\x1b[A", "\r"])
        self.assertEqual(result["chosen_option_index"], 1)
        self.assertEqual(result["chosen_label"], "Compact and continue")
        self.assertIn("2xUp (2->0)", result["action_trace"])

    async def test_option_2_start_new_session_sends_down_and_warns(self):
        await self.register()
        result, keys = await self.respond_and_collect(option_index=2)
        self.assertEqual(keys, ["\x1b[B", "\r"])
        self.assertEqual(result["chosen_option_index"], 2)
        self.assertEqual(result["chosen_label"], "Start a new session")
        notes = " ".join(result["notes"])
        self.assertIn("Start a new session", notes)
        self.assertIn("重新发送", notes)
        self.assertIn("新会话", notes)

    async def test_label_and_text_matching_resolves_cleanly(self):
        await self.register()
        result, keys = await self.respond_and_collect(decision="Continue as-is")
        self.assertEqual(keys, ["\x1b[B", "\x1b[B", "\r"])
        self.assertEqual(result["chosen_option_index"], 3)
        self.assertEqual(result["chosen_label"], "Continue as-is")

        # Fresh registration on the same session: custom_input shorthand.
        self.sess._prompt_quiet_until = 0.0
        self.screen[self.sess.session_id] = modal_screen(0)
        again = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertIsNotNone(again)
        result, keys = await self.respond_and_collect(custom_input="continue")
        self.assertEqual(keys, ["\x1b[B", "\x1b[B", "\r"])
        self.assertEqual(result["chosen_option_index"], 3)
        self.assertEqual(result["chosen_label"], "Continue as-is")

    async def test_custom_input_shorthand_compact(self):
        await self.register()
        result, keys = await self.respond_and_collect(custom_input="compact")
        self.assertEqual(keys, ["\r"])
        self.assertEqual(result["chosen_option_index"], 1)
        self.assertEqual(result["chosen_label"], "Compact and continue")

    async def test_invalid_answers_raise_and_write_zero_keys(self):
        inter = await self.register()
        for kwargs in (
            {"option_index": 9},
            {"decision": "banana"},
            {"custom_input": "banana"},
            {"decision": "approve"},
            {"decision": "3", "custom_input": "compact"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    await self.hub.respond_to_interaction(self.sess.session_id, **kwargs)
                self.assertEqual(self.inputs(), [])
                self.assertIs(self.sess.pending_interaction, inter)
        sig = inter["metadata"]["tui_signature"]
        self.assertIn(sig, self.sess._seen_tui_prompt_signatures)

    async def test_answering_clears_signature_for_a_later_popup(self):
        first = await self.register()
        sig = first["metadata"]["tui_signature"]
        result, keys = await self.respond_and_collect(option_index=1)
        self.assertEqual(keys, ["\r"])
        self.assertTrue(result["delivered"])
        self.assertNotIn(sig, self.sess._seen_tui_prompt_signatures)
        self.assertIsNone(self.sess.pending_interaction)
        # A later Cache expired popup in the same long-lived session is detected again.
        self.sess._prompt_quiet_until = 0.0
        self.screen[self.sess.session_id] = modal_screen(0)
        again = await self.hub.poll_tui_screen_interactions_once(self.sess)
        self.assertIsNotNone(again)
        self.assertEqual(again["kind"], "question")
        self.assertNotEqual(again["request_id"], first["request_id"])
        self.assertEqual(again["metadata"]["kimi_prompt"], "cache_expired")

    async def test_deliver_parent_message_text_routes_through_arrow_selector(self):
        await self.register()
        delivered = await self.hub.deliver_parent_message(
            self.sess.session_id, "Continue as-is", request_id=self.sess.pending_interaction["request_id"],
        )
        await asyncio.sleep(0.45)
        self.assertTrue(delivered["delivered"])
        self.assertEqual(self.inputs(), ["\x1b[B", "\x1b[B", "\r"])
        self.assertIsNone(self.sess.pending_interaction)

    async def test_b4_dismissed_modal_aborts_clears_stale_interaction_and_writes_zero_keys(self):
        import sqlite3

        inter = await self.register()
        sig = inter["metadata"]["tui_signature"]
        qid = inter["request_id"]
        # Someone dismissed the modal directly in the terminal and began typing a draft.
        self.screen[self.sess.session_id] = "Kimi CLI ready\n❯ git commit -m 'wip"
        with self.assertRaisesRegex(ValueError, "已消失或已变化"):
            await self.hub.respond_to_interaction(self.sess.session_id, option_index=1)
        await asyncio.sleep(0.2)
        self.assertEqual(self.inputs(), [])
        self.assertIsNone(self.sess.pending_interaction)
        self.assertEqual(self.sess.status, "running")
        self.assertNotIn(sig, self.sess._seen_tui_prompt_signatures)
        self.assertNotIn(qid, getattr(self.sess, "_responded_request_ids", {}))
        with contextlib.closing(sqlite3.connect(self.hub.db.db_path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM hub_v2_answer_claims").fetchone(), (0,))

    async def test_b4_changed_modal_signature_aborts_and_writes_zero_keys(self):
        inter = await self.register()
        sig = inter["metadata"]["tui_signature"]
        # Replace screen with a different cache-expired header (different signature).
        changed = CAPTURED_SCREEN.replace(
            "Cache expired — the next message re-sends the entire history at full price.",
            "Cache expired — the next message re-sends history with extra cost.",
        )
        self.screen[self.sess.session_id] = changed
        with self.assertRaisesRegex(ValueError, "已消失或已变化"):
            await self.hub.respond_to_interaction(self.sess.session_id, option_index=1)
        await asyncio.sleep(0.2)
        self.assertEqual(self.inputs(), [])
        self.assertIsNone(self.sess.pending_interaction)
        self.assertNotIn(sig, self.sess._seen_tui_prompt_signatures)


class GuardTests(KimiCacheExpiredCase):
    async def test_wire_question_is_registered_separately_not_adopted_by_cache_expired(self):
        cache = await self.register()
        wire = self.root / "kimi-wire-question.jsonl"
        wire.write_text(
            json.dumps({"type": "interaction.request", "id": "wire-q-1", "kind": "question",
                        "request": {"questions": [{"header": "Kimi Question", "question": "Pick one",
                                                   "options": [{"label": "A"}, {"label": "B"}]}]}}) + "\n",
            encoding="utf-8",
        )
        self.sess.transcript_path = wire
        wire_inter = await self.hub.poll_tui_screen_interactions_once(self.sess)
        # The wire question is a different prompt: it gets its own registration and never adopts
        # (overwrites) the pure-TUI cache-expired interaction.
        self.assertIsNotNone(wire_inter)
        self.assertNotEqual(wire_inter["request_id"], cache["request_id"])
        self.assertNotIn("kimi_prompt", wire_inter["metadata"])
        self.assertEqual(wire_inter["metadata"]["wire_id"], "wire-q-1")
        self.assertEqual(wire_inter["title"], "Kimi Question")
        self.assertEqual(wire_inter["options"], ["A", "B", "Other (custom text input)"])
        self.assertNotIn("(adopted", wire_inter["source"])

    async def test_blocking_dialog_detects_cache_expired_modal(self):
        self.assertTrue(HubSessionManager._tui_blocking_dialog(CAPTURED_SCREEN, self.sess)
                        == "kimi_cache_expired_modal")
        self.assertFalse(HubSessionManager._tui_blocking_dialog("Kimi CLI ready\n❯ ", self.sess))

    async def test_submit_refuses_to_type_into_an_open_cache_expired_modal(self):
        """An open modal owns the keyboard: no text is typed and no Enter picks a row."""
        await self.register()
        result = await self.hub._submit_text_to_tui(self.sess, "hello there", "\r")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "blocked_by_dialog")
        self.assertEqual(result["dialog"], "kimi_cache_expired_modal")
        self.assertEqual(self.inputs(), [])


if __name__ == "__main__":
    unittest.main()