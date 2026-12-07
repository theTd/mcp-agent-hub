"""The record a non-command agy prompt binds to, tested on the pure helpers (no screen, no engine)."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from session_manager import (
    agy_file_binding, agy_transcript_command, agy_transcript_tool_call,
)


def mcp_call(server, tool, call_id="call-mcp"):
    return {"tool_name": "default_api:call_mcp_tool", "call_id": call_id,
            "args": {"ServerName": server, "ToolName": tool,
                     "ToolArgs": json.dumps({"query": "x"}, separators=(",", ":"))}}


def file_call(path, tool="read_file", call_id="call-file"):
    return {"tool_name": f"default_api:{tool}", "call_id": call_id, "args": {"Path": path}}


class CommandHeaderTests(unittest.TestCase):
    def test_a_requesting_permission_header_binds_the_mcp_call_it_names(self):
        calls = [mcp_call("kb", "get_status")]
        bound = agy_transcript_tool_call("Requesting permission for: kb/get_status", "", calls)
        self.assertEqual(bound["call_id"], "call-mcp")

    def test_the_same_header_without_an_mcp_record_stays_a_command(self):
        # A `run_command` prompt is headed the same way; the record must not turn it into an MCP
        # subject, or the screen copy would stop standing on its own.
        calls = [{"tool_name": "default_api:run_command", "call_id": "c1",
                  "args": {"CommandLine": "rm -rf build"}}]
        self.assertIsNone(agy_transcript_tool_call("Requesting permission for: rm -rf build", "",
                                                   calls))

    def test_a_single_unrelated_mcp_call_does_not_claim_a_command_header(self):
        # One open MCP call is not enough for a header that usually heads a command: only a
        # subject naming that server/tool makes the prompt a tool prompt.
        calls = [mcp_call("kb", "search")]
        self.assertIsNotNone(agy_transcript_tool_call("Requesting permission for: kb/search",
                                                      "kb/search", calls))
        self.assertIsNone(agy_transcript_tool_call("Requesting permission for: rm -rf build",
                                                   "rm -rf build", calls))

    def test_allow_calling_this_tool_only_binds_the_named_server_tool(self):
        calls = [mcp_call("kb", "get_status"), mcp_call("kb", "search", call_id="call-2")]
        bound = agy_transcript_tool_call("Allow calling this tool?", "kb/get_status", calls)
        self.assertEqual(bound["call_id"], "call-mcp")
        self.assertIsNone(agy_transcript_tool_call("Allow calling this tool?", "kb", calls))

    def test_a_command_prompt_is_never_read_as_a_file_prompt(self):
        calls = [file_call(r"E:\work\a.fsh")]
        self.assertIsNone(agy_transcript_tool_call("Run this command?", "py -3 a.py", calls))


class FileBindingTests(unittest.TestCase):
    def test_one_exact_file_call_is_the_binding(self):
        binding = agy_file_binding("Allow access to this file?", "Read: E:/work/a.fsh",
                                   [file_call("E:/work/a.fsh")])
        self.assertEqual(binding["source"], "exact")
        self.assertEqual(binding["call_id"] if "call_id" in binding else binding["call"]["call_id"],
                         "call-file")
        self.assertEqual(binding["path"], "E:/work/a.fsh")
        self.assertFalse(binding["truncated"])

    def test_a_case_folded_spelling_is_the_same_file(self):
        binding = agy_file_binding("Accept this file edit", "Edit: e:/WORK/Shaders/a.fsh",
                                   [file_call(r"E:\work\shaders\A.fsh", "edit_file")])
        self.assertEqual(binding["source"], "exact")
        self.assertEqual(binding["call"]["call_id"], "call-file")

    def test_a_cut_screen_spelling_binds_only_by_its_head(self):
        long_path = r"E:\work\shaders\glsl\very_long_name_for_the_light_term.fsh"
        binding = agy_file_binding("Accept this file edit",
                                   "Path: E:/work/shaders/glsl/very_long…", [file_call(long_path, "edit_file")])
        self.assertEqual(binding["source"], "prefix")
        self.assertEqual(binding["call"]["call_id"], "call-file")
        self.assertTrue(binding["truncated"])
        self.assertEqual(binding["path"], "E:/work/shaders/glsl/very_long…")

    def test_two_calls_that_share_a_head_bind_nothing(self):
        one = file_call(r"E:\work\shaders\glsl\a_very_long_name.fsh", "edit_file")
        two = file_call(r"E:\work\shaders\glsl\a_very_long_name_too.fsh", "edit_file", call_id="call-2")
        binding = agy_file_binding("Accept this file edit", "Path: E:/work/shaders/glsl/a_very…",
                                   [one, two])
        self.assertIsNone(binding.get("call"))
        self.assertEqual(binding["source"], "ambiguous")

    def test_display_ellipsis_is_a_head_even_if_that_spelling_is_an_open_call(self):
        head = "E:/work/shaders/very_long"
        for ellipsis in ("...", "…"):
            with self.subTest(ellipsis=ellipsis):
                shown = head + ellipsis
                calls = [file_call(shown, "edit_file"), file_call(head + "_file.py", "edit_file", "two")]
                binding = agy_file_binding("Accept this file edit", "", calls, shown)
                self.assertEqual(binding["source"], "ambiguous")
                self.assertEqual(binding["head"], head)
                self.assertIsNone(binding["call"])

    def test_the_two_spellings_of_one_real_path_bind_together(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
            real = Path(temp) / "real"
            real.mkdir()
            (real / "a.fsh").write_text("void main() {}\n", encoding="utf-8")
            link = Path(temp) / "link"
            if os.name == "nt":
                made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)],
                                      capture_output=True, text=True)
                if made.returncode != 0:
                    self.skipTest("this account cannot create a junction")
                self.addCleanup(lambda: link.exists() and link.rmdir())
            else:
                link.symlink_to(real)
            head = "Accept this file edit"
            screen = f"Path: {link.as_posix()}/a.fsh"
            record = str(real / "a.fsh")
            binding = agy_file_binding(head, screen, [file_call(record, "edit_file")])
            self.assertEqual(binding["source"], "exact")
            self.assertEqual(binding["call"]["call_id"], "call-file")


class TranscriptCommandTests(unittest.TestCase):
    def test_matching_preserves_token_boundaries_and_quoted_whitespace(self):
        command = 'cat "folder/a  file.txt" other.txt'
        calls = [{"command": command}]
        self.assertEqual(agy_transcript_command('cat   "folder/a  file.txt"   other.txt', calls), command)
        self.assertIsNone(agy_transcript_command('cat "folder/a file.txt" other.txt', calls))
        self.assertIsNone(agy_transcript_command('cat "folder/a  file.txt"other.txt', calls))

    def test_an_open_record_wins_only_inside_its_prefix(self):
        call = {"command": "py -3 C:\\work\\remote.py --task CASTAWAYL --limit 10"}
        self.assertEqual(agy_transcript_command("py -3 C:\\work\\remote.py …", [call]),
                         call["command"])
        self.assertIsNone(agy_transcript_command("py -3 C:\\work\\other.py …", [call]))


if __name__ == "__main__":
    unittest.main()
