"""AGY CLI pure-TUI quota-limit modal & banner detection, step-1 wakeup, Esc dismissal, and model-scoped cooldowns.

Live primary captures: agy-53db93ce / agy-6149f1c1 / agy-82414522 (AGY CLI 1.6.4 running
claude-opus-5-5-high). AGY writes only step-0 USER_INPUT to transcript.jsonl (no ERROR_MESSAGE row)
and opens an interactive bottom modal (`Add AI credits` / `Switch model` / `Not now`).
"""
import asyncio
import datetime
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from engine_errors import classify_engine_error
from fake_terminal_core import FakeTerminal
from session_manager import (
    AgentSession,
    HubSessionManager,
    ScreenRead,
    TuiWriterQueue,
    _parse_agy_quota_reset_ts,
    parse_agy_quota_limit_banner,
    parse_agy_quota_limit_prompt,
)
from test_engine_accounts import ready
from transcript_summarizer import AGYTranscriptSummarizer

CAPTURED_SCREEN_53DB = """      ▄▀▀▄        Antigravity CLI 1.6.4
     ▀▀▀▀▀▀       user@example.com (Google AI Ultra)
    ▀▀▀▀▀▀▀▀      Claude Opus 5.5 (High)
   ▄▀▀    ▀▀▄     D:/work/sample-project
  ▄▀▀      ▀▀▄

────────────────────────────────────────────────────────────
> [agent-hub] You are a leaf worker: do this task yourself and never spawn subagents. Do not call spawn_subagent or
  spawn_subagents, and do not hand any part of the task to another agent.

  Read the full brief first: D:\\hub\\data\\briefs\\agy-53db93ce.md

  [Hub Session: session_id=agy-53db93ce]

⚠ You've reached your Google AI Ultra quota limit. Resets 7:33 PM.
You are subscribed to the best Google AI plan.
Add AI credits:
https://antigravity.google/g1-credits?utm_source=antigravity&utm_medium=web&utm_campaign=
argon_insufficient_credits_add_credits&email=user%40example.com
Error ID: e7006207-6a14-4248-9acb-ead6d2c1ed27-1

─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)
─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
Antigravity CLI  quota limit reached
Quota limit reached  (Google AI Ultra)
You are subscribed to the best Google AI plan.

> Add AI credits
  Purchase top-up credits in your browser
  Switch model
  Continue with another available model (/model)
  Not now
  Wait until quota resets 7:33 PM

Keyboard: ↑/↓ Navigate  enter Select  esc Close

                                                                                                auto · Claude Opus 5.5 · high"""

CAPTURED_SCREEN_6149 = (
    CAPTURED_SCREEN_53DB
    .replace("agy-53db93ce", "agy-6149f1c1")
    .replace("e7006207-6a14-4248-9acb-ead6d2c1ed27-1", "9a2210f4-31b0-4c91-81e5-1109ab442f01-1")
    .replace("7:33 PM", "8:15 PM")
)

BANNER_ONLY_AFTER_ESC = """────────────────────────────────────────────────────────────
> [agent-hub] You are a leaf worker: read the brief.

⚠ You've reached your Google AI Ultra quota limit. Resets 7:33 PM.
You are subscribed to the best Google AI plan.
Add AI credits:
https://antigravity.google/g1-credits?utm_source=antigravity&utm_medium=web&utm_campaign=
argon_insufficient_credits_add_credits&email=user%40example.com
Error ID: e7006207-6a14-4248-9acb-ead6d2c1ed27-1

─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)
─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
                                                                                                auto · Claude Opus 5.5 · high"""


def build_modal_screen(
    *,
    plan="Google AI Ultra",
    reset="7:33 PM",
    selected=0,
    marker=">",
    options=None,
    include_warning=True,
    error_id="err-1234-1",
    include_title=True,
    include_footer=True,
    include_status=True,
):
    opts = options or [
        ("Add AI credits", "Purchase top-up credits in your browser"),
        ("Switch model", "Continue with another available model (/model)"),
        ("Not now", f"Wait until quota resets {reset}" if reset else "Wait until quota resets"),
    ]
    lines = []
    if include_warning:
        plan_part = f"{plan} " if plan else ""
        reset_part = f" Resets {reset}." if reset else ""
        lines.extend([
            f"⚠ You've reached your {plan_part}quota limit.{reset_part}",
            "You are subscribed to the best Google AI plan.",
            "Add AI credits:",
            "https://antigravity.google/g1-credits?utm_source=antigravity",
        ])
        if error_id:
            lines.append(f"Error ID: {error_id}")
        lines.append("")
    lines.extend([
        "─" * 80,
        "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
        "─" * 80,
    ])
    if include_title:
        lines.append("Antigravity CLI  quota limit reached")
    lines.append(f"Quota limit reached  ({plan})" if plan else "Quota limit reached")
    lines.append("You are subscribed to the best Google AI plan.")
    lines.append("")
    for idx, (label, desc) in enumerate(opts):
        prefix = f"{marker} " if (marker and idx == selected) else "  "
        lines.append(prefix + label)
        if desc:
            lines.append("  " + desc)
    lines.append("")
    if include_footer:
        lines.append("Keyboard: ↑/↓ Navigate  enter Select  esc Close")
    if include_status:
        lines.append("")
        lines.append(" " * 50 + "auto · Claude Opus 5.5 · high")
    return "\n".join(lines)


class ParserTests(unittest.TestCase):
    def test_parses_exact_captured_screens(self):
        parsed = parse_agy_quota_limit_prompt(CAPTURED_SCREEN_53DB)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["mode"], "modal")
        self.assertEqual(parsed["plan"], "Google AI Ultra")
        self.assertEqual(parsed["reset_text"], "7:33 PM")
        self.assertEqual(parsed["error_id"], "e7006207-6a14-4248-9acb-ead6d2c1ed27-1")
        self.assertEqual(parsed["options"], ["Add AI credits", "Switch model", "Not now"])
        self.assertEqual(
            parsed["option_descriptions"],
            [
                "Purchase top-up credits in your browser",
                "Continue with another available model (/model)",
                "Wait until quota resets 7:33 PM",
            ],
        )
        self.assertEqual(parsed["selected_index"], 0)
        self.assertTrue(parsed["has_esc_close"])
        self.assertIn("Google AI Ultra", parsed["message"])
        self.assertIn("Resets 7:33 PM", parsed["message"])
        self.assertIn("e7006207-6a14-4248-9acb-ead6d2c1ed27-1", parsed["message"])
        classified = classify_engine_error(parsed["message"])
        self.assertEqual((classified["kind"], classified["retryable"]), ("quota", False))

        # Second captured variant with ANSI escapes mixed in.
        ansi_screen = "\x1b[33m" + CAPTURED_SCREEN_6149.replace("Quota limit reached", "\x1b[1mQuota limit reached\x1b[0m")
        parsed2 = parse_agy_quota_limit_prompt(ansi_screen)
        self.assertIsNotNone(parsed2)
        self.assertEqual(parsed2["reset_text"], "8:15 PM")
        self.assertEqual(parsed2["error_id"], "9a2210f4-31b0-4c91-81e5-1109ab442f01-1")
        self.assertNotEqual(parsed2["warning_signature"], parsed["warning_signature"])

    def test_plan_option_cursor_and_reset_variations(self):
        # Cursor glyphs and positions change only selected_index, never signature.
        sigs = set()
        for marker in (">", "❯", "›", "▶"):
            for pos in range(3):
                with self.subTest(marker=marker, pos=pos):
                    p = parse_agy_quota_limit_prompt(build_modal_screen(selected=pos, marker=marker))
                    self.assertIsNotNone(p)
                    self.assertEqual(p["selected_index"], pos)
                    sigs.add(p["signature"])
        self.assertEqual(len(sigs), 1)

        # Stripped cursor defaults to 0.
        stripped = parse_agy_quota_limit_prompt(build_modal_screen(marker=""))
        self.assertIsNotNone(stripped)
        self.assertEqual(stripped["selected_index"], 0)

        # Different plan names and omitted plan.
        for plan in ("Google AI Pro", "Free", "Team", "Enterprise", None):
            with self.subTest(plan=plan):
                p = parse_agy_quota_limit_prompt(
                    build_modal_screen(
                        plan=plan,
                        reset="tomorrow at 9:00 AM",
                        options=[
                            ("Upgrade to Google AI Ultra", "Unlock higher quota limits"),
                            ("Switch model", "Continue with another available model (/model)"),
                            ("Not now", "Wait until quota resets tomorrow at 9:00 AM"),
                        ],
                    )
                )
                self.assertIsNotNone(p)
                self.assertEqual(p["plan"], plan)
                self.assertEqual(p["reset_text"], "tomorrow at 9:00 AM")
                self.assertEqual(p["options"][0], "Upgrade to Google AI Ultra")

        # Missing reset time & scrolled-off warning (modal only).
        modal_only = parse_agy_quota_limit_prompt(
            build_modal_screen(
                plan="Google AI Pro",
                reset=None,
                include_warning=False,
                include_title=False,
                include_status=False,
            )
        )
        self.assertIsNotNone(modal_only)
        self.assertEqual(modal_only["plan"], "Google AI Pro")
        self.assertIsNone(modal_only["reset_text"])
        self.assertIsNone(modal_only["error_id"])
        self.assertIn("quota limit reached (Google AI Pro)", modal_only["message"])

        # Modal only WITH reset time in the Not now description.
        modal_with_desc_reset = parse_agy_quota_limit_prompt(
            build_modal_screen(include_warning=False, reset="10:45 PM")
        )
        self.assertIsNotNone(modal_with_desc_reset)
        self.assertEqual(modal_with_desc_reset["reset_text"], "10:45 PM")
        self.assertIn("Resets 10:45 PM", modal_with_desc_reset["message"])
        self.assertTrue(modal_with_desc_reset["has_esc_close"])
        self.assertEqual(modal_with_desc_reset["model_hint"], "claude-opus-5-5")

        # NB1: when the keyboard footer is absent, has_esc_close must truthfully be False.
        no_footer = parse_agy_quota_limit_prompt(build_modal_screen(include_footer=False))
        self.assertIsNotNone(no_footer)
        self.assertFalse(no_footer["has_esc_close"])

    def test_non_auto_mode_placeholders_and_tall_wrapped_modal_scan_window(self):
        # NB3: non-Auto mode AGY placeholders work for both modal warning extraction and banner-only.
        for placeholder in (
            "Plan mode: read-only planning (shift+tab to cycle)",
            "Ask mode: confirm edits before applying",
            "Review mode: inspect changes (shift+tab to cycle)",
            "Default mode: standard approvals",
        ):
            with self.subTest(placeholder=placeholder):
                modal_scr = CAPTURED_SCREEN_53DB.replace(
                    "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
                    placeholder,
                )
                parsed_modal = parse_agy_quota_limit_prompt(modal_scr)
                self.assertIsNotNone(parsed_modal)
                self.assertEqual(parsed_modal["error_id"], "e7006207-6a14-4248-9acb-ead6d2c1ed27-1")
                banner_scr = BANNER_ONLY_AFTER_ESC.replace(
                    "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
                    placeholder,
                )
                parsed_banner = parse_agy_quota_limit_banner(banner_scr)
                self.assertIsNotNone(parsed_banner)
                self.assertEqual(parsed_banner["error_id"], "e7006207-6a14-4248-9acb-ead6d2c1ed27-1")

        # Tall narrow modal exceeding 28 lines still finds the Keyboard footer within 36 lines.
        tall_modal = "\n".join([
            "────────────────────────",
            "Antigravity CLI",
            "quota limit reached",
            "Quota limit reached",
            "(Google AI Ultra)",
            "You are subscribed to",
            "the best Google AI plan.",
            "",
            "> Add AI credits",
            "  Purchase top-up",
            "  credits directly in",
            "  your browser for",
            "  additional usage",
            "  across models",
            "  Switch model",
            "  Continue working with",
            "  another available",
            "  model right now",
            "  using /model",
            "  Manage billing",
            "  Review your active",
            "  subscription and",
            "  usage quotas online",
            "  Not now",
            "  Wait until your",
            "  quota resets at",
            "  7:33 PM today",
            "",
            "Keyboard: ↑/↓ Navigate",
            "enter Select  esc Close",
            "",
            "auto · Claude Opus 5.5 · high",
        ])
        parsed_tall = parse_agy_quota_limit_prompt(tall_modal)
        self.assertIsNotNone(parsed_tall)
        self.assertTrue(parsed_tall["has_esc_close"])
        self.assertEqual(parsed_tall["reset_text"], "7:33 PM today")
        self.assertEqual(parsed_tall["options"], ["Add AI credits", "Switch model", "Manage billing", "Not now"])

    def test_narrow_wrapped_modal_and_status_bar_parse(self):
        narrow = """──────────────────────────────
> Auto mode: edits & safe
  commands auto-approved
──────────────────────────────
Antigravity CLI
quota limit reached
Quota limit reached
(Google AI Ultra)
You are subscribed to the best
Google AI plan.

> Add AI credits
  Purchase top-up credits in
  your browser
  Switch model
  Continue with another
  available model (/model)
  Not now
  Wait until quota resets
  7:33 PM

Keyboard: ↑/↓ Navigate
enter Select  esc Close

   auto · Claude Opus 5.5 ·
   high"""
        parsed = parse_agy_quota_limit_prompt(narrow)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["plan"], "Google AI Ultra")
        self.assertEqual(parsed["reset_text"], "7:33 PM")
        self.assertEqual(parsed["options"], ["Add AI credits", "Switch model", "Not now"])
        self.assertEqual(parsed["selected_index"], 0)

    def test_false_positives_in_code_diffs_pytest_and_scrollback_are_rejected(self):
        idle_composer = (
            "\n────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "                                        auto · Gemini 4 Neon · high"
        )
        negatives = (
            # Working on mcp-agent-hub itself: triple-quoted fixture string in a Python file.
            CAPTURED_SCREEN_53DB + '"""',
            # Quoted modal followed by Python code lines.
            CAPTURED_SCREEN_53DB + "\nassert parse_agy_quota_limit_prompt(screen) is not None\n",
            # Pytest failure output quoting the modal.
            CAPTURED_SCREEN_53DB + "\nE       AssertionError: None is not None\nFAILED test_agy_quota_limit.py\n",
            # Quoted modal in scrollback ABOVE AGY's real live composer.
            CAPTURED_SCREEN_53DB + idle_composer,
            # Git diff lines.
            "+Antigravity CLI  quota limit reached\n+Quota limit reached (Google AI Ultra)\n+> Add AI credits\n",
            # Assistant prose discussing the bug.
            "We need to detect `Antigravity CLI quota limit reached` and `Quota limit reached (Google AI Ultra)`.\n"
            "Options are Add AI credits, Switch model, and Not now." + idle_composer,
            # Header only without options.
            "Antigravity CLI  quota limit reached\nQuota limit reached (Google AI Ultra)\n",
            # Empty / blank screens.
            "",
            "   \n\t\n",
        )
        for screen in negatives:
            with self.subTest(tail=screen[-90:]):
                self.assertIsNone(parse_agy_quota_limit_prompt(screen))

    def test_quoted_modal_in_scrollback_above_real_live_modal_parses_live_modal(self):
        combined = (
            build_modal_screen(plan="Free", reset="1:00 PM", selected=0, include_status=False)
            + "\nEarlier in the conversation we read that test fixture.\n\n"
            + build_modal_screen(plan="Google AI Ultra", reset="7:33 PM", selected=2, error_id="live-err-9")
        )
        parsed = parse_agy_quota_limit_prompt(combined)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["plan"], "Google AI Ultra")
        self.assertEqual(parsed["reset_text"], "7:33 PM")
        self.assertEqual(parsed["selected_index"], 2)
        self.assertEqual(parsed["error_id"], "live-err-9")

    def test_banner_only_parser_and_false_positive_guards(self):
        banner = parse_agy_quota_limit_banner(BANNER_ONLY_AFTER_ESC)
        self.assertIsNotNone(banner)
        self.assertEqual(banner["mode"], "banner")
        self.assertEqual(banner["plan"], "Google AI Ultra")
        self.assertEqual(banner["reset_text"], "7:33 PM")
        self.assertEqual(banner["error_id"], "e7006207-6a14-4248-9acb-ead6d2c1ed27-1")
        self.assertEqual(banner["warning_signature"], "error_id:e7006207-6a14-4248-9acb-ead6d2c1ed27-1")

        # Modal screen is owned by the modal parser, not banner-only.
        self.assertIsNone(parse_agy_quota_limit_banner(CAPTURED_SCREEN_53DB))

        # Busy AGY screen must not match banner-only.
        busy_screen = BANNER_ONLY_AFTER_ESC.replace(
            "auto · Claude Opus 5.5 · high", "⣷ Generating...\nauto · Claude Opus 5.5 · high"
        )
        self.assertIsNone(parse_agy_quota_limit_banner(busy_screen))

        # Indented warning inside tool output or code must not match.
        indented = "\n".join(
            ("  " + ln if ln.startswith(("⚠", "You are", "Add AI", "https://", "argon_", "Error ID:")) else ln)
            for ln in BANNER_ONLY_AFTER_ESC.splitlines()
        )
        self.assertIsNone(parse_agy_quota_limit_banner(indented))

        # Prose / assistant reply after warning before composer must not match.
        with_prose = BANNER_ONLY_AFTER_ESC.replace(
            "Error ID: e7006207-6a14-4248-9acb-ead6d2c1ed27-1",
            "Error ID: e7006207-6a14-4248-9acb-ead6d2c1ed27-1\n\nI verified the test fixture above.",
        )
        self.assertIsNone(parse_agy_quota_limit_banner(with_prose))

        # User draft in composer means not idle.
        with_draft = BANNER_ONLY_AFTER_ESC.replace(
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
            "> /model gemini-4-neon",
        )
        self.assertIsNone(parse_agy_quota_limit_banner(with_draft))

    def test_reset_timestamp_parsing(self):
        base = datetime.datetime(2026, 12, 25, 18, 14, 0).timestamp()
        ts_today = _parse_agy_quota_reset_ts("7:33 PM", now=base)
        self.assertEqual(ts_today, datetime.datetime(2026, 12, 25, 19, 33, 0).timestamp())

        # Clock time well in the past today rolls to tomorrow (e.g. 23:30 -> resets 1:00 AM).
        late = datetime.datetime(2026, 12, 25, 23, 30, 0).timestamp()
        ts_roll = _parse_agy_quota_reset_ts("1:00 AM", now=late)
        self.assertEqual(ts_roll, datetime.datetime(2026, 12, 26, 1, 0, 0).timestamp())

        # Clock time that just passed (<= 5m ago) returns None instead of jumping +24h.
        just_past = datetime.datetime(2026, 12, 25, 19, 35, 0).timestamp()
        self.assertIsNone(_parse_agy_quota_reset_ts("7:33 PM", now=just_past))

        # Explicit tomorrow and relative durations.
        self.assertEqual(
            _parse_agy_quota_reset_ts("tomorrow at 9:00 AM", now=base),
            datetime.datetime(2026, 12, 26, 9, 0, 0).timestamp(),
        )
        self.assertEqual(_parse_agy_quota_reset_ts("in 2h 15m", now=base), base + 2 * 3600 + 15 * 60)
        self.assertEqual(
            _parse_agy_quota_reset_ts("Dec 26, 7:33 PM", now=base),
            datetime.datetime(2026, 12, 26, 19, 33, 0).timestamp(),
        )
        for bad in ("", None, "soon", "25:99", "in 0m"):
            self.assertIsNone(_parse_agy_quota_reset_ts(bad, now=base))


class ScreenGuardsAndSummarizerTests(unittest.TestCase):
    def test_composer_and_blocking_dialog_treat_quota_modal_as_modal_not_input_line(self):
        fake_sess = type("S", (), {"engine": "agy", "pending_interaction": None})()
        self.assertEqual(
            HubSessionManager._tui_blocking_dialog(CAPTURED_SCREEN_53DB, fake_sess),
            "agy_quota_limit_modal",
        )
        # Must NOT misread `> Add AI credits` as composer input_line.
        self.assertIsNone(HubSessionManager._tui_input_line(CAPTURED_SCREEN_53DB, "agy"))
        self.assertEqual(HubSessionManager._tui_ready(CAPTURED_SCREEN_53DB, "agy")[0], False)

        # Once Esc closes the modal, the composer is readable and unblocked again.
        self.assertEqual(HubSessionManager._tui_blocking_dialog(BANNER_ONLY_AFTER_ESC, fake_sess), "")
        self.assertEqual(
            HubSessionManager._tui_input_line(BANNER_ONLY_AFTER_ESC, "agy"),
            "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
        )

    def test_agy_summarizer_never_misreads_quota_modal_as_conclusion_or_step_1(self):
        with tempfile.TemporaryDirectory(prefix="agy-quota-sum-") as tmp:
            transcript = Path(tmp) / "transcript.jsonl"
            transcript.write_text(
                json.dumps({
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "content": "<USER_REQUEST>Read the brief</USER_REQUEST>",
                }) + "\n",
                encoding="utf-8",
            )
            summary = AGYTranscriptSummarizer().summarize(
                transcript_path=transcript,
                session_meta={"status": "running", "step_count": 0, "engine": "agy", "last_task": "Read brief"},
                db_tools=[],
                db_messages=[],
                raw_screen_fallback=CAPTURED_SCREEN_53DB,
            )
            self.assertIsNone(summary["latest_conclusion"])
            self.assertEqual(summary["step_count"], 0)

            # NB6: when final_response is already populated with engine_error, preserve it even
            # while raw_screen_fallback still shows the quota modal.
            err_summary = "agy turn ended on an engine error (quota): You've reached your Google AI Ultra quota limit."
            summary_err = AGYTranscriptSummarizer().summarize(
                transcript_path=transcript,
                session_meta={
                    "status": "completed",
                    "step_count": 1,
                    "engine": "agy",
                    "last_task": "Read brief",
                    "final_response": err_summary,
                    "final_response_source": "engine_error",
                },
                db_tools=[],
                db_messages=[],
                raw_screen_fallback=CAPTURED_SCREEN_53DB,
            )
            self.assertEqual(summary_err["latest_conclusion"], err_summary)

            # NB6: a clean terminal_turn_snapshot final_response is also preserved instead of dropped.
            summary_snap = AGYTranscriptSummarizer().summarize(
                transcript_path=transcript,
                session_meta={
                    "status": "completed",
                    "step_count": 1,
                    "engine": "agy",
                    "last_task": "Read brief",
                    "final_response": "Prior clean answer",
                    "final_response_source": "terminal_turn_snapshot",
                },
                db_tools=[],
                db_messages=[],
                raw_screen_fallback=CAPTURED_SCREEN_53DB,
            )
            self.assertEqual(summary_snap["latest_conclusion"], "Prior clean answer")

    def test_tui_writer_queue_has_waiters_after_public_api(self):
        # NB2: public waiter-inspection method on TuiWriterQueue (no private _open coupling).
        q = TuiWriterQueue()
        c1 = q.claim("dismiss")
        self.assertFalse(q.has_waiters_after(c1))
        self.assertFalse(q.has_waiters_after())
        c2 = q.claim("parent_message")
        self.assertTrue(q.has_waiters_after(c1))
        self.assertFalse(q.has_waiters_after(c2))
        self.assertTrue(q.has_waiters_after())
        c1.release()
        self.assertFalse(q.has_waiters_after(c2))
        c2.release()


class AgyQuotaHubCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agy-quota-limit-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        self.profiles = self.data / "agent_profiles.json"
        self.profiles.write_text(json.dumps({"profiles": {}}), encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda hub: hub._discovery_ready.set()):
            self.hub = HubSessionManager(self.profiles, base_dir=Path(__file__).parent, data_dir=self.data)
        self.fake = self.hub.core = FakeTerminal()
        await self.hub.start()
        self.addAsyncCleanup(self.hub.archive_all_sessions_on_shutdown)

    def make_agy_session(
        self,
        sid="agy-53db93ce",
        *,
        status="running",
        model="claude-opus-5-5-high",
        account_id="",
        with_user_input_only=True,
    ):
        sess = AgentSession(
            sid, "agy", "Antigravity CLI", "tui", "AGY Quota Test", str(self.work), "unused", [],
            core=self.fake,
        )
        sess.engine = "agy"
        sess.status = status
        sess.turn_open = True
        sess.step_count = 0
        sess.effective_model = model
        sess.profile_snapshot = {"engine": "agy", "model": model, "account_id": account_id}
        sess.current_activity = "Running initial task: Read the full brief"
        sess._loop = asyncio.get_running_loop()
        self.fake.spawn(sid, ["fixture"], cols=130, rows=40)
        self.hub.sessions[sid] = sess
        self.hub._on_core_tick()
        if with_user_input_only:
            brain = self.root / f"brain-{sid}" / ".system_generated" / "logs"
            brain.mkdir(parents=True, exist_ok=True)
            tpath = brain / "transcript.jsonl"
            tpath.write_text(
                json.dumps({
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-25T09:17:16Z",
                    "content": "<USER_REQUEST>Read the brief</USER_REQUEST>",
                }) + "\n",
                encoding="utf-8",
            )
            sess.transcript_path = tpath
        return sess

    async def until(self, predicate, timeout=4.0):
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(0.02)

    def events(self, sid, ev_type=None):
        return [
            e for e in self.hub.get_worker_events(session_id=sid, after_seq=0)
            if ev_type is None or e["type"] == ev_type
        ]


class Step1AndMultiTurnIntegrationTests(AgyQuotaHubCase):
    async def test_step1_zero_tool_call_modal_ends_turn_wakes_wait_inbox_and_dismisses_with_esc(self):
        sess = self.make_agy_session("agy-53db93ce", status="running", model="claude-opus-5-5-high")
        self.fake.session(sess.session_id).screen_text = CAPTURED_SCREEN_53DB
        handle = (await self.hub.wait_inbox.create([sess.session_id], {sess.session_id: sess.turn_id}))["wait_handle"]
        waiter = asyncio.create_task(self.hub.wait_inbox.wait(handle, timeout=5.0))
        await asyncio.sleep(0.03)

        inter = await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIsNone(inter)

        done = await asyncio.wait_for(waiter, timeout=2.0)
        self.assertEqual(done["state"], "done")
        self.assertEqual(len(done["results"]), 1)
        res = done["results"][0]
        self.assertEqual(res["outcome"], "error")
        self.assertEqual(res["error"]["kind"], "quota")
        self.assertFalse(res["error"]["retryable"])
        self.assertIn("Resets 7:33 PM", res["error"]["message"])
        self.assertIn("Google AI Ultra", res["error"]["message"])
        self.assertEqual(len(done["engine_errors"]), 1)
        self.assertEqual(done["engine_errors"][0]["session_id"], sess.session_id)
        self.assertEqual(done["engine_errors"][0]["kind"], "quota")
        self.assertFalse(done["engine_errors"][0]["retryable"])

        self.assertEqual(sess.status, "completed")
        self.assertFalse(sess.turn_open)
        self.assertTrue(sess.completion_reported)
        self.assertEqual(sess.last_turn_outcome, "error")
        self.assertEqual(sess.last_turn_error["kind"], "quota")
        self.assertFalse(sess.last_turn_error["retryable"])
        self.assertEqual(sess.final_response_source, "engine_error")
        self.assertTrue(sess.final_response.startswith("agy turn ended on an engine error (quota):"))
        self.assertIn("Resets 7:33 PM", sess.final_response)
        self.assertIsNone(sess.pending_interaction)

        # Non-blocking Esc dismissal ran and sent ONLY Esc, never Enter on `Add AI credits`.
        await self.until(lambda: len(self.fake.inputs_of(sess.session_id)) == 1)
        self.assertEqual(self.fake.inputs_of(sess.session_id), ["\x1b"])

        # Re-polling while the modal is still closing never double-ends or spams Esc.
        await self.hub.poll_tui_screen_interactions_once(sess)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.events(sess.session_id, "turn_completed")), 1)
        self.assertEqual(self.fake.inputs_of(sess.session_id), ["\x1b"])
        ev_data = self.events(sess.session_id, "turn_completed")[0]["data"]
        self.assertEqual(ev_data["source"], "agy_tui_quota_modal")
        self.assertEqual(ev_data["plan"], "Google AI Ultra")
        self.assertEqual(ev_data["reset_text"], "7:33 PM")

        # Parent status/trace view preserves the engine_error response and turn_outcome.
        view = await self.hub.get_subagent_status_and_trace(sess.session_id)
        self.assertEqual(view["final_response"], sess.final_response)
        self.assertEqual(view["final_response_source"], "engine_error")
        self.assertEqual(view["turn_outcome"], "error")
        self.assertEqual(view["turn_error"]["kind"], "quota")

    async def test_step1_starting_status_without_transcript_still_detects_and_wakes(self):
        sess = self.make_agy_session(
            "agy-starting-1", status="starting", with_user_input_only=False
        )
        self.assertIsNone(sess.transcript_path)
        self.fake.session(sess.session_id).screen_text = CAPTURED_SCREEN_6149
        handle = (await self.hub.wait_inbox.create([sess.session_id], {sess.session_id: sess.turn_id}))["wait_handle"]

        await self.hub.poll_tui_screen_interactions_once(sess)
        done = await self.hub.wait_inbox.wait(handle, timeout=1.0)
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["engine_errors"][0]["kind"], "quota")
        self.assertIn("8:15 PM", done["final_response"])
        self.assertEqual(sess.status, "completed")
        await self.until(lambda: self.fake.inputs_of(sess.session_id) == ["\x1b"])

    async def test_submit_refuses_to_type_into_open_quota_modal(self):
        sess = self.make_agy_session("agy-blocked-1")
        self.fake.session(sess.session_id).screen_text = CAPTURED_SCREEN_53DB
        result = await self.hub._submit_text_to_tui(sess, "please try again", "\r")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "blocked_by_dialog")
        self.assertEqual(result["dialog"], "agy_quota_limit_modal")
        self.assertEqual(self.fake.inputs_of(sess.session_id), [])

    async def test_pty_write_timeout_during_dismissal_never_blocks_turn_end_or_wakeup(self):
        # NB7: deterministic ordering barrier proving poll_tui_screen_interactions_once AND
        # wait_inbox.wait both return BEFORE a slow/blocking write_input ever unblocks.
        sess = self.make_agy_session("agy-timeout-pty")
        self.fake.session(sess.session_id).screen_text = CAPTURED_SCREEN_53DB
        handle = (await self.hub.wait_inbox.create([sess.session_id], {sess.session_id: sess.turn_id}))["wait_handle"]

        write_entered = threading.Event()
        release_write = threading.Event()
        written_payloads = []

        def blocking_write(text, *, during_cancel=False):
            written_payloads.append(text)
            write_entered.set()
            release_write.wait(timeout=3.0)
            return False

        sess.write_input = blocking_write
        try:
            await self.hub.poll_tui_screen_interactions_once(sess)
            # Both turn completion and parent wakeup already happened while write_input is still blocked.
            done = await self.hub.wait_inbox.wait(handle, timeout=1.0)
            self.assertEqual(done["state"], "done")
            self.assertEqual(done["engine_errors"][0]["kind"], "quota")
            self.assertEqual(sess.status, "completed")
            await self.until(lambda: write_entered.is_set(), timeout=2.0)
            self.assertEqual(written_payloads, ["\x1b"])
            self.assertFalse(release_write.is_set())
        finally:
            release_write.set()
        await self.until(lambda: not self.hub._tui_writer_queue(sess).busy(), timeout=2.0)

    async def test_b1_late_step0_user_input_after_esc_closes_modal_does_not_reopen_turn_or_wipe_wait_inbox(self):
        # B1 scenario 1: screen poll beats _watch_agy_transcript, ends Turn 1, Esc closes modal to
        # BANNER_ONLY_AFTER_ESC, then _watch_agy_transcript claims transcript.jsonl and reads step-0
        # USER_INPUT. Must NOT call begin_new_turn, wipe wait_inbox, or leave session stuck running.
        brain_root = self.root / "b1-brain-1"
        conv_dir = brain_root / "conv-step0-closed"
        tpath = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        tpath.parent.mkdir(parents=True)
        tpath.write_text(
            json.dumps({
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": "<USER_REQUEST>Read the brief</USER_REQUEST>",
            }) + "\n",
            encoding="utf-8",
        )
        sess = self.make_agy_session("agy-b1-closed", with_user_input_only=False)
        sess.resume_attach = True
        sess.attach_offset = 0
        sess.conversation_ref = {"brain_dir": str(conv_dir)}
        original_turn_id = sess.turn_id
        self.fake.session(sess.session_id).screen_text = CAPTURED_SCREEN_53DB

        orig_write = self.fake.write

        def close_modal_on_esc(sid, data):
            orig_write(sid, data)
            if sid == sess.session_id and data == "\x1b":
                self.fake.session(sid).screen_text = BANNER_ONLY_AFTER_ESC

        handle = (await self.hub.wait_inbox.create([sess.session_id], {sess.session_id: sess.turn_id}))["wait_handle"]
        with patch.object(self.fake, "write", side_effect=close_modal_on_esc):
            await self.hub.poll_tui_screen_interactions_once(sess)
            await self.until(lambda: self.fake.session(sess.session_id).screen_text == BANNER_ONLY_AFTER_ESC)

        # Now _watch_agy_transcript claims the file and reads step-0 USER_INPUT AFTER Turn 1 ended.
        watch_task = self.hub._schedule(self.hub._watch_agy_transcript(sess, brain_root))
        try:
            await self.until(lambda: sess.transcript_user_seq >= 1, timeout=3.0)
            with patch("session_manager.AGY_QUOTA_BANNER_STABLE_SEC", 0.05):
                for _ in range(3):
                    await self.hub.poll_tui_screen_interactions_once(sess)
                    await asyncio.sleep(0.04)
        finally:
            watch_task.cancel()
            await asyncio.gather(watch_task, return_exceptions=True)

        self.assertEqual(sess.status, "completed")
        self.assertEqual(sess.turn_id, original_turn_id)
        self.assertEqual(sess.last_turn_outcome, "error")
        self.assertEqual(sess.last_turn_error["kind"], "quota")
        self.assertEqual(len(self.events(sess.session_id, "turn_completed")), 1)
        done = await self.hub.wait_inbox.wait(handle, timeout=1.0)
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["engine_errors"][0]["kind"], "quota")

    async def test_b1_late_step0_user_input_while_modal_stays_open_never_double_ends_or_double_escs(self):
        # B1 scenario 2: modal stays open while _watch_agy_transcript reads step-0 USER_INPUT.
        brain_root = self.root / "b1-brain-2"
        conv_dir = brain_root / "conv-step0-open"
        tpath = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        tpath.parent.mkdir(parents=True)
        tpath.write_text(
            json.dumps({
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": "<USER_REQUEST>Read the brief</USER_REQUEST>",
            }) + "\n",
            encoding="utf-8",
        )
        sess = self.make_agy_session("agy-b1-open", with_user_input_only=False)
        sess.resume_attach = True
        sess.attach_offset = 0
        sess.conversation_ref = {"brain_dir": str(conv_dir)}
        original_turn_id = sess.turn_id
        self.fake.session(sess.session_id).screen_text = CAPTURED_SCREEN_53DB

        await self.hub.poll_tui_screen_interactions_once(sess)
        await self.until(lambda: self.fake.inputs_of(sess.session_id) == ["\x1b"])

        watch_task = self.hub._schedule(self.hub._watch_agy_transcript(sess, brain_root))
        try:
            await self.until(lambda: sess.transcript_user_seq >= 1, timeout=3.0)
            await self.hub.poll_tui_screen_interactions_once(sess)
            await asyncio.sleep(0.05)
        finally:
            watch_task.cancel()
            await asyncio.gather(watch_task, return_exceptions=True)

        self.assertEqual(sess.status, "completed")
        self.assertEqual(sess.turn_id, original_turn_id)
        self.assertEqual(len(self.events(sess.session_id, "turn_completed")), 1)
        self.assertEqual(self.fake.inputs_of(sess.session_id), ["\x1b"])

    async def test_b1_turn_n_late_user_input_and_genuine_human_console_turn(self):
        # B1 scenario 3: Turn 1 completes normally; Hub opens Turn 2 and ends it on quota BEFORE
        # _watch_agy_transcript reads Turn 2's USER_INPUT; then a genuine human console USER_INPUT
        # arrives later and MUST open Turn 3.
        brain_root = self.root / "b1-brain-3"
        conv_dir = brain_root / "conv-turn-n"
        tpath = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        tpath.parent.mkdir(parents=True)
        tpath.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>Turn 1</USER_REQUEST>"}) + "\n"
            + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "Turn 1 done", "tool_calls": "[]"}) + "\n",
            encoding="utf-8",
        )
        sess = self.make_agy_session("agy-b1-turn-n", with_user_input_only=False)
        sess.resume_attach = True
        sess.attach_offset = 0
        sess.conversation_ref = {"brain_dir": str(conv_dir)}

        # Turn 1 observed by watcher and completes cleanly.
        watch1 = self.hub._schedule(self.hub._watch_agy_transcript(sess, brain_root))
        try:
            await self.until(lambda: sess.status == "completed", timeout=3.0)
            self.assertEqual(sess.final_response, "Turn 1 done")
            end_of_turn1 = tpath.stat().st_size
        finally:
            watch1.cancel()
            await asyncio.gather(watch1, return_exceptions=True)

        # Hub starts Turn 2; Turn 2 writes USER_INPUT and hits quota modal; screen poll wins first.
        self.hub.begin_new_turn(sess, status="running")
        turn2_id = sess.turn_id
        handle2 = (await self.hub.wait_inbox.create([sess.session_id], {sess.session_id: turn2_id}))["wait_handle"]
        with tpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 2, "type": "USER_INPUT", "content": "<USER_REQUEST>Turn 2</USER_REQUEST>"}) + "\n")
        self.fake.session(sess.session_id).screen_text = CAPTURED_SCREEN_6149
        await self.hub.poll_tui_screen_interactions_once(sess)
        await self.until(lambda: self.fake.inputs_of(sess.session_id) == ["\x1b"])
        self.fake.session(sess.session_id).screen_text = BANNER_ONLY_AFTER_ESC

        # Watcher resumes from end_of_turn1 and reads Turn 2's late USER_INPUT -> must stay completed!
        sess.attach_offset = end_of_turn1
        watch2 = self.hub._schedule(self.hub._watch_agy_transcript(sess, brain_root))
        try:
            await self.until(lambda: sess.transcript_user_seq >= 2, timeout=3.0)
            await asyncio.sleep(0.08)
            self.assertEqual(sess.status, "completed")
            self.assertEqual(sess.turn_id, turn2_id)
            self.assertEqual(len(self.events(sess.session_id, "turn_completed")), 2)
            done2 = await self.hub.wait_inbox.wait(handle2, timeout=1.0)
            self.assertEqual(done2["state"], "done")
            self.assertEqual(done2["engine_errors"][0]["kind"], "quota")

            # Now a human types a brand-new console turn directly into AGY -> MUST open Turn 3!
            with tpath.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"step_index": 3, "type": "USER_INPUT", "content": "<USER_REQUEST>\nHuman Turn 3\n</USER_REQUEST>"}) + "\n")
            await self.until(lambda: sess.status == "running" and sess.turn_id != turn2_id, timeout=3.0)
            self.assertEqual(sess.transcript_user_text, "Human Turn 3")
        finally:
            watch2.cancel()
            await asyncio.gather(watch2, return_exceptions=True)

    async def test_b2_dismissal_retries_after_writer_queue_starvation_and_unblocks_followup_submit(self):
        # B2 scenario: startup holds TuiWriterQueue longer than AGY_QUOTA_DISMISS_WAIT_SEC.
        # Turn 1 must still end and wake wait_inbox immediately; once startup releases, the next
        # poll retries Esc, closes the modal, and a subsequent submit is NOT refused with blocked_by_dialog.
        sess = self.make_agy_session("agy-b2-starve")
        self.fake.session(sess.session_id).screen_text = CAPTURED_SCREEN_53DB
        handle = (await self.hub.wait_inbox.create([sess.session_id], {sess.session_id: sess.turn_id}))["wait_handle"]

        orig_write = self.fake.write

        def close_on_esc(sid, data):
            orig_write(sid, data)
            if sid == sess.session_id and data == "\x1b":
                self.fake.session(sid).screen_text = BANNER_ONLY_AFTER_ESC

        startup_claim = self.hub._tui_writer_queue(sess).claim("startup_task")
        try:
            with patch("session_manager.AGY_QUOTA_DISMISS_WAIT_SEC", 0.08), \
                 patch.object(self.fake, "write", side_effect=close_on_esc):
                await self.hub.poll_tui_screen_interactions_once(sess)
                # Turn ended & parent woke immediately even while startup holds the writer queue.
                done = await self.hub.wait_inbox.wait(handle, timeout=1.0)
                self.assertEqual(done["state"], "done")
                self.assertEqual(done["engine_errors"][0]["kind"], "quota")
                self.assertEqual(sess.status, "completed")

                # Hold startup_claim past AGY_QUOTA_DISMISS_WAIT_SEC so first wait_turn times out.
                await asyncio.sleep(0.16)
                self.assertEqual(self.fake.inputs_of(sess.session_id), [])
                self.assertEqual(sess._agy_quota_dismiss_attempts, 0)
                self.assertEqual(sess._agy_quota_dismiss_pending_turn_id, sess.turn_id)

                # Polling while startup still holds the queue must not queue duplicate claims.
                await self.hub.poll_tui_screen_interactions_once(sess)
                self.assertFalse(sess._agy_quota_dismiss_inflight)

                # Release startup claim -> next poll retries Esc and closes the modal cleanly.
                startup_claim.release()
                startup_claim = None
                await self.hub.poll_tui_screen_interactions_once(sess)
                await self.until(lambda: self.fake.inputs_of(sess.session_id) == ["\x1b"], timeout=2.0)
                self.assertEqual(self.fake.session(sess.session_id).screen_text, BANNER_ONLY_AFTER_ESC)

                # Polling once modal is gone clears pending dismissal state (no extra Esc ever sent).
                await self.hub.poll_tui_screen_interactions_once(sess)
                self.assertIsNone(sess._agy_quota_dismiss_pending_turn_id)
                self.assertEqual(self.fake.inputs_of(sess.session_id), ["\x1b"])

                # Subsequent submit is NOT blocked by agy_quota_limit_modal!
                with patch.object(self.hub, "_await_typed_text_settled", return_value=(BANNER_ONLY_AFTER_ESC, False, False, 0.0)):
                    res = await self.hub._submit_text_to_tui(sess, "follow up", "\r")
                self.assertNotEqual(res.get("dialog"), "agy_quota_limit_modal")
                self.assertNotEqual(res.get("reason"), "blocked_by_dialog")
        finally:
            if startup_claim is not None:
                startup_claim.release()

    async def test_b2_confirm_tui_submit_aborts_early_when_agy_quota_modal_appears(self):
        # B2 #1: AGY's exact_user_message submit confirmation aborts promptly when screen poll ends
        # the turn on a quota modal — without reading the screen inside _confirm_tui_submit — so
        # startup releases TuiWriterQueue well before the 15s deadline and Esc dismissal succeeds.
        sess = self.make_agy_session("agy-b2-confirm", with_user_input_only=False)
        self.assertIsNone(sess.transcript_path)
        self.fake.session(sess.session_id).screen_text = CAPTURED_SCREEN_53DB
        orig_write = self.fake.write

        def close_on_esc(sid, data):
            orig_write(sid, data)
            if sid == sess.session_id and data == "\x1b":
                self.fake.session(sid).screen_text = BANNER_ONLY_AFTER_ESC

        marks = {"expected_text": "run task", "agy_transcript_floor": None}
        startup_claim = self.hub._tui_writer_queue(sess).claim("startup_task")
        try:
            with patch.object(self.fake, "write", side_effect=close_on_esc):
                confirm_task = asyncio.create_task(
                    self.hub._confirm_tui_submit(
                        sess, "run task", "run task", 0, engine="agy",
                        echoed=True, deadline=time.time() + 15.0, marks=marks, typed_len=8,
                    )
                )
                await asyncio.sleep(0.05)
                self.assertFalse(confirm_task.done())
                # Screen poll detects the modal, ends Turn 1, and queues Esc dismissal behind startup.
                await self.hub.poll_tui_screen_interactions_once(sess)
                state, reason = await asyncio.wait_for(confirm_task, timeout=2.0)
                self.assertEqual((state, reason), ("aborted", "agy_quota_limit_modal"))
                # Startup releases its claim immediately -> queued Esc closes the modal on first try.
                startup_claim.release()
                startup_claim = None
                await self.until(lambda: self.fake.inputs_of(sess.session_id) == ["\x1b"], timeout=2.0)
                self.assertEqual(self.fake.session(sess.session_id).screen_text, BANNER_ONLY_AFTER_ESC)
        finally:
            if startup_claim is not None:
                startup_claim.release()
        self.assertFalse(HubSessionManager._live_message_undelivered({"ok": None, "reason": "agy_quota_limit_modal"}))

    async def test_b2_dismissal_retries_are_bounded_and_cleared_on_close(self):
        sess = self.make_agy_session("agy-b2-bounded")
        self.fake.session(sess.session_id).screen_text = CAPTURED_SCREEN_53DB
        with patch("session_manager.AGY_QUOTA_DISMISS_MAX_ATTEMPTS", 2), \
             patch("session_manager.AGY_QUOTA_DISMISS_RETRY_GAP_SEC", 0.03):
            await self.hub.poll_tui_screen_interactions_once(sess)
            await self.until(lambda: len(self.fake.inputs_of(sess.session_id)) == 1)
            await asyncio.sleep(0.05)
            await self.hub.poll_tui_screen_interactions_once(sess)
            await self.until(lambda: len(self.fake.inputs_of(sess.session_id)) == 2)
            # Past max attempts: no 3rd Esc even if modal stays stuck.
            await asyncio.sleep(0.05)
            await self.hub.poll_tui_screen_interactions_once(sess)
            await asyncio.sleep(0.05)
            self.assertEqual(self.fake.inputs_of(sess.session_id), ["\x1b", "\x1b"])
            # Modal closes -> clears pending dismissal state cleanly.
            self.fake.session(sess.session_id).screen_text = BANNER_ONLY_AFTER_ESC
            await self.hub.poll_tui_screen_interactions_once(sess)
            self.assertIsNone(sess._agy_quota_dismiss_pending_turn_id)

    async def test_multi_turn_stale_scrollback_ignored_while_fresh_turn2_modal_triggers(self):
        sess = self.make_agy_session("agy-multiturn")
        self.fake.session(sess.session_id).screen_text = CAPTURED_SCREEN_53DB
        await self.hub.poll_tui_screen_interactions_once(sess)
        await self.until(lambda: self.fake.inputs_of(sess.session_id) == ["\x1b"])
        self.assertEqual(sess.status, "completed")
        self.assertEqual(len(self.events(sess.session_id, "turn_completed")), 1)

        # Modal closed cleanly, leaving Turn 1's warning lines in scrollback above AGY's composer.
        self.fake.session(sess.session_id).screen_text = BANNER_ONLY_AFTER_ESC
        sess.last_screen = BANNER_ONLY_AFTER_ESC

        # Start Turn 2: stale Turn 1 scrollback MUST NOT re-trigger even past banner stability hold.
        self.hub.begin_new_turn(sess, status="running")
        with patch("session_manager.AGY_QUOTA_BANNER_STABLE_SEC", 0.05):
            for _ in range(4):
                await self.hub.poll_tui_screen_interactions_once(sess)
                await asyncio.sleep(0.04)
        self.assertEqual(sess.status, "running")
        self.assertEqual(len(self.events(sess.session_id, "turn_completed")), 1)
        self.assertEqual(self.fake.inputs_of(sess.session_id), ["\x1b"])

        # Turn 2 hits quota with a fresh bottom modal -> MUST detect, end Turn 2, and send Esc again.
        handle2 = (await self.hub.wait_inbox.create([sess.session_id], {sess.session_id: sess.turn_id}))["wait_handle"]
        self.fake.session(sess.session_id).screen_text = CAPTURED_SCREEN_6149
        await self.hub.poll_tui_screen_interactions_once(sess)
        done2 = await self.hub.wait_inbox.wait(handle2, timeout=1.0)
        self.assertEqual(done2["state"], "done")
        self.assertEqual(done2["engine_errors"][0]["kind"], "quota")
        self.assertIn("8:15 PM", done2["final_response"])
        self.assertEqual(sess.status, "completed")
        self.assertEqual(len(self.events(sess.session_id, "turn_completed")), 2)
        await self.until(lambda: self.fake.inputs_of(sess.session_id) == ["\x1b", "\x1b"])

    async def test_banner_only_warning_ends_turn_after_stability_hold_without_sending_esc(self):
        sess = self.make_agy_session("agy-banner-only")
        self.fake.session(sess.session_id).screen_text = BANNER_ONLY_AFTER_ESC
        handle = (await self.hub.wait_inbox.create([sess.session_id], {sess.session_id: sess.turn_id}))["wait_handle"]

        with patch("session_manager.AGY_QUOTA_BANNER_STABLE_SEC", 0.12):
            await self.hub.poll_tui_screen_interactions_once(sess)
            self.assertEqual(sess.status, "running")  # first sighting starts hold timer
            await asyncio.sleep(0.16)
            await self.hub.poll_tui_screen_interactions_once(sess)

        self.assertEqual(sess.status, "completed")
        done = await self.hub.wait_inbox.wait(handle, timeout=1.0)
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["engine_errors"][0]["kind"], "quota")
        self.assertEqual(self.events(sess.session_id, "turn_completed")[0]["data"]["source"], "agy_tui_quota_banner")
        # No modal was open, so zero keys were written.
        self.assertEqual(self.fake.inputs_of(sess.session_id), [])

    async def test_false_positive_screen_during_running_turn_never_ends_turn(self):
        sess = self.make_agy_session("agy-pytest-worker")
        self.fake.session(sess.session_id).screen_text = (
            CAPTURED_SCREEN_53DB
            + "\nE       AssertionError: expected modal\n"
            + "────────────────────────────────────────\n"
            + "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            + "────────────────────────────────────────\n"
            + "                                        auto · Gemini 4 Neon · high"
        )
        with patch("session_manager.AGY_QUOTA_BANNER_STABLE_SEC", 0.05):
            for _ in range(4):
                await self.hub.poll_tui_screen_interactions_once(sess)
                await asyncio.sleep(0.03)
        self.assertEqual(sess.status, "running")
        self.assertEqual(self.events(sess.session_id, "turn_completed"), [])
        self.assertEqual(self.fake.inputs_of(sess.session_id), [])


class AgyCooldownAndFallbackTests(AgyQuotaHubCase):
    async def test_agy_claude_opus_quota_cools_only_claude_opus_not_gemini_on_same_account(self):
        store = self.hub.engine_accounts
        store.root = self.root / "accounts"
        usage = self.hub.account_usage
        acct_a, _ = ready(store, "agy", name="UltraA")
        acct_b, _ = ready(store, "agy", name="UltraB")
        store.change("pool", "agy", members=[acct_a, acct_b])
        store.change("policy", "agy", model="claude-opus-5-5", policy="round_robin")
        store.change("policy", "agy", model="gemini-4-neon", policy="round_robin")
        store.change("policy", "agy", model="gemini-4-helium", policy="usage_balanced")

        # Session on acct_a running claude-opus-5-5-high hits AGY quota modal (`in 1h 30m`).
        sess = self.make_agy_session(
            "agy-opus-cool", model="claude-opus-5-5-high", account_id=acct_a
        )
        self.fake.session(sess.session_id).screen_text = build_modal_screen(
            plan="Google AI Ultra", reset="in 1h 30m", error_id="err-opus-cool"
        )
        before = time.time()
        await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertEqual(sess.status, "completed")

        # Claude Opus (all effort variants) IS cooling on acct_a with the parsed reset expiry.
        opus_cd = usage.active_cooldown("agy", acct_a, model="claude-opus-5-5-low")
        self.assertIsNotNone(opus_cd)
        self.assertEqual(opus_cd["reason"], "quota_exhausted")
        self.assertGreater(opus_cd["until_ts"], before + 5000)
        self.assertLess(opus_cd["until_ts"], before + 5800)

        # Account-wide cooldown and unrelated Gemini models on acct_a MUST NOT be poisoned!
        self.assertIsNone(usage.active_cooldown("agy", acct_a))
        self.assertIsNone(usage.active_cooldown("agy", acct_a, model="gemini-4-neon"))
        self.assertIsNone(usage.active_cooldown("agy", acct_a, model="gemini-4-helium"))

        # Pool selection for claude-opus-5-5 skips acct_a and picks acct_b only.
        opus_picks = [store.select("agy", "claude-opus-5-5").selected for _ in range(3)]
        self.assertEqual(opus_picks, [acct_b, acct_b, acct_b])

        # Pool selection for gemini-4-neon still rotates across BOTH acct_a and acct_b!
        neon_picks = {store.select("agy", "gemini-4-neon").selected for _ in range(4)}
        self.assertEqual(neon_picks, {acct_a, acct_b})

        # Even if BOTH accounts hit Claude Opus quota, Gemini Neon/Helium still work on both!
        usage.record_cooldown("agy", acct_b, model="claude-opus-5-5-medium")
        with self.assertRaisesRegex(ValueError, "冷却"):
            store.validate_selection("agy", "claude-opus-5-5")
        store.validate_selection("agy", "gemini-4-neon")
        store.validate_selection("agy", "gemini-4-helium")
        self.assertIn(store.select("agy", "gemini-4-neon").selected, {acct_a, acct_b})
        self.assertIn(store.select("agy", "gemini-4-helium").selected, {acct_a, acct_b})

        # Snapshot exposes model_cooldowns without falsely marking account-wide cooldown_until.
        snap = usage.snapshot_for_engine("agy", [acct_a])[acct_a]
        self.assertIsNone(snap["cooldown_until"])
        self.assertIn("claude-opus-5-5", snap.get("model_cooldowns") or {})

        # Clearing cooldown on acct_a from Settings clears the per-model cooldown too.
        store.change("clear_cooldown", "agy", member=acct_a)
        self.assertIsNone(usage.active_cooldown("agy", acct_a, model="claude-opus-5-5"))
        store.validate_selection("agy", "claude-opus-5-5")
        self.assertEqual(store.select("agy", "claude-opus-5-5").selected, acct_a)

    async def test_nb4_empty_agy_model_uses_status_bar_fallback_or_skips_account_wide_cooldown(self):
        store = self.hub.engine_accounts
        store.root = self.root / "accounts-nb4"
        usage = self.hub.account_usage
        acct_a, _ = ready(store, "agy", name="SoloA")
        store.change("pool", "agy", members=[acct_a])
        store.change("policy", "agy", model="gemini-4-neon", policy="round_robin")

        # 1) Session has empty model, but status bar names `Claude Opus 5.5` -> scopes to claude-opus-5-5.
        sess1 = self.make_agy_session("agy-nb4-bar", model="", account_id=acct_a)
        sess1.effective_model = ""
        sess1.profile_snapshot = {"engine": "agy", "account_id": acct_a}
        self.fake.session(sess1.session_id).screen_text = build_modal_screen(
            plan="Google AI Ultra", reset="in 1h", include_status=True, error_id="nb4-1"
        )
        await self.hub.poll_tui_screen_interactions_once(sess1)
        self.assertEqual(sess1.status, "completed")
        self.assertIsNotNone(usage.active_cooldown("agy", acct_a, model="claude-opus-5-5"))
        self.assertIsNone(usage.active_cooldown("agy", acct_a))
        self.assertIsNone(usage.active_cooldown("agy", acct_a, model="gemini-4-neon"))
        store.validate_selection("agy", "gemini-4-neon")
        store.change("clear_cooldown", "agy", member=acct_a)

        # 2) Both session model AND status bar are absent -> skip cooldown instead of poisoning Gemini.
        sess2 = self.make_agy_session("agy-nb4-none", model="", account_id=acct_a)
        sess2.effective_model = ""
        sess2.profile_snapshot = {"engine": "agy", "account_id": acct_a}
        self.fake.session(sess2.session_id).screen_text = build_modal_screen(
            plan="Google AI Ultra", reset="in 1h", include_status=False, error_id="nb4-2"
        )
        await self.hub.poll_tui_screen_interactions_once(sess2)
        self.assertEqual(sess2.status, "completed")
        self.assertIsNone(usage.active_cooldown("agy", acct_a))
        self.assertIsNone(usage.active_cooldown("agy", acct_a, model="gemini-4-neon"))
        store.validate_selection("agy", "gemini-4-neon")

    async def test_routing_presets_quota_fallback_applies_only_when_configured(self):
        # 1) Without policy.fallbacks, hitting AGY quota makes no failover mutation.
        sess1 = self.make_agy_session("agy-route-none", model="claude-opus-5-5-high")
        sess1.profile_snapshot["routing_preset"] = {
            "id": "default", "name": "默认预设", "source": "global", "revision": 0,
        }
        self.fake.session(sess1.session_id).screen_text = CAPTURED_SCREEN_53DB
        await self.hub.poll_tui_screen_interactions_once(sess1)
        self.assertEqual(sess1.status, "completed")
        self.assertFalse(self.hub.routing_presets.get("failovers"))

        # 2) When policy.fallbacks explicitly maps primary -> spare, AGY quota applies failover.
        doc = {
            "profiles": {},
            "routing_presets": {
                "version": 1,
                "revision": 1,
                "active": "primary",
                "previous": None,
                "items": [
                    {"id": "primary", "name": "Primary", "description": "", "version": 1, "instructions": "use opus"},
                    {"id": "spare", "name": "Spare", "description": "", "version": 1, "instructions": "use neon"},
                ],
                "policy": {"projects": {}, "fallbacks": {"primary": "spare"}, "fallback_minutes": 15},
            },
        }
        self.profiles.write_text(json.dumps(doc), encoding="utf-8")
        self.hub._reload_after_write(doc)
        sess2 = self.make_agy_session("agy-route-fb", model="claude-opus-5-5-high")
        sess2.profile_snapshot["routing_preset"] = {
            "id": "primary", "name": "Primary", "source": "global", "revision": 1,
        }
        self.fake.session(sess2.session_id).screen_text = CAPTURED_SCREEN_6149
        await self.hub.poll_tui_screen_interactions_once(sess2)
        self.assertEqual(sess2.status, "completed")
        disk = json.loads(self.profiles.read_text(encoding="utf-8"))
        self.assertEqual(disk["routing_presets"]["failovers"]["primary"]["id"], "spare")


if __name__ == "__main__":
    unittest.main()
