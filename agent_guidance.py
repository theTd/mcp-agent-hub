"""English instructions authored by the Hub for parent agents."""
from pathlib import Path

# The waiter parents run as one background command (stdlib only, shipped in the portable payload).
HUB_WAIT_CLI = Path(__file__).resolve().parent / "tools" / "hub_wait.py"

CLEANUP_HINT = (
    "After collecting: collect_and_terminate(wait_handle) closes finished sessions, terminate_subagent one; "
    "completion leaves it open, so close started ones unless handed off/cancelled. Results stay readable/resumable."
)

WAIT_HANDLE_HINT = (
    "Waiting: spawn/send/resume/respond return wait_url at once (one/session-group, all turns, no params); "
    "timeout GET=state=waiting. Default with any background shell, even auto-backgrounding after 10 s (AGY): "
    f'ONE background command python "{HUB_WAIT_CLI}" <wait_url|wh_handle> [...] [--watch-absent/--watch-exists path, '
    "--watch-cmd cmd]: 0=JSON (ask/undelivered/done/failed/blocker_cleared); 3=non-retryable 4xx (report, no "
    "retry) or 300 s budget on 5xx/disconnect/unreachable/superseded; 4=stall_detected (no progress "
    "--stall-seconds, default 1800); 5=hard_cap_reached (--hard-cap-seconds, default 10800). Re-waits internally; "
    "first concurrent settle prints other_wait_urls; --watch-* wakes with blocker_cleared+other_wait_urls; "
    "--max-seconds N/--no-auto-rewait = legacy single window, exit 2 still waiting. Never call wait_for_hub "
    'instead. Ask with tasks unfinished: prefer ONE-command respond-and-wait python "'
    f'{HUB_WAIT_CLI}" --respond-session <session_id> --request-id <request_id> --decision '
    "<approve|approve_session|deny> (or --option-index N, --answer TEXT, --custom-input TEXT, "
    "--deny-reason TEXT); free "
    'text/multiple: --respond-file <json_file> ("-" stdin) or --respond-json <json> '
    '(object/list/{"responses":[...]}, max 50): sends in order, checks receipts, waits on confirmed wait_url. '
    "respond_error (exit 3)=call failed, no waiter: read responses; never resend ambiguous/unconfirmed. "
    "responded_multiple_handles (exit 0): one waiter per wait_url in wait_urls, no resubmit. MCP "
    "respond_to_subagent(s) answer without waiting (fallback wait_for_hub, else skip). Fallback only (no "
    "background shell/async): wait_for_hub(wait_handle, timeout_seconds=50), shorter if capped, repeat. "
    '429/5xx/disconnect/superseded retry in-budget (Retry-After); planned restart=state=waiting "hub_restarting": '
    "true; keep waiting, never respawn/resend. undelivered=messages worker never read (still running): follow "
    "recovery_hint, GET wait_url; done lists undelivered_messages. Every ask lists ALL open requests: answer all "
    "(respond_to_subagent+request_id, idempotent; respond_to_subagents for several), re-wait till done. "
    "response_state=unconfirmed: GET wait_url; never inspect/resend. An answered request never returns: never "
    "make a waiter skip, filter or dedupe asks by request_id (hides the next); a repeated answered ask is a hub "
    "fault: call get_subagent_status_and_trace and report it, never change or filter the waiter. done "
    "outcome=error (engine_errors too)=engine stopped: quota/auth need user; rate_limit/network/server retry by "
    "message; request: smaller/changed. Wait only on wait_url or wait_for_hub; /api/sessions polling never waits. "
    + CLEANUP_HINT
)

# Peeking at a worker's internals pulls its work back into the parent's context; the parent waits on
# the wait_url and judges deliverables. Diagnostic calls stay narrow and explicit.
INSPECTION_HINT = (
    "While a worker runs, wait on wait_url only; never use read_subagent_screen, get_subagent_status_and_trace, "
    "summarize_subagent_transcript, list_active_sessions or /api/sessions to watch progress; never read raw "
    "session logs or transcript files. Call get_subagent_status_and_trace only for stall_detected (waiter exit 4), "
    "failed/outcome=error with unclear cause, hub fault (answered request_id reappears), undelivered "
    "idle-composer draft check, or user explicitly asks what a running worker is doing now; summarize/read screen "
    "only if still unclear; never raw files. response_state=unconfirmed is no exception: keep waiting, never "
    "inspect. After normal done use final_response and deliverables, not screen/summary."
)

# list_active_sessions is intentionally compact for routine orchestration; request the legacy payload only
# when a diagnostic caller needs it.
SESSION_LIST_HINT = (
    'list_active_sessions: compact default, view="full"=legacy; spawned_by=spawning session id+title or outside '
    "parent; mine=true=only yours."
)

# Prepended to a spawn's task when the parent passes leaf_worker=true. Advice only: nothing blocks the
# worker's agent-hub tools (for that, Codex and Claude take disabled_mcp_servers).
LEAF_WORKER_NOTE = (
    "[agent-hub] You are a leaf worker: do this task yourself and never spawn subagents. Do not call "
    "spawn_subagent or spawn_subagents, and do not hand any part of the task to another agent."
)


def with_leaf_worker_note(task: str) -> str:
    return f"{LEAF_WORKER_NOTE}\n\n{task}"


ROUTING_RULES = (
    "Use a short title.",
    "leaf_worker required on every spawn: true (usual, self-contained) prepends \"do the job yourself, never "
    "spawn subagents\"; false only for a dispatcher, task unchanged. Advice, not a block: Codex/Claude take "
    'disabled_mcp_servers=["agent-hub"].',
    'env={"KEY":"VALUE"} overrides profile env across resume; extra_args=["--flag","value"] are literal '
    "per-session TUI argv (non-TUI launches reject them).",
    "Codex/Claude mcp_servers: HTTP {url,headers} or stdio {command,args,env}; Doubao TUI takes them + "
    "strict_mcp_config via the Hub proxy, refuses disabled_mcp_servers. Session-only, no native overrides; "
    "config proves no connection/auth.",
    "Approvals: leave approval_mode unset (safe default; ask is not safer). Codex (--approve-for-me)/Claude auto "
    "mode run a reviewer that presses what it proves, escalating only open items (L0-L4: red lines/refusals, "
    "evidence+approve-once, bounded review, parent principle, filesystem-proven auto). "
    "Escalations: escalated_by_reviewer=true, gate_stage, escalation_reason, subject_summary, principle_required; "
    "other engines send high-risk actions. ask only if you/user want to approve every high-risk action; bypass "
    "(no checks) only if user asked or task needs none; bypass_approvals (legacy true/false=bypass/default) never "
    "with approval_mode. Prefer Allow once to session. Every approval deny MUST include a concrete "
    "deny_reason (or custom_input; --deny-reason in hub_wait.py, deny_reason in MCP/HTTP/V2), auto-sent "
    "to the worker after denying so it continues instead of stopping; missing/filler=error="
    "deny_reason_required, no key. principle_required=true: BOTH approve and deny/decline also require "
    "approval_principle=one sentence guiding auto-approval (allow/forbid scope, reason, boundary; "
    "--approval-principle/MCP/HTTP); bare approve/deny or filler=error=principle_required, no key. "
    "Per-session guidance: deny=forbid, revokes conflicting permits; later same-family asks obey it. "
    "GET /api/sessions/{id}/approval-principles & DELETE /api/sessions/{id}/approval-principles/"
    "{principle_id} (withdraws), principle_recorded per answer; no principle: reviewer keeps asking "
    "(safe default).",
    WAIT_HANDLE_HINT,
    INSPECTION_HINT,
    SESSION_LIST_HINT,
    "Layout: create the task's own worktree, scratch, logs, results under cwd; cwd-only sandbox/auto-accept "
    "makes outside work an approval (auto: reviewer; ask: yours). Only task-created files belong there: leave "
    "files it didn't create (sources, shared/others' data, credentials) in place; never widen cwd to parent/home/"
    "drive root. Outside folders: extra_roots=[exact absolute folders] (claude/codex/omp/kimi/agy), read/write "
    "like cwd; list each folder, never its parent; drive roots, home, credential, system, hub-data refused. One "
    "outside file stays put: read on approval, never copy/widen.",
    "Repeated outside-cwd approvals = wrong layout: answer pending one, move only task-created files under cwd, "
    "or respawn from a folder holding them. Never set auto_approval_rules: they match only structured-argv "
    "approvals inside cwd, unreported by any engine; cut them by spawning omp or agy with auto_approve_once_prefixes.",
    "auto_approve_once_prefixes (omp and agy only): approve once, never session, a high-risk command matching "
    "a listed prefix (absolute path each). Never auto-approved: ; | & > <, backtick, $(, (, ), control chars. "
    "Max 20/session. Only the prefix counts: name program+subcommand, never a bare shell/interpreter "
    "(python.exe, cmd.exe /c, env); logs approval_auto_resolved.",
    "brief_markdown: for descriptions over a few lines; hub writes a temp file, starts with a one-line pointer, "
    "deletes it on close. Limit 200 000 chars.",
    "Concurrency: each engine caps live turns (one in flight/session); a model group caps turns per aggregator "
    "prefix. Over limit with queue on: status=queued + ticket (position, ahead, limits); wait same wait_url, no "
    "resend, starts by itself. Refused spawn (capacity_full/queue_full): capacity snapshot, retry after a turn "
    "ends. Answering/steering needs no slot.",
    "Live measurements (running game/device/service, worker's conditions): brief must make the worker read back "
    "every variable it set per recorded row, write those values in the row, and mark a readback mismatch invalid.",
    "delivered=true = sent, not accepted; native records are authoritative; intermediate text is not "
    "completion, wait for done.",
    "Optional routing_reason explains your choice; user_directive=explicit user preferences. With the routing "
    "critic on, every spawn with work is audited BEFORE it starts: WARNING/HIGH_RISK refuses it (error "
    "routing_audit_rejected: reason, recommendation, review_token; nothing started). Prefer following the "
    "recommendation (skip unnecessary review/companion, or reroute and respawn without review_token); to keep "
    "route, retry same spec + review_token + one-line routing_override_reason. spawn_subagents is "
    "all-or-nothing: one refusal starts none; drop/fix/override flagged specs and resubmit (passing specs "
    "cached 5 min). Critic timeout/error never blocks (routing_review unreviewed).",
)

SERVER_INSTRUCTIONS = (
    "Manage subagents. list_agent_profiles: profiles, models, thinking levels, routing guidance; "
    "spawn_subagent starts, send_to_subagent steers, resume_subagent resumes. Never blindly resend a "
    "failed/unconfirmed Codex submission: inspect it, clear an idle nonempty draft with "
    "send_to_subagent(text='', clear_input=true). Keep sent text short; long follow-ups: file under cwd + "
    "pointer (long text types slowly). get_subagent_final_response only when no HTTP result.\n"
    + "\n".join(f"- {rule}" for rule in ROUTING_RULES)
)

# Console descriptions stay localized. Only built-in descriptions use these English equivalents;
# user-authored profile descriptions and routing notes are passed through verbatim.
PROFILE_DESCRIPTIONS = {
    "omp": "Oh-My-Pi terminal agent; model and thinking level are selected at launch (--model / --thinking).",
    "kimi": "Kimi Code CLI; model uses -m and per-session thinking uses KIMI_MODEL_THINKING_EFFORT. The status bar still shows the global setting.",
    "agy": "Antigravity CLI; the Hub appends the selected thinking level to the model name.",
    "codex": "Codex CLI; model uses -m and thinking uses -c model_reasoning_effort.",
    "claude": "Claude Code CLI; model and thinking use --model / --effort. Runs in Claude's auto mode by default: its classifier approves or blocks each tool call.",
    "doubao": "Doubao CLI; model and effort use --model / --effort, and the working directory leads as -C <cwd>. High-risk work uses --permission-mode ask_risky.",
    "pwsh": "Interactive PowerShell 7 terminal.",
}
