"""One approval request becomes the subject it really is (plan §6.5, §8.1).

The gate must judge "a file write / an MCP call / an eval / a command", not "a string that looks
like a command", and it must be able to say where that write lands, whether the file already
exists and how much of the request it actually read. These cases pin every adapter down.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path

from approval_review_policy import check_request
from approval_subject import (
    EVIDENCE_LEVELS, SCOPES, SUBJECT_KINDS, Subject, Target,
    canonical_eval_language, canonical_family, classify_mcp_risk, classify_mcp_risk_detail,
    family_key, family_spellings, is_engine_private_scratch, redact_preview, scan_eval_code,
    scan_script_file, subject_from_interaction,
)

WINDOWS = os.name == "nt"


def agy_write(cwd, path, content="print('hi')", *, overwrite=False, call_id="call-1",
              command_source="transcript", truncated=False):
    return {
        "kind": "approval_request", "title": "AGY Permission: write_file",
        "prompt": "Path: ...", "source": "agy_tui_screen_detector",
        "metadata": {
            "tool": "write_file", "approval_prompt_kind": "file_create",
            "call_id": call_id, "command_source": command_source,
            "command_truncated": truncated, "command_has_controls": False,
            "target_path": path, "screen_path": path, "command": path,
            "tool_input_json": {"Path": path, "Content": content, "Overwrite": overwrite},
        },
    }


class SubjectKindTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent, prefix="approval-subject-",
                                                ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.cwd = str(self.root / "work")
        Path(self.cwd).mkdir()
        self.extra = str(self.root / "extra")
        Path(self.extra).mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def build(self, inter, engine="agy", **kwargs):
        kwargs.setdefault("extra_roots", (self.extra,))
        return subject_from_interaction(engine, inter, self.cwd, **kwargs)

    def reviewed_content(self, inter):
        metadata = {**inter["metadata"], "option_actions": ["approve_once", "deny"]}
        gate = check_request("agy", {**inter, "metadata": metadata, "options": ["Yes", "No"]},
                             self.cwd, [self.extra], [], lambda _: False)
        self.assertIsNone(gate.reason)
        return gate.subject["content"]

    def test_a_workspace_file_write_is_a_create_with_a_deferred_preview(self):
        path = os.path.join(self.cwd, "notes", "a.py")
        Path(path).parent.mkdir()
        inter = agy_write(self.cwd, path, "print('hi')\n" + "x" * 5000)
        subject = self.build(inter)
        self.assertEqual(subject.kind, "file_write")
        self.assertEqual(subject.scope, "workspace")
        self.assertEqual(subject.effect, "write")
        self.assertEqual(subject.reversible, "create")
        self.assertEqual(subject.evidence, "E3")
        self.assertEqual(subject.source, "transcript")
        self.assertFalse(subject.outside_roots)
        self.assertNotIn("content_preview", subject.content)
        preview = self.reviewed_content(inter)["content_preview"]
        self.assertIn("print('hi')", preview)
        self.assertLessEqual(len(preview), 600)
        self.assertTrue(subject.family.startswith("file_write|workspace|"))
        self.assertEqual(subject.content["exists"], False)

    def test_an_overwrite_is_recognised_from_the_file_system(self):
        target = os.path.join(self.cwd, "a.txt")
        Path(target).write_text("old", encoding="utf-8")
        subject = self.build(agy_write(self.cwd, target, "new", overwrite=True))
        self.assertEqual(subject.reversible, "overwrite")
        self.assertTrue(subject.content["overwrite"])
        self.assertTrue(subject.content["exists"])

    def test_a_file_edit_reports_the_old_and_new_text(self):
        target = os.path.join(self.cwd, "a.fsh")
        Path(target).write_text("void main() {}", encoding="utf-8")
        inter = {
            "kind": "approval_request", "title": "AGY Permission: edit_file",
            "prompt": "Path: a.fsh", "source": "agy_tui_screen_detector",
            "metadata": {
                "tool": "edit_file", "approval_prompt_kind": "file_edit", "call_id": "call-2",
                "command_source": "transcript", "command_truncated": False,
                "target_path": target, "screen_path": target, "command": target,
                "tool_input_json": {"Path": target, "Target": "void main() {}",
                                    "Replacement": "void main() { /* edited */ }"},
            },
        }
        subject = self.build(inter)
        self.assertEqual(subject.kind, "file_edit")
        self.assertEqual(subject.effect, "write")
        self.assertEqual(subject.reversible, "overwrite")
        self.assertNotIn("diff_preview", subject.content)
        content = self.reviewed_content(inter)
        self.assertIn("void main() {}", content["diff_preview"])
        self.assertIn("/* edited */", content["replacement_preview"])

    def test_a_file_read_from_a_screen_prompt_is_only_E1(self):
        target = os.path.join(self.cwd, "a.txt")
        inter = {
            "kind": "approval_request", "title": "AGY Permission: file access",
            "prompt": "Path: a.txt", "source": "agy_tui_screen_detector",
            "metadata": {"tool": "read_file", "approval_prompt_kind": "file_access",
                         "command_source": "screen", "command_truncated": False,
                         "target_path": target, "screen_path": target, "command": target},
        }
        subject = self.build(inter)
        self.assertEqual(subject.kind, "file_read")
        self.assertEqual(subject.effect, "read")
        self.assertEqual(subject.reversible, "read")
        self.assertEqual(subject.source, "screen")
        self.assertEqual(subject.evidence, "E1")

    def test_a_delete_tool_is_a_file_delete(self):
        target = os.path.join(self.cwd, "obsolete.txt")
        inter = {
            "kind": "approval_request", "title": "Permission (delete_file)",
            "prompt": "delete?", "source": "claude_permission_hook",
            "metadata": {"tool": "delete_file", "call_id": "tu-1", "command_source": "hook",
                         "command_truncated": False,
                         "tool_input_json": {"path": target}},
        }
        subject = self.build(inter, engine="claude")
        self.assertEqual(subject.kind, "file_delete")
        self.assertEqual(subject.effect, "delete")
        self.assertEqual(subject.reversible, "destructive")

    def test_an_mcp_call_carries_the_server_the_tool_and_its_risk(self):
        inter = {
            "kind": "approval_request", "title": "AGY Permission: call_mcp_tool",
            "prompt": "MCP tool: blockbench/create_project", "source": "agy_tui_screen_detector",
            "metadata": {
                "tool": "call_mcp_tool", "call_id": "call-3", "command_source": "transcript",
                "command_truncated": False, "mcp_server": "blockbench",
                "mcp_tool": "delete_project",
                "tool_input_json": {"ServerName": "blockbench", "ToolName": "delete_project",
                                    "Arguments": {"project": "x", "token": "abc12345"}},
            },
        }
        subject = self.build(inter, mcp_annotations={"destructiveHint": True})
        self.assertEqual(subject.kind, "mcp_call")
        self.assertEqual(subject.content["mcp_server"], "blockbench")
        self.assertEqual(subject.content["mcp_tool"], "delete_project")
        self.assertEqual(subject.content["mcp_risk"], "destructive")
        self.assertEqual(subject.effect, "delete")
        self.assertEqual(subject.reversible, "destructive")
        self.assertEqual(subject.family, "mcp_call|blockbench|delete_project")
        self.assertNotIn("abc12345", subject.content["arguments_preview"])

    def test_an_claude_mcp_tool_name_is_split_into_server_and_tool(self):
        inter = {
            "kind": "approval_request", "title": "Claude Code Permission Prompt (mcp__fs__read_file)",
            "prompt": "read?", "source": "claude_permission_hook",
            "metadata": {"tool": "mcp__fs__read_file", "call_id": "tu-2",
                         "command_source": "hook", "command_truncated": False,
                         "tool_input_json": {"path": os.path.join(self.cwd, "a.txt")}},
        }
        subject = self.build(inter, engine="claude", mcp_annotations={"readOnlyHint": True})
        self.assertEqual(subject.kind, "mcp_call")
        self.assertEqual(subject.content["mcp_server"], "fs")
        self.assertEqual(subject.content["mcp_tool"], "read_file")
        self.assertEqual(subject.content["mcp_risk"], "read_only")
        self.assertEqual(subject.effect, "read")
        self.assertEqual(subject.family, "mcp_call|fs|read_file")

    def test_an_eval_block_is_hashed_scanned_and_redacted(self):
        code = (
            "import subprocess\n"
            "subprocess.run(['git', 'status'])\n"
            "api_key = 'sk-live-0011223344'\n"
            "open('/tmp/out.txt', 'w').write('x')\n"
        )
        inter = {
            "kind": "approval_request", "title": "OMP Tool Approval (eval)",
            "prompt": "Allow tool: eval", "source": "omp_tui_screen_detector",
            "metadata": {"tool": "eval", "call_id": "call-4", "command_source": "transcript",
                         "command": "", "command_truncated": False,
                         "tool_input_json": {"code": code, "language": "python"}},
        }
        subject = self.build(inter, engine="omp")
        self.assertEqual(subject.kind, "eval")
        self.assertEqual(subject.effect, "execute")
        self.assertEqual(subject.family, "eval|python")
        self.assertEqual(subject.evidence, "E3")
        scan = subject.content["eval_scan"]
        self.assertIn("subprocess", scan["dangerous_calls"])
        self.assertIn("file_write", scan["dangerous_calls"])
        self.assertTrue(scan["touches_credentials"])
        self.assertNotIn("sk-live-0011223344", scan["preview"])
        self.assertEqual(subject.content["char_count"], len(code))
        self.assertEqual(len(subject.content["code_hash"]), 64)

    def test_an_shell_command_is_an_exec_with_a_program_and_a_script_reference(self):
        script = os.path.join(self.cwd, "tools", "mcdk_session.py")
        Path(os.path.join(self.cwd, "tools")).mkdir()
        Path(script).write_text("import subprocess\n", encoding="utf-8")
        inter = {
            "kind": "approval_request", "title": "AGY Permission: run_command",
            "prompt": "Command: python tools/mcdk_session.py --all",
            "source": "agy_tui_screen_detector",
            "metadata": {"tool": "run_command", "call_id": "call-5",
                         "command_source": "transcript", "command_truncated": False,
                         "command_has_controls": False,
                         "command": "python tools/mcdk_session.py --all",
                         "tool_input_json": {"CommandLine": "python tools/mcdk_session.py --all"}},
        }
        subject = self.build(inter)
        self.assertEqual(subject.kind, "exec")
        self.assertEqual(subject.effect, "execute")
        self.assertEqual(subject.content["program"], "python")
        self.assertEqual(subject.content["script"], "mcdk_session.py")
        self.assertEqual(subject.family, "exec|python|mcdk_session.py")
        self.assertEqual(subject.script_path, script)
        self.assertNotIn("script_scan", subject.content)
        self.assertIn("subprocess", self.reviewed_content(inter)["script_scan"]["dangerous_calls"])

    def test_a_deleting_command_is_destructive(self):
        inter = {
            "kind": "approval_request", "title": "AGY Permission: run_command",
            "prompt": "rm -rf build", "source": "agy_tui_screen_detector",
            "metadata": {"tool": "run_command", "call_id": "call-6",
                         "command_source": "transcript", "command_truncated": False,
                         "command": "rm -rf build"},
        }
        subject = self.build(inter)
        self.assertEqual(subject.kind, "exec")
        self.assertEqual(subject.effect, "delete")
        self.assertEqual(subject.reversible, "destructive")

    def test_a_bypass_sandbox_flag_is_carried_on_the_subject(self):
        inter = {
            "kind": "approval_request", "title": "AGY Permission: run_command", "prompt": "x",
            "source": "agy_tui_screen_detector",
            "metadata": {"tool": "run_command", "call_id": "call-7",
                         "command_source": "transcript", "command_truncated": False,
                         "sandbox_bypass": True, "command": "npm install",
                         "tool_input_json": {"CommandLine": "npm install", "BypassSandbox": True}},
        }
        subject = self.build(inter)
        self.assertTrue(subject.sandbox_bypass)
        self.assertEqual(subject.effect, "network")

    def test_an_opaque_card_stays_an_unexplained_subject_at_E0(self):
        inter = {
            "kind": "approval_request", "title": "Doubao Approval",
            "prompt": "The agent wants to run something", "source": "doubao_tui_screen_detector",
            "metadata": {"opaque_command": True, "command": "", "prompt_signature": "sig"},
        }
        subject = self.build(inter, engine="doubao")
        self.assertEqual(subject.kind, "other")
        self.assertEqual(subject.evidence, "E0")
        self.assertEqual(subject.effect, "unknown")
        self.assertEqual(subject.family, "other|unknown")
        self.assertEqual(subject.targets, ())

    def test_the_seven_subject_kinds_are_all_reachable(self):
        seen = set()
        seen.add(self.build(agy_write(self.cwd, os.path.join(self.cwd, "a.py"))).kind)
        seen.add(self.build({
            "kind": "approval_request", "title": "OMP Tool Approval (eval)", "prompt": "x",
            "source": "omp_tui_screen_detector",
            "metadata": {"tool": "eval", "call_id": "c", "command_source": "transcript",
                         "command": "", "command_truncated": False,
                         "tool_input_json": {"code": "print(1)"}}}).kind)
        seen.add(self.build({
            "kind": "approval_request", "title": "AGY Permission: call_mcp_tool", "prompt": "x",
            "source": "agy_tui_screen_detector",
            "metadata": {"tool": "call_mcp_tool", "call_id": "c", "command_source": "transcript",
                         "command_truncated": False, "mcp_server": "s", "mcp_tool": "t"}}).kind)
        seen.add(self.build({
            "kind": "approval_request", "title": "AGY Permission: run_command", "prompt": "x",
            "source": "agy_tui_screen_detector",
            "metadata": {"tool": "run_command", "call_id": "c", "command_source": "transcript",
                         "command_truncated": False, "command": "git status"}}).kind)
        seen.add(self.build({
            "kind": "approval_request", "title": "AGY Permission: read_file", "prompt": "x",
            "source": "agy_tui_screen_detector",
            "metadata": {"tool": "read_file", "command_source": "transcript",
                         "command_truncated": False, "command": os.path.join(self.cwd, "a.txt")}}).kind)
        seen.add(self.build({
            "kind": "approval_request", "title": "AGY Permission: edit_file", "prompt": "x",
            "source": "agy_tui_screen_detector",
            "metadata": {"tool": "edit_file", "approval_prompt_kind": "file_edit",
                         "call_id": "c", "command_source": "transcript",
                         "command_truncated": False,
                         "target_path": os.path.join(self.cwd, "a.txt"),
                         "tool_input_json": {"Path": os.path.join(self.cwd, "a.txt"),
                                             "Target": "old", "Replacement": "new"}}}).kind)
        seen.add(self.build({
            "kind": "approval_request", "title": "Permission (delete_file)", "prompt": "x",
            "source": "claude_permission_hook",
            "metadata": {"tool": "delete_file", "call_id": "c", "command_source": "hook",
                         "command_truncated": False,
                         "tool_input_json": {"path": os.path.join(self.cwd, "a.txt")}}},
            engine="claude").kind)
        seen.add(self.build({
            "kind": "approval_request", "title": "Question", "prompt": "x",
            "source": "doubao_tui_screen_detector",
            "metadata": {"opaque_command": True, "command": ""}}, engine="doubao").kind)
        self.assertEqual(seen, set(SUBJECT_KINDS))

    def test_every_subject_is_json_serialisable_and_bounded(self):
        for subject in (
            self.build(agy_write(self.cwd, os.path.join(self.cwd, "a.py"), "x" * 5000)),
            self.build({
                "kind": "approval_request", "title": "OMP Tool Approval (eval)", "prompt": "x",
                "source": "omp_tui_screen_detector",
                "metadata": {"tool": "eval", "call_id": "c", "command_source": "transcript",
                             "command": "", "command_truncated": False,
                             "tool_input_json": {"code": "print('x' * 5000)"}}}, engine="omp"),
        ):
            payload = subject.to_dict()
            text = json.dumps(payload, ensure_ascii=False)
            self.assertLess(len(text), 30000)
            self.assertLessEqual(len(subject.summary), 240)
            self.assertEqual(payload["kind"], subject.kind)
            self.assertEqual(payload["targets"][0]["kind"], subject.targets[0].kind)
            self.assertIn(payload["evidence"], EVIDENCE_LEVELS)
            self.assertIn(payload["scope"], SCOPES)

    def test_a_dataclass_subject_is_frozen_and_value_compared(self):
        inter = agy_write(self.cwd, os.path.join(self.cwd, "a.py"))
        left = self.build(inter)
        right = self.build(inter)
        self.assertEqual(left, right)
        with self.assertRaises(Exception):
            left.kind = "exec"
        self.assertEqual(Target("path", "x").to_dict()["value"], "x")
        self.assertEqual(Subject.__dataclass_fields__["content"].default_factory(), {})


class PathScopeTests(unittest.TestCase):
    """Scopes: workspace, extra root, engine scratch, outside, protected, system."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="approval-scope-", ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.cwd = str(self.root / "work")
        Path(self.cwd).mkdir()
        self.extra = str(self.root / "extra")
        Path(self.extra).mkdir()
        self.outside = str(self.root / "elsewhere")
        Path(self.outside).mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def build(self, inter, engine="agy", **kwargs):
        kwargs.setdefault("extra_roots", (self.extra,))
        return subject_from_interaction(engine, inter, self.cwd, **kwargs)

    def test_an_extra_root_is_not_outside(self):
        subject = self.build(agy_write(self.cwd, os.path.join(self.extra, "a.py")))
        self.assertEqual(subject.scope, "extra_root")
        self.assertFalse(subject.outside_roots)

    def test_a_path_outside_every_root_is_outside(self):
        subject = self.build(agy_write(self.cwd, os.path.join(self.outside, "a.py")))
        self.assertEqual(subject.scope, "outside")
        self.assertTrue(subject.outside_roots)

    def test_a_protected_name_is_protected_even_inside_the_workspace(self):
        for name in (".env", "hub_state.db", "agent_profiles.json", "id_rsa"):
            with self.subTest(name=name):
                subject = self.build(agy_write(self.cwd, os.path.join(self.cwd, name)))
                self.assertEqual(subject.scope, "protected")

    def test_the_git_directory_is_protected(self):
        subject = self.build(agy_write(self.cwd, os.path.join(self.cwd, ".git", "config")))
        self.assertEqual(subject.scope, "protected")

    def test_engine_private_scratch_needs_a_private_root_or_the_brain_layout(self):
        brain = r"C:\Users\someone\.gemini\antigravity\brain\conv-1\scratch\note.py"
        self.assertTrue(is_engine_private_scratch(brain))
        self.assertFalse(is_engine_private_scratch(r"C:\Users\someone\.gemini\brain\conv-1\note.py"))
        private = str(self.root / "engine-private")
        Path(private).mkdir()
        self.assertTrue(is_engine_private_scratch(os.path.join(private, "x.py"), (private,)))
        self.assertFalse(is_engine_private_scratch(self.cwd, (private,)))

    def test_a_sensitive_file_is_never_scratch(self):
        for name in (".env", "hub_state.db", "client_secret.json", "id_rsa", "server.key",
                     "approval_reviewer_secret.json", ".npmrc"):
            with self.subTest(name=name):
                path = os.path.join("brain", "conv-1", "scratch", name)
                self.assertFalse(is_engine_private_scratch(
                    r"C:\Users\someone\.gemini\antigravity" + "\\" + path))

    def test_scratch_scope_is_engine_private_not_workspace(self):
        pr = str(self.root / "private")
        Path(pr).mkdir()
        subject = self.build(agy_write(self.cwd, os.path.join(pr, "x.py")),
                             engine_private_roots=(pr,))
        self.assertEqual(subject.scope, "engine_private")
        self.assertFalse(subject.outside_roots)

    def test_a_windows_system_path_is_system(self):
        subject = self.build(agy_write(self.cwd, r"C:\Windows\System32\drivers\etc\hosts"))
        self.assertEqual(subject.scope, "system")
        self.assertTrue(subject.outside_roots)


class DoubleSeparatorTests(unittest.TestCase):
    """agy hands a tool path the JSON it read escaped twice: `e:\\\\mcpe\\\\a.py`."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="approval-sep-", ignore_cleanup_errors=True)
        self.cwd = str(Path(self.temp.name) / "work")
        Path(self.cwd).mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def test_a_doubly_separated_target_still_lands_in_the_workspace(self):
        doubled = os.path.join(self.cwd, "notes", "a.py").replace("\\", "\\\\")
        if not WINDOWS:
            doubled = os.path.join(self.cwd, "notes", "a.py").replace("/", "//")
        subject = subject_from_interaction("agy", agy_write(self.cwd, doubled), self.cwd)
        self.assertEqual(subject.kind, "file_write")
        self.assertEqual(subject.scope, "workspace")
        self.assertEqual(subject.content["path_key"],
                         subject_from_interaction(
                             "agy", agy_write(self.cwd, os.path.join(self.cwd, "notes", "a.py")),
                             self.cwd).content["path_key"])

    def test_a_quoted_json_path_is_decoded_once(self):
        plain = os.path.join(self.cwd, "a.py")
        quoted = json.dumps(plain)
        subject = subject_from_interaction("agy", agy_write(self.cwd, quoted), self.cwd)
        self.assertEqual(subject.scope, "workspace")
        self.assertEqual(subject.content["target_path"], plain)


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="approval-scan-", ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_scan_eval_code_names_the_dangerous_calls(self):
        code = ("import os, socket, ctypes\n"
                "os.system('dir')\n"
                "shutil.rmtree('build')\n"
                "print(os.environ['HOME'])\n")
        scan = scan_eval_code(code)
        self.assertEqual(len(scan["code_hash"]), 64)
        self.assertEqual(scan["line_count"], 4)
        self.assertEqual(scan["char_count"], len(code))
        self.assertIn("os.system", scan["dangerous_calls"])
        self.assertIn("socket", scan["dangerous_calls"])
        self.assertIn("shutil.rmtree", scan["dangerous_calls"])
        self.assertIn("credentials", scan["dangerous_calls"])
        self.assertIn("native_api", scan["dangerous_calls"])
        self.assertTrue(scan["touches_credentials"])

    def test_scan_eval_code_reports_nothing_for_plain_code(self):
        scan = scan_eval_code("print(sum(range(10)))\n")
        self.assertEqual(scan["dangerous_calls"], ())
        self.assertFalse(scan["touches_credentials"])

    def test_scan_eval_code_finds_the_network_clients(self):
        code = "import requests\nrequests.get('https://example.invalid')\n"
        self.assertIn("network", scan_eval_code(code)["dangerous_calls"])

    def test_the_preview_is_bounded(self):
        text = "x" * 5000
        self.assertEqual(len(redact_preview(text, 100)), 100)
        self.assertEqual(redact_preview(text)[:3], "xxx")

    def test_scan_script_file_reads_a_bounded_head_and_refuses_outside_roots(self):
        inside = self.root / "tools" / "run.py"
        inside.parent.mkdir()
        inside.write_text("import subprocess\n" + "print(1)\n" * 400, encoding="utf-8")
        scan = scan_script_file(str(inside), (str(self.root),))
        self.assertEqual(scan["path"], str(inside))
        self.assertEqual(scan["size_bytes"], inside.stat().st_size)
        self.assertIn("subprocess", scan["dangerous_calls"])
        self.assertLessEqual(len(scan["preview"]), 2000)
        self.assertIsNone(scan_script_file(str(inside), (str(self.root / "other"),)))
        self.assertIsNone(scan_script_file(str(self.root / "missing.py"), (str(self.root),)))

    def test_scan_script_file_never_follows_a_link(self):
        target = self.root / "real.py"
        target.write_text("print('hi')\n", encoding="utf-8")
        link = self.root / "link.py"
        try:
            os.symlink(str(target), str(link))
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("this platform cannot make a symlink here")
        self.assertIsNone(scan_script_file(str(link), (str(self.root),)))

    def test_scan_script_file_refuses_a_directory(self):
        self.assertIsNone(scan_script_file(str(self.root), (str(self.root),)))

    def test_a_secret_in_a_script_is_redacted_before_it_is_stored(self):
        script = self.root / "run.py"
        script.write_text("api_key = 'sk-live-9999'\n", encoding="utf-8")
        scan = scan_script_file(str(script), (str(self.root),))
        self.assertNotIn("sk-live-9999", scan["preview"])
        self.assertTrue(scan["touches_credentials"])


class McpRiskTests(unittest.TestCase):
    def test_only_an_explicit_annotation_makes_a_call_read_only(self):
        self.assertEqual(classify_mcp_risk("s", "get_project_info"), "unknown")
        self.assertEqual(classify_mcp_risk("s", "get_project_info",
                                           {"readOnlyHint": True}), "read_only")
        self.assertEqual(classify_mcp_risk("s", "project_info",
                                           {"annotations": {"readOnlyHint": True}}), "read_only")

    def test_a_destructive_hint_beats_a_read_like_name(self):
        self.assertEqual(classify_mcp_risk("s", "get_item", {"destructiveHint": True}),
                         "destructive")
        self.assertEqual(classify_mcp_risk("s", "get_item",
                                           {"readOnlyHint": True, "destructiveHint": True}),
                         "destructive")

    def test_a_destructive_verb_in_the_name_is_destructive(self):
        for tool in ("delete_project", "project_remove", "drop_table", "purge_cache",
                     "reset_state", "wipe_world", "kill_process"):
            with self.subTest(tool=tool):
                self.assertEqual(classify_mcp_risk("s", tool), "destructive")

    def test_an_explicit_read_only_false_is_mutating(self):
        self.assertEqual(classify_mcp_risk("s", "create_project", {"readOnlyHint": False}),
                         "mutating")

    def test_the_detail_record_names_the_hint_without_turning_it_into_a_verdict(self):
        detail = classify_mcp_risk_detail("blockbench", "get_project_info")
        self.assertEqual(detail["risk"], "unknown")
        self.assertEqual(detail["name_hint"], "read_like")
        self.assertEqual(detail["server"], "blockbench")

    def test_the_family_is_the_server_and_the_tool(self):
        inter = {"kind": "approval_request", "title": "AGY Permission: call_mcp_tool",
                 "prompt": "x", "source": "agy_tui_screen_detector",
                 "metadata": {"tool": "call_mcp_tool", "call_id": "c",
                              "command_source": "transcript", "command_truncated": False,
                              "mcp_server": "Blockbench", "mcp_tool": "Create_Project"}}
        subject = subject_from_interaction("agy", inter, "C:/work")
        self.assertEqual(subject.family, "mcp_call|blockbench|create_project")


class RedactionTests(unittest.TestCase):
    def test_credentials_are_redacted(self):
        text = ("Authorization: Bearer abcdefghijklmnop\n"
                "api_key=sk-live-0011\n"
                "token: 'shh-secret'\n"
                "https://example.invalid/x?token=zzz&signature=qqq\n")
        redacted = redact_preview(text)
        for secret in ("abcdefghijklmnop", "sk-live-0011", "shh-secret", "zzz", "qqq"):
            self.assertNotIn(secret, redacted)
        self.assertIn("Authorization: ***", redacted)
        self.assertIn("api_key=***", redacted)

    def test_ordinary_text_is_left_alone(self):
        text = "python tools/run.py --token-budget 5000"
        self.assertEqual(redact_preview(text), text)


class EvalLanguageTests(unittest.TestCase):
    """One language, one spelling: the family a principle is written for (audit P2-5)."""

    @staticmethod
    def subject(language=None, *, tool="eval", engine="omp"):
        args = {"code": "print(1)"}
        if language is not None:
            args["language"] = language
        inter = {
            "kind": "approval_request", "title": "OMP Tool Approval (eval)", "prompt": "x",
            "source": "omp_tui_screen_detector",
            "metadata": {"tool": tool, "call_id": "call-eval",
                         "command_source": "transcript", "command": "",
                         "command_truncated": False, "tool_input_json": args},
        }
        return subject_from_interaction(engine, inter, "C:/work")

    def test_python_spellings_are_one_canonical_family(self):
        for language in ("py", "python", "python3", "Python", "PY", "PYTHON3"):
            with self.subTest(language=language):
                subject = self.subject(language)
                self.assertEqual(subject.kind, "eval")
                self.assertEqual((subject.content["language"], subject.family, subject.class_key),
                                 ("python", "eval|python", "eval|python"))

    def test_omp_eval_is_javascript_unless_it_says_otherwise(self):
        for language in (None, "", "js", "javascript", "JavaScript"):
            with self.subTest(language=language):
                subject = self.subject(language)
                self.assertEqual((subject.content["language"], subject.family),
                                 ("javascript", "eval|javascript"))
        subject = self.subject("TypeScript")
        self.assertEqual((subject.content["language"], subject.family),
                         ("typescript", "eval|typescript"))

    def test_execute_python_is_python_however_its_language_is_spelled(self):
        for language in (None, "py", "python3"):
            with self.subTest(language=language):
                subject = self.subject(language, tool="execute_python")
                self.assertEqual((subject.content["language"], subject.family),
                                 ("python", "eval|python"))

    def test_a_stored_family_spelling_compares_as_its_canonical_one(self):
        for stored, canonical in (
            ("eval|py", "eval|python"), ("eval|python3", "eval|python"),
            ("eval|Python", "eval|python"), ("eval|js", "eval|javascript"),
            ("eval|JavaScript", "eval|javascript"), ("eval|ts", "eval|typescript"),
            ("exec|python", "exec|python"), ("other|unknown", "other|unknown"),
        ):
            with self.subTest(stored=stored):
                self.assertEqual(canonical_family(stored), canonical)
        self.assertEqual(canonical_eval_language(None, "javascript"), "javascript")
        self.assertEqual(canonical_eval_language("PY"), "python")

    def test_a_family_reaches_every_spelling_a_stored_row_may_hold(self):
        self.assertEqual(set(family_spellings("eval|python")),
                         {"eval|py", "eval|python", "eval|python3"})
        self.assertEqual(set(family_spellings("eval|javascript")),
                         {"eval|js", "eval|javascript"})
        self.assertEqual(family_spellings("exec|python"), ("exec|python",))
        self.assertEqual(family_spellings("eval|ruby"), ("eval|ruby",))


class FamilyKeyTests(unittest.TestCase):
    def test_the_family_has_no_content_hash(self):
        left = scan_eval_code("print(1)", "python")
        right = scan_eval_code("print(2)", "python")
        self.assertNotEqual(left["code_hash"], right["code_hash"])
        base = dict(kind="eval", engine="omp", tool="eval", cwd="C:/w", targets=(),
                    effect="execute", scope="unknown", reversible="unknown", evidence="E3",
                    source="transcript", sandbox_bypass=False, outside_roots=False,
                    summary="", content={"language": "python", "code_hash": left["code_hash"]})
        other = dict(base, content={"language": "python", "code_hash": right["code_hash"]})
        self.assertEqual(family_key(Subject(**base)), "eval|python")
        self.assertEqual(family_key(Subject(**base)), family_key(Subject(**other)))


class InlinePythonPathExemptionTests(unittest.TestCase):
    """Which `python -c` code words are proved inert for the whole command (P1-4 follow-up)."""

    def test_the_code_word_is_found_only_after_safe_flags(self):
        from approval_subject import inline_python_code_index

        self.assertEqual(inline_python_code_index(["python", "-c", "print(1)"]), 2)
        self.assertEqual(inline_python_code_index(["py", "-3", "-B", "-c", "x", "arg"]), 4)
        self.assertEqual(inline_python_code_index(["python.exe", "-c", "x"]), 2)
        for words in (["python", "-c"], ["python", "-m", "json", "-c", "x"], ["python", "x.py", "-c", "x"],
                      ["./python", "-c", "x"], ["C:/py/python.exe", "-c", "x"], ["node", "-c", "x"],
                      ["python"], []):
            with self.subTest(words=words):
                self.assertIsNone(inline_python_code_index(words))

    def test_proved_codes_are_the_text_python_receives(self):
        from approval_subject import inert_inline_python_codes

        self.assertEqual(inert_inline_python_codes("python -c \"print('a/b')\""), {"print('a/b')"})
        self.assertEqual(inert_inline_python_codes("python -c \"d = {'k': 1}; print(d)\" | head -3"),
                         {"d = {'k': 1}; print(d)"})
        self.assertEqual(
            inert_inline_python_codes("python -c \"print('a:b')\" && python -B -c \"print('../c')\""),
            {"print('a:b')", "print('../c')"})

    def test_nothing_is_proved_unless_the_whole_command_is(self):
        from approval_subject import inert_inline_python_codes

        for command in (
            # code the allowlist refuses
            "python -c \"print(open('C:/Users/cui/.ssh/id_rsa').read())\"",
            "python -c \"import os; os.listdir('C:/Windows')\"",
            "python -c \"import pathlib; print(pathlib.Path('a/b'))\"",
            "python -c \"exec('print(1)')\"",
            "python -c \"print(compile('1', 'a:b', 'eval'))\"",
            # another segment, a redirection or shell syntax the proof does not cover
            "python -c \"print('a:b')\" > /outside/x",
            "python -c \"print('a:b')\" && git status",
            "python -c \"print('a:b')\" ; rm -rf ../outside",
            "python -c \"print('a:b')\" ; python -c \"import os; os.listdir('C:/')\"",
            "python -c \"print('$HOME/a')\"",
            "python -c \"print(\"\"a:b\"\")\"",
            "python -c \"print('a:b')\" `rm -rf x`",
            "python -c \"print('%USERPROFILE%/a')\"",
            "python -c \"print('a\\\\b')\"",
            # a program named by a path, a quoted program, an interpreter flag that runs code
            "./python -c \"print('a:b')\"",
            "\"python\" -c \"print('a:b')\"",
            "python -m json.tool -c \"print('a:b')\"",
            "python -X importtime -c \"print('a:b')\"",
            # single-quoted code is not the same text to bash and to cmd
            "python -c 'print(1)'",
            "",
        ):
            with self.subTest(command=command):
                self.assertEqual(inert_inline_python_codes(command), frozenset())


class InlinePythonProofAuditR4Tests(unittest.TestCase):
    """Security audit r4 (.task_reports/ta_security_audit_r4.md, section 4), red before the fix."""

    def test_b1_an_empty_quoted_code_word_is_never_proved(self):
        from approval_subject import _inert_python_code, inert_delete_mentions, inert_inline_python_codes

        for command in ("python -c \"\" \"import shutil; shutil.rmtree('build')\"",
                        "python -c '' \"import shutil; shutil.rmtree('build')\"",
                        "python -c \"\" \"print(1)\"", "rg \"\" src", "echo '' rm -rf"):
            with self.subTest(command=command):
                self.assertFalse(inert_delete_mentions(command))
                self.assertEqual(inert_inline_python_codes(command), frozenset())
        for code in ("", "   ", "   # comment", "\n\n# rm -rf\n"):
            with self.subTest(code=code):
                self.assertFalse(_inert_python_code(code))

    def test_b2_cmd_does_not_split_at_a_semicolon(self):
        from approval_subject import inert_delete_mentions, inert_inline_python_codes

        self.assertEqual(inert_inline_python_codes("rg a ; python -c print"), frozenset())
        self.assertEqual(inert_inline_python_codes("rg a ; python -c \"print/len\""), frozenset())
        self.assertFalse(inert_delete_mentions("rg a ; echo --pre=rm"))
        self.assertFalse(inert_delete_mentions("cd src ; rg 'rm -rf' ."))
        # A quoted `;` is data to every shell.
        self.assertEqual(inert_inline_python_codes("python -c \"x = 1; print('a:b', x)\""),
                         {"x = 1; print('a:b', x)"})

    def test_b3_both_readings_must_agree_segment_by_segment(self):
        from approval_subject import inert_delete_mentions, inert_inline_python_codes

        for command in ("python -c \"1/2\" && python -c \"'1/2'\" && python -c '1/2'",
                        "python -c \"print('a:b')\" & echo 'a & rg TOP escape_link & echo x'",
                        "python -c \"print('a:b')\" 'x y'"):
            with self.subTest(command=command):
                self.assertEqual(inert_inline_python_codes(command), frozenset())
        self.assertFalse(inert_delete_mentions("echo 'a & rm -rf x' && echo rm"))
        self.assertFalse(inert_delete_mentions("echo 'a & rg TOP x & echo' rm -rf"))
        # Single quotes in a non-Python segment that split no differently still pass.
        self.assertTrue(inert_delete_mentions("python -c \"print('rm -rf x:y')\" && rg -n 'rm -rf' src"))

    def test_b3_r2_a_double_quote_inside_single_quotes_cannot_rebalance_the_split(self):
        # Audit r4.2 B3-R2: cmd reads `"` inside '...' as a quote that hides the next `&`; paired
        # with an `&` inside another '...', the counts match while the boundaries do not.
        from approval_subject import (_shell_segments_for, inert_delete_mentions,
                                      inert_inline_python_code_words)

        hidden = "rg ' \" ' & rg ' \" ' & rg 'a & rg TOP {} x'"
        self.assertEqual(inert_inline_python_code_words(
            "rg 'a & python -c 1/2 & rg \" ' & python -c 1/2 & rg ' \" '"), {})
        for target in ("C:/Windows/win.ini", "../../outside.txt", "C:/work/.env",
                       "C:/Users/cui/hub_state.db", "escape_link"):
            with self.subTest(target=target):
                tail = hidden.format(target)
                self.assertEqual(inert_inline_python_code_words(
                    "python -c \"print('a:b')\" & " + tail), {})
                self.assertFalse(inert_delete_mentions("python -c \"print('rm -rf a:b')\" & " + tail))
        # The guard itself: a `"` inside '...' is refused by the bash/PowerShell reading.
        for text in ("rg ' \" ' src", "echo 'say \"hi\"'", "rg 'a\"' src"):
            with self.subTest(text=text):
                self.assertIsNone(_shell_segments_for(text, True))
        # `'` inside "..." is text to every shell and stays allowed.
        self.assertIsNotNone(_shell_segments_for("python -c \"print('a')\"", True))

    def test_segment_spans_are_character_offsets_shared_by_both_readings(self):
        from approval_subject import _shell_segments_for

        command = "rg -n 'rm -rf' src && python -c \"print(1)\" | head"
        for single_quotes in (True, False):
            with self.subTest(single_quotes=single_quotes):
                segments, spans = _shell_segments_for(command, single_quotes)
                self.assertEqual(spans, [(0, 18), (22, 42), (45, 49)])
                self.assertEqual([command[a:b] for a, b in spans],
                                 ["rg -n 'rm -rf' src", "python -c \"print(1)\"", "head"])
        # cmd also splits inside '...': same text, different spans.
        _, bash_spans = _shell_segments_for("echo 'a & b'", True)
        _, cmd_spans = _shell_segments_for("echo 'a & b'", False)
        self.assertEqual(bash_spans, [(0, 12)])
        self.assertEqual(cmd_spans, [(0, 7), (10, 12)])

    def test_the_exemption_is_bound_to_its_segment_and_word(self):
        from approval_subject import inert_inline_python_code_words

        self.assertEqual(
            inert_inline_python_code_words("rg -n 'rm -rf' src && python -B -c \"print('a:b')\" | head"),
            {1: (3, "print('a:b')")})
        self.assertEqual(inert_inline_python_code_words("python -c \"print('a/b')\" && cat x"),
                         {0: (2, "print('a/b')")})

    def test_nb1_only_spaces_and_tabs_are_stripped(self):
        from approval_subject import inert_delete_mentions, inert_inline_python_codes

        self.assertEqual(inert_inline_python_codes("\npython -c \"print('a:b')\"\n"), frozenset())
        for command in ("\u2028python -c \"print('rm -rf')\"", "\x0bpython -c \"print('rm -rf')\"",
                        "\u00a0python -c \"print('rm -rf')\"", "python -c \"print('rm -rf')\"\r\n"):
            with self.subTest(command=command):
                self.assertFalse(inert_delete_mentions(command))
        self.assertTrue(inert_delete_mentions(" \tpython -c \"print('rm -rf')\" \t"))


class InlinePythonReCompileTests(unittest.TestCase):
    """`re.compile` is the module's own function; the builtin `compile` stays refused."""

    def test_re_compile_is_allowed_as_a_module_function(self):
        from approval_subject import _inert_python_code

        for code in ("import re; print(re.compile('a+').findall('aaa'))",
                     "import re; p = re.compile('x', re.I); print(p.sub('y', 'X'))",
                     "import re as r; print(r.compile('a').split('bab'))",
                     "import re; m = re.compile('(a)').search('a'); print(m.group(1), m.span())",
                     "from re import compile as rc; print(rc('a').fullmatch('a'))"):
            with self.subTest(code=code):
                self.assertTrue(_inert_python_code(code))

    def test_the_builtin_compile_and_pattern_internals_stay_refused(self):
        from approval_subject import _inert_python_code

        for code in (
            "compile('1', 'x', 'eval')", "print(compile)", "compile = 1",
            "from re import compile", "from re import compile; print(compile('a'))",
            "import re as compile", "for compile in [1]:\n pass", "print([0 for compile in [1]])",
            "import json; json.compile('a')", "import re; x = re.compile; print(x)",
            # re.Pattern / re.Match attributes and methods off the method list
            "import re; print(re.compile('x').pattern)", "import re; print(re.compile('x').flags)",
            "import re; re.compile('x').scanner('x').match()",
            "import re; print(re.compile('x').__class__)",
            "import re; print(re.compile('(x)').search('x').expand('a'))",
            "import re; print(re.compile('x').search('x').re)",
            "import re; print(re.compile('x').search('x').string)",
            "import re; re.compile('x').__copy__()",
        ):
            with self.subTest(code=code):
                self.assertFalse(_inert_python_code(code))


if __name__ == "__main__":
    unittest.main()
