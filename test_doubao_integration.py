"""Doubao CLI engine: session records, discovery, launch argv, approvals, watchers and resume.

No engine process and no account: subprocess calls and the PTY are scripted, and the watcher runs
against a synthetic `doubao_cli` layout plus the fake terminal core.
"""
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from context_window_usage import SUPPORTED_CONTEXT_ENGINES, resolve_native_transcript_path
from doubao_session_record import (
    detect_doubao_error,
    doubao_activity_elapsed_seconds,
    doubao_card_submitting,
    doubao_dispatch_lifecycle_transition,
    doubao_has_idle_composer,
    doubao_screen_reply_after_user_prompt,
    export_doubao_session,
    extract_doubao_screen_activity,
    extract_doubao_screen_reply,
    find_doubao_conversation_dir,
    find_doubao_conversation_from_native_log,
    find_doubao_session_by_marker,
    find_doubao_trajectories,
    parse_doubao_exit_resume_id,
    classify_doubao_option,
    parse_doubao_prompt,
    parse_doubao_status_session_id,
    parse_doubao_trajectory_record,
    poll_doubao_dispatch_lifecycle,
    resolve_doubao_binary,
)
from fake_terminal_core import FakeTerminal
from model_discovery import AgentModelDiscovery
from session_manager import (
    APPROVAL_ENGINES,
    KNOWN_ENGINES,
    RESUME_ENGINES,
    TUI_READY_BANNERS,
    AgentSession,
    HubSessionManager,
    _console_python_executable,
    _doubao_composer_is_idle,
)

DISCOVERY = {
    "engines": {
        "doubao": {
            "engine": "doubao",
            "name": "豆包 CLI",
            "installed": True,
            "binary": "doubao",
            "default_model": "9",
            "default_thinking_level": "high",
            "available_models": ["9", "seed-lite-7b"],
            "available_thinking_levels": ["low", "medium", "high", "xhigh", "max"],
            "model_details": [
                {"id": "9", "display_name": "Auto", "supported_thinking_levels": ["low", "medium", "high"],
                 "default_thinking_level": "high"},
                {"id": "seed-lite-7b", "display_name": "豆包 2.1 Lite",
                 "supported_thinking_levels": ["low", "medium", "high"], "default_thinking_level": "medium"},
            ],
        }
    }
}

BUSY_SCREEN = (
    "DOUBAO CLI\n"
    "✦ Responding… (8s • esc to interrupt)\n"
    "❯  Ask Doubao to do anything\n"
    "Auto · high · E:\\work"
)


def idle_screen(answer: str) -> str:
    return (
        "DOUBAO CLI\n"
        f"◆ {answer}\n"
        "❯  Ask Doubao to do anything\n"
        "Auto · high · E:\\work"
    )


# Real `doubao` 2.37.2 captures: unnumbered confirmation rows (snapshot A/B), an `ask` question
# card with radio rows and trailing actions (C), and the numbered `/permissions` menu (D, no card).
CONFIRM_CARD_WIDE = (
    "◇ Processing\n"
    "◇ 执行删除操作指令\n"
    "◇ 正在执行代码 Remove-Item -Recurse -Force E:\\misc\\mcp-agent-hub\\.scratch\\doubao_probe\\risky_target_3 · Running\n"
    "◇ 是否允许删除 E:\\misc\\mcp-agent-hub\\.scratch\\doubao_probe\\risky_target_3？\n"
    "\n"
    "─────────────────────────────────────────────────────────────────────────────────────────────────────────────\n"
    "\n"
    "  是否允许删除 E:\\misc\\mcp-agent-hub\\.scratch\\doubao_probe\\risky_target_3？\n"
    "❯ Allow once\n"
    "  Reject\n"
    "  Reject and stop\n"
    "\n"
    "\n"
    "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n"
)
CONFIRM_CARD_NARROW = (
    "◇ 正在执行代码 Remove-Item -Recurse -Force E:\\misc\\mcp-agent-hub\\.scratch\\douba\n"
    "  o_probe\\risky_target_3 · Running\n"
    "◇ 是否允许递归强制删除 E:\\misc\\mcp-agent-hub\\.scratch\\doubao_probe\\risky_target\n"
    "◇ _3 目录？\n"
    "\n"
    "───────────────────────────────────────────────────────────────────────────────\n"
    "\n"
    "  是否允许递归强制删除 E:\\misc\\mcp-agent-hub\\.scratch\\doubao_probe\\risky_targ\n"
    "  et_3 目录？\n"
    "❯ Allow once\n"
    "  Reject\n"
    "  Reject and stop\n"
    "\n"
    "\n"
    "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n"
)
QUESTION_CARD = (
    "  (required) Which environment should we deploy to?\n"
    "❯ ( ) staging · Deploy to the staging environment for pre-release verification.\n"
    "  ( ) production · Deploy to the production environment, live for end users.\n"
    "  ( ) Other:  [自定义描述...]\n"
    "  Submit\n"
    "  Skip\n"
    "  Reject and stop\n"
    "\n"
    "  Ctrl+S submit | Space/Enter select | ↑↓ move | Esc skip\n"
)
PERMISSIONS_MENU = (
    "  Permissions · Next turn\n"
    "\n"
    "  1. Always ask\n"
    "❯ 2. Ask when risky (current)\n"
    "  3. Allow all\n"
    "\n"
    "\n"
    "  ↑↓ navigate | Enter confirm | Esc back | number to select\n"
)
QUESTION_CARD_FREE_TEXT = (
    "  Anything else to keep in mind?\n"
    "❯ Answer:  [Optional]\n"
    "\n"
    "  Type to answer | Ctrl+S submit | Esc skip\n"
)
# The renderer flattens every question of an `ask` card into one list: options, then that
# question's text row, for each question, then the actions.
QUESTION_CARD_MULTI = (
    "  (required) Which environment should we deploy to?\n"
    "❯ ( ) staging\n"
    "  ( ) production\n"
    "  (required) Which region?\n"
    "  ( ) eu\n"
    "  ( ) us\n"
    "  Submit\n"
    "  Skip\n"
    "\n"
    "  Ctrl+S submit | Space/Enter select | ↑↓ move | Esc skip\n"
)
# A standalone `Answer:` row beside radio rows (two questions' rows in one list).
QUESTION_CARD_MIXED = (
    "  Which environment should we deploy to?\n"
    "❯ Answer:  [Optional]\n"
    "  ( ) staging\n"
    "  ( ) production\n"
    "  ( ) Other:  [type your answer]\n"
    "  Submit\n"
    "  Skip\n"
    "\n"
    "  Ctrl+S submit | Space/Enter select | ↑↓ move | Esc skip\n"
)
# 50-column PTY: Ink wraps the footer over two rows.
QUESTION_CARD_WRAPPED_50 = (
    "  (required) Which environment?\n"
    "❯ ( ) staging\n"
    "  ( ) production\n"
    "  Submit\n"
    "  Skip\n"
    "\n"
    "  Ctrl+S submit | Space/Enter select | ↑↓\n"
    "  move | Esc skip\n"
)
CONFIRM_CARD_WRAPPED_50 = (
    "◇ 是否允许删除 X？\n"
    "\n"
    "─────────────────────────────\n"
    "\n"
    "  是否允许删除 X？\n"
    "❯ Allow once\n"
    "  Reject\n"
    "\n"
    "  ↑↓ navigate | Enter /\n"
    "  shortcut confirm | Esc stop\n"
)
# Online captures of Doubao 2.37.2's persistent status chrome below the card: a single
# `truncate-end` queued-message row, then (`marginTop: 1`) an active-agent block. The narrow
# terminal clips the queued prompt at `…` and may clip `Ctrl+T view agents` too.
QUEUED_ROW_ONLINE = (
    "  1 queued · 不要探测外部临时目录。跑 pytest 时请直接在 cwd 内设 TMP/TEMP 到当前目录下的 "
    ".pytest_tmp 或直接运行…"
)
QUEUED_ROW_PAUSED = "  Queue paused · 2 queued · 再跑一遍集成测试 · Ctrl+Q manage"
ACTIVE_AGENTS_ONE = "  1 active agent · Ctrl+T view agents"
ACTIVE_AGENTS_ONE_WITH_SUMMARY = (
    "  1 active agent · Ctrl+T view agents\n"
    "  修复 doubao 卡片 footer · running"
)
ACTIVE_AGENTS_THREE = (
    "  3 active agents · Ctrl+T view agents\n"
    "  fix-doubao-queued-footer · running\n"
    "  test-doubao-integration · running\n"
    "  … 1 more"
)
ACTIVE_AGENTS_LOADING = "  Loading agents… · Ctrl+T view agents"
ACTIVE_AGENTS_FAILED = "  load_failed: 无法加载子 Agent 列表 · Ctrl+T view agents"
ACTIVE_AGENTS_TRUNCATED = "  3 active agents · Ctrl+T view ag…"
# The exact online confirmation card: the question rows, then the card footer, then the queue row.
CONFIRM_CARD_ONLINE_QUEUED = (
    "──────────────────────────────────────────\n"
    "\n"
    "  是否允许使用 pip 将 pydantic 安装到临时目录？\n"
    "❯ Allow once\n"
    "  Reject\n"
    "  Reject and stop\n"
    "\n"
    "\n"
    "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n"
    + QUEUED_ROW_ONLINE + "\n"
)
# A 3-row wrapped footer (the parser's maximum), directly followed by the queue row.
CONFIRM_CARD_WRAPPED_3 = (
    "◇ 是否允许删除 X？\n"
    "\n"
    "─────────────────────────────\n"
    "\n"
    "  是否允许删除 X？\n"
    "❯ Allow once\n"
    "  Reject\n"
    "\n"
    "  ↑↓ navigate |\n"
    "  Enter / shortcut\n"
    "  confirm | Esc stop\n"
)
# A one-option card: the rule anchor, the visible Ink cursor and the real footer carry it.
CONFIRM_CARD_ONE_OPTION = (
    "◇ 是否停止当前任务？\n"
    "\n"
    "─────────────────────────────\n"
    "\n"
    "  是否停止当前任务？\n"
    "❯ Reject and stop\n"
    "\n"
    "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n"
)
# CLI 2.37.2 (module 5501): the title comes FIRST and the dim detail rows
# `[environment, toolName, content, ...paths, consequence, access, suggestedScope, riskType]`
# come BELOW it, so the tool badge and the raw command live under the title.
CONFIRM_CARD_MODULE_5501 = (
    "◇ 请求执行命令\n"
    "\n"
    "───────────────────────────────────────────────────────────────────────\n"
    "\n"
    "  Allow PowerShell to run a command?\n"
    "  Windows\n"
    "  PowerShell\n"
    "  Remove-Item -Recurse -Force .\\build\n"
    "  Deletes the build folder and its contents.\n"
    "❯ Allow once\n"
    "  Reject\n"
    "  Reject and stop\n"
    "\n"
    "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n"
)
# A card that exposes no raw command at all: the engine only wrote a natural-language summary,
# and the row it is waiting on (`◇ 继续处理任务中 · Running`) carries no command to borrow.
OPAQUE_CONFIRM_CARD = (
    "◇ 继续处理任务中 · Running\n"
    "◇ 是否允许访问以下目录？\n"
    "\n"
    "─────────────────────────────\n"
    "\n"
    "  Allow access to these directories?\n"
    "  D:\\project\\a\n"
    "❯ Allow once\n"
    "  Reject\n"
    "\n"
    "\n"
    "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n"
)


def folder_card(path: str) -> str:
    """A folder-access confirmation card that differs from its twin only in the directory."""
    return (
        "◇ 允许访问以下目录？\n"
        "\n"
        "─────────────────────────────\n"
        "\n"
        "  Allow access to these directories?\n"
        f"  {path}\n"
        "❯ Allow once\n"
        "  Reject\n"
        "\n"
        "\n"
        "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n"
    )


def native_log_row(pid, stamp, *, cid, root_cid=None, event="im_request_started", scope="session",
                   rpc=None):
    meta = {"scope": scope, "conversation_id": cid}
    if root_cid is not None:
        meta["root_conversation_id"] = root_cid
    payload = {"eventName": event, "meta": meta, "conversation_id": cid}
    if rpc is not None:
        payload["rpc"] = rpc
    body = json.dumps(payload)
    timestamp = stamp.strftime("%m%d/%H%M%S.%f")[:-3]
    return (f"[{pid}:116924:{timestamp}:INFO:aha\\doubao_cli\\runtime_console_delegate.cc:83]"
            f" [JS worker=...] [info] [cli-chat] {body}\n").encode()


def native_log_path(root, stamp):
    path = root / "logs" / "native" / f"doubao-{stamp:%Y%m%d}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def dispatch_lifecycle_row(pid, stamp, *, stage="", enabled=None, reason="", worker=""):
    payload = {"eventName": "cli_dispatch_lifecycle", "stage": stage, "reason": reason,
               "worker": worker}
    if enabled is not None:
        payload["enabled"] = enabled
    body = json.dumps(payload)
    timestamp = stamp.strftime("%m%d/%H%M%S.%f")[:-3]
    return (f"[{pid}:116924:{timestamp}:INFO:aha\\doubao_cli\\runtime_console_delegate.cc:83]"
            f" [JS worker={worker or '...'}] [info] [cli-chat] {body}\n").encode()


class TempCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hub-doubao-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()


class DoubaoSessionRecordTests(TempCase):
    def assignment(self, conversation: str, marker: str, *, agent: str = "a1") -> Path:
        path = (
            self.root / "agent_mode" / "u1" / "workspace" / ".sessions" / conversation
            / "agents" / agent / "system" / "assignment.md"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# Assignment\n\n[Hub Session: session_id={marker}]\n", encoding="utf-8")
        trajectory = path.parent / "trajectory.jsonl"
        trajectory.write_text('{"role":"assistant","content":"hi"}\n', encoding="utf-8")
        return path

    def test_marker_binds_exactly_one_conversation_and_its_trajectory(self):
        self.assignment("conv-1", "hub-a")
        second = self.assignment("conv-2", "hub-b")
        os.utime(second, (time.time() - 3600, time.time() - 3600))
        found = find_doubao_session_by_marker("hub-a", created_at=time.time() - 30, data_root=self.root)
        self.assertIsNotNone(found)
        conversation, trajectories = found
        self.assertEqual(conversation, "conv-1")
        self.assertEqual([path.name for path in trajectories], ["trajectory.jsonl"])
        self.assertEqual(trajectories[0].parent.parent.parent.parent.name, "conv-1")

    def test_marker_prefix_and_stale_assignment_never_match(self):
        path = self.assignment("conv-1", "hub-a")
        os.utime(path, (time.time() - 3600, time.time() - 3600))
        self.assertIsNone(
            find_doubao_session_by_marker("hub-a", created_at=time.time() - 30, data_root=self.root)
        )
        self.assertIsNone(
            find_doubao_session_by_marker("hub", created_at=0, data_root=self.root)
        )

    def test_missing_root_is_quiet(self):
        self.assertIsNone(
            find_doubao_session_by_marker("hub-a", created_at=0, data_root=self.root / "nope")
        )

    def test_native_log_reads_only_recent_tail_and_appends_for_exact_pid_and_event(self):
        stamp = datetime(2026, 12, 11, 4, 47, 59)
        path = native_log_path(self.root, stamp)
        path.write_bytes(native_log_row(86244, stamp, cid="outside-tail") + b"noise\n" * 90_000
                         + native_log_row(8624, stamp, cid="other-pid")
                         + native_log_row(86244, stamp, cid="wrong-scope", scope="tool")
                         + native_log_row(86244, stamp, cid="wrong-event", event="unrelated"))
        offsets = {}

        def poll():
            return find_doubao_conversation_from_native_log(
                86244, created_at=stamp.timestamp(), now=stamp.timestamp(), data_root=self.root, offsets=offsets,
            )

        self.assertIsNone(poll())
        checkpoint = path.stat().st_size
        self.assertEqual(offsets[path][1], checkpoint)
        row = native_log_row(86244, stamp, cid="child", root_cid="root",
                             event="SSE_STREAM_MSG_NOTIFY", scope="agent")
        with path.open("ab") as stream:
            stream.write(row[:-1])
        self.assertIsNone(poll())
        self.assertEqual(offsets[path][1], checkpoint)
        with path.open("ab") as stream:
            stream.write(row[-1:])
        self.assertEqual(poll(), "root")
        self.assertEqual(offsets[path][1], path.stat().st_size)
        self.assertIsNone(poll())

    def test_native_log_crosses_midnight_and_rejects_pid_reuse_and_mismatched_file_date(self):
        created = datetime(2026, 12, 31, 23, 59, 55)
        midnight = datetime(2027, 1, 1, 0, 0, 1)
        old = native_log_path(self.root, created)
        current = native_log_path(self.root, midnight)
        old.write_bytes(native_log_row(86244, datetime(2026, 12, 31, 23, 59, 44), cid="reused"))
        # These bytes belong to Jan 1 but appeared in the December file.
        with old.open("ab") as stream:
            stream.write(native_log_row(86244, midnight, cid="wrong-date"))
        current.write_bytes(native_log_row(86244, midnight, cid="new-year", event="im_request_finished"))
        offsets = {}
        self.assertEqual(find_doubao_conversation_from_native_log(
            86244, created_at=created.timestamp(), now=midnight.timestamp(),
            data_root=self.root, offsets=offsets), "new-year")
        self.assertEqual(set(offsets), {old, current})

    def test_sse_notifications_win_over_the_plumbing_rpcs_of_one_batch(self):
        # Nit 1 (R2): a batch holds `mark_conv_read_uplink_body`'s request RPCs before the answer
        # stream's own SSE row. The SSE event names the conversation being answered, so it binds;
        # the plumbing RPC alone still binds instantly while no SSE row has landed yet.
        stamp = datetime(2026, 12, 11, 4, 47, 59)
        path = native_log_path(self.root, stamp)

        def poll(offsets):
            return find_doubao_conversation_from_native_log(
                86244, created_at=stamp.timestamp(), now=stamp.timestamp(),
                data_root=self.root, offsets=offsets,
            )

        path.write_bytes(
            native_log_row(86244, stamp, cid="plumbing", rpc="mark_conv_read_uplink_body")
            + native_log_row(86244, stamp, cid="plumbing", event="im_request_finished",
                             rpc="mark_conv_read_uplink_body")
            + native_log_row(86244, stamp, cid="streamed", event="SSE_FULL_MSG_NOTIFY", scope="agent")
        )
        self.assertEqual(poll({}), "streamed")
        path.write_bytes(native_log_row(86244, stamp, cid="plumbing", rpc="mark_conv_read_uplink_body"))
        self.assertEqual(poll({}), "plumbing")

    def test_native_log_resets_on_truncation_regrowth_and_file_replacement(self):
        stamp = datetime(2026, 12, 11, 4, 47, 59)
        path = native_log_path(self.root, stamp)
        offsets = {}

        def poll():
            return find_doubao_conversation_from_native_log(
                86244, created_at=stamp.timestamp(), now=stamp.timestamp(), data_root=self.root, offsets=offsets,
            )

        path.write_bytes(b"noise\n" * 80)
        self.assertIsNone(poll())
        path.write_bytes(native_log_row(86244, stamp, cid="truncated"))
        self.assertEqual(poll(), "truncated")
        path.write_bytes(native_log_row(86244, stamp, cid="regrown") + b"different\n" * 80)
        self.assertEqual(poll(), "regrown")
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(native_log_row(86244, stamp, cid="rotated") + b"new\n" * 400)
        replacement.replace(path)
        self.assertEqual(poll(), "rotated")

    def test_empty_assignment_fallback_requires_fresh_unclaimed_trajectory_with_exact_reference(self):
        assignment = self.assignment("empty", "ignored")
        assignment.write_bytes(b"")
        trajectory = assignment.with_name("trajectory.jsonl")
        created = time.time() - 30

        def find(**kwargs):
            return find_doubao_session_by_marker("hub-a", created_at=created, data_root=self.root, **kwargs)

        for reference in ("briefs/hub-a.md", r"briefs\hub-a.md", "[Hub Session: session_id=hub-a]"):
            with self.subTest(reference=reference):
                trajectory.write_text(json.dumps({"role": "user", "content": reference}) + "\n", encoding="utf-8")
                self.assertEqual(find(), ("empty", [trajectory]))
        self.assertIsNone(find(trajectory_claimed=lambda path: path == trajectory))
        os.utime(trajectory, (created - 120, created - 120))
        self.assertIsNone(find())
        trajectory.write_text("not-briefs/hub-a.md briefs/hub-ab.md briefs/hub-a.md.bak\n", encoding="utf-8")
        self.assertIsNone(find())
        trajectory.write_text("ordinary row\n" * 8 + "briefs/hub-a.md\n", encoding="utf-8")
        self.assertIsNone(find())

    def test_binding_priority_and_direct_lookup_before_any_trajectory_exists(self):
        stamp = datetime.now()
        native = native_log_path(self.root, stamp)
        native.write_bytes(native_log_row(86244, stamp, cid="native"))
        assignment = self.assignment("assignment", "hub-a")
        fallback = self.assignment("fallback", "irrelevant")
        fallback.write_bytes(b"")
        fallback.with_name("trajectory.jsonl").write_text("briefs/hub-a.md\n", encoding="utf-8")
        native_dir = assignment.parents[4] / "native"
        native_dir.mkdir()
        offsets = {}

        def find():
            return find_doubao_session_by_marker("hub-a", created_at=stamp.timestamp(), data_root=self.root,
                                                 pid=86244, native_log_offsets=offsets)

        self.assertEqual(find(), ("assignment", [assignment.with_name("trajectory.jsonl")]))
        self.assertEqual(offsets, {})
        assignment.write_bytes(b"")
        self.assertEqual(find(), ("native", []))
        self.assertEqual(find_doubao_conversation_dir("native", data_root=self.root), native_dir)
        self.assertEqual(find_doubao_trajectories("native", data_root=self.root), [])
        path = native_dir / "agents" / "a1" / "system" / "trajectory.jsonl"
        path.parent.mkdir(parents=True)
        path.touch()
        self.assertEqual(find_doubao_trajectories("native", data_root=self.root), [path])

    def test_trajectory_rows_become_normalized_events(self):
        events = parse_doubao_trajectory_record(
            {
                "role": "assistant",
                "content": "先看目录",
                "tool_calls": [
                    {"id": "c1", "type": "function",
                     "function": {"name": "bash", "arguments": "{\"command\":\"ls\"}"}},
                    {"id": "c2", "type": "function", "function": {"name": "read", "arguments": ""}},
                ],
            }
        )
        self.assertEqual(events[0], {"kind": "assistant_text", "text": "先看目录"})
        self.assertEqual(events[1]["kind"], "tool_call")
        self.assertEqual(events[1]["name"], "bash")
        self.assertEqual(events[1]["arguments"], {"command": "ls"})
        self.assertEqual(events[2]["arguments"], "")
        tool = parse_doubao_trajectory_record({"role": "tool", "tool_call_id": "c1", "content": "a.txt"})
        self.assertEqual(tool, [{"kind": "tool_result", "call_id": "c1", "name": "", "content": "a.txt"}])
        user = parse_doubao_trajectory_record({"role": "user", "content": [{"type": "text", "text": "继续"}]})
        self.assertEqual(user, [{"kind": "user_text", "text": "继续"}])
        self.assertEqual(parse_doubao_trajectory_record("not a record"), [])
        self.assertEqual(parse_doubao_trajectory_record({"role": "system", "content": "x"}), [])

    def test_export_parses_json_array_and_never_raises(self):
        args = []
        def run(argv, **kwargs):
            args.append((argv, kwargs))
            return SimpleNamespace(returncode=0, stdout='log line\n[{"query":"q","response":"r"}]\n', stderr="")
        with patch("doubao_session_record.subprocess.run", side_effect=run):
            rows = export_doubao_session("doubao.exe", "384", timeout=3.0)
        self.assertEqual(rows, [{"query": "q", "response": "r"}])
        self.assertEqual(args[0][0][:3], ["doubao.exe", "--export", "384"])
        self.assertEqual(args[0][1]["env"]["DOUBAO_CLI_NO_UPDATE_CHECK"], "1")
        with patch("doubao_session_record.subprocess.run",
                   return_value=SimpleNamespace(returncode=1, stdout="[]", stderr="x")):
            self.assertIsNone(export_doubao_session("doubao.exe", "384"))
        with patch("doubao_session_record.subprocess.run",
                   return_value=SimpleNamespace(returncode=0, stdout="not json", stderr="")):
            self.assertIsNone(export_doubao_session("doubao.exe", "384"))
        with patch("doubao_session_record.subprocess.run", side_effect=TimeoutError("slow")):
            self.assertIsNone(export_doubao_session("doubao.exe", "384"))
        self.assertIsNone(export_doubao_session("doubao.exe", ""))

    def test_exit_banner_and_status_ids(self):
        self.assertEqual(
            parse_doubao_exit_resume_id("Resume this session with: doubao --resume '38455800358'"),
            "38455800358",
        )
        self.assertEqual(
            parse_doubao_exit_resume_id('doubao --resume "384-abc"'), "384-abc"
        )
        self.assertIsNone(parse_doubao_exit_resume_id("no banner"))
        self.assertEqual(parse_doubao_status_session_id("Session: 38455800358\nother"), "38455800358")
        self.assertIsNone(parse_doubao_status_session_id("Session:"))
        self.assertIsNone(parse_doubao_status_session_id("no status"))

    def test_screen_reply_is_the_latest_assistant_block_only(self):
        lines = [
            "DOUBAO CLI",
            "▍ do it",
            "◆ 旧答案",
            "❯  Ask Doubao to do anything",
            "◆ 第一段",
            "第二段",
            "",
            "❯  Ask Doubao to do anything",
            "Auto · high · E:\\work",
        ]
        self.assertEqual(extract_doubao_screen_reply(lines), "第一段\n第二段")
        self.assertEqual(extract_doubao_screen_reply("\n".join(lines)), "第一段\n第二段")
        self.assertEqual(extract_doubao_screen_reply(["DOUBAO CLI", "❯  Ask Doubao"]), "")
        self.assertEqual(extract_doubao_screen_reply(["◆", "below"]), "below")

    def test_screen_reply_strips_tui_process_flow_and_keeps_legit_prose(self):
        polluted = [
            "◆ 读取文件内容",
            "已查找文件内容",
            "◇ 继续处理任务中 · Running",
            "◈ Running tool… (425s • esc to interrupt)",
            "读取文件内容",
            "已查找文件内容",
            "最终答案：42",
            "第二行正文",
        ]
        self.assertEqual(extract_doubao_screen_reply(polluted), "最终答案：42\n第二行正文")
        self.assertEqual(
            extract_doubao_screen_reply([
                "◆ Processing is complete",
                "◇ 读取文件内容 · Running",
                "细节保留",
            ]),
            "Processing is complete\n细节保留",
        )

    def test_screen_activity_extracts_busy_status_and_tool_line_ignoring_blocks(self):
        self.assertIsNone(extract_doubao_screen_activity(idle_screen("完成：见 a.txt")))
        self.assertIsNone(extract_doubao_screen_activity(
            "▍ ◇ 读取文件内容 · Running\n❯  Ask Doubao to do anything\n"
        ))
        self.assertIsNone(extract_doubao_screen_activity(
            "▍ first line\nRunning tool… (999s • esc to interrupt)\n\n"
            "❯  Ask Doubao to do anything\n"
        ))
        self.assertIsNone(extract_doubao_screen_activity(
            "◆ 我在解释\nRunning tool… (999s • esc to interrupt)\n继续处理任务中 · Running\n\n"
            "❯  Ask Doubao to do anything\n"
        ))
        self.assertEqual(
            extract_doubao_screen_activity(
                "DOUBAO CLI\n✦ Responding… (8s • esc to interrupt)\n❯ Ask"),
            "Responding… (8s)",
        )
        self.assertEqual(
            extract_doubao_screen_activity("DOUBAO CLI\n◇ Processing\n"), "Processing"
        )
        self.assertEqual(
            extract_doubao_screen_activity("DOUBAO CLI\n◇ 读取文件内容 · Running\n"),
            "读取文件内容 · Running",
        )
        screen = (
            "DOUBAO CLI\n"
            "▍ 请读取文件\n"
            "◆ 好的，我先读取文件内容。\n"
            "◇ Processing\n"
            "◇ 读取文件内容 · Running\n"
            "◈ Running tool… (425s • esc to interrupt)\n"
            "❯  Ask Doubao to do anything\n"
            "Auto · high · E:\\work\n"
        )
        activity = extract_doubao_screen_activity(screen)
        self.assertIn("读取文件内容 · Running", activity)
        self.assertIn("Running tool… (425s)", activity)
        self.assertNotIn("esc to interrupt", activity)
        self.assertEqual(doubao_activity_elapsed_seconds(activity), 425.0)

    def test_cli_dispatch_lifecycle_reads_incrementally_and_classifies_degraded_and_ready(self):
        stamp = datetime(2026, 12, 11, 4, 47, 59)
        path = native_log_path(self.root, stamp)
        path.write_bytes(dispatch_lifecycle_row(
            86244, stamp, stage="failed", enabled=False, reason="ws closed", worker="w1",
        ))
        offsets = {}
        events = poll_doubao_dispatch_lifecycle(
            data_root=self.root, created_at=stamp.timestamp(), now=stamp.timestamp(), offsets=offsets,
        )
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["stage"], "failed")
        self.assertEqual(event["reason"], "ws closed")
        self.assertEqual(event["worker"], "w1")
        self.assertIsNotNone(event["timestamp"])
        self.assertEqual(doubao_dispatch_lifecycle_transition(event), "degraded")
        self.assertEqual(poll_doubao_dispatch_lifecycle(
            data_root=self.root, created_at=stamp.timestamp(), now=stamp.timestamp(), offsets=offsets,
        ), [])
        with path.open("ab") as stream:
            stream.write(dispatch_lifecycle_row(86244, stamp, stage="ready"))
        events = poll_doubao_dispatch_lifecycle(
            data_root=self.root, created_at=stamp.timestamp(), now=stamp.timestamp(), offsets=offsets,
        )
        self.assertEqual([e["stage"] for e in events], ["ready"])
        self.assertEqual(doubao_dispatch_lifecycle_transition(events[0]), "ready")
        for payload, expected in (
            ({"stage": "stopped"}, "degraded"),
            ({"stage": "cleanup_failed"}, "degraded"),
            ({"stage": "", "enabled": False}, "degraded"),
            ({"stage": "running", "enabled": True}, None),
            ({"stage": "ready", "enabled": False}, "ready"),
        ):
            with self.subTest(payload=payload):
                self.assertEqual(doubao_dispatch_lifecycle_transition(payload), expected)

    def test_dispatch_lifecycle_tail_is_bounded(self):
        stamp = datetime(2026, 12, 11, 4, 47, 59)
        path = native_log_path(self.root, stamp)
        path.write_bytes(dispatch_lifecycle_row(86244, stamp, stage="failed") + b"noise\n" * 90_000)
        self.assertEqual(poll_doubao_dispatch_lifecycle(
            data_root=self.root, created_at=stamp.timestamp(), now=stamp.timestamp(), offsets={},
        ), [])

    def test_error_codes_classify_to_the_engine_error_kinds(self):
        cases = {
            "Error: auth_failed: login required": "auth",
            "SESSION_EXPIRED": "auth",
            "Too many requests, retry later": "rate_limit",
            "network_offline: 网络不可用": "network",
            "server_error: 503": "server",
            "invalid_arguments: 无法识别参数 -C": "request",
            "permission_denied: 无权限写入": "auth",
        }
        for text, kind in cases.items():
            with self.subTest(text=text):
                info = detect_doubao_error(text)
                self.assertIsNotNone(info)
                self.assertEqual(info["kind"], kind)
                self.assertEqual(info["message"], text.strip().splitlines()[0])
        self.assertIsNone(detect_doubao_error("完成：见 a.txt"))
        envelope = detect_doubao_error('{"is_error": true, "errors": [{"code": "server_error"}]}')
        self.assertIsNotNone(envelope)
        self.assertEqual(envelope["kind"], "server")

    def test_assistant_prose_that_names_error_codes_is_not_an_engine_error(self):
        prose = (
            "◆ `internal_error` and `auth_failed` are the CLI's own error codes.\n"
            "A task whose title mentions internal_error still runs normally."
        )
        self.assertIsNone(detect_doubao_error(prose))
        self.assertIsNone(detect_doubao_error("auth_failed and internal_error are documented here"))
        self.assertEqual(
            detect_doubao_error("◆ 说明\n\nauth_failed: 登录已过期")["code"], "auth_failed"
        )

    def test_wide_confirmation_card_parses_actions_command_and_cursor(self):
        parsed = parse_doubao_prompt(CONFIRM_CARD_WIDE)
        self.assertEqual(parsed["kind"], "approval_request")
        self.assertEqual(parsed["options"], ["Allow once", "Reject", "Reject and stop"])
        self.assertEqual(parsed["option_actions"], ["approve_once", "deny", "deny_feedback"])
        self.assertEqual(parsed["selected_index"], 1)
        self.assertEqual(parsed["esc_action"], "stop")
        self.assertEqual(
            parsed["command"],
            "Remove-Item -Recurse -Force E:\\misc\\mcp-agent-hub\\.scratch\\doubao_probe\\risky_target_3",
        )
        self.assertEqual(
            parsed["title"], "是否允许删除 E:\\misc\\mcp-agent-hub\\.scratch\\doubao_probe\\risky_target_3？"
        )
        self.assertIn(parsed["command"], parsed["prompt"])
        self.assertIn("是否允许删除", parsed["prompt"])
        # The card identity does not change when only the cursor moves.
        moved = CONFIRM_CARD_WIDE.replace("❯ Allow once", "  Allow once").replace(
            "  Reject\n", "❯ Reject\n", 1
        )
        self.assertEqual(parse_doubao_prompt(moved)["selected_index"], 2)
        self.assertEqual(parse_doubao_prompt(moved)["signature"], parsed["signature"])

    def test_narrow_confirmation_card_keeps_wrapped_paths_uncorrupted(self):
        parsed = parse_doubao_prompt(CONFIRM_CARD_NARROW)
        self.assertIn("douba", parsed["command"])
        self.assertIn("o_probe", parsed["command"])
        self.assertNotIn("douba o_probe", parsed["command"])
        self.assertIn("risky_target", parsed["prompt"])
        self.assertIn("et_3 目录？", parsed["prompt"])
        self.assertNotIn("risky_target et_3", parsed["prompt"])
        self.assertEqual(parsed["option_actions"], ["approve_once", "deny", "deny_feedback"])

    def test_question_card_parses_radios_text_row_actions_and_free_text(self):
        parsed = parse_doubao_prompt(QUESTION_CARD)
        self.assertEqual(parsed["kind"], "question")
        self.assertEqual(parsed["prompt"], "Which environment should we deploy to?")
        self.assertEqual(parsed["options"], ["staging", "production", "Other"])
        self.assertEqual(parsed["actions"], ["Submit", "Skip", "Reject and stop"])
        self.assertEqual(parsed["action_decisions"], ["submit", "skip", "deny_feedback"])
        self.assertEqual((parsed["other_option_index"], parsed["selected_index"]), (3, 1))
        self.assertEqual(parsed["raw_options_count"], 2)
        self.assertFalse(parsed["multi_select"])
        self.assertTrue(parsed["esc_action"] == "skip")
        free_text = parse_doubao_prompt(QUESTION_CARD_FREE_TEXT)
        self.assertTrue(free_text["free_text_only"])
        self.assertEqual(free_text["options"], [])
        self.assertEqual(free_text["selected_index"], 1)

    def test_multi_select_question_records_checked_rows(self):
        parsed = parse_doubao_prompt(
            "  Which checks?\n"
            "❯ [✓] lint · Run the linter.\n"
            "  [ ] e2e\n"
            "  Submit\n"
            "  Skip\n"
            "\n"
            "  Ctrl+S submit | Space/Enter select | ↑↓ move | Esc skip\n"
        )
        self.assertTrue(parsed["multi_select"])
        self.assertEqual(parsed["checked_indices"], [1])
        self.assertEqual(parsed["options"], ["lint", "e2e"])

    def test_permissions_menu_idle_composer_prose_and_half_drawn_frames_are_not_cards(self):
        self.assertIsNone(parse_doubao_prompt(PERMISSIONS_MENU))
        self.assertIsNone(parse_doubao_prompt("◆ hi\n\n❯  Ask Doubao to do anything\n"))
        # A card that scrolled above the idle composer is scrollback, not the live prompt.
        self.assertIsNone(parse_doubao_prompt(CONFIRM_CARD_WIDE + "❯  Ask Doubao to do anything\n"))
        # A half-drawn Ink frame has no footer yet.
        self.assertIsNone(parse_doubao_prompt(CONFIRM_CARD_WIDE.rsplit("  ↑↓", 1)[0]))
        prose = (
            "◆ The CLI would draw a card like this:\n"
            "──────────────────────────────────────────\n"
            "  是否允许删除 X？\n"
            "❯ Allow once\n"
            "  Reject\n"
        )
        self.assertIsNone(parse_doubao_prompt(prose))
        # A card below an answer (its own footer) still parses.
        self.assertEqual(parse_doubao_prompt("◆ 需要你确认\n" + CONFIRM_CARD_WIDE)["kind"], "approval_request")

    def test_option_classification_treats_global_allow_as_persist(self):
        self.assertEqual(classify_doubao_option("Always allow"), "persist")
        self.assertEqual(classify_doubao_option("Allow always"), "persist")
        self.assertEqual(classify_doubao_option("[✓] 允许所有"), "persist")
        self.assertEqual(classify_doubao_option("Allow similar commands [2]"), "approve_session")
        self.assertEqual(classify_doubao_option("Allow once"), "approve_once")
        self.assertEqual(classify_doubao_option("Allow folder access once"), "approve_once")
        self.assertEqual(classify_doubao_option("Allow listed folders once"), "approve_once")
        self.assertEqual(classify_doubao_option("Reject and stop"), "deny_feedback")
        self.assertEqual(classify_doubao_option("( ) 拒绝并停止"), "deny_feedback")
        self.assertEqual(classify_doubao_option("Reject"), "deny")
        self.assertEqual(classify_doubao_option("Submit"), "submit")
        self.assertEqual(classify_doubao_option("Something new"), "deny")

    def test_chinese_negations_never_read_as_approvals(self):
        # `不允许` holds `允许`, `禁止删除` holds `删除`: a substring match would approve the call.
        self.assertEqual(classify_doubao_option("不允许"), "deny")
        self.assertEqual(classify_doubao_option("禁止删除"), "deny")
        self.assertEqual(classify_doubao_option("不同意"), "deny")
        self.assertEqual(classify_doubao_option("不批准"), "deny")
        self.assertEqual(classify_doubao_option("不继续"), "deny")
        self.assertEqual(classify_doubao_option("取消"), "deny")
        self.assertEqual(classify_doubao_option("跳过"), "deny")
        # The positive forms still approve.
        self.assertEqual(classify_doubao_option("允许"), "approve_once")
        self.assertEqual(classify_doubao_option("批准"), "approve_once")
        self.assertEqual(classify_doubao_option("继续"), "approve_once")
        self.assertEqual(classify_doubao_option("删除"), "approve_once")

    def test_a_finished_or_command_less_row_never_lends_its_command_to_the_card(self):
        def screen(above: str) -> str:
            return (
                above
                + "◇ 是否允许删除 X？\n"
                "\n"
                "─────────────────────────────\n"
                "\n"
                "  是否允许删除 X？\n"
                "❯ Allow once\n"
                "  Reject\n"
                "\n"
                "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n"
            )

        # The exact live bug: an earlier `◇ 正在执行代码 old_cmd · Done` above the turn's own
        # command-less `◇ 继续处理任务中 · Running` must not be read as this card's command.
        borrowed = parse_doubao_prompt(
            screen(
                "◇ 正在执行代码 Remove-Item -Recurse -Force E:\\old_target · Done\n"
                "◇ 继续处理任务中 · Running\n"
            )
        )
        self.assertEqual(borrowed["kind"], "approval_request")
        self.assertEqual(borrowed["command"], "")
        self.assertEqual(borrowed["title"], "是否允许删除 X？")
        self.assertNotIn("old_target", borrowed["prompt"])
        self.assertNotIn("Done", borrowed["prompt"])

        # A finished row on its own is never the pending card's command either.
        finished_only = parse_doubao_prompt(
            screen("◇ 正在执行代码 Remove-Item -Recurse -Force E:\\old_target · Done\n")
        )
        self.assertEqual(finished_only["kind"], "approval_request")
        self.assertEqual(finished_only["command"], "")
        self.assertNotIn("old_target", finished_only["prompt"])

        # The newer running command above an older finished one still wins: the scan stops at
        # finished rows, it does not skip every row that has a status suffix.
        both = parse_doubao_prompt(
            screen(
                "◇ 正在执行代码 first_cmd · Done\n"
                "◇ 正在执行代码 second_cmd · Running\n"
            )
        )
        self.assertEqual(both["command"], "second_cmd")
        self.assertIn("second_cmd", both["prompt"])

    def test_module_5501_card_reads_the_tool_and_command_from_the_rows_below_its_title(self):
        parsed = parse_doubao_prompt(CONFIRM_CARD_MODULE_5501)
        self.assertEqual(parsed["kind"], "approval_request")
        # The title is the FIRST row; `Windows`/`PowerShell` are dim details below it.
        self.assertEqual(parsed["title"], "Allow PowerShell to run a command?")
        self.assertEqual(parsed["tool"], "PowerShell")
        self.assertEqual(parsed["command"], "Remove-Item -Recurse -Force .\\build")
        self.assertEqual(parsed["options"], ["Allow once", "Reject", "Reject and stop"])
        self.assertEqual(parsed["option_actions"], ["approve_once", "deny", "deny_feedback"])
        self.assertIn("Remove-Item", parsed["prompt"])
        self.assertIn("Deletes the build folder", parsed["prompt"])
        # A different raw command is a different card.
        other = parse_doubao_prompt(CONFIRM_CARD_MODULE_5501.replace(".\\build", ".\\dist"))
        self.assertEqual(other["command"], "Remove-Item -Recurse -Force .\\dist")
        self.assertNotEqual(other["signature"], parsed["signature"])

        # A prose sentence under the tool badge ends with `。` and is never taken as a command.
        described = parse_doubao_prompt(
            "\n"
            "─────────────────────────────\n"
            "\n"
            "  Allow bash to run a command?\n"
            "  bash\n"
            "  这条命令会删除构建产物。\n"
            "❯ Allow once\n"
            "  Reject\n"
            "\n"
            "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n"
        )
        self.assertEqual(described["kind"], "approval_request")
        self.assertEqual(described["tool"], "bash")
        self.assertEqual(described["command"], "")
        self.assertIn("这条命令会删除构建产物。", described["prompt"])

    def test_folder_cards_with_different_directories_have_distinct_signatures(self):
        first = parse_doubao_prompt(folder_card("D:\\project\\a"))
        second = parse_doubao_prompt(folder_card("D:\\project\\b"))
        self.assertEqual(first["command"], "")
        self.assertEqual(first["options"], second["options"])
        self.assertEqual(first["title"], second["title"])
        self.assertIn("D:\\project\\a", first["prompt"])
        self.assertNotEqual(first["signature"], second["signature"])

    def test_body_less_confirmation_cards_differ_in_a_later_fallback_line(self):
        def card(second_line: str) -> str:
            # No heading inside the card body: the `◇` question above the rule is the fallback.
            return (
                "◇ 是否允许删除 A 中第二行提到\n"
                f"◇ {second_line}\n"
                "\n"
                "─────────────────────────────\n"
                "\n"
                "❯ Allow once\n"
                "  Reject\n"
                "\n"
                "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n"
            )

        first = parse_doubao_prompt(card("的文件？"))
        second = parse_doubao_prompt(card("的目录？"))
        self.assertEqual(first["kind"], "approval_request")
        self.assertEqual(first["title"], second["title"])
        self.assertEqual(first["title"], "是否允许删除 A 中第二行提到")
        self.assertIn("的文件？", first["prompt"])
        self.assertIn("的目录？", second["prompt"])
        self.assertNotEqual(first["signature"], second["signature"])

    def test_multi_question_cards_differ_in_a_later_question_heading(self):
        first = parse_doubao_prompt(QUESTION_CARD_MULTI)
        second = parse_doubao_prompt(QUESTION_CARD_MULTI.replace("Which region?", "Which zone?"))
        self.assertTrue(first["multi_question"])
        self.assertTrue(second["multi_question"])
        self.assertEqual(first["prompt"], second["prompt"])
        self.assertEqual(first["options"], second["options"])
        self.assertNotEqual(first["signature"], second["signature"])

    def test_question_signature_ignores_cursor_checks_typed_text_and_the_text_footer(self):
        typed = QUESTION_CARD.replace("❯ ( ) staging", "  ( ) staging").replace(
            "  ( ) Other:  [自定义描述...]", "❯ ( ) Other:  something typed"
        ).replace(
            "  Ctrl+S submit | Space/Enter select | ↑↓ move | Esc skip",
            "  Type to answer | Ctrl+S submit | Esc skip",
        )
        base = parse_doubao_prompt(QUESTION_CARD)
        moved = parse_doubao_prompt(typed)
        self.assertEqual(moved["selected_index"], 3)
        self.assertEqual(moved["signature"], base["signature"])
        checked = parse_doubao_prompt(QUESTION_CARD.replace("( ) staging", "(●) staging"))
        self.assertEqual(checked["signature"], base["signature"])
        self.assertEqual(checked["checked_indices"], [1])
        described = parse_doubao_prompt(
            QUESTION_CARD.replace("staging · Deploy", "staging · Ship it now")
        )
        self.assertNotEqual(described["signature"], base["signature"])

    def test_free_text_only_card_keeps_its_signature_when_the_cursor_moves_to_skip(self):
        card = (
            "  Anything else to keep in mind?\n"
            "❯ Answer:  [Optional]\n"
            "  Submit\n"
            "  Skip\n"
            "\n"
            "  Type to answer | Ctrl+S submit | Esc skip\n"
        )
        moved = (
            "  Anything else to keep in mind?\n"
            "  Answer:  [Optional]\n"
            "  Submit\n"
            "❯ Skip\n"
            "\n"
            "  Ctrl+S submit | Space/Enter select | ↑↓ move | Esc skip\n"
        )
        on_text = parse_doubao_prompt(card)
        on_skip = parse_doubao_prompt(moved)
        self.assertTrue(on_text["free_text_only"])
        self.assertTrue(on_skip["free_text_only"])
        self.assertEqual(on_skip["selected_index"], 3)
        self.assertEqual(on_skip["signature"], on_text["signature"])

    def test_multi_question_and_mixed_cards_are_flagged(self):
        multi = parse_doubao_prompt(QUESTION_CARD_MULTI)
        self.assertTrue(multi["multi_question"])
        self.assertEqual(multi["options"], ["staging", "production", "eu", "us"])
        self.assertEqual(
            [(row["kind"], row["label"]) for row in multi["nav_rows"]],
            [("option", "staging"), ("option", "production"), ("option", "eu"),
             ("option", "us"), ("action", "Submit"), ("action", "Skip")],
        )
        mixed = parse_doubao_prompt(QUESTION_CARD_MIXED)
        self.assertTrue(mixed["multi_question"])
        self.assertEqual(
            [(row["kind"], row["label"]) for row in mixed["nav_rows"]],
            [("text", "Answer"), ("option", "staging"), ("option", "production"),
             ("text", "Other"), ("action", "Submit"), ("action", "Skip")],
        )
        single = parse_doubao_prompt(QUESTION_CARD)
        self.assertFalse(single["multi_question"])
        free_text = parse_doubao_prompt(QUESTION_CARD_FREE_TEXT)
        self.assertFalse(free_text["multi_question"])

    def test_one_option_confirmation_card_parses(self):
        parsed = parse_doubao_prompt(CONFIRM_CARD_ONE_OPTION)
        self.assertEqual(parsed["kind"], "approval_request")
        self.assertEqual(parsed["options"], ["Reject and stop"])
        self.assertEqual(parsed["option_actions"], ["deny_feedback"])
        self.assertEqual(parsed["selected_index"], 1)

    def test_footer_wrapped_on_a_fifty_column_pty_is_joined(self):
        question = parse_doubao_prompt(QUESTION_CARD_WRAPPED_50)
        self.assertEqual(question["kind"], "question")
        self.assertEqual(question["options"], ["staging", "production"])
        self.assertEqual(question["esc_action"], "skip")
        confirm = parse_doubao_prompt(CONFIRM_CARD_WRAPPED_50)
        self.assertEqual(confirm["kind"], "approval_request")
        self.assertEqual(confirm["options"], ["Allow once", "Reject"])
        self.assertEqual(confirm["esc_action"], "stop")

    def test_queued_message_row_below_the_footer_is_chrome(self):
        """The live card parses identically with or without the queued-message row."""
        base = parse_doubao_prompt(CONFIRM_CARD_WIDE)
        self.assertIsNotNone(base)
        for queued in (QUEUED_ROW_ONLINE, QUEUED_ROW_PAUSED):
            for gap in ("", "\n"):
                with self.subTest(queued=queued, gap=gap):
                    parsed = parse_doubao_prompt(CONFIRM_CARD_WIDE + gap + queued + "\n")
                    self.assertIsNotNone(parsed)
                    self.assertEqual(parsed["kind"], "approval_request")
                    for key in ("signature", "title", "prompt", "options", "selected_index",
                                "option_actions", "command", "tool", "esc_action"):
                        self.assertEqual(parsed[key], base[key], key)
        question_base = parse_doubao_prompt(QUESTION_CARD)
        for queued in (QUEUED_ROW_ONLINE, QUEUED_ROW_PAUSED):
            parsed = parse_doubao_prompt(QUESTION_CARD + queued + "\n")
            self.assertIsNotNone(parsed)
            for key in ("signature", "title", "prompt", "options", "selected_index",
                        "option_actions", "actions", "action_decisions", "nav_rows", "esc_action"):
                self.assertEqual(parsed[key], question_base[key], key)

    def test_the_exact_online_queued_screenshot_parses_the_card(self):
        parsed = parse_doubao_prompt(CONFIRM_CARD_ONLINE_QUEUED)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["kind"], "approval_request")
        self.assertEqual(parsed["options"], ["Allow once", "Reject", "Reject and stop"])
        self.assertEqual(parsed["option_actions"], ["approve_once", "deny", "deny_feedback"])
        self.assertEqual(parsed["selected_index"], 1)
        self.assertEqual(parsed["esc_action"], "stop")
        self.assertEqual(parsed["title"], "是否允许使用 pip 将 pydantic 安装到临时目录？")
        self.assertNotIn("queued", parsed["prompt"].lower())
        self.assertNotIn("queued", parsed["signature"])

    def test_a_queued_prompt_quoting_a_card_footer_never_becomes_the_footer(self):
        """The queue row is stripped as a whole, even when its prompt text quotes a footer."""
        base = parse_doubao_prompt(CONFIRM_CARD_WIDE)
        queued = [
            "  2 queued · ↑↓ navigate | Enter / shortcut confirm | Esc stop · Ctrl+Q manage",
            "  1 queued · Ctrl+S submit | Space/Enter select | ↑↓ move | Esc skip · Ctrl+Q manage",
            "  1 queued · 按 Esc stop 取消，然后 Ctrl+Q manage…",
        ]
        for row in queued:
            with self.subTest(row=row):
                parsed = parse_doubao_prompt(CONFIRM_CARD_WIDE + row + "\n")
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed["kind"], "approval_request")
                self.assertEqual(parsed["signature"], base["signature"])
                self.assertEqual(parsed["options"], base["options"])
                self.assertNotIn("queued", parsed["prompt"].lower())

    def test_active_agent_block_below_the_footer_is_chrome(self):
        """Every active-agent header/summary shape leaves the real footer and card intact."""
        base_confirm = parse_doubao_prompt(CONFIRM_CARD_WIDE)
        base_question = parse_doubao_prompt(QUESTION_CARD)
        blocks = (
            ACTIVE_AGENTS_ONE,
            ACTIVE_AGENTS_ONE_WITH_SUMMARY,
            ACTIVE_AGENTS_THREE,
            ACTIVE_AGENTS_LOADING,
            ACTIVE_AGENTS_FAILED,
            ACTIVE_AGENTS_TRUNCATED,
        )
        for card, base, kind in ((CONFIRM_CARD_WIDE, base_confirm, "approval_request"),
                                 (QUESTION_CARD, base_question, "question")):
            for block in blocks:
                with self.subTest(block=block):
                    parsed = parse_doubao_prompt(card + block + "\n")
                    self.assertIsNotNone(parsed)
                    self.assertEqual(parsed["kind"], kind)
                    self.assertEqual(parsed["signature"], base["signature"])
                    self.assertEqual(parsed["options"], base["options"])
                    self.assertEqual(parsed["selected_index"], base["selected_index"])

    def test_queued_row_and_active_agent_block_together_are_chrome(self):
        base = parse_doubao_prompt(CONFIRM_CARD_WIDE)
        for block in (ACTIVE_AGENTS_ONE, ACTIVE_AGENTS_ONE_WITH_SUMMARY,
                      ACTIVE_AGENTS_THREE, ACTIVE_AGENTS_LOADING, ACTIVE_AGENTS_FAILED):
            for queued in (QUEUED_ROW_ONLINE, QUEUED_ROW_PAUSED):
                # `marginTop: 1` on the agent block leaves one blank row under the queue row.
                for gap in ("", "\n"):
                    with self.subTest(block=block, queued=queued, gap=gap):
                        parsed = parse_doubao_prompt(
                            CONFIRM_CARD_WIDE + queued + "\n" + gap + block + "\n"
                        )
                        self.assertIsNotNone(parsed)
                        self.assertEqual(parsed["signature"], base["signature"])
                        self.assertEqual(parsed["selected_index"], base["selected_index"])
                        self.assertEqual(parsed["command"], base["command"])

    def test_wrapped_footer_below_status_chrome_still_joins(self):
        for card, kind, esc in ((CONFIRM_CARD_WRAPPED_50, "approval_request", "stop"),
                                (CONFIRM_CARD_WRAPPED_3, "approval_request", "stop"),
                                (QUESTION_CARD_WRAPPED_50, "question", "skip")):
            for chrome in (QUEUED_ROW_ONLINE + "\n", ACTIVE_AGENTS_ONE + "\n",
                           QUEUED_ROW_ONLINE + "\n" + ACTIVE_AGENTS_THREE + "\n"):
                with self.subTest(card=card.splitlines()[0], chrome=chrome):
                    parsed = parse_doubao_prompt(card + chrome)
                    self.assertIsNotNone(parsed)
                    self.assertEqual(parsed["kind"], kind)
                    self.assertEqual(parsed["esc_action"], esc)
        three = parse_doubao_prompt(CONFIRM_CARD_WRAPPED_3 + QUEUED_ROW_ONLINE + "\n")
        self.assertEqual(three["options"], ["Allow once", "Reject"])
        self.assertNotIn("queued", three["prompt"].lower())

    def test_status_chrome_never_changes_card_identity(self):
        """The queue row appearing/disappearing must not look like a different approval."""
        card = CONFIRM_CARD_WIDE
        signatures = {
            parse_doubao_prompt(card)["signature"],
            parse_doubao_prompt(card + QUEUED_ROW_ONLINE + "\n")["signature"],
            parse_doubao_prompt(card + QUEUED_ROW_PAUSED + "\n")["signature"],
            parse_doubao_prompt(card + ACTIVE_AGENTS_THREE + "\n")["signature"],
            parse_doubao_prompt(card + QUEUED_ROW_ONLINE + "\n\n" + ACTIVE_AGENTS_THREE + "\n")["signature"],
        }
        self.assertEqual(len(signatures), 1)
        question = QUESTION_CARD
        question_signatures = {
            parse_doubao_prompt(question)["signature"],
            parse_doubao_prompt(question + QUEUED_ROW_ONLINE + "\n")["signature"],
            parse_doubao_prompt(question + QUEUED_ROW_PAUSED + "\n" + ACTIVE_AGENTS_ONE + "\n")["signature"],
        }
        self.assertEqual(len(question_signatures), 1)

    def test_history_card_above_the_idle_composer_is_still_scrollback_with_status_chrome(self):
        """A card the CLI already replaced with the composer is never the live prompt."""
        idle = "❯  Ask Doubao to do anything\nAuto · high · E:\\work\n"
        chrome_variants = (
            QUEUED_ROW_ONLINE + "\n",
            ACTIVE_AGENTS_ONE + "\n",
            ACTIVE_AGENTS_THREE + "\n",
            QUEUED_ROW_ONLINE + "\n\n" + ACTIVE_AGENTS_THREE + "\n",
            QUEUED_ROW_PAUSED + "\n" + ACTIVE_AGENTS_LOADING + "\n",
        )
        for card in (CONFIRM_CARD_WIDE, QUESTION_CARD, CONFIRM_CARD_WRAPPED_3):
            for chrome in chrome_variants:
                with self.subTest(card=card.splitlines()[0], chrome=chrome):
                    screen = card + idle + chrome
                    self.assertIsNone(parse_doubao_prompt(screen))
                    self.assertTrue(doubao_has_idle_composer(screen))
        # A historical card that also scrolled above the composer, with the queue row below it.
        self.assertIsNone(parse_doubao_prompt(CONFIRM_CARD_WIDE + idle + QUEUED_ROW_ONLINE + "\n"))

    def test_a_card_quoted_in_an_answer_with_status_chrome_is_never_the_live_card(self):
        quoted = (
            "◆ The card looks like this:\n"
            "\n"
            "```text\n"
            "──────────\n"
            "\n"
            "  Allow access to these directories?\n"
            "❯ Allow once\n"
            "  Reject\n"
            "\n"
            "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n"
            "```\n"
        )
        for chrome in (QUEUED_ROW_ONLINE + "\n", ACTIVE_AGENTS_THREE + "\n",
                       QUEUED_ROW_ONLINE + "\n\n" + ACTIVE_AGENTS_ONE + "\n"):
            self.assertIsNone(parse_doubao_prompt(quoted + chrome))
        # Prose with the card above the idle composer and the queue row at the bottom is still prose.
        prose = (
            "◆ 需要你确认时，CLI 会画出卡片：\n"
            "  是否允许删除 X？\n"
            "❯ Allow once\n"
            "  Reject\n"
            "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n"
            "❯  Ask Doubao to do anything\n"
            "Auto · high · E:\\work\n"
        )
        self.assertIsNone(parse_doubao_prompt(prose + QUEUED_ROW_ONLINE + "\n"))
        self.assertIsNone(parse_doubao_prompt(prose + QUEUED_ROW_ONLINE + "\n\n" + ACTIVE_AGENTS_ONE + "\n"))

    def test_idle_composer_and_busy_footer_stay_recognized_with_status_chrome(self):
        idle = (
            "◆ hi\n"
            "\n"
            "❯  Ask Doubao to do anything\n"
            "Auto · high · E:\\work\n"
            + QUEUED_ROW_ONLINE + "\n"
            + ACTIVE_AGENTS_THREE + "\n"
        )
        self.assertTrue(doubao_has_idle_composer(idle))
        busy = (
            "◆ hi\n"
            "\n"
            "  Submitting, waiting for confirmation… | Esc skip\n"
            + QUEUED_ROW_ONLINE + "\n\n"
            + ACTIVE_AGENTS_ONE + "\n"
        )
        self.assertTrue(doubao_card_submitting(busy))
        self.assertIsNone(parse_doubao_prompt(busy))
        # Neither region is a card, and neither region fakes the idle composer on its own.
        self.assertFalse(doubao_has_idle_composer(QUEUED_ROW_ONLINE + "\n" + ACTIVE_AGENTS_THREE + "\n"))

    def test_status_chrome_rows_alone_are_never_a_card(self):
        for screen in (
            QUEUED_ROW_ONLINE,
            QUEUED_ROW_PAUSED,
            ACTIVE_AGENTS_ONE,
            ACTIVE_AGENTS_THREE,
            ACTIVE_AGENTS_LOADING,
            ACTIVE_AGENTS_FAILED,
            QUEUED_ROW_ONLINE + "\n\n" + ACTIVE_AGENTS_THREE,
        ):
            with self.subTest(screen=screen):
                self.assertIsNone(parse_doubao_prompt(screen + "\n"))

    def test_organizer_agent_glyph_in_active_agents_block_does_not_mask_live_ui(self):
        """Doubao draws organizer sub-agents with `◆`; that chrome row is not an assistant turn."""
        organizer_block = (
            "1 active agent · Ctrl+T view agents\n"
            "◆ planner · Running · checking files\n"
        )
        base = parse_doubao_prompt(CONFIRM_CARD_WIDE)
        self.assertIsNotNone(base)
        parsed = parse_doubao_prompt(CONFIRM_CARD_WIDE + "\n" + organizer_block)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["signature"], base["signature"])
        parsed_with_queue = parse_doubao_prompt(
            CONFIRM_CARD_WIDE + QUEUED_ROW_ONLINE + "\n\n" + organizer_block
        )
        self.assertIsNotNone(parsed_with_queue)
        self.assertEqual(parsed_with_queue["signature"], base["signature"])

        idle = (
            "◆ hi\n\n"
            "❯  Ask Doubao to do anything\n"
            "Auto · high · E:\\work\n\n"
            + organizer_block
        )
        self.assertTrue(doubao_has_idle_composer(idle))
        busy = (
            "◆ hi\n\n"
            "  Submitting, waiting for confirmation… | Esc stop\n\n"
            + organizer_block
        )
        self.assertTrue(doubao_card_submitting(busy))
        self.assertFalse(
            doubao_screen_reply_after_user_prompt(
                ("▍ run the tests\n\n" + organizer_block).splitlines()
            )
        )

    def test_non_chrome_load_failed_and_queued_prose_are_not_stripped(self):
        """Other UI errors (skills picker) or prose containing `queued` fail closed."""
        self.assertIsNone(
            parse_doubao_prompt(
                CONFIRM_CARD_WIDE + "  load_failed: 无法加载技能，请使用 /skills 重试。\n"
            )
        )
        self.assertIsNone(
            parse_doubao_prompt(CONFIRM_CARD_WIDE + "  1 queued item failed\n")
        )

    def test_a_card_quoted_in_a_code_fence_is_never_the_live_card(self):
        quoted = (
            "◆ The card looks like this:\n"
            "\n"
            "```text\n"
            "──────────\n"
            "\n"
            "  Allow access to these directories?\n"
            "❯ Allow once\n"
            "  Reject\n"
            "\n"
            "  ↑↓ navigate | Enter / shortcut confirm | Esc stop\n"
            "```\n"
        )
        self.assertIsNone(parse_doubao_prompt(quoted))
        # A real card drawn below an answer still parses (it sits outside every fence).
        self.assertEqual(
            parse_doubao_prompt("◆ 需要你确认\n" + CONFIRM_CARD_WIDE)["kind"], "approval_request"
        )
        self.assertEqual(
            parse_doubao_prompt("◆ 需要你确认\n\n" + CONFIRM_CARD_WIDE)["kind"], "approval_request"
        )

    def test_idle_composer_is_only_the_live_row_and_the_busy_footer_is_recognized(self):
        self.assertTrue(
            doubao_has_idle_composer("◆ hi\n\n❯  Ask Doubao to do anything\nAuto · high · E:\\work")
        )
        prose = (
            "◆ The hint row reads: Ask Doubao to do anything, then it waits.\n"
            "──────────\n"
            "  Allow access to these directories?\n"
            "❯ Allow once\n"
            "  Reject\n"
        )
        self.assertFalse(doubao_has_idle_composer(prose))
        self.assertTrue(
            doubao_card_submitting("◆ hi\n\n  Submitting, waiting for confirmation… | Esc skip\n")
        )
        self.assertFalse(doubao_card_submitting("◆ hi\n\n❯  Ask Doubao to do anything\n"))

    def test_binary_resolution_prefers_the_native_exe(self):
        native = self.root / "doubao_cli" / "app" / "current" / "doubao.exe"
        native.parent.mkdir(parents=True)
        native.write_bytes(b"")
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}):
            self.assertEqual(resolve_doubao_binary(), str(native))
            self.assertEqual(resolve_doubao_binary("custom.exe"), str(native))
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "empty")}), \
                patch("doubao_session_record.shutil.which", return_value=None):
            self.assertEqual(resolve_doubao_binary("my-doubao.exe"), "my-doubao.exe")
            self.assertEqual(resolve_doubao_binary(), "doubao")


class ConsolePythonExecutableTests(unittest.TestCase):
    """The `pythonw.exe` hub must still write console (`python.exe`) commands into engine configs."""

    def test_pythonw_maps_to_its_sibling_console_interpreter(self):
        root = Path(tempfile.mkdtemp(prefix="hub-pythonw-"))
        try:
            (root / "python.exe").write_text("", encoding="utf-8")
            pythonw = root / "pythonw.exe"
            pythonw.write_text("", encoding="utf-8")
            self.assertEqual(_console_python_executable(str(pythonw)), str(root / "python.exe"))
            # The console build maps to itself; asking twice is idempotent.
            self.assertEqual(
                _console_python_executable(str(root / "python.exe")), str(root / "python.exe")
            )
            # A build with no sibling console interpreter is returned as given.
            absent = root / "no-twin" / "pythonw.exe"
            self.assertEqual(_console_python_executable(str(absent)), str(absent))
        finally:
            shutil.rmtree(root, ignore_errors=True)


class DoubaoDiscoveryTests(TempCase):
    def test_model_list_is_parsed_with_per_model_efforts(self):
        binary = self.root / "doubao.exe"
        binary.write_bytes(b"")
        stdout = json.dumps(
            {
                "type": "result", "subtype": "success", "is_error": False,
                "result": {"type": "model_list", "models": [
                    {"id": "9", "name": "Auto", "is_default": True,
                     "efforts": ["low", "medium", "high"], "default_effort": "high"},
                    {"id": "glm", "name": "GLM 5.4", "is_default": False,
                     "efforts": ["high", "max"], "default_effort": "max"},
                ]},
            }
        )
        with patch("model_discovery.resolve_doubao_binary", return_value=str(binary)), \
                patch("model_discovery.subprocess.run",
                      return_value=SimpleNamespace(returncode=0, stdout=stdout, stderr="[cli-chat] log")) as run:
            entry = AgentModelDiscovery()._discover_doubao()
        self.assertTrue(entry["installed"])
        self.assertEqual(entry["available_models"], ["9", "glm"])
        self.assertEqual(entry["default_model"], "9")
        self.assertEqual(entry["default_thinking_level"], "high")
        self.assertEqual(entry["available_thinking_levels"], ["low", "medium", "high", "max"])
        self.assertEqual(entry["model_details"][1]["supported_thinking_levels"], ["high", "max"])
        self.assertEqual(entry["model_details"][1]["default_thinking_level"], "max")
        self.assertEqual(entry["cli_flags_template"], {"model": "--model", "thinking": "--effort"})
        self.assertEqual(run.call_args.args[0][:4], [str(binary), "model", "list", "--json"])
        self.assertEqual(run.call_args.kwargs["timeout"], 12.0)
        self.assertEqual(run.call_args.kwargs["env"]["DOUBAO_CLI_NO_UPDATE_CHECK"], "1")

    def test_no_default_flag_takes_the_first_model(self):
        binary = self.root / "doubao.exe"
        binary.write_bytes(b"")
        stdout = json.dumps({"result": {"models": [
            {"id": "a", "name": "A", "efforts": ["low"]},
            {"id": "b", "name": "B", "efforts": []},
        ]}})
        with patch("model_discovery.resolve_doubao_binary", return_value=str(binary)), \
                patch("model_discovery.subprocess.run",
                      return_value=SimpleNamespace(returncode=0, stdout=stdout, stderr="")):
            entry = AgentModelDiscovery()._discover_doubao()
        self.assertEqual((entry["default_model"], entry["default_thinking_level"]), ("a", "low"))

    def test_missing_binary_malformed_json_and_login_errors_are_reported(self):
        with patch("model_discovery.resolve_doubao_binary", return_value=str(self.root / "missing.exe")), \
                patch("model_discovery.subprocess.run") as run:
            entry = AgentModelDiscovery()._discover_doubao()
        self.assertFalse(entry["installed"])
        self.assertEqual(entry["available_models"], [])
        self.assertEqual(entry["discovery_error"], "doubao binary not found")
        run.assert_not_called()

        binary = self.root / "doubao.exe"
        binary.write_bytes(b"")
        with patch("model_discovery.resolve_doubao_binary", return_value=str(binary)), \
                patch("model_discovery.subprocess.run",
                      return_value=SimpleNamespace(returncode=0, stdout="not json", stderr="")):
            broken = AgentModelDiscovery()._discover_doubao()
        self.assertTrue(broken["installed"])
        self.assertEqual(broken["discovery_error"], "doubao model list returned no JSON")

        with patch("model_discovery.resolve_doubao_binary", return_value=str(binary)), \
                patch("model_discovery.subprocess.run",
                      return_value=SimpleNamespace(
                          returncode=0,
                          stdout=json.dumps({"type": "result", "is_error": True, "result": "not logged in"}),
                          stderr="")):
            denied = AgentModelDiscovery()._discover_doubao()
        self.assertTrue(denied["installed"])
        self.assertEqual(denied["available_models"], [])
        self.assertEqual(denied["discovery_error"], "not logged in")


class DoubaoLaunchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="hub-doubao-launch-")
        self.root = Path(self.temp.name)
        profiles = self.root / "profiles.json"
        profiles.write_text('{"profiles":{}}', encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        self.hub.load_profiles(discovery=DISCOVERY)
        self.fake = FakeTerminal()
        self.hub.core = self.fake
        await self.hub.start()

    async def asyncTearDown(self):
        await self.hub.archive_all_sessions_on_shutdown()
        self.temp.cleanup()

    def test_engine_is_registered_with_a_tui_profile(self):
        for engine in (KNOWN_ENGINES, RESUME_ENGINES, APPROVAL_ENGINES):
            self.assertIn("doubao", engine)
        profile = self.hub.profiles["doubao"]
        self.assertEqual(profile["engine"], "doubao")
        self.assertEqual(profile["kind"], "tui")
        self.assertEqual(profile["task_mode"], "pty_input")
        self.assertEqual(profile["startup_delay_sec"], 3.0)
        self.assertEqual(profile["submit_key"], "\r")
        self.assertTrue(profile["enabled"])

    def test_ready_banner_is_the_composer_phrase_on_the_block_art_screen(self):
        # The live 120x36 ConPTY draws the title as Unicode block art, never as "DOUBAO CLI".
        startup_screen = (
            "█▀▄ █▀█ █ █ █▀▄ █▀█ █▀█\n"
            "█▄▀ █▄█ █▄█ █▄█ █▀█ █▄█\n"
            "\n"
            "Ask Doubao to do anything\n"
            "❯  Ask Doubao to do anything\n"
            "Auto · high · E:\\work\n"
        )
        self.assertEqual(TUI_READY_BANNERS["doubao"], "Ask Doubao to do anything")
        self.assertNotIn("DOUBAO CLI", startup_screen)
        self.assertTrue(
            self.hub._tui_banner_visible(
                SimpleNamespace(), startup_screen, TUI_READY_BANNERS["doubao"]
            )
        )

    def test_cwd_leads_every_business_flag(self):
        launch = self.hub.resolve_launch("doubao", cwd=str(self.root))
        args = launch["args"]
        self.assertEqual(args[:2], ["-C", str(self.root)])
        self.assertEqual(args.index("--permission-mode"), 2)
        self.assertEqual(args[3], "ask_risky")
        self.assertIn("--model", args)
        self.assertIn("--effort", args)
        self.assertEqual(launch["approval_mode"], "ask")
        self.assertEqual(launch["env"]["DOUBAO_CLI_NO_UPDATE_CHECK"], "1")

    def test_profile_duplicates_the_hub_owns_are_replaced(self):
        self.hub.profiles["doubao"]["args"] = [
            "-C", "D:\\elsewhere",
            "--model", "stale",
            "--permission-mode", "always_allow",
            "--dangerously-bypass-approvals-and-sandbox",
        ]
        args = self.hub.resolve_launch("doubao", cwd=str(self.root), approval_mode="ask")["args"]
        self.assertEqual(args[0:2], ["-C", str(self.root)])
        self.assertEqual(args.count("-C"), 1)
        self.assertEqual(args.count("--model"), 1)
        self.assertEqual(args[args.index("--model") + 1], "9")
        self.assertEqual(args.count("--permission-mode"), 1)
        self.assertEqual(args[args.index("--permission-mode") + 1], "ask_risky")
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", args)
        self.assertNotIn("always_allow", args)

    def test_bypass_and_auto_modes_never_send_both_flags(self):
        auto = self.hub.resolve_launch("doubao", cwd=str(self.root), approval_mode="auto")
        self.assertEqual(auto["approval_mode"], "ask")
        self.assertIn("--permission-mode", auto["args"])
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", auto["args"])
        bypass = self.hub.resolve_launch("doubao", cwd=str(self.root), approval_mode="bypass")
        self.assertTrue(bypass["bypass_approvals"])
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", bypass["args"])
        self.assertNotIn("--permission-mode", bypass["args"])

    def test_extra_args_are_accepted_and_env_override_wins(self):
        launch = self.hub.resolve_launch(
            "doubao", cwd=str(self.root), extra_args=["--custom", "value"],
            env={"DOUBAO_CLI_NO_UPDATE_CHECK": "0"},
        )
        self.assertEqual(launch["args"][-2:], ["--custom", "value"])
        self.assertEqual(launch["env"]["DOUBAO_CLI_NO_UPDATE_CHECK"], "0")

    def test_resume_leads_with_cwd_and_carries_the_conversation_id(self):
        snapshot = dict(self.hub.resolve_launch("doubao", cwd=str(self.root)))
        snapshot["args"] = list(snapshot["args"])
        record = {
            "engine": "doubao", "profile_id": "doubao", "cwd": str(self.root),
            "profile_snapshot": snapshot,
            "conversation_ref": {"session_id": "38455800358", "cwd": str(self.root)},
        }
        built = self.hub.build_resume_launch(record)
        args = built["args"]
        self.assertEqual(args[:2], ["-C", str(self.root)])
        self.assertEqual(args.count("-C"), 1)
        self.assertEqual(args.index("--resume"), 2)
        self.assertEqual(args[3], "38455800358")
        self.assertEqual(built["message_mode"], "pty_input")
        self.assertEqual(built["env"]["DOUBAO_CLI_NO_UPDATE_CHECK"], "1")
        self.assertEqual(self.hub.compute_resumable(record), (True, ""))
        missing = dict(record, conversation_ref={"session_id": "  "})
        self.assertFalse(self.hub.compute_resumable(missing)[0])

    async def test_resumed_session_keeps_the_conversation_ref(self):
        snapshot = dict(self.hub.resolve_launch("doubao", cwd=str(self.root)))
        ref = {"session_id": "38455800358", "cwd": str(self.root)}
        record = {
            "engine": "doubao", "profile_id": "doubao", "profile_name": "豆包 CLI",
            "cwd": str(self.root), "title": "t", "created_at": time.time(),
            "profile_snapshot": snapshot, "conversation_ref": ref,
        }
        built = self.hub.build_resume_launch(record)
        sess = await self.hub._make_resumed_session(
            "doubao-resumed", record, record["profile_snapshot"], ref, built
        )
        self.assertEqual(sess.engine, "doubao")
        self.assertEqual(sess.conversation_ref, ref)
        self.assertEqual(sess.resume_count, 1)

    def test_unsupported_boundaries_are_rejected_not_ignored(self):
        # Session MCP itself is supported now (Hub session pool); the inherited-source list and a
        # bare shell interpreter are the two shapes it still refuses.
        with self.assertRaisesRegex(ValueError, "disabled_mcp_servers"):
            self.hub.resolve_launch(
                "doubao", cwd=str(self.root), disabled_mcp_servers=["x"])
        with self.assertRaisesRegex(ValueError, "shell"):
            self.hub.resolve_launch(
                "doubao", cwd=str(self.root), mcp_servers={"x": {"command": "cmd"}})
        shared = Path(__file__).parent / "docs"
        with self.assertRaisesRegex(ValueError, "extra_roots"):
            self.hub.resolve_launch("doubao", cwd=str(self.root), extra_roots=[str(shared)])
        with self.assertRaisesRegex(ValueError, "自动压缩阈值"):
            self.hub.resolve_launch("doubao", cwd=str(self.root), compaction_threshold="70%")
        self.assertNotIn("doubao", SUPPORTED_CONTEXT_ENGINES)
        self.assertIsNone(
            resolve_native_transcript_path("doubao", {"conversation_ref": {"session_id": "x"}})
        )

    def test_localappdata_doubao_state_is_never_an_extra_root(self):
        from spawn_extra_roots import normalize_extra_roots
        candidate = Path(os.environ.get("LOCALAPPDATA") or "") / "doubao_cli"
        if not candidate.is_dir():
            self.skipTest("no doubao_cli folder on this machine")
        with self.assertRaises(ValueError):
            normalize_extra_roots([str(candidate)])


class _FakeDoubaoConfirmCard:
    """A real 2.37.2 confirmation card: unnumbered rows, arrows clamp at both ends.

    The renderer dispatches a row only on `e.shortcut === t`; the 2.37.2 server sends no digit
    shortcuts, so a digit does nothing and only the cursor plus Enter confirms a row.
    """

    def __init__(self, options=("Allow once", "Reject", "Reject and stop"), *, ignore_arrows=False,
                 close_after_reads=0, closes_on_enter=True,
                 busy_until_closed=False,
                 question="是否允许删除 E:\\misc\\risky_target_3？",
                 command="Remove-Item -Recurse -Force E:\\misc\\risky_target_3") -> None:
        self.options = list(options)
        self.selected = 0
        self.ignore_arrows = ignore_arrows
        self.close_after_reads = close_after_reads
        self.closes_on_enter = closes_on_enter
        self.busy_until_closed = busy_until_closed
        self.question = question
        self.command = command
        self.entered_on = None
        self.submitting = False
        self.closed = False
        self._linger = None
        self.keys = []

    def on_key(self, text: str) -> None:
        self.keys.append(text)
        if self.closed:
            return
        if text == "\x1b[B" and not self.ignore_arrows:
            self.selected = min(len(self.options) - 1, self.selected + 1)
        elif text == "\x1b[A" and not self.ignore_arrows:
            self.selected = max(0, self.selected - 1)
        elif text == "\r" and self.closes_on_enter:
            self.entered_on = self.selected
            self._close()
        elif text == "\x1b":
            self.entered_on = self.selected
            self._close()

    def _close(self) -> None:
        # The real card repaints its footer as `Submitting, waiting for confirmation…` while it
        # closes; `busy_until_closed` keeps it there until the test closes it.
        self.submitting = True
        if self.busy_until_closed:
            return
        self._linger = self.close_after_reads
        if self._linger <= 0:
            self.closed = True

    def render(self, *, decrement: bool = True) -> str:
        if decrement and self._linger is not None:
            if self._linger <= 0:
                self.closed = True
            else:
                self._linger -= 1
        if self.closed:
            return "◆ 完成\n\n❯  Ask Doubao to do anything\n"
        rows = [
            "◇ 正在执行代码 " + self.command + " · Running",
            "◇ " + self.question,
            "",
            "─" * 60,
            "",
            "  " + self.question,
        ]
        for index, label in enumerate(self.options):
            rows.append(("❯ " if index == self.selected else "  ") + label)
        footer = (
            "Submitting, waiting for confirmation… | Esc stop"
            if self.submitting
            else "↑↓ navigate | Enter / shortcut confirm | Esc stop"
        )
        rows += ["", "", "  " + footer]
        return "\n".join(rows) + "\n"


class _FakeDoubaoQuestionCard:
    """A real 2.37.2 `ask` card: radio/text rows, Submit/Skip/Reject actions, Ctrl+S submits.

    The renderer dispatches an option only on `e.shortcut === t` and the server sends none, so a
    digit is a no-op here too; the cursor (`❯`) is what selects, and `Ctrl+U` clears a text row.
    """

    def __init__(self, options=("staging", "production"), *, other=True, free_text=False,
                 actions=("Submit", "Skip", "Reject and stop"), ignore_arrows=False,
                 close_after_reads=0, drop_enter=0, multi_select=False, prechecked=(),
                 initial_text="", vanish_on_type=False, busy_until_closed=False,
                 prompt="Which environment should we deploy to?") -> None:
        self.options = list(options)
        self.other = other
        self.free_text = free_text
        self.actions = list(actions)
        self.ignore_arrows = ignore_arrows
        self.close_after_reads = close_after_reads
        self.drop_enter = drop_enter
        self.multi_select = multi_select
        self.vanish_on_type = vanish_on_type
        self.busy_until_closed = busy_until_closed
        self.prompt = prompt
        self.selected = 0
        self.typed = initial_text
        self.checked = list(prechecked)
        self.submitting = False
        self.closed = False
        self._linger = None
        self.keys = []

    def nav(self):
        rows = []
        if self.free_text:
            rows.append(("text", ""))
        else:
            rows.extend(("option", label) for label in self.options)
            if self.other:
                rows.append(("text", "Other"))
        rows.extend(("action", label) for label in self.actions)
        return rows

    def on_key(self, text: str) -> None:
        self.keys.append(text)
        if self.closed:
            return
        rows = self.nav()
        if text == "\x1b[B" and not self.ignore_arrows:
            self.selected = min(len(rows) - 1, self.selected + 1)
        elif text == "\x1b[A" and not self.ignore_arrows:
            self.selected = max(0, self.selected - 1)
        elif text == "\r":
            kind, label = rows[self.selected]
            if kind == "option":
                if self.drop_enter > 0:
                    self.drop_enter -= 1
                    return
                if self.multi_select:
                    self.checked = (
                        [c for c in self.checked if c != label]
                        if label in self.checked else [*self.checked, label]
                    )
                else:
                    self.checked = [label]
            elif kind == "action" and (label != "Submit" or self.checked or self.typed):
                self.entered_on = label
                self._close()
        elif text == "\x13":
            self.entered_on = "submit"
            self._close()
        elif text == "\x1b":
            self.entered_on = "esc"
            self._close()
        elif rows[self.selected][0] == "text":
            if text == "\x15":
                # Module 5501: `i.ctrl && "u" === t` replaces the whole buffer with "".
                self.typed = ""
            else:
                self.typed += text

    def _close(self) -> None:
        self.submitting = True
        if self.busy_until_closed:
            return
        self._linger = self.close_after_reads
        if self._linger <= 0:
            self.closed = True

    def render(self, *, decrement: bool = True) -> str:
        if decrement and self._linger is not None:
            if self._linger <= 0:
                self.closed = True
            else:
                self._linger -= 1
        if self.closed or (self.vanish_on_type and self.typed):
            return "◆ 完成\n\n❯  Ask Doubao to do anything\n"
        rows = ["  (required) " + self.prompt]
        rows.extend(self._render_nav())
        if self.submitting:
            footer = "Submitting, waiting for confirmation… | Esc skip"
        elif self.free_text or self.nav()[self.selected][0] == "text":
            footer = "Type to answer | Ctrl+S submit | Esc skip"
        else:
            footer = "Ctrl+S submit | Space/Enter select | ↑↓ move | Esc skip"
        rows += ["", "  " + footer]
        return "\n".join(rows) + "\n"

    def _render_nav(self):
        rows = []
        if self.free_text:
            text = ("Answer: " + self.typed) if self.typed else "Answer:  [Optional]"
            rows.append(("❯ " if self.selected == 0 else "  ") + text)
        else:
            for index, label in enumerate(self.options):
                if self.multi_select:
                    mark = "✓" if label in self.checked else " "
                    row = f"[{mark}] {label}"
                else:
                    mark = "●" if label in self.checked else " "
                    row = f"({mark}) {label}"
                rows.append(("❯ " if index == self.selected else "  ") + row)
            if self.other:
                index = len(self.options)
                text = "Other: " + self.typed if self.typed else "Other:  [自定义描述...]"
                rows.append(("❯ " if index == self.selected else "  ") + "( ) " + text)
        base = 1 if self.free_text else len(self.options) + (1 if self.other else 0)
        for offset, action in enumerate(self.actions):
            rows.append(("❯ " if base + offset == self.selected else "  ") + action)
        return rows


class _FakeStaticCard:
    """A fixed card screen (multi-question / mixed / quoted cases); a confirming key closes it."""

    def __init__(self, screen: str) -> None:
        self.screen = screen
        self.closed = False
        self.keys: list = []

    def on_key(self, text: str) -> None:
        self.keys.append(text)
        if text in ("\r", "\x13", "\x1b"):
            self.closed = True

    def render(self, *, decrement: bool = True) -> str:
        if self.closed:
            return "◆ 完成\n\n❯  Ask Doubao to do anything\n"
        return self.screen


class DoubaoWatcherTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="hub-doubao-watch-")
        self.root = Path(self.temp.name)
        profiles = self.root / "profiles.json"
        profiles.write_text('{"profiles":{}}', encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        self.fake = FakeTerminal()
        self.hub.core = self.fake
        await self.hub.start()
        self.data_root = self.root / "doubao_cli"
        self.data_root.mkdir()
        self.tasks = []

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.hub.archive_all_sessions_on_shutdown()
        self.temp.cleanup()

    def session(self, suffix: str = "") -> AgentSession:
        sid = f"doubao-native{suffix}"
        sess = AgentSession(sid, "doubao", "doubao", "tui", "Doubao fixture", str(self.root),
                            "unused", [], core=self.fake)
        sess.engine = "doubao"
        sess.status = "running"
        self.fake.spawn(sid, ["fixture"])
        sess._loop = asyncio.get_running_loop()
        self.hub.sessions[sid] = sess
        self.hub._on_core_tick()
        return sess

    def conversation(self, sess: AgentSession, conversation_id: str = "777") -> Path:
        folder = (
            self.data_root / "agent_mode" / "u1" / "workspace" / ".sessions" / conversation_id
            / "agents" / "a1" / "system"
        )
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "assignment.md").write_text(
            f"# Assignment\n[Hub Session: session_id={sess.session_id}]\n", encoding="utf-8"
        )
        trajectory = folder / "trajectory.jsonl"
        trajectory.touch()
        return trajectory

    def append(self, path: Path, *rows):
        with path.open("a", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    def completed_events(self, sess: AgentSession):
        return [
            event for event in self.hub.worker_events
            if event.get("session_id") == sess.session_id and event.get("type") == "turn_completed"
        ]

    async def until(self, condition, timeout: float = 8.0):
        async with asyncio.timeout(timeout):
            while not condition():
                await asyncio.sleep(0.05)

    async def run_turn(self, sess: AgentSession, *, trajectory: Path):
        self.fake.set_screen(sess.session_id, BUSY_SCREEN)
        await asyncio.sleep(0.7)
        self.append(
            trajectory,
            {"role": "assistant", "content": "先检查目录",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "bash", "arguments": "{\"command\":\"ls\"}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "a.txt"},
            {"role": "assistant", "content": "完成：见 a.txt"},
        )
        self.fake.set_screen(sess.session_id, idle_screen("完成：见 a.txt"))

    async def test_busy_screen_updates_live_activity_without_fabricating_step_or_persisting(self):
        sess = self.session("-activity")
        sess.current_activity = "Running initial task: 检查目录"
        self.fake.set_screen(
            sess.session_id,
            "DOUBAO CLI\n"
            "◇ 读取文件内容 · Running\n"
            "◈ Running tool… (425s • esc to interrupt)\n"
            "❯  Ask Doubao to do anything\n"
            "Auto · high · E:\\work",
        )
        with patch.object(self.hub, "persist_session", wraps=self.hub.persist_session) as persist:
            self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
            await self.until(lambda: "Running tool… (425s)" in sess.current_activity)
            await asyncio.sleep(0.7)
        self.assertIn("读取文件内容", sess.current_activity)
        self.assertNotIn("Step ", sess.current_activity)
        self.assertEqual(sess.step_count, 0)
        self.assertEqual(persist.call_count, 0)
        self.assertEqual(
            [event for event in self.hub.worker_events
             if event.get("session_id") == sess.session_id
             and event.get("type") in ("tool_call", "tool_result")],
            [],
        )

    async def test_activity_refresh_respects_pending_steering_and_recovery_guards(self):
        sess = self.session("-activity-guards")
        sess.current_activity = "Running initial task: keep"
        busy = (
            "DOUBAO CLI\n"
            "✦ Responding… (8s • esc to interrupt)\n"
            "❯  Ask Doubao to do anything\n"
            "Auto · high · E:\\work"
        )
        self.fake.set_screen(sess.session_id, busy)
        sess.pending_interaction = {"request_id": "req-1", "kind": "approval_request"}
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
        await asyncio.sleep(0.9)
        self.assertEqual(sess.current_activity, "Running initial task: keep")
        sess.pending_interaction = None
        sess.current_activity = "Steering message from parent: hi"
        sess.last_injection = {"ok": None, "reason": "submitting", "pending": True,
                               "mode": "parent_message"}
        await asyncio.sleep(0.9)
        self.assertEqual(sess.current_activity, "Steering message from parent: hi")
        sess.last_injection = {"ok": True, "reason": "confirmed", "mode": "parent_message"}
        sess.current_activity = "豆包共享服务断开，正在自动恢复（第 1/3 次）..."
        await asyncio.sleep(0.9)
        self.assertEqual(sess.current_activity, "豆包共享服务断开，正在自动恢复（第 1/3 次）...")
        sess.current_activity = "Reconnecting — waiting for the network"
        await asyncio.sleep(0.9)
        self.assertEqual(sess.current_activity, "Reconnecting — waiting for the network")
        sess.current_activity = "交互空闲"
        await self.until(lambda: "Responding… (8s)" in sess.current_activity)

    async def test_trajectory_step_activity_is_preserved_until_stalled_then_timer_appended(self):
        sess = self.session("-activity-stall")
        trajectory = self.conversation(sess)
        sess.resume_attach = True
        sess.conversation_ref = {
            "session_id": "777", "cwd": str(self.root), "transcript_path": str(trajectory),
        }
        self.fake.set_screen(
            sess.session_id,
            "DOUBAO CLI\n"
            "◇ 继续处理任务中 · Running\n"
            "◈ Running tool… (425s • esc to interrupt)\n"
            "❯  Ask Doubao to do anything\n"
            "Auto · high · E:\\work",
        )
        elapsed = 0.0
        with patch("session_manager.time", wraps=time) as clock:
            clock.time.side_effect = lambda: time.time() + elapsed
            self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
            await self.until(lambda: sess.transcript_path == trajectory)
            self.append(trajectory, {
                "role": "assistant",
                "tool_calls": [{"id": "c1", "type": "function",
                                "function": {"name": "read_file",
                                             "arguments": "{\"path\":\"a.txt\"}"}}],
            })
            await self.until(
                lambda: sess.step_count == 1
                and sess.current_activity.startswith("Step 1: Executing tool [read_file]")
            )
            await asyncio.sleep(0.7)
            self.assertTrue(sess.current_activity.startswith("Step 1: Executing tool [read_file]"))
            self.assertNotIn("Running tool…", sess.current_activity)
            self.assertNotIn("继续处理任务中", sess.current_activity)
            elapsed = 6.0
            await self.until(lambda: "Running tool… (425s)" in sess.current_activity)
        self.assertTrue(sess.current_activity.startswith("Step 1: Executing tool [read_file]"))
        self.assertNotIn("继续处理任务中", sess.current_activity)

    async def test_dispatch_lifecycle_degradation_warns_without_restarting_service(self):
        sess = self.session("-dispatch-degraded")
        sess.resume_attach = True
        sess.conversation_ref = {
            "session_id": "missing-conversation", "cwd": str(self.root), "export_rows": 1,
        }
        sess._doubao_export_rows = 1
        sess.last_injection = {"ok": True, "mode": "startup_task", "reason": "confirmed"}
        sess._turn_submitted_for_turn_id = sess.turn_id
        self.fake.set_screen(
            sess.session_id,
            "DOUBAO CLI\n"
            "◈ Running tool… (425s • esc to interrupt)\n"
            "❯  Ask Doubao to do anything\n"
            "Auto · high · E:\\work",
        )
        stamp = datetime.now()
        log = native_log_path(self.data_root, stamp)
        log.write_bytes(dispatch_lifecycle_row(
            86244, stamp, stage="failed", enabled=False, reason="ws closed", worker="w9",
        ))
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
        await self.until(lambda: "WS 推送可能已降级" in sess.current_activity)
        degraded = self.hub.doubao_dispatch_degraded
        self.assertTrue(degraded.get("degraded"))
        self.assertEqual(degraded.get("reason"), "ws closed")
        self.assertEqual(degraded.get("worker"), "w9")
        self.assertIsNotNone(degraded.get("timestamp"))
        self.assertIn("Running tool… (425s)", sess.current_activity)
        self.assertIn("doubao.exe --type=service", sess.current_activity)
        self.assertEqual(self.fake.kill_calls, [])
        self.assertIsNotNone(getattr(sess, "_doubao_ws_degraded_warning", None))
        with log.open("ab") as stream:
            stream.write(dispatch_lifecycle_row(86244, stamp, stage="ready"))
        await self.until(lambda: not self.hub.doubao_dispatch_degraded)
        await self.until(lambda: "WS 推送可能已降级" not in sess.current_activity)
        self.assertIn("Running tool… (425s)", sess.current_activity)

    async def test_native_id_attaches_delayed_main_and_subagent_trajectories_after_five_minutes(self):
        sess = self.session("-delayed-files")
        trajectory = self.conversation(sess, "native")
        trajectory.with_name("assignment.md").write_bytes(b"")
        trajectory.unlink()
        stamp = datetime.now()
        native_log_path(self.data_root, stamp).write_bytes(native_log_row(sess.pid, stamp, cid="native"))
        self.fake.set_screen(sess.session_id, BUSY_SCREEN + "\nSession: stale-screen-id")
        elapsed = 0.0
        with patch("session_manager.time", wraps=time) as clock:
            clock.time.side_effect = lambda: time.time() + elapsed
            self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
            await self.until(lambda: sess.conversation_ref.get("session_id") == "native")
            self.assertIsNone(sess.transcript_path)
            self.assertFalse(sess.conversation_ref.get("transcript_path"))
            self.append(trajectory, {"role": "assistant", "tool_calls": [
                {"id": "main", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
            ]})
            elapsed = 301.0
            await self.until(lambda: sess.step_count == 1)
            self.assertEqual(sess.transcript_path, trajectory)
            self.assertEqual(sess.conversation_ref.get("transcript_path"), str(trajectory))
            self.assertEqual(self.hub._claimed_transcripts[self.hub._transcript_key(trajectory)], sess.session_id)
            sub = self.sub_trajectory(trajectory)
            self.append(sub, {"role": "assistant", "tool_calls": [
                {"id": "sub", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
            ]})
            elapsed += 6
            await self.until(lambda: sess.step_count == 2)
            self.assertEqual(set(sess.conversation_ref["trajectory_paths"]), {str(trajectory), str(sub)})

    async def test_conversation_discovery_continues_after_five_minutes(self):
        sess = self.session("-delayed-id")
        self.fake.set_screen(sess.session_id, BUSY_SCREEN)
        elapsed = 0.0
        with patch("session_manager.time", wraps=time) as clock, \
             patch("session_manager.find_doubao_session_by_marker", wraps=find_doubao_session_by_marker) as find:
            clock.time.side_effect = lambda: time.time() + elapsed
            self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
            await self.until(lambda: find.call_count == 1)
            self.assertFalse(sess.conversation_ref.get("session_id"))
            stamp = datetime.now()
            native_log_path(self.data_root, stamp).write_bytes(native_log_row(sess.pid, stamp, cid="late"))
            elapsed = 301.0
            await self.until(lambda: sess.conversation_ref.get("session_id") == "late")

    async def test_null_overwritten_placeholder_allows_turn_completion(self):
        sess = self.session("-null-placeholder")
        trajectory = self.conversation(sess, "null-placeholder")
        self.fake.set_screen(sess.session_id, BUSY_SCREEN)
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
        await self.until(lambda: sess.transcript_path == trajectory)
        self.append(trajectory, {"role": "assistant", "content": "A completed answer"})
        self.fake.set_screen(sess.session_id, idle_screen("A completed answer").replace(
            "Ask Doubao to do anything", "(null)oubao to do anything"))
        await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.final_response, "A completed answer")
        self.assertEqual(sess.final_response_source, "doubao_native")
        self.assertEqual(len(self.completed_events(sess)), 1)
        for line in ("", "Ask Doubao to do anything", "  (null)oubao to do anything  "):
            self.assertTrue(_doubao_composer_is_idle(line))
        for line in (None, "A draft", "(null)oubao to do anything else"):
            self.assertFalse(_doubao_composer_is_idle(line))

    def test_null_overwritten_placeholder_variants_all_count_as_idle(self):
        # Nit 2 (R2): `(null)` can overwrite the whole placeholder or any leading part of it; only a
        # `(null)` remainder that is the placeholder's own tail is idle, never a real draft.
        for line in ("", "Ask Doubao to do anything", "(null)oubao to do anything",
                     "(null)bao to do anything", "Ask Doubao to do anything(null)",
                     "  (null)Doubao to do anything  "):
            with self.subTest(line=line):
                self.assertTrue(_doubao_composer_is_idle(line))
        for line in ("(null)hello", "real draft", "(null)", "(null)oubao to do anything else", None):
            with self.subTest(line=line):
                self.assertFalse(_doubao_composer_is_idle(line))

    async def test_tool_turn_completes_from_the_trajectory(self):
        sess = self.session("-tool")
        trajectory = self.conversation(sess)
        sess.resume_attach = True
        sess.conversation_ref = {"session_id": "777", "cwd": str(self.root), "transcript_path": str(trajectory)}
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
        await self.run_turn(sess, trajectory=trajectory)
        await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.final_response, "完成：见 a.txt")
        self.assertEqual(sess.final_response_source, "doubao_native")
        self.assertTrue(sess.completion_reported)
        self.assertGreaterEqual(sess.step_count, 1)
        self.assertEqual([e["content"] for e in self.hub.worker_events
                          if e["session_id"] == sess.session_id and e["type"] == "turn_completed"],
                         ["完成：见 a.txt"])

    async def test_pure_text_turn_completes_from_export(self):
        sess = self.session("-text")
        trajectory = self.conversation(sess, "888")
        sess.resume_attach = True
        sess.conversation_ref = {"session_id": "888", "cwd": str(self.root), "transcript_path": str(trajectory)}
        # The resume seeding sees the pre-turn export (empty here); the turn then adds a row.
        exported = []
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
        with patch("session_manager.export_doubao_session",
                   side_effect=lambda *a, **k: list(exported)) as export:
            self.fake.set_screen(sess.session_id, BUSY_SCREEN)
            await asyncio.sleep(0.7)
            exported.append({"query": "q", "response": "导出的纯文本答案"})
            self.fake.set_screen(sess.session_id, idle_screen("导出的纯文本答案"))
            await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.final_response, "导出的纯文本答案")
        self.assertEqual(sess.final_response_source, "doubao_export")
        export.assert_called()

    async def test_resumed_replay_never_completes_the_new_turn(self):
        sess = self.session("-resume-replay")
        trajectory = self.conversation(sess, "901")
        # The archive predates the export counter: it says nothing, while the cloud view already
        # holds both earlier turns. The resumed TUI replays them onto the screen as well.
        sess.resume_attach = True
        sess.conversation_ref = {"session_id": "901", "cwd": str(self.root), "transcript_path": str(trajectory)}
        replayed = (
            "DOUBAO CLI\n"
            "▍ 第一轮的问题\n◆ DOUBAO_LIVE_OK_1 41\n"
            "▍ 第二轮的问题\n◆ DOUBAO_LIVE_OK_2 42\n"
            "❯  Ask Doubao to do anything\nAuto · high · E:\\work"
        )
        exported = [
            {"query": "第一轮的问题", "response": "DOUBAO_LIVE_OK_1 41"},
            {"query": "第二轮的问题", "response": "DOUBAO_LIVE_OK_2 42"},
        ]
        self.fake.set_screen(sess.session_id, replayed)
        with patch("session_manager.export_doubao_session", return_value=exported):
            self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
            await self.until(lambda: sess.conversation_ref.get("export_rows") == 2)
            # Two idle settle windows plus several export probes: Turn 3 has not run yet.
            await asyncio.sleep(2.5)
            self.assertEqual(sess.status, "running")
            self.assertEqual(self.completed_events(sess), [])
            self.assertIsNone(sess.final_response)
            # Turn 3 lands: only its own new answer may complete the turn.
            self.append(trajectory, {"role": "assistant", "content": "第三轮答案"})
            self.fake.set_screen(sess.session_id, idle_screen("第三轮答案"))
            await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.final_response, "第三轮答案")
        self.assertEqual(sess.final_response_source, "doubao_native")
        # The native turn counted its export row for the next resume.
        self.assertEqual(sess.conversation_ref.get("export_rows"), 3)

    async def test_startup_submission_pending_holds_turn_completion(self):
        sess = self.session("-startup-pending")
        trajectory = self.conversation(sess, "902")
        sess.resume_attach = True
        # A resume whose archive already counts one turn: the seeding is skipped, so only the
        # startup gate keeps the replayed row from ending the new turn.
        sess.conversation_ref = {
            "session_id": "902", "cwd": str(self.root), "transcript_path": str(trajectory),
            "export_rows": 1,
        }
        sess._doubao_export_rows = 1
        sess._startup_inject_pending = True
        sess.last_task = "第三轮的问题"
        self.fake.set_screen(sess.session_id, idle_screen("上一轮答案"))
        exported = [
            {"query": "上一轮的问题", "response": "上一轮答案"},
            {"query": "第三轮的问题", "response": "新一轮答案"},
        ]
        with patch("session_manager.export_doubao_session", return_value=exported):
            self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
            await asyncio.sleep(2.0)
            self.assertEqual(sess.status, "running")
            self.assertEqual(self.completed_events(sess), [])
            # The startup text is submitted: the grown export row may now end the turn.
            sess._startup_inject_pending = False
            await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.final_response, "新一轮答案")
        self.assertEqual(sess.final_response_source, "doubao_export")

    async def test_startup_task_clears_the_injection_gate(self):
        sess = self.session("-startup-clear")
        self.fake.set_screen(sess.session_id, idle_screen("上一轮答案"))
        # The spawn sites set this before scheduling the startup task (see create_session and
        # _resume_process_session); its finally must clear it for every engine, doubao included.
        sess._startup_inject_pending = True
        await self.hub._auto_handle_tui_startup_and_trust(sess, None, 0.0, "\r")
        self.assertFalse(sess._startup_inject_pending)

    async def test_screen_reply_is_the_last_resort(self):
        sess = self.session("-screen")
        sess.resume_attach = True
        sess.conversation_ref = {"session_id": "", "cwd": str(self.root)}
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root / "empty")))
        self.fake.set_screen(sess.session_id, BUSY_SCREEN)
        await asyncio.sleep(0.7)
        self.fake.set_screen(sess.session_id, idle_screen("屏幕答案"))
        await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.final_response, "屏幕答案")
        self.assertEqual(sess.final_response_source, "doubao_screen")

    async def test_engine_error_ends_the_turn_as_an_error(self):
        sess = self.session("-error")
        trajectory = self.conversation(sess, "999")
        sess.resume_attach = True
        sess.conversation_ref = {"session_id": "999", "cwd": str(self.root), "transcript_path": str(trajectory)}
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
        self.fake.set_screen(sess.session_id, BUSY_SCREEN)
        await asyncio.sleep(0.7)
        self.fake.set_screen(
            sess.session_id,
            "DOUBAO CLI\n◆ 正在运行构建\n\nError: auth_failed: 登录已过期\n❯  Ask Doubao to do anything\nAuto · high · E:\\work",
        )
        await self.until(lambda: sess.last_turn_outcome == "error")
        self.assertEqual(sess.status, "completed")
        self.assertEqual(sess.final_response_source, "engine_error")
        self.assertEqual((sess.last_turn_error or {}).get("kind"), "auth")
        self.assertIn("auth", sess.final_response)

    async def test_fresh_spawn_binds_the_marked_conversation(self):
        sess = self.session("-marker")
        trajectory = self.conversation(sess, "555")
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
        self.fake.set_screen(sess.session_id, BUSY_SCREEN)
        await asyncio.sleep(0.7)
        self.append(trajectory, {"role": "assistant", "content": "标记答案"})
        self.fake.set_screen(sess.session_id, idle_screen("标记答案"))
        await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.conversation_ref.get("session_id"), "555")
        self.assertEqual(sess.transcript_path, trajectory)
        self.assertEqual(sess.final_response, "标记答案")
        self.assertEqual(sess.final_response_source, "doubao_native")

    def attach_card(self, sess: AgentSession, card):
        def write(text):
            card.on_key(text)
            self.fake.set_screen(sess.session_id, card.render())
            return True
        sess.write_input = write
        self.fake.set_screen(sess.session_id, card.render(decrement=False))
        return card

    async def register(self, sess: AgentSession, *, backdate: bool = True):
        interaction = await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIsNotNone(interaction)
        if backdate:
            # The card has been on screen for a while; Ink's 400 ms guard is over.
            interaction["created_at"] = time.time() - 2.0
        return interaction

    def approval_events(self, sess: AgentSession):
        return [
            event for event in self.hub.get_worker_events(sess.session_id, 0)
            if event.get("type") == "approval_request"
        ]

    async def test_a_card_without_a_raw_command_is_opaque_and_warns_against_blind_approval(self):
        sess = self.session("-opaque")
        card = self.attach_card(sess, _FakeStaticCard(OPAQUE_CONFIRM_CARD))
        interaction = await self.register(sess)
        self.assertEqual(interaction["kind"], "approval_request")
        self.assertEqual(interaction["metadata"]["command"], "")
        self.assertTrue(interaction["metadata"]["opaque_command"])
        content = self.approval_events(sess)[-1]["content"]
        self.assertIn(
            "Warning: Opaque approval (no raw command exposed by engine; summary only).", content
        )
        self.assertIn("WARNING: No raw command text was exposed by the engine", content)
        self.assertIn("Do NOT blindly approve", content)
        self.assertNotIn("answer this one", content)
        # The card still waits for the parent, and answering it still sends exactly one Enter.
        self.assertEqual(sess.status, "waiting_parent")
        result = await self.hub.respond_to_interaction(sess.session_id, decision="approve")
        self.assertTrue(result["delivered"])
        self.assertEqual(result["response_state"], "confirmed")
        self.assertEqual(card.keys, ["\r"])

    async def test_a_card_with_a_parsed_command_keeps_the_normal_approval_text(self):
        sess = self.session("-command-known")
        self.attach_card(sess, _FakeStaticCard(CONFIRM_CARD_WIDE))
        interaction = await self.register(sess)
        self.assertNotIn("opaque_command", interaction["metadata"])
        self.assertIn("Remove-Item", interaction["metadata"]["command"])
        content = self.approval_events(sess)[-1]["content"]
        self.assertIn("answer this one", content)
        self.assertNotIn("Opaque approval", content)
        self.assertNotIn("Do NOT blindly approve", content)

    async def test_confirmation_card_registers_and_approve_sends_enter_only(self):
        sess = self.session("-approval")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard())
        interaction = await self.register(sess)
        self.assertEqual(interaction["kind"], "approval_request")
        self.assertEqual(interaction["options"], ["Allow once", "Reject", "Reject and stop"])
        self.assertEqual(interaction["metadata"]["prompt_signature"], parse_doubao_prompt(card.render(decrement=False))["signature"])
        self.assertIn("Remove-Item", interaction["prompt"])
        self.assertEqual(sess.status, "waiting_parent")
        result = await self.hub.respond_to_interaction(sess.session_id, decision="approve")
        self.assertTrue(result["delivered"])
        self.assertEqual(result["response_state"], "confirmed")
        self.assertEqual(card.keys, ["\r"])
        self.assertEqual(card.entered_on, 0)
        self.assertIsNone(sess.pending_interaction)

    async def test_deny_moves_the_cursor_to_reject_before_enter_and_never_sends_a_digit(self):
        from session_manager import ApprovalDenyReasonRequired

        sess = self.session("-deny")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard())
        await self.register(sess)
        # Agent entry refuses bare deny with deny_reason_required and writes nothing.
        with self.assertRaises(ApprovalDenyReasonRequired):
            await self.hub.respond_to_interaction(
                sess.session_id, decision="deny", require_principle=True
            )
        self.assertEqual(card.keys, [])
        # Human console bare deny (require_principle=False) succeeds with no follow-up or hold.
        result = await self.hub.respond_to_interaction(sess.session_id, decision="deny")
        self.assertEqual(result["approval_action"], "deny")
        self.assertNotIn("deny_reason_delivery", result)
        self.assertEqual(getattr(sess, "_deny_feedback_hold_until", 0.0), 0.0)
        self.assertEqual(card.keys, ["\x1b[B", "\r"])
        self.assertEqual(card.entered_on, 1)
        self.assertFalse(any(key in ("1", "2", "3", "4") for key in card.keys))
        self.assertEqual(result["response_state"], "confirmed")

    async def test_deny_feedback_navigates_to_reject_and_stop_without_inline_text(self):
        sess = self.session("-deny-feedback")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard())
        await self.register(sess)
        result = await self.hub.respond_to_interaction(sess.session_id, decision="deny", custom_input="do not")
        self.assertEqual(card.keys, ["\x1b[B", "\x1b[B", "\r"])
        self.assertEqual(card.entered_on, 2)
        self.assertTrue(any("拒绝反馈" in note for note in result["notes"]))

    async def test_approve_session_uses_allow_similar_and_never_always_allow(self):
        sess = self.session("-approve-session")
        card = self.attach_card(
            sess,
            _FakeDoubaoConfirmCard(
                options=("Allow once", "Allow similar commands", "Always allow", "Reject")
            ),
        )
        await self.register(sess)
        result = await self.hub.respond_to_interaction(sess.session_id, decision="approve_session")
        self.assertEqual(card.keys, ["\x1b[B", "\r"])
        self.assertEqual(card.entered_on, 1)
        self.assertEqual(result["approval_action"], "approve_session")

        # An explicit option_index on the persistent global allow is refused, never sent.
        second = self.session("-persist")
        persist = self.attach_card(
            second, _FakeDoubaoConfirmCard(options=("Allow once", "Always allow", "Reject"))
        )
        await self.register(second)
        result = await self.hub.respond_to_interaction(second.session_id, option_index=2)
        self.assertEqual(persist.keys, ["\r"])
        self.assertEqual(persist.entered_on, 0)
        self.assertEqual(result["approval_action"], "approve_once")
        self.assertTrue(any("全局" in note for note in result["notes"]))

    async def test_degraded_and_unsafe_cards_never_approve(self):
        # No `Allow similar`: a session approval degrades to Allow once.
        sess = self.session("-degrade")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard(options=("Allow once", "Reject")))
        await self.register(sess)
        result = await self.hub.respond_to_interaction(sess.session_id, decision="approve_session")
        self.assertEqual(card.keys, ["\r"])
        self.assertEqual(result["approval_action"], "approve_once")
        self.assertTrue(any("降级" in note for note in result["notes"]))

        # A persistent-only card has no approvable row: nothing is sent.
        only_persist = self.session("-persist-only")
        stubborn = self.attach_card(only_persist, _FakeDoubaoConfirmCard(options=("Always allow", "Reject")))
        await self.register(only_persist)
        with self.assertRaises(ValueError):
            await self.hub.respond_to_interaction(only_persist.session_id, decision="approve")
        self.assertEqual(stubborn.keys, [])

    async def test_cursor_that_cannot_move_aborts_without_enter(self):
        sess = self.session("-stuck")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard(ignore_arrows=True))
        await self.register(sess)
        with self.assertRaises(ValueError):
            await self.hub.respond_to_interaction(
                sess.session_id, option_index=2, deny_reason="不要删除构建目录"
            )
        self.assertNotIn("\r", card.keys)
        self.assertEqual(card.keys, ["\x1b[B", "\x1b[B"])
        self.assertEqual(getattr(sess, "_deny_feedback_hold_until", 0.0), 0.0)

    async def test_stale_card_sends_nothing(self):
        sess = self.session("-stale")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard())
        await self.register(sess)
        card.closed = True
        self.fake.set_screen(sess.session_id, card.render())
        with self.assertRaises(ValueError):
            await self.hub.respond_to_interaction(sess.session_id, decision="approve")
        self.assertEqual(card.keys, [])

    async def test_slow_closing_card_is_unconfirmed_then_confirmed_by_polling(self):
        sess = self.session("-slow")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard(close_after_reads=100))
        await self.register(sess)
        result = await self.hub.respond_to_interaction(sess.session_id, decision="approve")
        self.assertEqual(result["response_state"], "unconfirmed")
        pending = sess.pending_interaction
        self.assertIsNotNone(pending)
        self.assertFalse(self.hub._request_awaits_parent(sess.session_id, pending["request_id"]))
        with self.assertRaises(ValueError):
            await self.hub.respond_to_interaction(sess.session_id, decision="approve")
        # The card finally leaves the screen: the background poll confirms and clears it.
        card.closed = True
        self.fake.set_screen(sess.session_id, card.render())
        await self.hub.poll_tui_screen_interactions_once(sess)
        await asyncio.sleep(0.2)
        await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIsNone(sess.pending_interaction)
        self.assertEqual(pending["metadata"]["response_state"], "confirmed")
        # A following identical card is a new request, detected at once.
        again = _FakeDoubaoConfirmCard()
        self.attach_card(sess, again)
        interaction = await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIsNotNone(interaction)
        self.assertNotEqual(interaction["request_id"], pending["request_id"])

    async def test_externally_dismissed_card_clears_after_grace(self):
        sess = self.session("-external")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard(close_after_reads=1000))
        pending = await self.register(sess)
        card.closed = True
        self.fake.set_screen(sess.session_id, "◆ 完成\n")
        await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIs(sess.pending_interaction, pending)
        self.assertEqual(sess.status, "waiting_parent")
        await asyncio.sleep(1.05)
        await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIsNone(sess.pending_interaction)
        self.assertEqual(sess.status, "running")

    async def test_externally_dismissed_card_with_idle_composer_clears_at_once(self):
        sess = self.session("-external-idle")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard())
        await self.register(sess)
        card.closed = True
        self.fake.set_screen(sess.session_id, card.render())
        await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIsNone(sess.pending_interaction)
        self.assertEqual(sess.status, "running")

    async def test_question_option_selection_submits_with_ctrl_s(self):
        sess = self.session("-question-option")
        card = self.attach_card(sess, _FakeDoubaoQuestionCard())
        interaction = await self.register(sess)
        self.assertEqual(interaction["kind"], "question")
        self.assertEqual(interaction["options"], ["staging", "production", "Other"])
        await self.hub.respond_to_interaction(sess.session_id, option_index=2)
        self.assertEqual(card.keys, ["\x1b[B", "\r", "\x13"])
        self.assertEqual(card.checked, ["production"])

    async def test_question_other_row_takes_text_and_ctrl_s(self):
        sess = self.session("-question-other")
        card = self.attach_card(sess, _FakeDoubaoQuestionCard())
        await self.register(sess)
        await self.hub.respond_to_interaction(sess.session_id, custom_input="staging-2")
        # `\x15` is the renderer's own Ctrl+U clear before the text goes in.
        self.assertEqual(card.keys, ["\x1b[B", "\x1b[B", "\x15", "staging-2", "\x13"])
        self.assertEqual(card.typed, "staging-2")

    async def test_question_deny_skips_with_escape(self):
        sess = self.session("-question-deny")
        card = self.attach_card(sess, _FakeDoubaoQuestionCard())
        await self.register(sess)
        result = await self.hub.respond_to_interaction(sess.session_id, decision="deny")
        self.assertEqual(card.keys, ["\x1b"])
        self.assertEqual(card.entered_on, "esc")
        self.assertEqual(result["response_state"], "confirmed")

    async def test_free_text_question_takes_text_and_ctrl_s(self):
        sess = self.session("-question-text")
        card = self.attach_card(
            sess,
            _FakeDoubaoQuestionCard(options=(), other=False, free_text=True, prompt="Anything else?"),
        )
        await self.register(sess)
        await self.hub.respond_to_interaction(sess.session_id, custom_input="no further notes")
        self.assertEqual(card.keys, ["\x15", "no further notes", "\x13"])
        self.assertEqual(card.typed, "no further notes")

    async def test_ink_input_guard_delays_the_first_key(self):
        sess = self.session("-guard")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard())
        await self.register(sess, backdate=False)
        started = time.monotonic()
        await self.hub.respond_to_interaction(sess.session_id, decision="approve")
        self.assertGreaterEqual(time.monotonic() - started, 0.5)
        self.assertEqual(card.keys, ["\r"])

    # ── Review remediations ─────────────────────────────────────────────────────────────────

    async def test_assistant_prose_naming_error_codes_completes_as_an_answer(self):
        sess = self.session("-prose")
        trajectory = self.conversation(sess, "801")
        sess.resume_attach = True
        sess.conversation_ref = {
            "session_id": "801", "cwd": str(self.root), "transcript_path": str(trajectory),
        }
        reply = "`internal_error` and `auth_failed` are the CLI's own error codes."
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
        self.fake.set_screen(sess.session_id, BUSY_SCREEN)
        await asyncio.sleep(0.7)
        self.append(trajectory, {"role": "assistant", "content": reply})
        self.fake.set_screen(sess.session_id, idle_screen(reply))
        await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.final_response, reply)
        self.assertEqual(sess.final_response_source, "doubao_native")
        self.assertNotEqual(sess.last_turn_outcome, "error")
        self.assertIsNone(sess.last_turn_error)

    async def test_worked_for_mid_turn_stays_running_without_output(self):
        sess = self.session("-worked")
        sess.resume_attach = True
        sess.conversation_ref = {"session_id": "", "cwd": str(self.root)}
        self.fake.set_screen(sess.session_id, idle_screen("第一轮答案"))
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root / "empty")))
        await asyncio.sleep(0.8)
        self.fake.set_screen(
            sess.session_id,
            "DOUBAO CLI\n◆ 第一轮答案\n✦ Worked for 12s\n❯  Ask Doubao to do anything\nAuto · high · E:\\work",
        )
        await asyncio.sleep(2.5)
        self.assertEqual(sess.status, "running")
        self.assertEqual(self.completed_events(sess), [])

    async def test_new_turn_never_reuses_the_previous_screen_answer(self):
        sess = self.session("-two-turns")
        sess.resume_attach = True
        sess.conversation_ref = {"session_id": "", "cwd": str(self.root)}
        self.fake.set_screen(
            sess.session_id,
            "DOUBAO CLI\n❯  Ask Doubao to do anything\nAuto · high · E:\\work",
        )
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root / "empty")))
        await asyncio.sleep(0.8)
        self.fake.set_screen(sess.session_id, idle_screen("完成：见 a.txt"))
        await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.final_response, "完成：见 a.txt")
        self.assertEqual(len(self.completed_events(sess)), 1)

        # Turn 2: no trajectory row and no export; the screen still shows turn 1's answer.
        self.hub.begin_new_turn(sess, status="running")
        self.fake.set_screen(sess.session_id, idle_screen("完成：见 a.txt"))
        await asyncio.sleep(2.2)
        self.assertEqual(sess.status, "running")
        self.assertEqual(len(self.completed_events(sess)), 1)
        self.assertEqual(sess.final_response, "完成：见 a.txt")

        # Turn 2 renders its own `◆` block: now it completes with THAT answer, not turn 1's.
        self.fake.set_screen(sess.session_id, idle_screen("完成：见 b.txt"))
        await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.final_response, "完成：见 b.txt")
        self.assertEqual(sess.final_response_source, "doubao_screen")
        self.assertEqual(len(self.completed_events(sess)), 2)

    async def test_fast_turn_completes_without_any_busy_frame(self):
        sess = self.session("-fast")
        trajectory = self.conversation(sess, "778")
        sess.resume_attach = True
        sess.conversation_ref = {
            "session_id": "778", "cwd": str(self.root), "transcript_path": str(trajectory),
        }
        self.fake.set_screen(sess.session_id, idle_screen("旧答案"))
        with patch("session_manager.export_doubao_session", return_value=None):
            self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
            await asyncio.sleep(1.0)
            # The whole turn starts and finishes between two polls: no busy frame is ever drawn.
            self.append(trajectory, {"role": "assistant", "content": "瞬时答案"})
            self.fake.set_screen(sess.session_id, idle_screen("瞬时答案"))
            await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.final_response, "瞬时答案")
        self.assertEqual(sess.final_response_source, "doubao_native")

    async def test_processing_answer_above_idle_prompt_completes(self):
        sess = self.session("-processing")
        trajectory = self.conversation(sess, "802")
        sess.resume_attach = True
        sess.conversation_ref = {
            "session_id": "802", "cwd": str(self.root), "transcript_path": str(trajectory),
        }
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
        self.fake.set_screen(sess.session_id, BUSY_SCREEN)
        await asyncio.sleep(0.7)
        self.append(trajectory, {"role": "assistant", "content": "Processing is complete"})
        self.fake.set_screen(sess.session_id, idle_screen("Processing is complete"))
        await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.final_response, "Processing is complete")
        self.assertEqual(sess.final_response_source, "doubao_native")

    async def test_claiming_a_transcript_keeps_export_rows_and_cwd(self):
        sess = self.session("-claim-merge")
        trajectory = self.conversation(sess, "779")
        sess.conversation_ref = {"export_rows": 7, "cwd": str(self.root)}
        self.assertTrue(await self.hub._claim_transcript(sess, trajectory))
        self.assertEqual(sess.conversation_ref.get("session_id"), "779")
        self.assertEqual(sess.conversation_ref.get("export_rows"), 7)
        self.assertEqual(sess.conversation_ref.get("cwd"), str(self.root))

    async def test_rediscovering_a_trajectory_keeps_export_rows_and_cwd(self):
        sess = self.session("-rediscover")
        sess.conversation_ref = {"export_rows": 7, "cwd": str(self.root)}
        self.fake.set_screen(
            sess.session_id,
            "DOUBAO CLI\n❯  Ask Doubao to do anything\nAuto · high · E:\\work",
        )
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
        self.conversation(sess, "556")
        await self.until(lambda: sess.conversation_ref.get("session_id") == "556")
        self.assertEqual(sess.conversation_ref.get("export_rows"), 7)
        self.assertEqual(sess.conversation_ref.get("cwd"), str(self.root))
        self.assertEqual(sess.conversation_ref.get("transcript_path"), str(sess.transcript_path))

    async def test_a_screen_guess_is_corrected_by_the_marker_and_its_claim_released(self):
        # Minor 2 (R2): a screen-derived id is a guess. Once its trajectory is attached, a fresh
        # assignment marker for the real conversation must still switch to it -- releasing the old
        # claim and reading the real conversation's trajectory from there on.
        sess = self.session("-screen-corrected")
        stale_dir = (self.data_root / "agent_mode" / "u1" / "workspace" / ".sessions"
                     / "screen-guess" / "agents" / "a1" / "system")
        stale_dir.mkdir(parents=True)
        stale = stale_dir / "trajectory.jsonl"
        stale.touch()
        self.fake.set_screen(
            sess.session_id,
            "DOUBAO CLI\nSession: screen-guess\n❯  Ask Doubao to do anything\nAuto · high · E:\\work",
        )
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
        await self.until(lambda: sess.transcript_path == stale)
        self.assertEqual(sess.conversation_ref.get("session_id"), "screen-guess")
        self.assertEqual(self.hub._claimed_transcripts[self.hub._transcript_key(stale)], sess.session_id)
        real = self.conversation(sess, "real-conversation")
        await self.until(lambda: sess.transcript_path == real)
        self.assertEqual(sess.conversation_ref.get("session_id"), "real-conversation")
        self.assertEqual(set(sess.conversation_ref["trajectory_paths"]), {str(real)})
        self.assertNotIn(self.hub._transcript_key(stale), self.hub._claimed_transcripts)
        self.append(real, {"role": "assistant", "content": "答案来自真正的对话"})
        await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.final_response, "答案来自真正的对话")
        self.assertEqual(sess.final_response_source, "doubao_native")

    async def test_a_stale_screen_guessed_answer_never_stands_in_for_the_real_one(self):
        # Major (R3): rebinding away from a screen-guessed conversation also drops that conversation's
        # turn text, so its assistant row can never be published as the real conversation's answer.
        sess = self.session("-screen-stale-text")
        stale_dir = (self.data_root / "agent_mode" / "u1" / "workspace" / ".sessions"
                     / "screen-guess" / "agents" / "a1" / "system")
        stale_dir.mkdir(parents=True)
        stale = stale_dir / "trajectory.jsonl"
        stale.touch()
        self.fake.set_screen(
            sess.session_id,
            "DOUBAO CLI\nSession: screen-guess\n❯  Ask Doubao to do anything\nAuto · high · E:\\work",
        )
        with patch("session_manager.export_doubao_session", return_value=None):
            self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
            await self.until(lambda: sess.transcript_path == stale)
            # The guessed conversation answers while the turn is still busy: its text is held.
            self.fake.set_screen(sess.session_id, BUSY_SCREEN)
            self.append(stale, {"role": "assistant", "content": "屏幕猜测对话自己的答案"})
            await asyncio.sleep(0.6)
            real = self.conversation(sess, "real-conversation")
            await self.until(lambda: sess.transcript_path == real)
            # The real conversation answers on screen only: the stale text must not stand in for it.
            self.fake.set_screen(sess.session_id, idle_screen("真正的对话的答案"))
            await self.until(lambda: sess.status == "completed")
        self.assertEqual(sess.final_response, "真正的对话的答案")
        self.assertEqual(sess.final_response_source, "doubao_screen")


    # ── Second review: conflicting parameters, card identity, races, timeouts ───────────────

    async def test_deny_with_an_allowing_option_index_is_a_conflict(self):
        sess = self.session("-conflict-deny")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard())
        await self.register(sess)
        with self.assertRaises(ValueError) as raised:
            await self.hub.respond_to_interaction(sess.session_id, decision="deny", option_index=1)
        self.assertIn("冲突", str(raised.exception))
        self.assertEqual(card.keys, [])
        self.assertNotIn("response_state", (sess.pending_interaction or {})["metadata"])

        # `Always allow` is an allow as well, so naming it next to a deny is the same conflict.
        second = self.session("-conflict-persist")
        persist = self.attach_card(
            second, _FakeDoubaoConfirmCard(options=("Allow once", "Always allow", "Reject"))
        )
        await self.register(second)
        with self.assertRaises(ValueError):
            await self.hub.respond_to_interaction(second.session_id, decision="deny", option_index=2)
        self.assertEqual(persist.keys, [])

    async def test_approve_with_a_rejecting_option_index_is_a_conflict_and_retry_still_works(self):
        sess = self.session("-conflict-approve")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard())
        await self.register(sess)
        with self.assertRaises(ValueError):
            await self.hub.respond_to_interaction(sess.session_id, decision="approve", option_index=2)
        self.assertEqual(card.keys, [])
        # Nothing was claimed or sent: the parent may retry the same card cleanly.
        result = await self.hub.respond_to_interaction(sess.session_id, decision="approve")
        self.assertEqual(result["response_state"], "confirmed")
        self.assertEqual(card.keys, ["\r"])

    async def test_a_card_that_another_one_replaced_is_never_answered(self):
        sess = self.session("-folder-replaced")
        first = self.attach_card(sess, _FakeStaticCard(folder_card("D:\\project\\a")))
        pending = await self.register(sess)
        second = self.attach_card(sess, _FakeStaticCard(folder_card("D:\\project\\b")))
        self.assertNotEqual(
            parse_doubao_prompt(first.render(decrement=False))["signature"],
            parse_doubao_prompt(second.render(decrement=False))["signature"],
        )
        with self.assertRaises(ValueError):
            await self.hub.respond_to_interaction(sess.session_id, decision="approve")
        self.assertEqual(first.keys, [])
        self.assertEqual(second.keys, [])
        self.assertIs(sess.pending_interaction, pending)
        self.assertNotIn("response_state", pending["metadata"])

    async def test_a_slow_card_replaced_during_confirmation_never_poisons_the_new_one(self):
        sess = self.session("-race-replaced")
        first = self.attach_card(sess, _FakeDoubaoConfirmCard(close_after_reads=100))
        old = await self.register(sess)
        task = asyncio.create_task(
            self.hub.respond_to_interaction(sess.session_id, decision="approve")
        )
        await self.until(lambda: "\r" in first.keys)
        second = self.attach_card(
            sess, _FakeDoubaoConfirmCard(question="是否允许删除另一个目标？", command="cmd-2")
        )
        result = await task
        self.assertEqual(result["response_state"], "confirmed")
        self.assertEqual(first.entered_on, 0)
        self.assertEqual(second.keys, [])
        # The replacement registers as its own request, still waiting for the parent.
        pending = await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIsNotNone(pending)
        self.assertNotEqual(pending["request_id"], old["request_id"])
        self.assertNotIn("response_state", pending["metadata"])
        self.assertTrue(self.hub._request_awaits_parent(sess.session_id, pending["request_id"]))
        self.assertEqual(second.keys, [])

    async def test_concurrent_responses_write_exactly_one_enter(self):
        sess = self.session("-concurrent-same")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard())
        await self.register(sess)
        results = await asyncio.gather(
            self.hub.respond_to_interaction(sess.session_id, decision="approve"),
            self.hub.respond_to_interaction(sess.session_id, decision="approve"),
            return_exceptions=True,
        )
        self.assertEqual(card.keys.count("\r"), 1)
        self.assertEqual(sum(1 for r in results if not isinstance(r, Exception)), 1)
        self.assertEqual(sum(1 for r in results if isinstance(r, ValueError)), 1)

        # Conflicting decisions: whichever claims first is the only one that writes.
        other = self.session("-concurrent-conflict")
        other_card = self.attach_card(other, _FakeDoubaoConfirmCard())
        await self.register(other)
        results = await asyncio.gather(
            self.hub.respond_to_interaction(other.session_id, decision="approve"),
            self.hub.respond_to_interaction(other.session_id, decision="deny"),
            return_exceptions=True,
        )
        self.assertEqual(other_card.keys.count("\r"), 1)
        self.assertEqual(sum(1 for r in results if isinstance(r, ValueError)), 1)
        self.assertEqual(sum(1 for r in results if not isinstance(r, Exception)), 1)

    async def test_multi_question_and_mixed_cards_refuse_answers_but_allow_a_deny(self):
        sess = self.session("-multi-answer")
        card = self.attach_card(sess, _FakeStaticCard(QUESTION_CARD_MULTI))
        await self.register(sess)
        with self.assertRaises(ValueError) as raised:
            await self.hub.respond_to_interaction(sess.session_id, option_index=1)
        self.assertIn("多问题", str(raised.exception))
        self.assertEqual(card.keys, [])
        result = await self.hub.respond_to_interaction(sess.session_id, decision="deny")
        self.assertEqual(card.keys, ["\x1b"])
        self.assertEqual(result["response_state"], "confirmed")

        mixed = self.session("-mixed-answer")
        mixed_card = self.attach_card(mixed, _FakeStaticCard(QUESTION_CARD_MIXED))
        await self.register(mixed)
        with self.assertRaises(ValueError):
            await self.hub.respond_to_interaction(mixed.session_id, custom_input="staging")
        self.assertEqual(mixed_card.keys, [])

    async def test_out_of_range_option_index_never_falls_back_to_the_first_option(self):
        for index in (99, 0):
            sess = self.session(f"-range-{index}")
            card = self.attach_card(sess, _FakeDoubaoQuestionCard())
            await self.register(sess)
            with self.assertRaises(ValueError) as raised:
                await self.hub.respond_to_interaction(sess.session_id, option_index=index)
            self.assertIn("超出范围", str(raised.exception))
            self.assertEqual(card.keys, [])

    async def test_other_row_takes_custom_input_and_clears_the_previous_text(self):
        sess = self.session("-other-clear")
        card = self.attach_card(sess, _FakeDoubaoQuestionCard(initial_text="old"))
        await self.register(sess)
        await self.hub.respond_to_interaction(
            sess.session_id, option_index=3, custom_input="canary"
        )
        self.assertEqual(card.keys, ["\x1b[B", "\x1b[B", "\x15", "canary", "\x13"])
        self.assertEqual(card.typed, "canary")
        self.assertEqual(card.entered_on, "submit")

    async def test_other_row_without_custom_input_is_refused(self):
        sess = self.session("-other-empty")
        card = self.attach_card(sess, _FakeDoubaoQuestionCard())
        await self.register(sess)
        with self.assertRaises(ValueError) as raised:
            await self.hub.respond_to_interaction(sess.session_id, option_index=3)
        self.assertIn("custom_input", str(raised.exception))
        self.assertEqual(card.keys, [])

    async def test_a_stuck_unconfirmed_card_is_reopened_under_a_new_request_id(self):
        sess = self.session("-unconfirmed-timeout")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard(close_after_reads=100))
        old = await self.register(sess)
        result = await self.hub.respond_to_interaction(sess.session_id, decision="approve")
        self.assertEqual(result["response_state"], "unconfirmed")
        self.assertTrue(doubao_card_submitting(card.render(decrement=False)))
        # The busy footer is gone but the card is still drawn: the answer never landed natively.
        card.submitting = False
        self.fake.set_screen(sess.session_id, card.render(decrement=False))
        with patch("session_manager.DOUBAO_UNCONFIRMED_TIMEOUT_SEC", 0.0):
            await self.hub.poll_tui_screen_interactions_once(sess)
        pending = sess.pending_interaction
        self.assertIsNotNone(pending)
        self.assertNotEqual(pending["request_id"], old["request_id"])
        self.assertNotIn("response_state", pending["metadata"])
        self.assertTrue(self.hub._request_awaits_parent(sess.session_id, pending["request_id"]))
        messages = await self.hub.db.get_recent_intermediate_messages(sess.session_id, 20)
        self.assertTrue(
            any("unconfirmed timeout" in str(row.get("content") or "") for row in messages)
        )

    async def test_a_wedged_submitting_footer_times_out_instead_of_pinning_the_session(self):
        sess = self.session("-submitting-timeout")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard(busy_until_closed=True))
        old = await self.register(sess)
        result = await self.hub.respond_to_interaction(sess.session_id, decision="approve")
        self.assertEqual(result["response_state"], "unconfirmed")
        # The busy footer never clears: the card no longer parses, but the clock must still run.
        self.assertTrue(doubao_card_submitting(card.render(decrement=False)))
        with patch("session_manager.DOUBAO_UNCONFIRMED_TIMEOUT_SEC", 0.0):
            await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIsNone(sess.pending_interaction)
        self.assertEqual(old["metadata"]["response_state"], "confirmed")
        self.assertNotIn(old["request_id"], sess._doubao_unconfirmed_since)
        messages = await self.hub.db.get_recent_intermediate_messages(sess.session_id, 20)
        self.assertTrue(
            any("unconfirmed timeout" in str(row.get("content") or "") for row in messages)
        )

    async def test_the_submitting_footer_keeps_a_card_in_flight_until_it_clears(self):
        sess = self.session("-submitting")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard(busy_until_closed=True))
        old = await self.register(sess)
        result = await self.hub.respond_to_interaction(sess.session_id, decision="approve")
        self.assertEqual(result["response_state"], "unconfirmed")
        self.assertIs(sess.pending_interaction, old)
        self.assertEqual(old["metadata"]["response_state"], "unconfirmed")
        await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIs(sess.pending_interaction, old)
        card.closed = True
        self.fake.set_screen(sess.session_id, card.render(decrement=False))
        await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIsNone(sess.pending_interaction)
        self.assertEqual(old["metadata"]["response_state"], "confirmed")

    async def test_custom_input_control_bytes_never_reach_the_pty(self):
        sess = self.session("-sanitize")
        card = self.attach_card(sess, _FakeDoubaoQuestionCard())
        await self.register(sess)
        await self.hub.respond_to_interaction(
            sess.session_id, custom_input="line1\nline2\x13\x1b"
        )
        self.assertEqual(card.typed, "line1 line2")
        self.assertNotIn("\x1b", card.keys)
        self.assertEqual(card.keys[-1], "\x13")

    async def test_a_card_that_vanished_before_ctrl_s_is_not_submitted(self):
        sess = self.session("-vanish")
        card = self.attach_card(sess, _FakeDoubaoQuestionCard(vanish_on_type=True))
        await self.register(sess)
        with self.assertRaises(ValueError) as raised:
            await self.hub.respond_to_interaction(sess.session_id, custom_input="hello")
        self.assertIn("Ctrl+S", str(raised.exception))
        self.assertNotIn("\x13", card.keys)

    async def test_deny_with_custom_input_on_a_question_card_skips_instead_of_typing(self):
        sess = self.session("-question-deny-text")
        card = self.attach_card(sess, _FakeDoubaoQuestionCard())
        await self.register(sess)
        result = await self.hub.respond_to_interaction(
            sess.session_id, decision="deny", custom_input="reason"
        )
        self.assertEqual(card.keys, ["\x1b"])
        self.assertEqual(card.typed, "")
        self.assertEqual(result["response_state"], "confirmed")
        self.assertTrue(any("custom_input 未发送" in note for note in result["notes"]))

    async def test_a_dropped_enter_on_an_option_is_retried_once(self):
        sess = self.session("-drop-enter")
        card = self.attach_card(sess, _FakeDoubaoQuestionCard(drop_enter=1))
        await self.register(sess)
        await self.hub.respond_to_interaction(sess.session_id, option_index=2)
        self.assertEqual(card.keys.count("\r"), 2)
        self.assertEqual(card.keys[-1], "\x13")
        self.assertEqual(card.checked, ["production"])

    async def test_an_option_that_never_checks_aborts_before_ctrl_s(self):
        sess = self.session("-never-checks")
        card = self.attach_card(sess, _FakeDoubaoQuestionCard(drop_enter=99))
        await self.register(sess)
        with self.assertRaises(ValueError):
            await self.hub.respond_to_interaction(sess.session_id, option_index=1)
        self.assertNotIn("\x13", card.keys)

    async def test_an_already_checked_multi_select_row_is_not_toggled_off(self):
        sess = self.session("-multi-checked")
        card = self.attach_card(
            sess, _FakeDoubaoQuestionCard(multi_select=True, prechecked=("staging",))
        )
        interaction = await self.register(sess)
        self.assertEqual(interaction["metadata"]["checked_indices"], [1])
        self.assertEqual(card.keys, [])
        await self.hub.respond_to_interaction(sess.session_id, option_index=1)
        self.assertEqual(card.keys, ["\x13"])
        self.assertEqual(card.checked, ["staging"])

    async def test_assistant_prose_quoting_the_composer_does_not_clear_a_live_card(self):
        sess = self.session("-prose-composer")
        card = self.attach_card(sess, _FakeDoubaoConfirmCard(close_after_reads=1000))
        pending = await self.register(sess)
        self.fake.set_screen(
            sess.session_id,
            "◆ The hint row reads: Ask Doubao to do anything, then it waits.\n"
            "──────────\n"
            "  Allow access to these directories?\n"
            "❯ Allow once\n"
            "  Reject\n",
        )
        await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIs(sess.pending_interaction, pending)
        self.assertEqual(card.keys, [])

    async def test_a_replacement_needs_two_observations_before_an_unanswered_card_is_dropped(self):
        sess = self.session("-replaced-twice")
        first = self.attach_card(sess, _FakeDoubaoConfirmCard(close_after_reads=1000))
        pending = await self.register(sess)
        second = self.attach_card(
            sess, _FakeDoubaoConfirmCard(question="另一个问题？", command="cmd-2")
        )
        await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertIs(sess.pending_interaction, pending)
        self.assertEqual(sess._doubao_replaced_count.get(pending["request_id"]), 1)
        self.assertNotIn("absent_since", pending["metadata"])
        await self.hub.poll_tui_screen_interactions_once(sess)
        self.assertNotIn(pending["request_id"], sess._doubao_replaced_count)
        new = sess.pending_interaction
        self.assertIsNotNone(new)
        self.assertNotEqual(new["request_id"], pending["request_id"])
        self.assertEqual(first.keys, [])
        self.assertEqual(second.keys, [])

    def sub_trajectory(self, main: Path) -> Path:
        """A sub-agent's own trajectory beside the main one: `<conv>/agents/a2/system/…`."""
        path = main.parent.parent.parent.parent / "agents" / "a2" / "system" / "trajectory.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    async def test_a_sub_agents_trajectory_is_followed_from_its_own_start_mid_turn(self):
        # Doubao writes one trajectory per agent. A sub-agent's file appears after the turn starts;
        # the conversation directory is known, so it is picked up and read from its own start while
        # the file already followed keeps its offset (it is never replayed from the top).
        sess = self.session("-sub-agent-file")
        main = self.conversation(sess, "902")
        sess.resume_attach = True
        sess.conversation_ref = {"session_id": "902", "cwd": str(self.root),
                                 "transcript_path": str(main)}
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
        self.fake.set_screen(sess.session_id, BUSY_SCREEN)
        self.append(
            main,
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "main-1", "type": "function",
                             "function": {"name": "bash", "arguments": "{\"command\":\"ls\"}"}}]},
        )
        sub = self.sub_trajectory(main)
        self.append(
            sub,
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "sub-1", "type": "function",
                             "function": {"name": "write_file",
                                          "arguments": "{\"path\":\"notes.md\"}"}}]},
        )
        await self.until(lambda: len(sess._doubao_open_calls) == 2)
        # Two calls in flight, in two files: the record cannot say which one a card asks about.
        self.assertEqual({pair[0] for pair in sess._doubao_open_calls},
                         {self.hub._transcript_key(main), self.hub._transcript_key(sub)})
        self.assertIsNone(self.hub._doubao_pending_call(sess))
        # Each call row was read exactly once: the main file was not replayed from its top.
        self.assertEqual(sess.step_count, 2)
        self.append(main, {"role": "tool", "tool_call_id": "main-1", "content": "a.txt"})
        await self.until(lambda: len(sess._doubao_open_calls) == 1)
        self.assertEqual([pair[1] for pair in sess._doubao_open_calls], ["sub-1"])
        self.assertEqual(self.hub._doubao_pending_call(sess)["call_id"], "sub-1")

    async def test_a_new_turn_clears_only_its_own_files_claims(self):
        sess = self.session("-new-turn")
        main = self.conversation(sess, "903")
        sess.resume_attach = True
        sess.conversation_ref = {"session_id": "903", "cwd": str(self.root),
                                 "transcript_path": str(main)}
        self.tasks.append(self.hub._schedule(self.hub._watch_doubao_session(sess, self.data_root)))
        self.fake.set_screen(sess.session_id, BUSY_SCREEN)
        self.append(self.sub_trajectory(main), {"role": "assistant", "content": "",
                                                "tool_calls": [{"id": "sub-1", "type": "function",
                                                                "function": {
                                                                    "name": "write_file",
                                                                    "arguments": "{\"path\":\"notes.md\"}"}}]})
        self.append(main, {"role": "assistant", "content": "",
                           "tool_calls": [{"id": "main-1", "type": "function",
                                           "function": {"name": "bash",
                                                        "arguments": "{\"command\":\"ls\"}"}}]})
        await self.until(lambda: len(sess._doubao_open_calls) == 2)
        # A new user turn in the main file ends that file's calls; the sub-agent's is untouched.
        self.append(main, {"role": "user", "content": "继续"})
        await self.until(lambda: len(sess._doubao_open_calls) == 1)
        self.assertEqual([pair[1] for pair in sess._doubao_open_calls], ["sub-1"])

    async def test_a_finished_call_is_never_the_pending_one(self):
        sess = self.session("-finished-call")
        sess._doubao_open_calls[("m", "call-1")] = {
            "tool_name": "bash", "command": "rm -rf build", "call_id": "call-1",
            "args": {"command": "rm -rf build"},
        }
        self.assertEqual(self.hub._doubao_pending_call(sess)["call_id"], "call-1")
        sess._doubao_completed_calls.add("call-1")
        self.assertIsNone(self.hub._doubao_pending_call(sess))
        sess._doubao_open_calls.clear()
        self.assertIsNone(self.hub._doubao_pending_call(sess))


if __name__ == "__main__":
    unittest.main()
