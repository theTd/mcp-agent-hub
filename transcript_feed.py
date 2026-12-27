"""Engine-neutral transcript feed for the console's default session view.

The Hub already normalizes every engine into worker events (tool calls and results, assistant
text, reasoning, questions, approvals, lifecycle) plus a few persisted side tables.  This module
turns those records into a reading-order list of entries for `GET /api/sessions/{id}/transcript`:

* a tool call and its result become one `tool` entry (paired by call id, else in call order);
* engine wrappers around tool output (`[{"type": "input_text", ...}]`) are unwrapped to text;
* an answered question or approval carries its answer instead of a loose parent bubble;
* delivery receipts and approval proxy traces stay out of the reading flow;
* an assistant message repeated as the turn's final reply is shown once.

It never reads engine-specific files or fields, and it does no I/O: `HubSessionManager` gathers
the records and calls `build_transcript_feed`.
"""
from __future__ import annotations

import json
import math
import ntpath
import posixpath
import re
from typing import Any, Dict, Iterable, List, Optional

FEED_DEFAULT_LIMIT = 80
FEED_MAX_LIMIT = 400
TEXT_LIMIT = 6000
# The task and the messages sent to the agent are kept longer: a brief is often the longest text
# of a session and the reader needs all of it (the view clamps it and offers 展开全文).
PROMPT_TEXT_LIMIT = 20000
TOOL_DIFF_LIMIT = 12000
FILES_CHANGED_LIMIT = 30
# hub_database keeps this many characters of an intermediate message; the worker event that
# carries the same text keeps more, so the two copies are matched on this head.
STORED_MESSAGE_HEAD = 4000

TOOL_EVENT_TYPES = ("tool_call", "tool_result")
STEP_MARKER_TOOL = "llm_inference"  # pre-data_json events marked Hub step counts with this name
LIVE_STATUSES = ("starting", "running", "waiting_parent")
ASSISTANT_EVENT_TYPES = ("progress", "message", "message_to_parent")
INTERACTION_EVENT_TYPES = ("question", "approval_request")
# An answer in flight blocks another responder and stops the parent from being asked again.
APPROVAL_ANSWERED_STATES = ("sending", "sent", "unconfirmed", "confirmed")
OPTION_ACTIONS = ("approve_once", "approve_session", "deny", "deny_feedback", "other")
NOTICE_EVENTS = {
    "exited": ("info", "进程已结束"),
    "session_exited": ("info", "会话已结束"),
    "terminated": ("warn", "会话已终止"),
    "crashed": ("error", "进程异常退出"),
    "turn_aborted": ("warn", "本轮已中断"),
    "error": ("error", "错误"),
    "resumed": ("info", "会话已恢复"),
    "delivery_failed": ("error", "消息投递失败"),
}
# Intermediate-message sources that only trace Hub plumbing; their content reaches the feed
# through the parent message or the interaction resolution instead.
HIDDEN_MESSAGE_SOURCES = frozenset({"parent_approval_proxy"})
# Engines whose record readers used to join the model's thinking and its reply into one message
# (now recorded as separate reasoning events): in older records the text in front of a repeated
# final reply is that thinking.
THINKING_JOINED_ENGINES = frozenset({"claude", "kimi", "omp", "agy"})
# The note the hub appends to text it clipped before storing it (session_manager._clip_detail).
CLIP_NOTE = re.compile(r"\s*…（已截断，原文 \d+ 字符）\s*$")
TASK_SUFFIXES = (
    re.compile(r"\s*\[Sub-Agent Bridge Info[\s\S]*$", re.IGNORECASE),
    re.compile(r"\s*\[Hub Session: session_id=[^\]]+\]"),
)
FAILED_OUTPUT = re.compile(
    r"^(?:Script failed|Error\b|error:|Traceback \(most recent call last\))"
    r"|\b(?:exit code|exited with code|Exit code)[:\s]+-?[1-9]\d*",
    re.MULTILINE,
)
# The two alternatives must not overlap (a backslash is only ever the start of an escape):
# otherwise a Windows path full of backslashes backtracks exponentially.
COMMAND_IN_CODE = re.compile(r"\b(?:cmd|command)\s*:\s*([\"'`])((?:\\.|(?!\1)[^\\])+)\1", re.DOTALL)
COMMAND_LIST_IN_CODE = re.compile(
    r"\b(?:cmds|commands)\s*=\s*\[\s*([\"'`])((?:\\.|(?!\1)[^\\])+)\1\s*(,\s*[\"'`])?")
TOOL_CALLS_IN_CODE = re.compile(r"\btools\.([A-Za-z_][\w]*)\s*\(")
# The first string argument of a call, positional or the first field of an options object.
TOOL_CALL_FIRST_ARG = re.compile(
    r"\btools\.[A-Za-z_]\w*\s*\(\s*\{?\s*(?:\w+\s*:\s*)?([\"'`])((?:\\.|(?!\1)[^\\])+)\1")
# An absolute path with at least three directories before its last part (see _compact_paths).
LONG_PATH = re.compile(r"(?<![\w:/.\\])(?:[A-Za-z]:)?[\\/](?:[^\s\"'`\\/]+[\\/]){3,}(?=[^\s\"'`\\/])")
# SessionManager's worker->parent notice (see register_pending_interaction); the stored copy may
# be clipped, so everything after the details is optional.
PARENT_NOTICE = re.compile(
    r"(?:Approval request|Interactive question)\n- Engine: [^\n]*\n- Title: (?P<title>[^\n]*)\n"
    r"- Details: (?P<details>.*?)(?:\n- Options:\n(?P<options>.*?))?(?:\nUse respond_to_\w+\(.*)?\Z",
    re.DOTALL,
)
NOTICE_OPTION = re.compile(r"^[ \t]*\[\d+\][ \t]*(.*)$", re.MULTILINE)
# A Hub-written intermediate message starts with a bracketed tag ("[Parent replied] ...");
# a Markdown link at the start of an agent message is not one.
NOTICE_TAG = re.compile(r"\[[^\]\n]{1,58}\](?!\()")
MARKDOWN_EMPHASIS = re.compile(r"\*\*|`")
# Lead-ins that say nothing about the request itself (see interaction_summary).
GENERIC_ASK_LINES = frozenset({"Would you like to run the following command?"})
# apply_patch input; inside a code cell the patch is a string literal with escaped newlines.
PATCH_FILE_OP = re.compile(r"\*\*\* (Add|Update|Delete) File: (.+?)(?=\\n|\n|\"|$)")
# Argument names that describe a call, best first, matched case-insensitively. `toolSummary` is
# AGY's one-line description of each call; `CommandLine` / `Path` are AGY's spellings.
TITLE_KEYS = ("toolsummary", "intent", "description", "title", "commandline", "command", "cmd", "file_path",
              "filepath", "path", "pattern", "query", "url", "prompt", "text", "code")
# A search names its pattern first and the place searched second (`pattern · …\dir`).
SEARCH_KEYS = ("pattern", "query")
# AGY's own cut of a long argument value: the head of its JSON text and the bytes left out.
AGY_TRUNCATED_VALUE = re.compile(r'^("[\s\S]*)\n<truncated (\d+) bytes>$')
# One complete `"key": "string"` / `"key": number` pair in JSON whose tail was clipped.
PARTIAL_JSON_FIELD = re.compile(r'"([A-Za-z_][\w-]*)"\s*:\s*(?:"((?:[^"\\]|\\.)*)"|(-?\d+(?:\.\d+)?)\b)')


def _text(value: Any, limit: int = TEXT_LIMIT) -> str:
    text = str(value if value is not None else "").replace("\x00", "").strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n…（已截断，原文 {len(text)} 字符）"


def _finite_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _ts(value: Any) -> Optional[float]:
    number = _finite_number(value)
    return number if number is not None and number >= 0 else None


def normalized_changed_paths(*groups: Any) -> List[str]:
    paths: List[str] = []
    seen = set()
    for group in groups:
        if not isinstance(group, (list, tuple)):
            continue
        for raw in group:
            if (not isinstance(raw, str) or len(raw) > 4096 or not raw.strip()
                    or any(c in raw for c in "\r\n\x00")):
                continue
            path = raw.strip().replace("\\", "/")
            windows_path = bool(ntpath.splitdrive(path)[0])
            path = ntpath.normpath(path).replace("\\", "/") if windows_path else posixpath.normpath(path)
            key = path.casefold() if windows_path else path
            if path != "." and key not in seen:
                paths.append(path)
                seen.add(key)
                if len(paths) == FILES_CHANGED_LIMIT:
                    return paths
    return paths


_FILE_MUTATORS = {
    "write", "edit", "multiedit", "notebookedit", "write_file", "edit_file", "create_file",
    "delete_file", "replace_file_content", "multi_replace_file_content", "str_replace",
    "writefile", "editfile", "createfile", "deletefile", "patch_file", "move_file",
}
_PATCH_PATH = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.M)
_CODEX_COMMAND_RESULT = re.compile(
    r"\AChunk ID: [^\r\n]+\r?\nWall time: ([\d.]+) seconds\r?\nProcess exited with code (-?\d{1,10})\b"
)


def _structured_diff(value: Any) -> Optional[Dict[str, str]]:
    fields = _as_dict(value)
    before = next((fields[k] for k in ("before", "old_string", "oldString", "old_text")
                   if isinstance(fields.get(k), str)), None)
    after = next((fields[k] for k in ("after", "new_string", "newString", "new_text")
                  if isinstance(fields.get(k), str)), None)
    if before is not None and after is not None:
        return {"kind": "edit", "before": before[:TOOL_DIFF_LIMIT // 2],
                "after": after[:TOOL_DIFF_LIMIT // 2]}
    patch = value if isinstance(value, str) else fields.get("text")
    if isinstance(patch, str) and patch.strip():
        return {"kind": "unified", "text": patch[:TOOL_DIFF_LIMIT]}
    return None


def _tool_record(value: Any) -> Any:
    if isinstance(value, str) and value.lstrip().startswith("{"):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            pass
    return json_valued_arguments(value)


def tool_evidence(name: str, args: Any, result: Any, *metadata: Any, is_result: bool = False) -> Dict[str, Any]:
    """Extract bounded evidence from structured tool records before clipping their display text."""
    parsed_args = _tool_record(args)
    parsed_result = _tool_record(result)
    inputs = _as_dict(parsed_args)
    output = _as_dict(parsed_result)
    sources = [fields for item in (*metadata, output) if isinstance(item, dict)
               for fields in (item, _as_dict(item.get("metadata")), _as_dict(item.get("details")))]
    paths = [fields.get(key) for fields in (*sources, inputs)
             for key in ("files_changed", "changed_paths", "changed_files", "filesChanged")]
    tool = name.lower().rsplit(".", 1)[-1]
    patch = inputs.get("patch") or inputs.get("input") or parsed_args
    if tool == "apply_patch" and isinstance(patch, str):
        paths.append(_PATCH_PATH.findall(patch))
    if tool in _FILE_MUTATORS:
        paths.append([value for key, value in inputs.items() if key.lower() in
                      ("file_path", "filepath", "path", "filename", "notebook_path", "targetfile",
                       "target_file", "source", "destination")])
    diff = next((diff for fields in (*sources, inputs) for key in ("diff", "patch", "unified_diff")
                 if (diff := _structured_diff(fields.get(key)))), None)
    if diff is None:
        if tool == "apply_patch" and isinstance(patch, str) and patch.startswith("*** Begin Patch"):
            diff = _structured_diff(patch)
        elif tool in _FILE_MUTATORS:
            diff = _structured_diff(inputs)

    evidence: Dict[str, Any] = {}
    if changed := normalized_changed_paths(*paths):
        evidence["files_changed"] = changed
    if diff:
        evidence["diff"] = diff
    for fields in sources:
        for key in ("started_at", "ended_at"):
            if (stamp := _ts(fields.get(key))) is not None:
                evidence.setdefault(key, stamp)
        if "duration_ms" not in evidence:
            duration = next((n for key in ("duration_ms", "durationMs", "elapsed_ms", "elapsedMs")
                             if (n := _ts(fields.get(key))) is not None), None)
            seconds = next((n for key in ("elapsed_seconds", "duration_seconds", "wall_time_seconds")
                            if (n := _ts(fields.get(key))) is not None), None)
            if duration is None and seconds is not None:
                duration = seconds * 1000
            if duration is not None and math.isfinite(duration) and duration >= 0:
                evidence["duration_ms"] = round(duration)
        if is_result and "exit_code" not in evidence:
            code = next((fields[k] for k in ("exit_code", "exitCode", "returncode") if k in fields), None)
            if type(code) is int:
                evidence["exit_code"] = code
        if is_result and "ok" not in evidence:
            for key in ("ok", "success", "is_error", "isError"):
                if isinstance(fields.get(key), bool):
                    evidence["ok"] = fields[key] if key in ("ok", "success") else not fields[key]
                    break
    # Codex encodes process metadata in a header before the actual command output.
    if (is_result and isinstance(result, str)
            and any(fields.get("source") == "codex_jsonl" for fields in sources)
            and (match := _CODEX_COMMAND_RESULT.match(result))):
        evidence.setdefault("exit_code", int(match[2]))
        seconds = _ts(match[1])
        if seconds is not None and math.isfinite(seconds * 1000):
            evidence.setdefault("duration_ms", round(seconds * 1000))
    return evidence


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _seq(event: Dict[str, Any]) -> int:
    try:
        return int(event.get("seq") or 0)
    except (TypeError, ValueError):
        return 0


def _one_line(text: str, limit: int = 160) -> str:
    for line in str(text or "").splitlines():
        line = line.strip()
        if line and line not in ("{", "[", "(", "```"):
            return line if len(line) <= limit else f"{line[:limit - 1]}…"
    return ""


def tool_output_text(value: Any) -> str:
    """Plain text of a tool output, unwrapping `[{"type": "...", "text": ...}]` content lists."""
    if isinstance(value, list):
        parts = []
        for part in value:
            if isinstance(part, dict):
                if part.get("text"):
                    parts.append(str(part["text"]))
                elif "image" in str(part.get("type") or ""):
                    parts.append("[图片]")
            elif part is not None:
                parts.append(str(part))
        return "\n".join(parts).strip()
    text = str(value if value is not None else "").strip()
    if text.startswith("[{") and '"type"' in text[:80]:
        try:
            parsed = json.loads(text)
        except ValueError:
            # Older records clipped the JSON; keep every complete or partial text part.
            parts = []
            for match in re.finditer(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)("?)', text):
                raw = match.group(1)
                try:
                    parts.append(json.loads(f'"{raw}"'))
                except ValueError:
                    parts.append(raw.replace("\\n", "\n"))
                if not match.group(2):
                    parts.append("…")
                    break
            if '"input_image"' in text or '"image_url"' in text:
                parts.append("[图片]")
            return "\n".join(parts).strip() if parts else text
        if isinstance(parsed, list):
            return tool_output_text(parsed)
    return text


def _compact_paths(text: str) -> str:
    r"""`C:\Users\me\a\b\tool.py run` -> `…\tool.py run`: in a one-line title the file name is what counts."""
    return LONG_PATH.sub(lambda match: "…\\" if "\\" in match.group(0) else "…/", text)


def tool_title(name: str, tool_input: str, explicit: str = "") -> str:
    """A one-line description of what a tool call does, from its own arguments (`name` is the tool)."""
    return _compact_paths(_tool_title(tool_input, explicit))


def json_valued_arguments(args: Any) -> Any:
    """`{"Path": "\\"C:\\\\a.txt\\"", "StartLine": "1"}` -> `{"Path": "C:\\a.txt", "StartLine": 1}`.

    AGY writes every argument value as JSON text. A dict is decoded only when all its values are
    JSON text, so ordinary string arguments (`"ls -la"`) are never touched.
    """
    if not isinstance(args, dict) or not args or not all(isinstance(v, str) for v in args.values()):
        return args
    decoded = {}
    for key, value in args.items():
        try:
            decoded[key] = json.loads(value)
            continue
        except ValueError:
            pass
        # agy cuts a long value itself: `"<head of the JSON string>\n<truncated 5872 bytes>`.
        cut = AGY_TRUNCATED_VALUE.match(value)
        head = _json_string_head(cut.group(1)) if cut else None
        if cut is None or head is None:
            return args
        decoded[key] = f"{head}…（已截断 {cut.group(2)} 字节）"
    return decoded


def _json_string_head(text: str) -> Optional[str]:
    """The decoded text of an unterminated JSON string literal, dropping a split escape at its end."""
    for trim in range(0, 7):
        try:
            value = json.loads(text[:len(text) - trim] + '"')
        except ValueError:
            continue
        return value if isinstance(value, str) else None
    return None


def _partial_json_fields(text: str) -> Dict[str, Any]:
    """The complete string and number fields at the head of JSON whose tail was clipped."""
    fields: Dict[str, Any] = {}
    for match in PARTIAL_JSON_FIELD.finditer(text):
        key, raw, number = match.groups()
        if key in fields:
            continue
        if number is not None:
            fields[key] = number
            continue
        try:
            fields[key] = json.loads(f'"{raw}"')
        except ValueError:
            fields[key] = raw
    return fields


def _todos_title(todos: List[Any]) -> str:
    """`TodoWrite` / `TodoList`: how many items, and the one in progress."""
    items = [item for item in todos if isinstance(item, dict)]
    active = next((item for item in items if str(item.get("status") or "") == "in_progress"), None)
    label = ""
    if active:
        label = str(active.get("activeForm") or active.get("content") or active.get("title") or "").strip()
    return f"待办 {len(todos)} 项" + (f" · 进行中：{label}" if label else "")


def _title_from_fields(fields: Dict[str, Any]) -> str:
    lower: Dict[str, Any] = {}
    for key, value in fields.items():
        lower.setdefault(str(key).lower(), value)
    todos = lower.get("todos")
    if isinstance(todos, list) and todos:
        return _todos_title(todos)
    # A generic MCP bridge call (AGY `call_mcp_tool`): the server and tool say what it does.
    mcp_tool = lower.get("toolname")
    if isinstance(mcp_tool, str) and mcp_tool.strip():
        server = lower.get("servername")
        return f"{server} · {mcp_tool}" if isinstance(server, str) and server.strip() else mcp_tool
    search = next((lower[key] for key in SEARCH_KEYS
                   if isinstance(lower.get(key), str) and lower[key].strip()), "")
    for key in TITLE_KEYS:
        if key == "description" and isinstance(lower.get("i"), str) and lower["i"].strip():
            return _one_line(lower["i"], 200)
        value = lower.get(key)
        if isinstance(value, list):
            value = " ".join(str(item) for item in value if not isinstance(item, (dict, list)))
        if not isinstance(value, str) or not value.strip():
            continue
        if search and key in ("file_path", "filepath", "path"):
            return f"{_one_line(search, 120)} · {_one_line(value, 120)}"
        return _one_line(value, 200)
    if isinstance(lower.get("items"), list) and lower["items"] and isinstance(lower.get("op"), str):
        return f"待办 {len(lower['items'])} 项"
    # No describing argument: name the first few scalar ones (e.g. `cell_id=88`).
    scalars = [f"{key}={value}" for key, value in fields.items()
               if isinstance(value, (str, int, float)) and not isinstance(value, bool)
               and str(value).strip()][:3]
    return _one_line(" · ".join(scalars), 200) if scalars else ""


def _tool_title(tool_input: str, explicit: str) -> str:
    if explicit and explicit.strip():
        return _one_line(explicit, 200)
    text = str(tool_input or "").strip()
    if not text:
        return ""
    if text[:1] in "{[":
        try:
            parsed = json.loads(text)
        except ValueError:
            # Stored arguments are clipped (see session_manager._clip_detail): the fields at the
            # head still name the call.
            parsed = json_valued_arguments(_partial_json_fields(text)) if text[:1] == "{" else None
            if not parsed:
                parsed = None
        if isinstance(parsed, dict):
            title = _title_from_fields(json_valued_arguments(parsed))
            if title:
                return title
    if "*** Begin Patch" in text:
        files = PATCH_FILE_OP.findall(text)
        if files:
            verb, path = files[0]
            more = f" 等 {len(files)} 个文件" if len(files) > 1 else ""
            return _one_line(f"apply_patch · {verb} {path.replace(chr(92) * 2, chr(92))}{more}", 200)
    commands = COMMAND_LIST_IN_CODE.search(text)
    if commands:
        first = commands.group(2)
        if commands.group(1) == '"':
            try:
                first = json.loads(f'"{first}"')
            except ValueError:
                pass
        return _one_line(first, 200) + (" 等" if commands.group(3) else "")
    command = COMMAND_IN_CODE.search(text)
    if command:
        raw = command.group(2)
        try:
            raw = json.loads(f'"{raw}"') if command.group(1) == '"' else raw
        except ValueError:
            pass
        return _one_line(raw, 200)
    called = list(dict.fromkeys(TOOL_CALLS_IN_CODE.findall(text)))
    if len(called) == 1:
        argument = TOOL_CALL_FIRST_ARG.search(text)
        if argument:
            value = argument.group(2)
            if argument.group(1) == '"':
                try:
                    value = json.loads(f'"{value}"')
                except ValueError:
                    pass
            return _one_line(f"{called[0]} · {value}", 200)
    if called:
        return "调用 " + "、".join(called[:4]) + (" 等" if len(called) > 4 else "")
    return _one_line(text, 200)


def pretty_tool_input(text: str) -> str:
    """Indent JSON arguments so the expanded view is readable; leave code and prose alone."""
    stripped = str(text or "").strip()
    if stripped[:1] in "{[":
        try:
            return json.dumps(json_valued_arguments(json.loads(stripped)), ensure_ascii=False, indent=2)
        except ValueError:
            pass
    return stripped


def _split_legacy(content: str) -> tuple:
    """`name: body` as written by older Hub versions; the name never contains spaces."""
    head, sep, body = str(content or "").partition(": ")
    if sep and head and " " not in head and len(head) <= 120:
        return head, body
    return "", str(content or "")


def _looks_failed(output: str) -> bool:
    return bool(FAILED_OUTPUT.search(output[:400]))


def _clean_task(text: str) -> str:
    for pattern in TASK_SUFFIXES:
        text = pattern.sub("", text)
    return text.strip()


def parse_parent_notice(text: str) -> Optional[Dict[str, Any]]:
    """Split the Hub's worker->parent notice of an approval or question into its parts.

    Events recorded before the interaction itself was stored with the event carry only this
    notice, which is written for the parent agent (engine, request id, reply instructions)."""
    match = PARENT_NOTICE.match(str(text or ""))
    if not match:
        return None
    options = [line.group(1).strip() for line in NOTICE_OPTION.finditer(match.group("options") or "")]
    return {"title": match.group("title").strip(), "prompt": match.group("details").strip(), "options": options}


def interaction_view(interaction: Dict[str, Any]) -> Dict[str, Any]:
    """The display fields of an interaction; engine metadata (tokens, ids) stays server-side."""
    metadata = _as_dict(interaction.get("metadata"))
    raw_options = interaction.get("options")
    has_options = isinstance(raw_options, (list, tuple))
    options = [option if isinstance(option, str) else "" for option in raw_options] if has_options else []
    prompt = _text(metadata.get("display_prompt") or interaction.get("prompt")
                   or interaction.get("question") or interaction.get("text"))
    notice = parse_parent_notice(prompt)
    if notice:
        prompt = notice["prompt"]
        if not has_options:
            options = notice["options"]
    return {
        "request_id": str(interaction.get("request_id") or interaction.get("id") or ""),
        "kind": "approval_request" if interaction.get("kind") == "approval_request" else "question",
        "title": _text(interaction.get("title"), 300),
        "summary": interaction_summary(prompt),
        "prompt": prompt,
        "options": options,
        **({"waiting_on": interaction["waiting_on"]} if interaction.get("waiting_on") else {}),
        **({"review": interaction["review"]} if interaction.get("review") else {}),
    }


def _optional_text(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    return _text(value) or None


def console_pending_interaction(
    interaction: Any, *, session_id: str, engine: Optional[str] = None, live: bool = False,
    subject: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Project pending and historical cards without engine protocol metadata."""
    if not isinstance(interaction, dict) or not interaction:
        return None
    display = interaction_view(interaction)
    metadata = _as_dict(interaction.get("metadata"))
    stored = _as_dict(metadata.get("review_view"))
    review = _as_dict(interaction.get("review"))
    subject = _as_dict(metadata.get("review_subject")) or subject or {}
    options = display["options"]
    actions = metadata.get("option_actions", interaction.get("option_actions"))
    action_view = None
    if isinstance(actions, (list, tuple)) and len(actions) == len(options):
        action_view = [action if action in OPTION_ACTIONS else "other" for action in actions]

    response_state = metadata.get("response_state", interaction.get("response_state"))
    waiting_on = "confirmation" if response_state == "unconfirmed" else interaction.get("waiting_on")
    waiting_on = waiting_on if waiting_on in ("parent", "reviewer", "confirmation") else None
    principles = _as_dict(metadata.get("active_principles")) or _as_dict(stored.get("active_principles"))
    principles = principles or _as_dict(interaction.get("active_principles"))
    raw_items = principles.get("items")
    items = [item for item in raw_items if isinstance(item, dict)] if isinstance(raw_items, list) else []
    count = principles.get("count")

    def field(key, verdict_key=None, fallback=None):
        return (_optional_text(stored.get(key)) or _optional_text(review.get(verdict_key or key))
                or _optional_text(interaction.get(key)) or _optional_text(fallback))

    escalated = stored.get("escalated_by_reviewer", interaction.get("escalated_by_reviewer", bool(stored)))
    if isinstance(review.get("escalated_by_reviewer"), bool):
        escalated = review["escalated_by_reviewer"]
    elif review.get("decision"):
        escalated = review["decision"] == "escalate"
    required = review.get("principle_required")
    if required is None:
        required = stored.get("principle_required", interaction.get("principle_required"))

    return {
        "request_id": display["request_id"],
        "session_id": _optional_text(interaction.get("session_id")) or session_id,
        "engine": _optional_text(interaction.get("engine")) or _optional_text(engine),
        "kind": display["kind"],
        "title": display["title"],
        "summary": display["summary"],
        "prompt": display["prompt"],
        "source": _optional_text(interaction.get("source")),
        "created_at": _ts(interaction.get("created_at")),
        "waiting_on": waiting_on,
        "can_respond": (live and bool(interaction.get("request_id")) and waiting_on != "confirmation"
                        and not interaction.get("already_resolved")
                        and response_state not in APPROVAL_ANSWERED_STATES),
        "options": options,
        "option_actions": action_view,
        "escalated_by_reviewer": bool(escalated),
        "escalation_reason": field("escalation_reason", "reason_code"),
        "gate_stage": field("gate_stage", "stage"),
        "gate_detail": field("gate_detail", "detail"),
        "subject_kind": field("subject_kind", fallback=subject.get("kind")),
        "subject_family": field("subject_family", fallback=subject.get("family")),
        "subject_summary": field("subject_summary", fallback=subject.get("summary") or review.get("detail")),
        "principle_required": bool(required),
        "active_principles": {
            "count": max(len(items), count) if type(count) is int else len(items),
            "items": [
                {key: (_optional_text(item.get(key)) or "")[:160]
                 for key in ("principle_id", "decision", "subject_kind", "subject_family", "text")}
                for item in items[:5]
            ],
        },
        "review": {
            "summary": _optional_text(review.get("summary")) or "",
            "suggestion": "deny" if review.get("suggestion") == "deny" else None,
            "decision": _optional_text(review.get("decision")),
            "reason_code": _optional_text(review.get("reason_code")),
        } if review else None,
    }


def interaction_summary(prompt: str) -> str:
    """One line saying what is asked: the command an approval would run, else the first line."""
    lines = [line.strip() for line in str(prompt or "").splitlines() if line.strip()]
    for line in lines:
        if line.startswith("$ "):
            return _compact_paths(_one_line(line[2:], 200))
    for line in lines:
        plain = MARKDOWN_EMPHASIS.sub("", line)
        if plain and plain not in GENERIC_ASK_LINES:
            return _compact_paths(_one_line(plain, 200))
    return ""


def _same_or_clipped(text: str, final: str) -> bool:
    """`text` repeats the final reply, or previews its start (job logs collapse line breaks)."""
    if not text or not final:
        return False
    if text == final:
        return True
    head = " ".join(CLIP_NOTE.sub("", text).split()).rstrip("…").rstrip(".").rstrip()
    return len(head) >= 40 and " ".join(final.split()).startswith(head)


def _split_streamed_thoughts(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Older Kimi records hold each step twice: the streamed thought, later thought + text joined.

    When a later, longer message starts with an earlier one, the earlier one is that step's
    thinking; the later one keeps only its own text and goes away when that text is already shown.
    """
    assistants = [item for item in entries if item["kind"] == "assistant" and not item.get("channel")]
    drop = set()
    for index, early in enumerate(assistants):
        head = early["text"].strip()
        if len(head) < 40 or id(early) in drop:
            continue
        for later in assistants[index + 1:]:
            body = later["text"].strip()
            if id(later) in drop or len(body) <= len(head) or not body.startswith(head):
                continue
            early["kind"] = "thinking"
            rest = body[len(head):].strip()
            later["text"] = rest
            if not rest or any(other is not later and other["text"].strip() == rest for other in assistants):
                drop.add(id(later))
            break
    return [item for item in entries if id(item) not in drop]


def _prompt_key(text: str) -> str:
    """A prompt as compared across records: no hub markers or clip note, whitespace collapsed."""
    return " ".join(_clean_task(CLIP_NOTE.sub("", str(text or ""))).split())


def _is_sent_copy(key: str, sent_keys: List[str]) -> bool:
    """`key` is one of the texts the hub sent, or a clipped copy of one (or the other way round)."""
    if not key:
        return True
    for other in sent_keys:
        if not other:
            continue
        if key == other:
            return True
        short, long = (key, other) if len(key) < len(other) else (other, key)
        if len(short) >= 40 and long.startswith(short):
            return True
    return False


def _text_before_reply(text: str, final: str) -> str:
    """The text in front of a (possibly clipped) copy of the final reply inside `text`, else ""."""
    reply = final.strip()
    probe = reply[:200]
    if len(probe) < 40:
        return ""
    at = text.find(probe)
    if at <= 0 or not _same_or_clipped(text[at:].strip(), reply):
        return ""
    return text[:at].rstrip()


def build_transcript_feed(
    *,
    session_id: str,
    meta: Dict[str, Any],
    events: Iterable[Dict[str, Any]],
    messages: Iterable[Dict[str, Any]] = (),
    parent_messages: Iterable[Any] = (),
    pending_interaction: Optional[Dict[str, Any]] = None,
    limit: int = FEED_DEFAULT_LIMIT,
    window_saturated: bool = False,
) -> Dict[str, Any]:
    """Build the console transcript.  `window_saturated` says older events were not fetched."""
    try:
        limit = max(10, min(FEED_MAX_LIMIT, int(limit)))
    except (TypeError, ValueError):
        limit = FEED_DEFAULT_LIMIT

    entries: List[Dict[str, Any]] = []
    resolutions: Dict[str, Dict[str, Any]] = {}
    seen_text = set()  # heads (see STORED_MESSAGE_HEAD) of message texts already shown

    task = _clean_task(_text(meta.get("last_task"), PROMPT_TEXT_LIMIT))
    task_entry = {"id": "task", "kind": "task", "text": task, "timestamp": _ts(meta.get("created_at"))} if task else None
    sent = [task] if task else []  # texts the hub handed to the agent (see _is_sent_copy)
    typed: List[Dict[str, Any]] = []  # user prompts read from the engine's record

    for index, message in enumerate(parent_messages or ()):
        if isinstance(message, dict):
            if message.get("direction") == "worker":
                # An archived thread keeps the Hub's worker->parent notices too; each one copies a
                # worker event (approval, question, report, final answer) the feed already shows.
                continue
            body = _text(message.get("content"), PROMPT_TEXT_LIMIT)
            mid = str(message.get("id") or message.get("message_id") or f"p{index}")
            stamp = _ts(message.get("timestamp"))
            resolved = str(message.get("resolved_question_id") or "")
        else:
            body, mid, stamp, resolved = _text(message, PROMPT_TEXT_LIMIT), f"p{index}", None, ""
        if not body:
            continue
        sent.append(body)
        if resolved:
            resolutions[resolved] = {"text": body, "timestamp": stamp, "by": "parent"}
            continue
        origin = "console" if isinstance(message, dict) and message.get("source") == "console" else "parent"
        entries.append({"id": f"parent:{mid}", "kind": "parent", "origin": origin, "text": body, "timestamp": stamp})

    open_tools: List[Dict[str, Any]] = []
    interactions: Dict[str, Dict[str, Any]] = {}
    ordered = sorted(events, key=lambda ev: (_ts(ev.get("timestamp")) or 0.0, _seq(ev)))
    for ev in ordered:
        ev_type = str(ev.get("type") or "message")
        seq = _seq(ev)
        stamp = _ts(ev.get("timestamp"))
        content = _text(ev.get("content"))
        data = _as_dict(ev.get("data"))

        if ev_type == "tool_call":
            legacy_name, legacy_body = _split_legacy(content)
            if data.get("step_marker") or (not data and legacy_name == STEP_MARKER_TOOL):
                continue  # the Hub's step counter, not a tool the agent ran
            name = str(data.get("tool") or legacy_name or "tool")
            raw_input = data.get("input") if data.get("input") is not None else legacy_body
            evidence = tool_evidence(name, raw_input, None, data, ev)
            tool_input = pretty_tool_input(_text(raw_input))
            started_at = evidence.get("started_at", stamp)
            entry = {
                "id": f"tool:{seq}", "kind": "tool", "timestamp": stamp,
                "tool": {
                    "name": name, "title": tool_title(name, tool_input, str(data.get("title") or "")),
                    "input": tool_input, "output": "", "status": "running",
                    "started_at": started_at, "ended_at": None,
                    **evidence,
                },
                "_call_id": str(data.get("call_id") or ""),
            }
            entries.append(entry)
            open_tools.append(entry)
        elif ev_type == "tool_result":
            legacy_name, legacy_body = _split_legacy(content)
            call_id = str(data.get("call_id") or "")
            unattributed = data.get("unattributed") is True
            if not unattributed and not call_id and legacy_name.startswith("call_"):
                call_id = legacy_name
            name = str(data.get("tool") or ("" if legacy_name.startswith("call_") else legacy_name))
            raw_output = data.get("output") if data.get("output") is not None else legacy_body
            output = tool_output_text(raw_output)
            match = next((item for item in open_tools if call_id and item["_call_id"] == call_id), None)
            if not unattributed and match is None and name:
                match = next((item for item in open_tools if item["tool"]["name"] == name and not item["_call_id"]), None)
            if not unattributed and match is None:
                match = next((item for item in open_tools if not (call_id and item["_call_id"])), None)
            # AGY may finish a parallel batch without naming each result. Preserve
            # those outputs separately and retire the other calls without guessing.
            closed = data.get("closed_call_ids") or ()
            for item in list(open_tools) if closed else ():
                if item is not match and item["_call_id"] in closed:
                    item["tool"].update(status="unknown", ended_at=stamp)
                    open_tools.remove(item)
            paired = match is not None
            if match is None:
                match = {
                    "id": f"tool:{seq}", "kind": "tool", "timestamp": stamp, "_call_id": call_id,
                    "tool": {"name": name or "tool", "title": "", "input": "", "output": "",
                             "status": "running", "started_at": stamp, "ended_at": None},
                }
                entries.append(match)
            else:
                open_tools.remove(match)
            tool = match["tool"]
            evidence = tool_evidence(tool["name"], None, raw_output, data, ev, is_result=True)
            ok = evidence.pop("ok", None)
            changed = normalized_changed_paths(tool.get("files_changed"), evidence.get("files_changed"))
            if ok is False or evidence.get("exit_code") not in (None, 0):
                # A failed result proves nothing about the files it meant to change -- the same gate
                # session-level files_changed applies, so the card never claims a failed edit landed.
                tool.pop("files_changed", None)
                evidence.pop("files_changed", None)
            elif changed:
                evidence["files_changed"] = changed
            ended_at = evidence.get("ended_at", stamp)
            started_at = evidence.get("started_at")
            if started_at is not None:
                tool["started_at"] = started_at
            elif paired:
                started_at = tool["started_at"]
            if "duration_ms" not in tool and "duration_ms" not in evidence and (
                started_at is not None and ended_at is not None and ended_at >= started_at
            ):
                duration = (ended_at - started_at) * 1000
                if math.isfinite(duration):
                    evidence["duration_ms"] = round(duration)
            failed = ok is False or (
                ok is None and (evidence.get("exit_code", 0) != 0 or _looks_failed(output))
            )
            tool.update(evidence, output=_text(output), status="error" if failed else "ok", ended_at=ended_at)
        elif ev_type == "reasoning":
            if content:
                entries.append({"id": f"think:{seq}", "kind": "thinking", "text": content, "timestamp": stamp})
        elif ev_type in ASSISTANT_EVENT_TYPES:
            if content:
                seen_text.add(content[:STORED_MESSAGE_HEAD])
                entry = {"id": f"msg:{seq}", "kind": "assistant", "text": content, "timestamp": stamp}
                if ev_type == "message_to_parent":
                    entry["channel"] = "report"
                entries.append(entry)
        elif ev_type == "turn_completed":
            if content:
                seen_text.add(content[:STORED_MESSAGE_HEAD])
                entries.append({"id": f"final:{seq}", "kind": "final", "text": content, "timestamp": stamp})
        elif ev_type == "user_message":
            if content:
                typed.append({"id": f"user:{seq}", "kind": "parent", "origin": "user", "text": content,
                              "timestamp": stamp})
        elif ev_type in INTERACTION_EVENT_TYPES:
            interaction = ev.get("interaction") if isinstance(ev.get("interaction"), dict) else None
            if interaction is None and isinstance(data.get("interaction"), dict):
                interaction = data["interaction"]
            if interaction is None:
                interaction = {"request_id": ev.get("request_id") or f"event-{seq}", "kind": ev_type,
                               "title": "需要审批" if ev_type == "approval_request" else "需要回答",
                               "prompt": content}
            view = console_pending_interaction(interaction, session_id=session_id, engine=meta.get("engine"))
            if view is None:
                continue
            key = view["request_id"] or f"event-{seq}"
            if key in interactions:
                continue
            entry = {"id": f"ask:{key}", "kind": "interaction", "timestamp": stamp,
                     "interaction": view, "pending": False, "resolution": None}
            interactions[key] = entry
            entries.append(entry)
        elif ev_type == "approval_auto_resolved":
            request_id = str(ev.get("request_id") or "")
            # An automatic approval never raises an approval_request event of its own.
            view = console_pending_interaction(data.get("interaction"), session_id=session_id, engine=meta.get("engine"))
            if view is not None:
                key = view["request_id"] or request_id or f"event-{seq}"
                if key not in interactions:
                    entry = {"id": f"ask:{key}", "kind": "interaction", "timestamp": stamp,
                             "interaction": view, "pending": False, "resolution": None}
                    interactions[key] = entry
                    entries.append(entry)
                request_id = request_id or key
            if request_id:
                resolutions.setdefault(request_id, {"text": "已按自动批准规则放行", "timestamp": stamp, "by": "auto"})
        elif ev_type == "input_delivery":
            if str(ev.get("status") or "") == "failed":
                entries.append({"id": f"note:{seq}", "kind": "notice", "tone": "error",
                                "text": f"消息投递失败：{content}" if content else "消息投递失败", "timestamp": stamp})
        elif ev_type in NOTICE_EVENTS:
            tone, label = NOTICE_EVENTS[ev_type]
            text = content if content and content != label else label
            entries.append({"id": f"note:{seq}", "kind": "notice", "tone": tone, "text": text, "timestamp": stamp})
        elif content:
            entries.append({"id": f"note:{seq}", "kind": "notice", "tone": "info", "text": content, "timestamp": stamp})

    for message in messages or ():
        body = _text(message.get("content"))
        source = str(message.get("source") or "")
        if not body or body[:STORED_MESSAGE_HEAD] in seen_text or source in HIDDEN_MESSAGE_SOURCES:
            continue
        seen_text.add(body[:STORED_MESSAGE_HEAD])
        stamp = _ts(message.get("timestamp"))
        mid = f"im:{message.get('timestamp') or len(entries)}"
        if NOTICE_TAG.match(body) or source.endswith("_notice"):
            entries.append({"id": mid, "kind": "notice", "tone": "info", "text": body, "timestamp": stamp})
        elif re.search(r"(?:think|reason)", source.lower()):
            entries.append({"id": mid, "kind": "thinking", "text": body, "timestamp": stamp})
        else:
            entries.append({"id": mid, "kind": "assistant", "text": body, "timestamp": stamp})

    # The engine's record repeats the task and every message the hub typed in; only prompts the
    # user typed straight into the TUI are new.
    sent_keys = [_prompt_key(text) for text in sent]
    entries.extend(item for item in typed if not _is_sent_copy(_prompt_key(item["text"]), sent_keys))

    current_text = None if meta.get("from_previous_turn") else _text(meta.get("final_response")) or None
    previous_text = _text(meta.get("previous_turn_answer") or (
        meta.get("final_response") if meta.get("from_previous_turn") else None))
    final_text = current_text or previous_text
    if final_text and not any(item["kind"] == "final" and item.get("text") == final_text for item in entries):
        # Engines that end a turn without a native completion event still have a stored answer.
        for item in entries:
            if item["kind"] == "assistant" and item.get("text") == final_text:
                item["kind"] = "final"
                break
        else:
            entries.append({"id": "final:stored", "kind": "final", "text": final_text,
                            "timestamp": _ts(meta.get("ended_at")) or _ts(meta.get("updated_at"))})
    if previous_text and previous_text != current_text:
        for item in entries:
            if item["kind"] == "final" and item.get("text") == previous_text:
                item["previous_turn"] = True

    pending = pending_interaction
    if pending:
        key = pending["request_id"]
        entry = interactions.get(key)
        if entry is None:
            entry = {"id": f"ask:{key or 'pending'}", "kind": "interaction",
                     "timestamp": _ts(pending.get("created_at")),
                     "pending": True, "resolution": None}
            interactions[key] = entry
            entries.append(entry)
        entry["pending"] = True
        entry["interaction"] = pending
    for key, entry in interactions.items():
        if not entry["pending"] and key in resolutions:
            entry["resolution"] = resolutions[key]

    entries.sort(key=lambda item: (item.get("timestamp") or 0.0))
    engine = str(meta.get("engine") or "").strip().lower()
    if engine in THINKING_JOINED_ENGINES:
        entries = _split_streamed_thoughts(entries)
    # Drop an assistant message that only repeats (or previews) the final reply; one that holds
    # text in front of the reply keeps that text (older records: the thinking).
    finals = [item for item in entries if item["kind"] == "final"]
    if finals:
        drop = set()
        turn_final = None  # the final reply of the current turn, once it has been shown
        for index, item in enumerate(entries):
            if item["kind"] == "final":
                turn_final = item
                continue
            if item["kind"] == "parent":
                turn_final = None
                continue
            if item["kind"] != "assistant":
                continue
            following = next((later for later in entries[index + 1:] if later["kind"] == "final"), None)
            # A stored copy of the reply can be timestamped just after the final itself.
            if any(final and _same_or_clipped(item["text"], final["text"]) for final in (following, turn_final)):
                drop.add(id(item))
                continue
            before = _text_before_reply(item["text"], following["text"]) if following and not item.get("channel") else ""
            if before:
                item["text"] = before
                if engine in THINKING_JOINED_ENGINES:
                    item["kind"] = "thinking"
        entries = [item for item in entries if id(item) not in drop]

    # A call whose result never arrives (screen-detected tools, engines without result records)
    # stops spinning once the agent has moved on or the session is no longer live.
    live = str(meta.get("status") or "") in LIVE_STATUSES
    last_progress = max((i for i, item in enumerate(entries) if item["kind"] not in ("tool", "parent")), default=-1)
    for index, item in enumerate(entries):
        if item["kind"] == "tool" and item["tool"]["status"] == "running" and (not live or index < last_progress):
            item["tool"]["status"] = "unknown"
    for item in entries:
        item.pop("_call_id", None)
    total = len(entries)
    visible = entries[-limit:]
    result = [task_entry] + visible if task_entry else visible
    return {
        "session_id": session_id,
        "status": meta.get("status"),
        "step_count": meta.get("step_count", 0),
        "current_activity": meta.get("current_activity", ""),
        "pending_interaction": pending,
        "final_response": current_text,
        "updated_at": meta.get("updated_at"),
        "context_window": meta.get("context_window") if isinstance(meta.get("context_window"), dict) else None,
        "entries": result,
        "limit": limit,
        "has_more": total > limit or window_saturated,
        "hidden_count": max(0, total - limit),
    }
