"""Spawn-time approve-once prefixes, agy's full transcript command, and brief files.

No model calls and no real terminal: the fake core records keystrokes and the sessions' PTY start
is patched where a spawn test only needs the launch record.
"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fake_terminal_core import FakeTerminal
from session_manager import (
    AGY_NON_COMMAND_TOOLS,
    AUTO_APPROVE_ONCE_MAX_USES,
    CLIPPED_COMMAND_NOTE,
    AgentSession,
    HubSessionManager,
    agy_calls_after_generic,
    agy_calls_and_pending_after_generic,
    agy_file_binding,
    agy_transcript_command,
    agy_transcript_tool_call,
    command_starts_with_prefix,
    normalize_brief_markdown,
    normalize_auto_approve_once_prefixes,
    parent_interaction_view,
    parse_agy_approval_prompt,
)

PREFIX = r"C:\tools\adb.exe shell"
COMMAND = r"C:\tools\adb.exe shell getprop ro.build.version"
# omp's own transcript start row is a display copy: every string argument is cut at 200
# characters + `…`, so the `; Remove-Item …` tail never reaches the hub.
CUT_COMMAND = (PREFIX + r" getprop ro.product." + "x" * 170)[:200] + "…"
AGY_FULL = r"py -3 C:\work\remote.py --task CASTAWAYL --limit 10"
AGY_SCREEN = r"py -3 C:\work\remote.py --task CASTAWAYL…"


def append_rows(path: Path, *rows) -> None:
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")


class PrefixValidationTests(unittest.TestCase):
    def test_absolute_program_paths_are_accepted(self):
        prefixes = [PREFIX, r"\\server\share\run.exe --flag", "/d/tools/run.sh"]
        self.assertEqual(normalize_auto_approve_once_prefixes(prefixes), prefixes)

    def test_bare_and_relative_program_names_are_rejected(self):
        for bad in ("adb.exe shell", "py -3 x.py", r"tools\adb.exe", "run.sh", "./run.sh"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_auto_approve_once_prefixes([bad])

    def test_shape_and_shell_syntax_are_rejected(self):
        for bad in ("not a list", [""], [None], [PREFIX + "\nnext"], [PREFIX + "\x7f"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_auto_approve_once_prefixes(bad)
        for syntax in (";", "|", "&", ">", "<", "`", "$(", "(", ")"):
            with self.subTest(syntax=syntax), self.assertRaises(ValueError):
                normalize_auto_approve_once_prefixes([PREFIX + " a " + syntax + " b"])
        with self.assertRaises(ValueError):
            normalize_auto_approve_once_prefixes([PREFIX] * 33)

    def test_prefix_matches_at_a_word_boundary_only(self):
        self.assertTrue(command_starts_with_prefix(COMMAND, PREFIX))
        self.assertTrue(command_starts_with_prefix(PREFIX, PREFIX))
        self.assertFalse(command_starts_with_prefix(PREFIX + "x --flag", PREFIX))
        self.assertFalse(command_starts_with_prefix(r"C:\tools\adb.exe.shell", PREFIX))
        self.assertFalse(command_starts_with_prefix(COMMAND.lower(), PREFIX))


class PrefixMatchTests(unittest.TestCase):
    def session(self, prefixes=(PREFIX,)):
        return SimpleNamespace(engine="omp", profile_snapshot={"auto_approve_once_prefixes": list(prefixes)})

    def interaction(self, command=COMMAND, source="transcript", truncated=False):
        return {"metadata": {"command": command, "command_source": source,
                             "command_truncated": truncated}}

    def test_complete_transcript_command_matches(self):
        self.assertEqual(
            HubSessionManager._auto_approve_once_prefix_matches(self.session(), self.interaction()), PREFIX
        )

    def test_every_shell_metacharacter_blocks_the_match(self):
        for token in (";", "|", "&", ">", "<", "`", "$(", "(", ")"):
            with self.subTest(token=token):
                self.assertIsNone(
                    HubSessionManager._auto_approve_once_prefix_matches(
                        self.session(), self.interaction(COMMAND + " " + token + " x")
                    )
                )
        self.assertIsNone(
            HubSessionManager._auto_approve_once_prefix_matches(
                self.session(), self.interaction(COMMAND + "\nrm -rf x")
            )
        )
        # PowerShell runs a subexpression in argument position; it is never auto-approved.
        self.assertIsNone(
            HubSessionManager._auto_approve_once_prefix_matches(
                self.session(), self.interaction(PREFIX + " (Remove-Item C:\\x -Recurse)")
            )
        )

    def test_any_control_character_blocks_the_match(self):
        for control in ("\x07", "\t", "\x1b", "\x7f"):
            with self.subTest(control=repr(control)):
                self.assertIsNone(
                    HubSessionManager._auto_approve_once_prefix_matches(
                        self.session(), self.interaction(COMMAND + " x" + control + "y")
                    )
                )

    def test_missing_complete_flag_is_not_trusted(self):
        interaction = {"metadata": {"command": COMMAND, "command_source": "transcript"}}
        self.assertIsNone(
            HubSessionManager._auto_approve_once_prefix_matches(self.session(), interaction)
        )

    def test_screen_and_truncated_commands_never_match(self):
        for source, truncated in (("screen", False), ("screen", True), ("none", False), ("transcript", True)):
            with self.subTest(source=source, truncated=truncated):
                self.assertIsNone(
                    HubSessionManager._auto_approve_once_prefix_matches(
                        self.session(), self.interaction(source=source, truncated=truncated)
                    )
                )

    def test_a_cut_command_is_never_approved_even_marked_complete(self):
        # A later caller that builds the metadata itself must not get past the cut text: the flag
        # alone is not the guard (omp's own start row is a transcript record with a cut command).
        for engine in ("omp", "agy"):
            session = self.session()
            session.engine = engine
            with self.subTest(engine=engine):
                self.assertIsNone(HubSessionManager._auto_approve_once_prefix_matches(
                    session, self.interaction(COMMAND + "…", truncated=False)
                ))
                self.assertIsNone(HubSessionManager._auto_approve_once_prefix_matches(
                    session, self.interaction(CUT_COMMAND, truncated=False)
                ))

    def test_other_engines_and_unmatched_commands_never_match(self):
        session = self.session()
        command = self.interaction()
        session.engine = "codex"
        self.assertIsNone(HubSessionManager._auto_approve_once_prefix_matches(session, command))
        session.engine = "omp"
        self.assertIsNone(HubSessionManager._auto_approve_once_prefix_matches(
            session, self.interaction(r"D:\other\adb.exe shell getprop")
        ))

    def test_agy_sandbox_bypass_and_file_prompts_never_match(self):
        session = self.session()
        session.engine = "agy"
        for extra in ({"sandbox_bypass": True}, {"tool": "read_file"}, {"tool": "call_mcp_tool"}):
            with self.subTest(extra=extra):
                interaction = self.interaction()
                interaction["metadata"].update(extra)
                self.assertIsNone(
                    HubSessionManager._auto_approve_once_prefix_matches(session, interaction)
                )
        interaction = self.interaction()
        interaction["metadata"]["tool"] = "run_command"
        self.assertEqual(
            HubSessionManager._auto_approve_once_prefix_matches(session, interaction), PREFIX
        )


AGY_BOX = "────────────────────────────────────────"
# The live `outside workspace` prompt (int-16471d59): agy heads its diff with a bare label, names
# the file with its diff stats on the next row, and asks again below the box.
AGY_PENDING_EDIT = "\n".join((
    "╭────────────────────────────────────────────────────────────────────────╮",
    "│ Pending edit                                                           │",
    "│ E:/work/shaders/glsl/cvt_light.fsh  +2 -1",
    "│  @@ -12,7 +12,7 @@",
    "│  12  uniform sampler2D uDepth;",
    "│  13 -  float light = computeLight(uv);",
    "│  13 +  float light = computeLight(uv, normal);",
    "│  14  gl_FragColor = vec4(light);",
    "╰────────────────────────────────────────────────────────────────────────╯",
    "Reason: outside workspace",
    "Accept this file edit?",
    "1. Yes, accept this change",
    "2. Yes, and always allow non-workspace access",
    "3. No, reject this change",
    "esc to cancel",
))
AGY_PENDING_FILE = "E:/work/shaders/glsl/cvt_light.fsh"


class AgyPromptParseTests(unittest.TestCase):
    """agy's permission prompts as its TUI draws them: a framed command, and its other questions."""

    RUN_OPTIONS = (
        "│ 1. Yes, run command │",
        "│ 2. Yes, and always allow in this conversation │",
        "│ 4. No, cancel │",
    )

    def test_a_framed_command_is_read_without_its_box_characters(self):
        screen = "\n".join((
            AGY_BOX,
            "Requesting permission for",
            r"│ py -3 C:\work\remote.py --task CASTAWAYL │",
            "│ --limit 10 │",
            "Run this command?",
            "Reason: fetch the board listing",
            *self.RUN_OPTIONS,
            "esc to cancel",
        ))
        parsed = parse_agy_approval_prompt(screen)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["header"], "Run this command?")
        self.assertEqual(parsed["reason"], "fetch the board listing")
        # The rows join with one space and no frame character survives.
        self.assertEqual(parsed["command"],
                         r"py -3 C:\work\remote.py --task CASTAWAYL --limit 10")
        self.assertEqual([o["key"] for o in parsed["options"]], ["1", "2", "4"])
        self.assertEqual([o["action"] for o in parsed["options"]],
                         ["approve_once", "approve_session", "deny"])

    def test_reason_and_option_rows_never_join_the_command(self):
        screen = "\n".join((
            "Requesting permission for",
            "rm -rf .\\dist",
            "Reason: the build directory is disposable",
            "Run this command?",
            *self.RUN_OPTIONS,
            "esc to cancel",
        ))
        parsed = parse_agy_approval_prompt(screen)
        self.assertEqual(parsed["command"], "rm -rf .\\dist")
        self.assertEqual(parsed["reason"], "the build directory is disposable")

    def test_a_file_prompt_keeps_its_path_and_shows_the_reason_once(self):
        screen = "\n".join((
            AGY_BOX,
            r"  Read: C:\work\report.md",
            "  Reason: needed for the summary",
            "  Allow access to this file?",
            "  1. Yes, allow this read",
            "  2. Yes, and always allow reads in this conversation",
            "  3. No, deny",
            "  esc to cancel",
        ))
        parsed = parse_agy_approval_prompt(screen)
        self.assertEqual(parsed["header"], "Allow access to this file?")
        self.assertEqual(parsed["reason"], "needed for the summary")
        self.assertEqual(parsed["command"], r"Read: C:\work\report.md")
        self.assertNotIn("Reason", parsed["command"])
        self.assertEqual([o["action"] for o in parsed["options"]],
                         ["approve_once", "approve_session", "deny"])

    def test_a_create_prompt_keeps_the_target_path(self):
        screen = "\n".join((
            AGY_BOX,
            r"  Create: C:\work\notes\new.md",
            "  Allow creation of this file?",
            "  1. Yes, create this file",
            "  2. Yes, and always allow creating files in this conversation",
            "  3. No, deny",
            "  esc to cancel",
        ))
        parsed = parse_agy_approval_prompt(screen)
        self.assertEqual(parsed["header"], "Allow creation of this file?")
        self.assertEqual(parsed["command"], r"Create: C:\work\notes\new.md")
        self.assertEqual([o["action"] for o in parsed["options"]],
                         ["approve_once", "approve_session", "deny"])

    def test_a_tool_prompt_keeps_the_server_tool_and_its_arguments(self):
        screen = "\n".join((
            AGY_BOX,
            "  kb/get_status",
            '  Arguments: {"repo": "knowledge"}',
            "  Allow calling this tool?",
            "  1. Yes, allow this call",
            "  2. Yes, and always allow this tool in this conversation",
            "  3. No, and always deny tool 'kb/get_status' (Persist to settings.json)",
            "  4. No, deny",
            "  esc to cancel",
        ))
        parsed = parse_agy_approval_prompt(screen)
        self.assertEqual(parsed["header"], "Allow calling this tool?")
        # Both subject rows survive, in screen order, and no `Reason:` row joined them.
        self.assertEqual(parsed["command"],
                         'kb/get_status Arguments: {"repo": "knowledge"}')
        self.assertEqual([o["key"] for o in parsed["options"]], ["1", "2", "3", "4"])
        self.assertEqual([o["action"] for o in parsed["options"]],
                         ["approve_once", "approve_session", "persist", "deny"])

    def test_a_sandbox_bypass_prompt_keeps_the_command_it_would_run(self):
        screen = "\n".join((
            AGY_BOX,
            "  run_command",
            r"  CommandLine: Get-ChildItem -Recurse C:\work",
            "  Allow sandbox bypass for command execution?",
            "  1. Yes, run without the sandbox",
            "  2. No, deny",
            "  esc to cancel",
        ))
        parsed = parse_agy_approval_prompt(screen)
        self.assertEqual(parsed["header"], "Allow sandbox bypass for command execution?")
        self.assertIn(r"Get-ChildItem -Recurse C:\work", parsed["command"])
        self.assertEqual([o["action"] for o in parsed["options"]], ["approve_once", "deny"])

    def test_the_subject_block_is_bounded(self):
        rows = [f"  Diff row {i}" for i in range(1, 12)]
        screen = "\n".join((AGY_BOX, *rows, "  Accept this file edit", "  1. Yes, accept",
                            "  2. No, deny", "  esc to cancel"))
        parsed = parse_agy_approval_prompt(screen)
        self.assertEqual(parsed["header"], "Accept this file edit")
        # At most eight rows, joined into one line, nearest the question first.
        self.assertEqual(parsed["command"], " ".join(f"Diff row {i}" for i in range(4, 12)))

    def test_a_pending_edit_prompt_names_its_file_from_the_diff_head(self):
        # int-16471d59: the heading names no file, the row under it does, and the diff between it
        # and the question pushes both out of the bounded subject block.
        parsed = parse_agy_approval_prompt(AGY_PENDING_EDIT)
        self.assertEqual(parsed["header"], "Accept this file edit?")
        self.assertEqual(parsed["reason"], "outside workspace")
        self.assertEqual(parsed["prompt_kind"], "file_edit")
        self.assertEqual(parsed["path"], AGY_PENDING_FILE)
        self.assertEqual([o["action"] for o in parsed["options"]],
                         ["approve_once", "persist", "deny"])

    def test_a_pending_creation_prompt_names_the_file_it_would_create(self):
        screen = "\n".join((
            "Pending creation",
            "E:/work/notes/new.md  +12",
            "Reason: outside workspace",
            "Allow creation of this file?",
            "1. Yes, create this file",
            "2. Yes, and always allow creating files in this conversation",
            "3. No, deny",
            "esc to cancel",
        ))
        parsed = parse_agy_approval_prompt(screen)
        self.assertEqual(parsed["prompt_kind"], "file_create")
        self.assertEqual(parsed["path"], "E:/work/notes/new.md")

    def test_a_diff_body_row_never_becomes_the_path(self):
        # A context row in a shader diff starts with `//`; it is a comment, not an absolute path.
        screen = "\n".join((
            "Pending edit",
            "  // light accumulation",
            "  // global uniform",
            "Accept this file edit?",
            "1. Yes, accept this change",
            "2. No, reject this change",
            "esc to cancel",
        ))
        parsed = parse_agy_approval_prompt(screen)
        self.assertEqual(parsed["prompt_kind"], "file_edit")
        self.assertEqual(parsed["path"], "")

    def test_a_newer_action_row_beats_an_older_pending_edit_in_scrollback(self):
        screen = "\n".join((
            "Pending edit",
            "E:/work/old.fsh  +1 -1",
            "Completed edit.",
            "Read: E:/work/new.txt",
            "Reason: outside workspace",
            "Allow access to this file?",
            "1. Yes, allow once",
            "2. No, deny",
            "esc to cancel",
        ))
        parsed = parse_agy_approval_prompt(screen)
        self.assertEqual(parsed["prompt_kind"], "file_access")
        self.assertEqual(parsed["path"], "E:/work/new.txt")

    def test_a_numbered_list_in_the_output_is_not_a_permission_prompt(self):
        # int-97539512's other half: a worker streamed a numbered list while agy sat idle, and its
        # `No …` row plus the TUI's status hint made it look like an approval prompt.
        for screen in (
            "\n".join(("Plan:", "1. Read the shader", "2. No changes needed", "3. Done",
                       "esc to cancel")),
            "\n".join(("1. Fix the light term", "2. Rerun the render", "esc to cancel")),
            "\n".join(("Would this work?", "1. Check the shader", "2. No changes needed",
                       "esc to cancel")),
            "\n".join(("Which module?", "Question 1/2", "1. Yes", "2. No", "esc to cancel")),
        ):
            with self.subTest(screen=screen.splitlines()[:2]):
                self.assertIsNone(parse_agy_approval_prompt(screen))

    def test_a_prompt_whose_question_row_is_unknown_is_still_read(self):
        # Never under-report a real prompt: a question this code does not know, with agy's hint and
        # Yes/No rows under a row ending in `?`, is still one.
        screen = "\n".join((
            AGY_BOX,
            "  Delete the build directory?",
            "  1. Yes, delete it",
            "  2. No, keep it",
            "  esc to cancel",
        ))
        parsed = parse_agy_approval_prompt(screen)
        self.assertEqual(parsed["header"], "Delete the build directory?")
        self.assertEqual([o["action"] for o in parsed["options"]], ["approve_once", "deny"])


class AgyCreationRowPathTests(unittest.TestCase):
    """agy's creation rows, labelled rows and framed sections: which file the prompt names.

    agy draws a creation row as the bare path followed by its diff stat and the first line of the
    content (`D:/…/file.md  +1 1  +  # first line`), and it frames the prompt's section, so the
    file name has to be read off the row itself rather than off the bounded subject block.
    """

    CREATE_OPTIONS = (
        "1. Yes, create this file",
        "2. Yes, and always allow creating files in this conversation",
        "3. No, deny",
    )

    def parsed_path(self, section, *, framed=False):
        if framed:
            rows = ["╭" + "─" * 70 + "╮",
                    *[f"│ {row}" for row in section],
                    "╰" + "─" * 70 + "╯"]
        else:
            rows = list(section)
        screen = "\n".join((*rows, "Reason: outside workspace",
                            "Allow creation of this file?", *self.CREATE_OPTIONS,
                            "esc to cancel"))
        parsed = parse_agy_approval_prompt(screen)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["prompt_kind"], "file_create")
        return parsed["path"]

    def test_a_creation_row_keeps_the_file_and_drops_its_stat_and_content(self):
        # `+1 1  +  # first line` is the stat, the added-line count and the content's first row.
        for row in ("D:/work/notes/new.md  +1 1  +  # first line",
                    "D:/work/notes/new.md  +1",
                    "D:/work/notes/new.md  +1 -0"):
            with self.subTest(row=row):
                self.assertEqual(self.parsed_path([row]), "D:/work/notes/new.md")

    def test_a_creation_row_inside_the_frame_is_read_the_same_way(self):
        self.assertEqual(
            self.parsed_path(["D:/work/notes/new.md  +1 1  +  # first line"], framed=True),
            "D:/work/notes/new.md",
        )

    def test_a_labelled_row_names_the_file_after_its_label(self):
        for row in ("Path: D:/work/settings/config.json",
                    "TargetFile: D:/work/settings/config.json",
                    "File: D:/work/settings/config.json",
                    "Create: D:/work/settings/config.json"):
            with self.subTest(row=row):
                self.assertEqual(self.parsed_path([row]), "D:/work/settings/config.json")

    def test_a_path_above_a_long_framed_diff_is_still_read(self):
        # A diff longer than the old 40-row window: the frame's own top border bounds the scan, and
        # the file name at the head of the section is still found.
        section = ["Pending creation", "D:/work/notes/long.md  +60 0",
                   *[f"  {index} +  line {index} of the new file" for index in range(1, 61)]]
        self.assertEqual(self.parsed_path(section, framed=True), "D:/work/notes/long.md")

    def test_a_path_in_an_older_prompt_above_the_frame_is_never_read(self):
        # The section starts at its own top border: the previous prompt's file is scrollback.
        screen = "\n".join((
            "Pending creation",
            "D:/work/notes/closed.md  +1",
            "Allow creation of this file?",
            "1. Yes, create this file", "2. No, deny",
            "╭" + "─" * 70 + "╮",
            "│ D:/work/notes/new.md  +1 1",
            "╰" + "─" * 70 + "╯",
            "Reason: outside workspace",
            "Allow creation of this file?", *self.CREATE_OPTIONS, "esc to cancel",
        ))
        parsed = parse_agy_approval_prompt(screen)
        self.assertEqual(parsed["prompt_kind"], "file_create")
        self.assertEqual(parsed["path"], "D:/work/notes/new.md")


class AgyFileBindingTests(unittest.TestCase):
    """Which open call a file prompt asks about, and how much the screen's own path proves."""

    @staticmethod
    def call(path, tool="default_api:write_file", call_id=""):
        return {"tool_name": tool, "command": path, "args": {"Path": path}, "call_id": call_id}

    HEAD = "D:/work/deeply/nested/tree/s"
    DEEP = "D:/work/deeply/nested/tree/src/cvt_light.fsh"

    def test_a_truncated_screen_path_binds_the_one_record_it_leads_into(self):
        deep = self.call(self.DEEP, call_id="c1")
        other = self.call("D:/work/other.md", call_id="c2")
        bind = agy_file_binding("Allow creation of this file?", "", [deep, other], self.HEAD)
        self.assertIs(bind["call"], deep)
        self.assertTrue(bind["truncated"])
        self.assertEqual(bind["source"], "prefix")
        self.assertEqual(bind["path"], self.HEAD)

    def test_two_records_under_the_same_head_stay_unbound(self):
        first = self.call("D:/work/deeply/nested/tree/src/a.fsh", call_id="c1")
        second = self.call("D:/work/deeply/nested/tree/src/b.fsh", call_id="c2")
        bind = agy_file_binding("Allow creation of this file?", "", [first, second], self.HEAD)
        self.assertIsNone(bind["call"])
        self.assertTrue(bind["truncated"])
        self.assertEqual(bind["source"], "ambiguous")

    def test_an_exact_path_is_not_reported_as_truncated(self):
        exact = self.call(self.DEEP, call_id="c1")
        bind = agy_file_binding("Allow creation of this file?", "", [exact], self.DEEP.upper())
        self.assertIs(bind["call"], exact)
        self.assertFalse(bind["truncated"])
        self.assertEqual(bind["source"], "exact")

    def test_a_head_that_leads_nowhere_binds_nothing(self):
        deep = self.call(self.DEEP, call_id="c1")
        bind = agy_file_binding("Allow creation of this file?", "", [deep], "E:/work/deeply/nested/tree")
        self.assertIsNone(bind["call"])
        self.assertEqual(bind["source"], "unmatched")

    def test_a_row_that_names_the_file_exactly_binds_the_record(self):
        # The wrapped/creation row spellings are read off the prompt's own section.
        deep = self.call(self.DEEP, call_id="c1")
        bind = agy_file_binding(
            "Allow creation of this file?", "", [deep], "",
            rows=[f"{self.DEEP}  +1 1  +  # first line", "Pending creation"],
        )
        self.assertIs(deep, bind["call"])
        self.assertFalse(bind["truncated"])
        self.assertEqual(bind["path"], self.DEEP)


class AgyTranscriptMatchTests(unittest.TestCase):
    """The record behind agy's non-command prompts, and what a finished call leaves open."""

    @staticmethod
    def call(tool, command="", call_id="", **args):
        return {"tool_name": tool, "command": command, "args": args, "call_id": call_id}

    def test_a_file_prompt_matches_the_one_call_with_that_path(self):
        read = self.call("read_file", **{"Path": r"C:\work\a.txt", "StartLine": 1, "EndLine": 20})
        run = self.call("run_command", command="Get-ChildItem", **{"CommandLine": "Get-ChildItem"})
        self.assertIs(agy_transcript_tool_call(
            "Allow access to this file?", r"Read: C:\work\a.txt", [read, run]
        ), read)
        self.assertIsNone(agy_transcript_tool_call(
            "Accept this file edit", r"Edit: C:\work\a.txt", [read, run]
        ))

    def test_two_calls_on_the_same_path_are_ambiguous(self):
        first = self.call("read_file", call_id="r1", **{"Path": r"C:\work\a.txt"})
        second = self.call("read_file", call_id="r2", **{"Path": r"C:\work\a.txt"})
        self.assertIsNone(agy_transcript_tool_call(
            "Allow access to this file?", r"Read: C:\work\a.txt", [first, second]
        ))

    def test_a_path_only_inside_diff_content_is_not_prompt_identity(self):
        edit = self.call("edit_file", call_id="e1", **{"Path": r"C:\work\a.py"})
        read = self.call("read_file", call_id="r1", **{"Path": r"C:\work\b.py"})
        subject = "\n".join((
            r"--- a/C:\work\a.py",
            r"+++ b/C:\work\a.py",
            "-  old line",
            "+  new line",
        ))
        self.assertIsNone(agy_transcript_tool_call("Accept this file edit", subject, [edit, read]))

    def test_the_screen_path_matches_a_call_the_bounded_block_no_longer_names(self):
        # int-16471d59: the path row sits above the diff, so the prompt's bounded subject block is
        # only diff rows. The path the prompt itself named is what ties it to the record.
        first = self.call("edit_file", call_id="e1", **{"Path": r"E:\work\a.fsh"})
        second = self.call("edit_file", call_id="e2", **{"Path": r"E:\work\b.fsh"})
        block = " ".join(("uniform sampler2D uDepth;", "-  float light = f(uv);",
                          "+  float light = f(uv, n);"))
        self.assertIs(agy_transcript_tool_call(
            "Accept this file edit?", block, [first, second], r"E:/WORK/a.fsh"
        ), first)
        # A path no open call owns is never taken as the single open call's answer.
        self.assertIsNone(agy_transcript_tool_call(
            "Accept this file edit?", block, [first, second], r"E:/work/c.fsh"
        ))

    def test_an_unreadable_subject_cannot_bind_a_single_file_call(self):
        read = self.call("read_file", **{"Path": r"C:\work\a.txt"})
        run = self.call("run_command", command="ls", **{"CommandLine": "ls"})
        self.assertIsNone(agy_transcript_tool_call("Allow access to this file?", "", [read, run]))

    def test_an_unreadable_subject_fits_no_call_at_all(self):
        first = self.call("read_file", call_id="r1", **{"Path": r"C:\work\a.txt"})
        second = self.call("read_file", call_id="r2", **{"Path": r"C:\work\b.txt"})
        self.assertIsNone(agy_transcript_tool_call("Allow access to this file?", "", [first, second]))

    def test_an_mcp_prompt_matches_the_call_it_names(self):
        status = self.call("call_mcp_tool", **{"ServerName": "kb", "ToolName": "get_status",
                                              "Arguments": "{}"})
        read = self.call("call_mcp_tool", **{"ServerName": "fs", "ToolName": "read_file",
                                             "Arguments": "{}"})
        self.assertIs(agy_transcript_tool_call(
            "Allow calling this tool?", "kb/get_status\nArguments: {}", [status, read]
        ), status)
        self.assertIs(agy_transcript_tool_call(
            "Allow calling this tool?", "Tool: fs/read_file", [status, read]
        ), read)

    def test_an_mcp_prompt_naming_no_open_call_is_ambiguous(self):
        status = self.call("call_mcp_tool", **{"ServerName": "kb", "ToolName": "get_status"})
        read = self.call("call_mcp_tool", **{"ServerName": "fs", "ToolName": "read_file"})
        self.assertIsNone(agy_transcript_tool_call(
            "Allow calling this tool?", "some-other-server/other_tool", [status, read]
        ))

    def test_a_sandbox_bypass_prompt_matches_the_flagged_run_command(self):
        plain = self.call("run_command", command="ls", **{"CommandLine": "ls"})
        bypass = self.call("run_command", command="ls -R", **{"CommandLine": "ls -R",
                                                              "BypassSandbox": True})
        self.assertIs(agy_transcript_tool_call(
            "Allow sandbox bypass for command execution?", "", [plain, bypass]
        ), bypass)

    def test_the_bypass_flag_may_be_json_text(self):
        one = self.call("run_command", command="ls", call_id="a", **{"CommandLine": "ls"})
        two = self.call("run_command", command="ls -R", call_id="b",
                        **{"CommandLine": "ls -R", "BypassSandbox": "true"})
        self.assertIs(agy_transcript_tool_call(
            "Allow sandbox bypass for command execution?", "", [one, two]
        ), two)

    def test_two_unflagged_run_commands_are_ambiguous(self):
        one = self.call("run_command", command="ls", **{"CommandLine": "ls"})
        two = self.call("run_command", command="ls -R", **{"CommandLine": "ls -R"})
        self.assertIsNone(agy_transcript_tool_call(
            "Allow sandbox bypass for command execution?", "", [one, two]
        ))

    def test_a_lone_run_command_answers_its_bypass_prompt(self):
        only = self.call("run_command", command="ls", **{"CommandLine": "ls"})
        self.assertIs(agy_transcript_tool_call(
            "Allow sandbox bypass for command execution?", "", [only]
        ), only)

    def test_the_non_command_tools_never_come_from_a_plain_command(self):
        self.assertNotIn("run_command", AGY_NON_COMMAND_TOOLS)
        self.assertTrue({"read_file", "write_file", "edit_file", "call_mcp_tool"}
                        <= AGY_NON_COMMAND_TOOLS)

    def test_a_generic_row_empties_a_single_call(self):
        call = self.call("run_command", command="ls", call_id="c1", **{"CommandLine": "ls"})
        self.assertEqual(agy_calls_after_generic({"type": "GENERIC"}, [call]), [])

    def test_a_generic_row_keeps_the_calls_still_open(self):
        # Two calls open and a row that names neither: only ONE of them finished, and agy emits the
        # rows in completion order, so the earliest open call is not necessarily the finished one.
        # Dropping it was the parallel-call bug (a batch of [write_file, run_command] lost the
        # write_file record the moment run_command answered). Both stay candidates.
        first = self.call("run_command", command="ls", call_id="c1", **{"CommandLine": "ls"})
        second = self.call("run_command", command="git status", call_id="c2",
                           **{"CommandLine": "git status"})
        self.assertEqual(agy_calls_after_generic({"type": "GENERIC"}, [first, second]),
                         [first, second])

    def test_a_generic_row_echoing_one_command_drops_that_call(self):
        # The row's content is exactly one call's command: that names the finished call.
        first = self.call("run_command", command="ls", call_id="c1", **{"CommandLine": "ls"})
        second = self.call("run_command", command="git status", call_id="c2",
                           **{"CommandLine": "git status"})
        self.assertEqual(agy_calls_after_generic({"type": "GENERIC", "content": "git status"},
                                                 [first, second]), [first])

    def test_a_named_generic_row_drops_only_that_call(self):
        first = self.call("run_command", command="ls", call_id="c1", **{"CommandLine": "ls"})
        second = self.call("run_command", command="git status", call_id="c2",
                           **{"CommandLine": "git status"})
        for key in ("call_id", "tool_call_id", "id"):
            with self.subTest(key=key):
                self.assertEqual(
                    agy_calls_after_generic({"type": "GENERIC", key: "c2"}, [first, second]), [first]
                )

    def test_a_name_nothing_knows_keeps_every_call(self):
        # A row naming a call this batch does not know used to drop the earliest open call - the
        # same guess that lost a still-open parallel call.
        first = self.call("run_command", command="ls", call_id="c1", **{"CommandLine": "ls"})
        second = self.call("run_command", command="git status", call_id="c2",
                           **{"CommandLine": "git status"})
        self.assertEqual(
            agy_calls_after_generic({"type": "GENERIC", "call_id": "other"}, [first, second]),
            [first, second]
        )

    def test_a_counted_batch_stays_until_every_result_arrives(self):
        first = self.call("run_command", command="ls", call_id="c1", **{"CommandLine": "ls"})
        second = self.call("write_file", command="a.txt", call_id="c2", **{"Path": "a.txt"})
        # First result in, out of issue order: the write_file call must stay (its prompt may be
        # the next one on screen). The list clears only when the batch's count reaches zero.
        calls, pending = agy_calls_and_pending_after_generic({"type": "GENERIC"}, [first, second], 2)
        self.assertEqual((calls, pending), ([first, second], 1))
        calls, pending = agy_calls_and_pending_after_generic(
            {"type": "GENERIC", "content": "a.txt"}, [first, second], 1)
        self.assertEqual((calls, pending), ([first], 0))
        self.assertEqual(agy_calls_and_pending_after_generic({"type": "GENERIC"}, [first], 1), ([], 0))

    def test_a_multi_row_command_matches_the_joined_screen_row(self):
        full = "py -3 C:\\work\\remote.py\n--task CASTAWAYL --limit 10"
        screen = r"py -3 C:\work\remote.py --task CASTAWAYL --limit 10"
        self.assertEqual(agy_transcript_command(screen, [{"command": full}]), full)

    def test_a_joined_copy_of_two_closed(self):
        full = "py -3 C:\\work\\remote.py\n--task CASTAWAYL --limit 10"
        calls = [{"command": full}, {"command": full}]
        self.assertIsNone(agy_transcript_command(r"py -3 C:\work\remote.py --task CASTAWAYL --limit 10", calls))

    def test_a_whitespace_run_inside_a_row_is_the_same_command(self):
        # agy re-indents a command and draws a double space before its diff stat. Whitespace runs
        # fold on both sides, so a re-spaced copy of one command is that command - the tokens
        # themselves still have to agree, which is what the next test pins.
        calls = [{"command": "py  -3 x.py"}]
        self.assertEqual(agy_transcript_command("py -3 x.py", calls), "py  -3 x.py")

    def test_the_fold_never_makes_a_different_command(self):
        calls = [{"command": "py -3 x.py"}]
        self.assertIsNone(agy_transcript_command("py -3 y.py", calls))
        self.assertIsNone(agy_transcript_command("py -3 x.pyz", calls))

    def test_a_cut_command_still_matches_by_unique_prefix(self):
        calls = [{"command": r"py -3 C:\work\remote.py --task CASTAWAYL --limit 10"}]
        self.assertEqual(agy_transcript_command(AGY_SCREEN, calls),
                         r"py -3 C:\work\remote.py --task CASTAWAYL --limit 10")


class HubCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.temp = tempfile.TemporaryDirectory(prefix="hub-prefix-")
        self.root = Path(self.temp.name)
        profiles = self.root / "profiles.json"
        profiles.write_text('{"profiles":{}}', encoding="utf-8")
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            self.hub = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        self.fake = FakeTerminal()
        self.hub.core = self.fake
        await self.hub.start()
        self.hub.profiles["omp-brief"] = {
            "name": "OMP Brief", "engine": "omp", "enabled": True, "kind": "tui",
            "command": "unused", "args": [], "task_mode": "omp_positional",
        }

    async def asyncTearDown(self):
        await self.hub.archive_all_sessions_on_shutdown()
        self.temp.cleanup()

    def session(self, engine, prefixes=(), uses=0):
        sid = f"{engine}-prefix"
        sess = AgentSession(sid, engine, engine, "tui", "Prefix fixture", str(self.root), "unused", [],
                            core=self.fake)
        sess.engine = engine
        sess.status = "running"
        sess.profile_snapshot = {
            "engine": engine,
            "auto_approve_once_prefixes": list(prefixes),
            "auto_approve_once_uses": uses,
        }
        sess._loop = asyncio.get_running_loop()
        self.fake.spawn(sid, ["fixture"])
        self.hub.sessions[sid] = sess
        self.inputs = self.fake.inputs_of(sid)
        return sess

    async def until(self, predicate, timeout=5.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() >= deadline:
                self.fail("condition not reached")
            await asyncio.sleep(0.02)

    def approval(self, command=COMMAND, source="transcript", truncated=False):
        return {
            "kind": "approval_request",
            "title": "OMP Tool Approval (bash)",
            "prompt": f"Allow tool: bash\nCommand: {command}",
            "options": ["Approve", "Deny"],
            "source": "omp_approval_event",
            "metadata": {
                "omp_prompt": "tool", "omp_options": ["Approve", "Deny"],
                "command": command, "command_source": source, "command_truncated": truncated,
            },
        }


class AutoApproveOnceTests(HubCase):
    async def test_prefix_answers_approve_once_and_records_the_event(self):
        sess = self.session("omp", [PREFIX])
        with patch.object(sess, "write_input", side_effect=self.inputs.append):
            interaction = await self.hub.register_pending_interaction(sess, **self.approval())
        self.assertEqual(interaction["auto_approval"]["prefix"], PREFIX)
        await asyncio.sleep(0.8)
        self.assertIn("\x11", self.inputs)          # Ctrl+Q: Approve once
        self.assertNotIn("\x1b[B", "".join(self.inputs))  # never the session row
        self.assertIsNone(sess.pending_interaction)
        self.assertEqual(sess.profile_snapshot["auto_approve_once_uses"], 1)
        events = [e for e in self.hub.get_worker_events(sess.session_id, 0)
                  if e["type"] == "approval_auto_resolved"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["data"]["command"], COMMAND)
        self.assertEqual(events[0]["data"]["prefix"], PREFIX)
        self.assertEqual(events[0]["data"]["count"], 1)
        self.assertEqual(events[0]["data"]["decision"], "approve_once")

    async def test_cap_sends_the_request_to_the_parent_and_says_so(self):
        sess = self.session("omp", [PREFIX], uses=AUTO_APPROVE_ONCE_MAX_USES)
        with patch.object(sess, "write_input", side_effect=self.inputs.append):
            interaction = await self.hub.register_pending_interaction(sess, **self.approval())
        self.assertTrue(interaction["metadata"]["auto_approve_once_cap_reached"])
        self.assertIs(sess.pending_interaction, interaction)
        self.assertEqual(self.inputs, [])
        event = [e for e in self.hub.get_worker_events(sess.session_id, 0) if e["type"] == "approval_request"][-1]
        self.assertIn(f"cap of {AUTO_APPROVE_ONCE_MAX_USES}", event["content"])

    async def test_screen_command_is_never_approved(self):
        sess = self.session("omp", [PREFIX])
        with patch.object(sess, "write_input", side_effect=self.inputs.append):
            interaction = await self.hub.register_pending_interaction(
                sess, **self.approval(source="screen", truncated=True)
            )
        self.assertNotIn("auto_approval", interaction)
        self.assertIsNotNone(sess.pending_interaction)
        self.assertEqual(self.inputs, [])

    async def test_a_cut_start_row_goes_to_the_parent_with_the_clipped_note(self):
        """omp's start row alone: the call's command is a cut copy marked full by its source."""
        sess = self.session("omp", [PREFIX])
        # Start the fixture before file creation at Windows filesystem clock precision.
        sess.spawned_at = sess.created_at - 1.0
        work = self.root / "omp-cut-start"
        work.mkdir()
        path = work / "session.jsonl"
        append_rows(path, {
            "type": "custom", "customType": "tool_execution_start",
            "data": {"toolCallId": "call-cut", "toolName": "bash",
                     "args": {"command": CUT_COMMAND}},
        })
        watch = self.hub._schedule(self.hub._watch_omp_session(sess, work))
        try:
            await self.until(lambda: "call-cut" in sess._open_transcript_tools)
            parsed = {
                "tool": "bash", "command": CUT_COMMAND,
                "details": [f"Command: {CUT_COMMAND}"],
                "options": ["Approve", "Approve for this session", "Deny"],
                "selected_index": 0,
            }
            with patch.object(sess, "write_input", side_effect=self.inputs.append):
                interaction = await self.hub._register_omp_screen_approval(sess, parsed)
            await asyncio.sleep(0.3)
            self.assertEqual(self.inputs, [])
            self.assertNotIn("auto_approval", interaction)
            self.assertIs(sess.pending_interaction, interaction)
            self.assertEqual(interaction["metadata"]["command"], CUT_COMMAND)
            self.assertEqual(interaction["metadata"]["command_source"], "transcript")
            self.assertTrue(interaction["metadata"]["command_truncated"])
            self.assertIn(CLIPPED_COMMAND_NOTE, interaction["prompt"])
            self.assertEqual(sess.profile_snapshot.get("auto_approve_once_uses"), 0)
            asks = [e for e in self.hub.get_worker_events(sess.session_id, 0)
                    if e["type"] == "approval_request"]
            self.assertEqual(len(asks), 1)
            self.assertIn(CLIPPED_COMMAND_NOTE, asks[0]["content"])
        finally:
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)

    async def test_missing_complete_flag_goes_to_the_parent(self):
        sess = self.session("omp", [PREFIX])
        approval = self.approval()
        approval["metadata"].pop("command_truncated")
        with patch.object(sess, "write_input", side_effect=self.inputs.append):
            interaction = await self.hub.register_pending_interaction(sess, **approval)
        self.assertNotIn("auto_approval", interaction)
        self.assertIsNotNone(sess.pending_interaction)
        self.assertEqual(self.inputs, [])

    async def test_agy_full_transcript_command_is_approved_once(self):
        sess = self.session("agy", [r"py -3 C:\work\remote.py"])
        work = self.root / "agy-run"
        path = work / ".system_generated" / "logs" / "transcript.jsonl"
        path.parent.mkdir(parents=True)
        path.touch()
        sess.resume_attach = True
        sess.conversation_ref = {"brain_dir": str(work)}
        watch = self.hub._schedule(self.hub._watch_agy_transcript(sess, self.root))
        try:
            append_rows(path, {"type": "PLANNER_RESPONSE", "content": "", "tool_calls": json.dumps(
                [{"name": "run_command", "args": {"CommandLine": json.dumps(AGY_FULL)}}])})
            await self.until(lambda: sess._inflight_transcript_tool is not None)
            parsed = {
                "header": "Requesting permission for py -3 C:\\work\\remote.py --task CASTAWAYL…",
                "reason": "", "command": AGY_SCREEN,
                "options": [{"key": "1", "label": "Yes, run command", "action": "approve_once"},
                            {"key": "4", "label": "No, cancel", "action": "deny"}],
            }
            with patch.object(sess, "write_input", side_effect=self.inputs.append):
                interaction = await self.hub._register_agy_screen_approval(sess, parsed, "screen")
            self.assertEqual(interaction["metadata"]["command_source"], "transcript")
            self.assertEqual(interaction["metadata"]["command"], AGY_FULL)
            self.assertIn("auto_approval", interaction)
            await asyncio.sleep(0.2)
            self.assertEqual(self.inputs, ["1"])  # approve once, never the session option
        finally:
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)

    async def test_prefixes_survive_a_resume(self):
        with patch.object(AgentSession, "start_pty"), \
                patch.object(self.hub, "_schedule", lambda coro: coro.close()):
            sess = await self.hub.create_session(
                "omp-brief", task="Task body", cwd=str(self.root),
                auto_approve_once_prefixes=[PREFIX],
            )
        self.assertEqual(sess.profile_snapshot["auto_approve_once_prefixes"], [PREFIX])
        await self.hub.db.flush()
        record = await self.hub.db.get_session_record(sess.session_id)
        resumed = await self.hub._make_resumed_session(
            sess.session_id, record, record["profile_snapshot"], {}, {},
        )
        self.assertEqual(resumed.engine, "omp")
        self.assertEqual(resumed.profile_snapshot["auto_approve_once_prefixes"], [PREFIX])
        self.assertEqual(resumed.profile_snapshot["auto_approve_once_uses"], 0)


class AgyTranscriptCommandTests(HubCase):
    def command_prompt(self, command, header=None):
        return {
            "header": header or f"Requesting permission for {command}",
            "reason": "", "command": command,
            "options": [{"key": "1", "label": "Yes, run command", "action": "approve_once"},
                        {"key": "4", "label": "No, cancel", "action": "deny"}],
        }

    async def test_unclipped_screen_command_equal_to_the_record_uses_it(self):
        sess = self.session("agy")
        sess._agy_response_tools = [{"tool_name": "run_command", "command": AGY_FULL, "call_id": "agy-1"}]
        interaction = await self.hub._register_agy_screen_approval(
            sess, self.command_prompt(AGY_FULL), "screen"
        )
        self.assertEqual(interaction["metadata"]["command"], AGY_FULL)
        self.assertEqual(interaction["metadata"]["command_source"], "transcript")
        self.assertFalse(interaction["metadata"]["command_truncated"])

    async def test_unclipped_screen_command_that_differs_keeps_the_screen_copy(self):
        sess = self.session("agy")
        sess._agy_response_tools = [{"tool_name": "run_command", "command": AGY_FULL}]
        other = r"py -3 C:\work\other.py --task X"
        interaction = await self.hub._register_agy_screen_approval(
            sess, self.command_prompt(other), "screen"
        )
        self.assertEqual(interaction["metadata"]["command"], other)
        self.assertEqual(interaction["metadata"]["command_source"], "screen")

    async def test_two_open_calls_sharing_a_visible_start_are_not_approved(self):
        clean = r"C:\tools\run.exe --task ALPHA"
        dirty = r"C:\tools\run.exe --task ALPHA; Remove-Item C:\x -Recurse"
        sess = self.session("agy", [r"C:\tools\run.exe"])
        work = self.root / "agy-two"
        path = work / ".system_generated" / "logs" / "transcript.jsonl"
        path.parent.mkdir(parents=True)
        path.touch()
        sess.resume_attach = True
        sess.conversation_ref = {"brain_dir": str(work)}
        watch = self.hub._schedule(self.hub._watch_agy_transcript(sess, self.root))
        try:
            append_rows(path, {"type": "PLANNER_RESPONSE", "content": "", "tool_calls": json.dumps([
                {"name": "run_command", "args": {"CommandLine": json.dumps(clean)}},
                {"name": "run_command", "args": {"CommandLine": json.dumps(dirty)}},
            ])})
            await self.until(lambda: len(sess._agy_response_tools) == 2)
            visible = r"C:\tools\run.exe --task ALPHA…"
            with patch("session_manager.AGY_BOX_CALL_WAIT_SEC", 0.05), \
                    patch.object(sess, "write_input", side_effect=self.inputs.append):
                interaction = await self.hub._register_agy_screen_approval(
                    sess, self.command_prompt(visible), "screen"
                )
            self.assertEqual(interaction["metadata"]["command"], visible)
            self.assertEqual(interaction["metadata"]["command_source"], "screen")
            self.assertTrue(interaction["metadata"]["command_truncated"])
            self.assertNotIn("auto_approval", interaction)
            self.assertIsNotNone(sess.pending_interaction)
            self.assertEqual(self.inputs, [])
        finally:
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)

    async def test_no_matching_record_keeps_the_screen_text_marked_truncated(self):
        sess = self.session("agy")
        with patch("session_manager.AGY_BOX_CALL_WAIT_SEC", 0.05):
            interaction = await self.hub._register_agy_screen_approval(
                sess, self.command_prompt(AGY_SCREEN), "screen"
            )
        self.assertEqual(interaction["metadata"]["command"], AGY_SCREEN)
        self.assertEqual(interaction["metadata"]["command_source"], "screen")
        self.assertTrue(interaction["metadata"]["command_truncated"])

    async def test_record_of_another_call_is_not_used(self):
        sess = self.session("agy")
        sess._inflight_transcript_tool = {"tool_name": "run_command", "command": "Get-ChildItem",
                                          "args": {}, "call_id": "c9"}
        with patch("session_manager.AGY_BOX_CALL_WAIT_SEC", 0.05):
            interaction = await self.hub._register_agy_screen_approval(
                sess, self.command_prompt(AGY_SCREEN), "screen"
            )
        self.assertEqual(interaction["metadata"]["command_source"], "screen")
        self.assertTrue(interaction["metadata"]["command_truncated"])


class AgyApprovalDetailTests(HubCase):
    """The record behind agy's other prompts, and the fields the parent gets instead of a screen."""

    FILE = r"C:\work\report.md"
    command_prompt = AgyTranscriptCommandTests.command_prompt

    def file_prompt(self, subject=None, reason="needed for the summary"):
        return {
            "header": "Allow access to this file?",
            "reason": reason,
            "command": subject if subject is not None else r"Read: C:\work\report.md",
            "options": [{"key": "1", "label": "Yes, allow this read", "action": "approve_once"},
                        {"key": "3", "label": "No, deny", "action": "deny"}],
        }

    def mcp_prompt(self):
        return {
            "header": "Allow calling this tool?",
            "reason": "look the repository up",
            "command": 'kb/get_status Arguments: {"repo": "knowledge"}',
            "options": [{"key": "1", "label": "Yes, allow this call", "action": "approve_once"},
                        {"key": "3", "label": "No, and always deny tool (Persist to settings.json)",
                         "action": "persist"},
                        {"key": "4", "label": "No, deny", "action": "deny"}],
        }

    def bypass_prompt(self):
        return {
            "header": "Allow sandbox bypass for command execution?",
            "reason": "the build needs the sandbox off",
            "command": "run_command",
            "options": [{"key": "1", "label": "Yes, run without the sandbox", "action": "approve_once"},
                        {"key": "2", "label": "No, deny", "action": "deny"}],
        }

    def watched(self, sess, name):
        work = self.root / name
        path = work / ".system_generated" / "logs" / "transcript.jsonl"
        path.parent.mkdir(parents=True)
        path.touch()
        sess.resume_attach = True
        sess.conversation_ref = {"brain_dir": str(work)}
        return path, self.hub._schedule(self.hub._watch_agy_transcript(sess, self.root))

    async def test_a_file_prompt_carries_its_tool_path_and_reason(self):
        sess = self.session("agy")
        sess._agy_response_tools = [{
            "tool_name": "read_file", "command": self.FILE,
            "args": {"Path": self.FILE, "StartLine": 1, "EndLine": 20}, "call_id": "call-read",
        }]
        interaction = await self.hub._register_agy_screen_approval(sess, self.file_prompt(), "screen")
        view = parent_interaction_view(interaction)
        meta = view["metadata"]
        self.assertEqual(meta["tool"], "read_file")
        self.assertEqual(meta["call_id"], "call-read")
        self.assertEqual(meta["approval_reason"], "needed for the summary")
        self.assertEqual(meta["target_path"], self.FILE)
        for hidden in ("tool_input_json", "review_screen_command", "review_screen_header"):
            self.assertNotIn(hidden, meta)
        self.assertEqual(interaction["title"], "AGY Permission: read_file")
        self.assertEqual(interaction["prompt"].splitlines(), [
            "Tool: read_file",
            f"Path: {self.FILE} (lines 1-20)",
            "Reason: needed for the summary",
            "Allow access to this file?",
        ])
        self.assertNotIn("Reason: needed for the summary\nReason", interaction["prompt"])

    async def test_an_edit_prompt_names_the_file_it_writes(self):
        sess = self.session("agy")
        sess._agy_response_tools = [{
            "tool_name": "edit_file", "command": self.FILE,
            "args": {"Path": self.FILE, "StartLine": 12, "EndLine": 12}, "call_id": "call-edit",
        }]
        parsed = self.file_prompt()
        parsed["header"] = "Accept this file edit"
        parsed["command"] = r"Edit: C:\work\report.md"
        interaction = await self.hub._register_agy_screen_approval(sess, parsed, "screen")
        self.assertEqual(interaction["metadata"]["tool"], "edit_file")
        self.assertEqual(interaction["metadata"]["target_path"], self.FILE)
        self.assertEqual(interaction["title"], "AGY Permission: edit_file")
        self.assertIn(f"Path: {self.FILE} (lines 12-12)", interaction["prompt"])

    def pending_edit(self, path=r"E:/work/shaders/glsl/cvt_light.fsh"):
        return {
            "header": "Accept this file edit?",
            "reason": "outside workspace",
            "command": "",                      # the framed diff leaves no bounded subject block
            "prompt_kind": "file_edit",
            "path": path,
            "options": [{"key": "1", "label": "Yes, accept this change", "action": "approve_once"},
                        {"key": "2", "label": "Yes, and always allow non-workspace access",
                         "action": "persist"},
                        {"key": "3", "label": "No, reject this change", "action": "deny"}],
        }

    async def test_a_pending_edit_shows_its_path_even_before_the_record_lands(self):
        sess = self.session("agy")
        interaction = await self.hub._register_agy_screen_approval(sess, self.pending_edit(), "screen")
        meta = interaction["metadata"]
        self.assertIsNone(meta["tool"])
        self.assertIsNone(meta["call_id"])
        self.assertEqual(meta["approval_reason"], "outside workspace")
        self.assertEqual(meta["approval_prompt_kind"], "file_edit")
        self.assertEqual(meta["screen_path"], r"E:/work/shaders/glsl/cvt_light.fsh")
        # The display spelling is what the parent reads, never the recorded operand: without the
        # call there is no `target_path`, and no display spelling becomes a `command`.
        self.assertIsNone(meta["target_path"])
        self.assertEqual(interaction["title"], "AGY Permission: file edit")
        self.assertEqual(interaction["options"], ["Yes, accept this change", "No, reject this change"])
        self.assertEqual(interaction["prompt"].splitlines(), [
            "Path: E:/work/shaders/glsl/cvt_light.fsh",
            "Reason: outside workspace",
            "Accept this file edit?",
        ])
        # A file prompt carries no command at all; the reviewer's subject is the path, and a prompt
        # with no bound record stays with the parent at L1.
        self.assertEqual(meta["command"], "")
        self.assertFalse(meta["command_truncated"])

    async def test_a_pending_edit_carries_the_record_and_the_screen_spelling(self):
        sess = self.session("agy")
        sess._agy_response_tools = [{
            "tool_name": "default_api:edit_file", "command": r"e:\work\shaders\glsl\cvt_light.fsh",
            "args": {"Path": r"e:\work\shaders\glsl\cvt_light.fsh", "StartLine": 12, "EndLine": 14,
                     "toolSummary": "Change the light term"},
            "call_id": "call-edit",
        }]
        interaction = await self.hub._register_agy_screen_approval(sess, self.pending_edit(), "screen")
        meta = interaction["metadata"]
        self.assertEqual(meta["tool"], "default_api:edit_file")
        self.assertEqual(meta["call_id"], "call-edit")
        self.assertEqual(meta["target_path"], r"e:\work\shaders\glsl\cvt_light.fsh")
        self.assertEqual(meta["tool_summary"], "Change the light term")
        self.assertEqual(interaction["title"], "AGY Permission: edit_file")
        self.assertTrue(interaction["prompt"].startswith("Tool: edit_file — Change the light term\n"
                                                         "Path: e:\\work\\shaders\\glsl\\cvt_light.fsh"))

    async def test_an_mcp_prompt_carries_the_server_tool_and_its_arguments(self):
        sess = self.session("agy")
        sess._agy_response_tools = [{
            "tool_name": "call_mcp_tool", "command": "kb/get_status",
            "args": {"ServerName": "kb", "ToolName": "get_status",
                     "Arguments": '{"repo": "knowledge"}'},
            "call_id": "call-mcp",
        }]
        interaction = await self.hub._register_agy_screen_approval(sess, self.mcp_prompt(), "screen")
        view = parent_interaction_view(interaction)
        meta = view["metadata"]
        self.assertEqual(meta["tool"], "call_mcp_tool")
        self.assertEqual(meta["mcp_server"], "kb")
        self.assertEqual(meta["mcp_tool"], "get_status")
        self.assertEqual(meta["arguments_preview"], '{"repo":"knowledge"}')
        self.assertEqual(interaction["title"], "AGY Permission: call_mcp_tool")
        self.assertEqual(interaction["prompt"].splitlines(), [
            "Tool: call_mcp_tool",
            "MCP tool: kb/get_status",
            'Arguments: {"repo":"knowledge"}',
            "Reason: look the repository up",
            "Allow calling this tool?",
        ])
        # The persisting deny row is never offered.
        self.assertEqual(interaction["options"], ["Yes, allow this call", "No, deny"])

    async def test_a_sandbox_bypass_prompt_shows_the_command_and_the_flag(self):
        sess = self.session("agy", [r"Get-ChildItem -Recurse"])
        sess._agy_response_tools = [{
            "tool_name": "run_command", "command": r"Get-ChildItem -Recurse C:\work",
            "args": {"CommandLine": r"Get-ChildItem -Recurse C:\work", "BypassSandbox": True,
                     "toolSummary": "list the workspace"},
            "call_id": "call-bypass",
        }]
        with patch.object(sess, "write_input", side_effect=self.inputs.append):
            interaction = await self.hub._register_agy_screen_approval(sess, self.bypass_prompt(), "screen")
        self.assertEqual(interaction["metadata"]["command"], r"Get-ChildItem -Recurse C:\work")
        self.assertEqual(interaction["metadata"]["tool"], "run_command")
        self.assertIs(interaction["metadata"]["sandbox_bypass"], True)
        self.assertEqual(interaction["prompt"].splitlines(), [
            "Tool: run_command — list the workspace",
            r"Command: Get-ChildItem -Recurse C:\work",
            "BypassSandbox: true",
            "Reason: the build needs the sandbox off",
            "Allow sandbox bypass for command execution?",
        ])
        # A spawn-time approve-once prefix never answers a sandbox bypass.
        self.assertNotIn("auto_approval", interaction)
        self.assertIs(sess.pending_interaction, interaction)
        await asyncio.sleep(0.2)
        self.assertEqual(self.inputs, [])

    async def test_a_second_call_of_one_response_still_matches_after_the_first_generic(self):
        sess = self.session("agy", [r"py -3 C:\work\remote.py"])
        path, watch = self.watched(sess, "agy-parallel")
        first = "Get-ChildItem -Name"
        try:
            append_rows(path, {"type": "PLANNER_RESPONSE", "content": "", "tool_calls": json.dumps([
                {"name": "run_command", "args": {"CommandLine": json.dumps(first)}},
                {"name": "run_command", "args": {"CommandLine": json.dumps(AGY_FULL)}},
            ])})
            await self.until(lambda: len(sess._agy_response_tools) == 2)
            append_rows(path, {"type": "GENERIC", "content": first})
            await self.until(lambda: len(sess._agy_response_tools) == 1)
            self.assertEqual(sess._agy_response_tools[0]["command"], AGY_FULL)
            with patch.object(sess, "write_input", side_effect=self.inputs.append):
                interaction = await self.hub._register_agy_screen_approval(
                    sess, self.command_prompt(AGY_SCREEN), "screen"
                )
            await asyncio.sleep(0.2)
            self.assertEqual(interaction["metadata"]["command"], AGY_FULL)
            self.assertEqual(interaction["metadata"]["command_source"], "transcript")
            self.assertEqual(interaction["metadata"]["tool"], "run_command")
            self.assertFalse(interaction["metadata"]["command_truncated"])
            self.assertEqual(self.inputs, ["1"])
        finally:
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)

    async def test_an_unclipped_command_waits_for_a_late_record(self):
        sess = self.session("agy")
        path, watch = self.watched(sess, "agy-late")
        try:
            await self.until(lambda: sess.transcript_path is not None)

            async def append_later():
                await asyncio.sleep(0.2)
                append_rows(path, {"type": "PLANNER_RESPONSE", "content": "", "tool_calls": json.dumps(
                    [{"name": "run_command", "args": {"CommandLine": json.dumps(AGY_FULL)}}])})

            task = asyncio.create_task(append_later())
            with patch.object(sess, "write_input", side_effect=self.inputs.append):
                interaction = await self.hub._register_agy_screen_approval(
                    sess, self.command_prompt(AGY_FULL), "screen"
                )
            await task
            self.assertEqual(interaction["metadata"]["command"], AGY_FULL)
            self.assertEqual(interaction["metadata"]["command_source"], "transcript")
            self.assertFalse(interaction["metadata"]["command_truncated"])
            self.assertNotIn(CLIPPED_COMMAND_NOTE, interaction["prompt"])
        finally:
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)


class ParentViewTests(HubCase):
    async def register_omp_box(self, sess):
        return await self.hub.register_pending_interaction(
            sess,
            kind="approval_request",
            title="OMP Tool Approval (bash)",
            prompt="Allow tool: bash",
            options=["Approve", "Approve for this session", "Deny"],
            source="omp_tui_screen_detector",
            metadata={
                "omp_prompt": "tool",
                "omp_options": ["Approve", "Approve for this session", "Deny"],
                "selected_index": 0,
                "session_label": "Approve for this session",
                "command": "adb devices",
                "command_source": "screen",
                "command_truncated": False,
            },
        )

    async def test_no_parent_view_exposes_the_omp_cursor(self):
        sess = self.session("omp")
        info = await self.hub.wait_inbox.ensure_for_sessions([sess.session_id], {sess.session_id: sess.turn_id})
        interaction = await self.register_omp_box(sess)
        self.assertEqual(sess.pending_interaction["metadata"]["selected_index"], 0)
        self.assertEqual(interaction["metadata"]["selected_index"], 0)  # internal state keeps it
        self.assertNotIn("selected_index", sess.to_dict()["pending_interaction"]["metadata"])
        ask = await self.hub.wait_inbox.wait(info["wait_handle"], 0.5)
        self.assertEqual(ask["state"], "ask")
        self.assertNotIn("selected_index", ask["requests"][0]["interaction"]["metadata"])
        pending = await self.hub.get_pending_interactions(sess.session_id)
        self.assertNotIn("selected_index", pending[0]["metadata"])
        with patch.object(self.hub, "summarize_transcript", return_value={}):
            trace = await self.hub.get_subagent_status_and_trace(sess.session_id, 0, 0)
        self.assertIsNotNone(trace["pending_interaction"])
        self.assertNotIn("selected_index", trace["pending_interaction"]["metadata"])

    async def test_the_pending_interaction_keeps_the_cursor_in_memory_only(self):
        sess = self.session("omp")
        await self.register_omp_box(sess)
        # The cursor is the hub's own state, kept on the live interaction (approve_session moves it).
        self.assertEqual(sess.pending_interaction["metadata"]["selected_index"], 0)
        # Nothing persisted carries it: the record keeps the parent view and the sessions table
        # has no column for the interaction at all (only these fixed keys reach SQLite).
        record = HubSessionManager._record_from_session(sess)
        self.assertNotIn("selected_index", record["pending_interaction"]["metadata"])
        self.assertNotIn("selected_index", sess.to_dict()["pending_interaction"]["metadata"])

    async def test_a_handle_made_after_the_request_does_not_show_the_cursor(self):
        sess = self.session("omp")
        await self.register_omp_box(sess)  # published before any handle exists
        info = await self.hub.wait_inbox.ensure_for_sessions(
            [sess.session_id], {sess.session_id: sess.turn_id}
        )
        ask = await self.hub.wait_inbox.wait(info["wait_handle"], 0.5)
        self.assertEqual(ask["state"], "ask")
        # No ask event exists for a handle made after the request, so this is the state provider's
        # fallback entry: it must carry the parent view, not the raw interaction.
        self.assertNotIn("selected_index", json.dumps(ask))
        self.assertEqual(ask["requests"][0]["request_id"], sess.pending_interaction["request_id"])
        self.assertEqual(ask["requests"][0]["kind"], "approval_request")

    async def test_omp_cursor_move_still_works(self):
        sess = self.session("omp")
        await self.register_omp_box(sess)
        with patch.object(sess, "write_input", side_effect=self.inputs.append):
            await self.hub.respond_to_interaction(
                sess.session_id, decision="approve_session",
                request_id=sess.pending_interaction["request_id"],
            )
        await asyncio.sleep(0.8)
        self.assertEqual(self.inputs, ["\x1b[B", "\r"])


class BriefMarkdownTests(HubCase):
    async def spawn(self, task="Do the work", **kwargs):
        with patch.object(AgentSession, "start_pty"), \
                patch.object(self.hub, "_schedule", lambda coro: coro.close()):
            return await self.hub.create_session("omp-brief", task=task, cwd=str(self.root), **kwargs)

    def brief_path(self, sess):
        return self.root / "briefs" / f"{sess.session_id}.md"

    def kept_record(self):
        return self.root / "briefs" / "kept-at-stop.json"

    def new_hub(self):
        profiles = self.root / "profiles.json"
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            return HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)

    def cut_off_session(self):
        """A live session holding a brief, as the graceful stop meets it."""
        sess = self.session("omp")
        self.hub._write_session_brief(sess.session_id, "resume reads me")
        return sess

    async def test_a_graceful_stop_keeps_and_records_the_brief_it_cut_off(self):
        sess = self.cut_off_session()
        path = self.brief_path(sess)
        await self.hub.archive_all_sessions_on_shutdown()
        self.assertTrue(path.exists())
        record = json.loads(self.kept_record().read_text(encoding="utf-8"))
        self.assertEqual(record["session_ids"], [sess.session_id])

    async def test_the_next_start_keeps_it_and_the_one_after_removes_it(self):
        sess = self.cut_off_session()
        path = self.brief_path(sess)
        await self.hub.archive_all_sessions_on_shutdown()

        second = self.new_hub()
        await second.start()
        try:
            self.assertTrue(path.exists())
            self.assertFalse(self.kept_record().exists())
        finally:
            await second.archive_all_sessions_on_shutdown()

        third = self.new_hub()
        await third.start()
        try:
            self.assertFalse(path.exists())
        finally:
            await third.archive_all_sessions_on_shutdown()

    async def test_a_resumed_session_that_closes_deletes_the_kept_brief(self):
        sess = self.cut_off_session()
        path = self.brief_path(sess)
        await self.hub.archive_all_sessions_on_shutdown()

        second = self.new_hub()
        await second.start()
        resumed = AgentSession(sess.session_id, "omp", "omp", "tui", "Resumed", str(self.root),
                               "unused", [], core=self.fake)
        resumed.status = "running"
        resumed._loop = asyncio.get_running_loop()
        self.fake.spawn(sess.session_id, ["fixture"])
        second.sessions[sess.session_id] = resumed
        try:
            self.assertTrue(path.exists())
            await second.close_session(sess.session_id, source="mcp")
            self.assertFalse(path.exists())
        finally:
            await second.archive_all_sessions_on_shutdown()

    async def test_a_missing_or_unreadable_record_keeps_no_extra_brief(self):
        briefs = self.root / "briefs"
        briefs.mkdir(parents=True, exist_ok=True)
        ghost = briefs / "stale-session.md"
        ghost.write_text("no reader", encoding="utf-8")
        self.kept_record().write_text("{not json", encoding="utf-8")
        second = self.new_hub()
        await second.start()
        try:
            self.assertFalse(ghost.exists())
            self.assertFalse(self.kept_record().exists())
        finally:
            await second.archive_all_sessions_on_shutdown()

    async def test_brief_written_and_the_pointer_comes_first(self):
        brief = "# Brief\n\nA long task description."
        sess = await self.spawn(brief_markdown=brief)
        path = self.brief_path(sess)
        self.assertEqual(path.read_text(encoding="utf-8"), brief)
        self.assertEqual(sess.profile_snapshot["brief_path"], str(path))
        arg = next(a for a in sess.args if "Read the full brief first:" in a)
        self.assertTrue(arg.startswith(f"Read the full brief first: {path.absolute()}"))
        self.assertNotIn(brief, arg)  # the brief itself is not typed into the task
        self.assertIn("\n\nDo the work", arg)
        self.assertEqual(sess.last_task, "Do the work")

    async def test_brief_deleted_on_terminate(self):
        sess = await self.spawn(brief_markdown="term brief")
        path = self.brief_path(sess)
        self.assertTrue(path.exists())
        await self.hub.close_session(sess.session_id, source="mcp")
        self.assertFalse(path.exists())

    async def test_brief_deleted_on_archive(self):
        sess = await self.spawn(brief_markdown="archive brief")
        path = self.brief_path(sess)
        self.assertTrue(path.exists())
        await self.hub._archive_session(sess)
        self.assertFalse(path.exists())

    async def test_oversized_brief_is_rejected_without_a_leftover(self):
        with self.assertRaises(ValueError):
            await self.spawn(brief_markdown="x" * 200_001)
        self.assertFalse((self.root / "briefs").exists() and any((self.root / "briefs").iterdir()))
        self.assertIsNone(normalize_brief_markdown(None))

    async def test_bad_prefix_is_rejected_before_any_session(self):
        with self.assertRaises(ValueError):
            await self.spawn(auto_approve_once_prefixes=["adb.exe shell"])
        self.assertEqual(self.hub.sessions, {})

    async def test_stale_briefs_are_pruned_and_a_live_one_is_kept(self):
        briefs = self.root / "briefs"
        briefs.mkdir(parents=True, exist_ok=True)
        ghost = briefs / "ghost-session.md"
        ghost.write_text("left by a crash", encoding="utf-8")
        live = briefs / "omp-live.md"
        live.write_text("live", encoding="utf-8")
        self.hub.sessions["omp-live"] = SimpleNamespace()
        try:
            self.assertEqual(self.hub._prune_stale_briefs(), 1)
        finally:
            self.hub.sessions.pop("omp-live", None)
        self.assertFalse(ghost.exists())
        self.assertTrue(live.exists())

    async def test_start_deletes_briefs_no_session_owns(self):
        briefs = self.root / "briefs"
        briefs.mkdir(parents=True, exist_ok=True)
        ghost = briefs / "interrupted-run.md"
        ghost.write_text("left by a crash", encoding="utf-8")
        await self.hub.archive_all_sessions_on_shutdown()
        profiles = self.root / "profiles.json"
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            second = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        await second.start()
        try:
            self.assertFalse(ghost.exists())
        finally:
            await second.archive_all_sessions_on_shutdown()

    async def test_start_keeps_the_brief_of_a_session_the_stop_cut_off(self):
        briefs = self.root / "briefs"
        briefs.mkdir(parents=True, exist_ok=True)
        cut_off = briefs / "omp-cut-off.md"
        cut_off.write_text("resume reads me", encoding="utf-8")
        closed = briefs / "omp-closed.md"
        closed.write_text("no reader", encoding="utf-8")
        await self.hub.archive_all_sessions_on_shutdown()
        profiles = self.root / "profiles.json"
        with patch.object(HubSessionManager, "_initial_discovery", lambda h: h._discovery_ready.set()):
            second = HubSessionManager(profiles, base_dir=Path(__file__).parent, data_dir=self.root)
        live_at_stop = {"omp-cut-off": {"engine": "omp", "status": "interrupted"}}
        with patch.object(second, "_normalize_archive_on_startup", AsyncMock(return_value=live_at_stop)):
            await second.start()
        try:
            self.assertTrue(cut_off.exists())
            self.assertFalse(closed.exists())
        finally:
            await second.archive_all_sessions_on_shutdown()


if __name__ == "__main__":
    unittest.main()
