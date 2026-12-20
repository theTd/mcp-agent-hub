"""English instructions authored by the Hub for parent agents."""
from pathlib import Path

# The waiter parents run as one background command (stdlib only, shipped in the portable payload).
HUB_WAIT_CLI = Path(__file__).resolve().parent / "tools" / "hub_wait.py"

CLEANUP_HINT = (
    "After collecting a result, close the session: collect_and_terminate(wait_handle) collects and closes every "
    "finished session in one call, terminate_subagent one. Completion leaves it open; close started sessions unless "
    "handed off or cancelled. Results stay readable and resumable."
)

WAIT_HANDLE_HINT = (
    "Waiting: spawn/send/resume/respond return wait_url at once, one URL per session/group, all turns, no "
    "cursor/session params; timeout GET = state=waiting (states: waiting/ask/undelivered/done/failed). Default "
    "with any background shell, even auto-backgrounding after 10 s (AGY): ONE background "
    f'command python "{HUB_WAIT_CLI}" <wait_url|wh_handle> [...] [--watch-absent path] '
    "[--watch-exists path] [--watch-cmd cmd]: 0 = JSON (ask/undelivered/done/failed/blocker_cleared); 3 = "
    "non-retryable 4xx (report, no retry), or 300 s budget out on 5xx/disconnect/unreachable/superseded; "
    "4 = stall_detected (no session progress for --stall-seconds, default 1800), 5 = hard_cap_reached "
    "(--hard-cap-seconds, default 10800). Re-waits internally; several handles wait concurrently (first "
    "settle prints other_wait_urls); --watch-* wakes with blocker_cleared + other_wait_urls; explicit "
    "--max-seconds N / --no-auto-rewait = legacy single window, exit 2 still waiting. Do not call "
    "wait_for_hub instead. Ask with tasks unfinished: prefer ONE-command respond-and-wait python "
    f'"{HUB_WAIT_CLI}" --respond-session <session_id> --request-id <request_id> --decision '
    "<approve|approve_session|deny> (or --option-index N, --answer TEXT, --custom-input TEXT); free text/several "
    'asks: --respond-file <json_file> ("-" stdin) / --respond-json <json> (object, list or {"responses":[...]}, '
    "max 50): submits in order, checks receipts, waits on the confirmed wait_url. respond_error (exit 3) = a call "
    "failed, no waiter started: read responses; never resend an ambiguous/unconfirmed entry. "
    "responded_multiple_handles (exit 0) = every answer landed across several handles: one waiter per wait_url in "
    "wait_urls, no resubmit. MCP respond_to_subagent(s) answer without waiting (fallback host: wait_for_hub "
    "after; or not continuing). Fallback only, no background shell/async tasks: wait_for_hub(wait_handle, "
    "timeout_seconds=50), shorter if capped, repeat on state=waiting. Restarts/429/502/503/504/disconnects/"
    'superseded: retried in-budget (500s: Retry-After); planned restart = state=waiting "hub_restarting": true; '
    "keep waiting, never respawn/resend. undelivered = messages the worker never read; it still runs: follow "
    "each recovery_hint, GET wait_url again; done lists them in undelivered_messages. Every ask lists ALL open "
    "requests in requests: answer all at once (respond_to_subagent+request_id, idempotent; respond_to_subagents "
    "for several), then re-wait while any task is unfinished. response_state=unconfirmed: GET wait_url; never "
    "inspect or resend. An answered request never returns: never make a waiter skip, filter or dedupe asks by "
    "request_id (that hides the next); a repeated answered ask is a hub fault: call get_subagent_status_and_trace "
    "and report it, never change or filter the waiter. done outcome=error (engine_errors too) = engine stopped: "
    "quota/auth need the user; rate_limit/network/server retry by message; request: smaller/changed request. "
    "Wait only on wait_url or wait_for_hub; /api/sessions polling never waits. "
    + CLEANUP_HINT
)

# Peeking at a worker's internals pulls its work back into the parent's context; the parent waits on
# the wait_url and judges deliverables. Diagnostic calls stay narrow and explicit.
INSPECTION_HINT = (
    "Never inspect a worker's internals: while it runs, don't call read_subagent_screen, "
    "get_subagent_status_and_trace, summarize_subagent_transcript or list_active_sessions to watch progress, "
    "check steps or see how it is doing, and never read raw session logs or transcript files; wait on wait_url "
    "only. After a normal done, use final_response and verify deliverables directly (git diff, output files, "
    "test results), never its trace, transcript, screen or logs. Call get_subagent_status_and_trace "
    "(summarize_subagent_transcript / read_subagent_screen only if still unclear; never raw transcript files) "
    "only for: stall_detected (waiter exit 4), failed or outcome=error with unclear cause, hub fault (an "
    "answered request_id reappears), undelivered idle-composer draft check (response_state=unconfirmed is not "
    "one: keep waiting, never inspect), or the user explicitly asks what a running worker is doing right now."
)

# list_active_sessions is intentionally compact for routine orchestration; request the legacy payload only
# when a diagnostic caller needs it.
SESSION_LIST_HINT = (
    "list_active_sessions: compact by default, view=\"full\" = legacy payload; spawned_by = spawning session "
    "id+title or outside parent; mine=true = only your spawns."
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
    "Approvals: approval_mode unset is the default and safe; ask is not safer. Codex (--approve-for-me) and "
    "Claude auto mode run a reviewer that presses what it proves and escalates only open items, judged L0-L4: "
    "L0 hard red lines/refusals, no principle may override; L1 evidence + approve-once option exist; L2 model "
    "review of a bounded subject; L3 a boundary a parent principle covers, still model-reviewed; L4 a "
    "deterministic auto press the filesystem proves. Escalations carry "
    "escalated_by_reviewer=true, gate_stage, escalation_reason, subject_summary, principle_required; other "
    "engines send their high-risk actions. ask only if you/user approve every high-risk action yourselves; "
    "bypass (no checks) only if the user asked or the task needs none; bypass_approvals (legacy: true=bypass, "
    "false=default) never combined with approval_mode (any value). Prefer Allow once to session. "
    "principle_required=true needs approval_principle: one sentence on scope/risk/why, via --approval-principle "
    "/ MCP argument / HTTP body; bare approve = error=principle_required, no key; deny needs none. Per-session "
    "standing guidance (deny = forbid, revokes conflicting permits): later same-family asks can clear the gate. "
    "GET /api/sessions/{id}/approval-principles, DELETE + principle_id withdraws, approval_principle_recorded "
    "per answer. No principle: reviewer keeps asking (safe default).",
    WAIT_HANDLE_HINT,
    INSPECTION_HINT,
    SESSION_LIST_HINT,
    "Layout: create the task's own worktree, scratch, logs, results under cwd before spawning; cwd-only "
    "sandbox/auto-accept makes outside work an approval (auto: reviewer; ask: yours). Only task-created files "
    "belong there: leave files it didn't create (sources, shared/others' data, credentials) in place; never "
    "widen cwd to a parent, home or drive root. Outside folders: extra_roots=[exact absolute "
    "folders] (claude/codex/omp/kimi/agy), read/write as cwd; list each folder, never its parent; drive roots, "
    "home, credential, system, hub-data refused. One outside file stays put: read it on approval, never copy or "
    "widen.",
    "Repeated outside-cwd approvals = wrong layout: answer the pending one, move only task-created files under cwd, or respawn from a folder holding them. Never set auto_approval_rules: they match only structured-argv approvals inside cwd, unreported by any engine; cut them by spawning omp or agy with auto_approve_once_prefixes.",
    "auto_approve_once_prefixes (omp and agy only): approve once, never session, a high-risk command matching "
    "a listed prefix (absolute path each). Never auto-approved: ; | & > <, backtick, $(, (, ), control chars. "
    "Max 20/session. Only the prefix counts: name a program+subcommand, never a bare shell or interpreter "
    "like python.exe, cmd.exe /c, env; logs approval_auto_resolved.",
    "brief_markdown: for descriptions over a few lines; hub writes a temp file, starts with a one-line pointer, "
    "deletes it on close. Limit 200 000 chars.",
    "Concurrency: each engine caps live turns (one in flight/session); a model group caps turns per aggregator "
    "prefix. Over the limit with queue on: status=queued + ticket (position, ahead, limits); wait on the same "
    "wait_url, no resend, starts by itself. Refused spawn (capacity_full/queue_full): capacity snapshot, retry "
    "after a turn ends. Answering/steering needs no slot.",
    "Live measurements (running game/device/service, worker's conditions): the brief must make the worker read "
    "back every variable it set per recorded row, write those values into the row, and mark a readback mismatch "
    "invalid.",
    "delivered=true = sent, not accepted; native records are authoritative; intermediate text is not "
    "completion, wait for done.",
    "Optional routing_reason explains your choice. user_directive relays explicit user preferences only. "
    "With the routing critic on, every spawn with work is audited BEFORE it starts. WARNING or HIGH_RISK "
    "refuses it (error routing_audit_rejected: reason, recommendation, review_token; nothing started). "
    "Prefer rerouting as recommended and spawning again without review_token; to keep the route, retry "
    "the exact same spec with review_token + a one-line routing_override_reason. spawn_subagents is all "
    "or nothing: one refusal starts none; fix or override the flagged specs and resubmit (passing specs "
    "are cached 5 min). A critic timeout or error never blocks (routing_review status unreviewed).",
)

SERVER_INSTRUCTIONS = (
    "Manage subagents. list_agent_profiles gives profiles, models, thinking levels, routing guidance; "
    "spawn_subagent starts, send_to_subagent steers, resume_subagent resumes. Never blindly resend a "
    "failed/unconfirmed Codex submission: inspect it, then clear an idle nonempty draft with "
    "send_to_subagent(text='', clear_input=true). Keep sent text short: long follow-ups go in a file under cwd "
    "with a pointer; long text types slowly. get_subagent_final_response only when an HTTP result is unavailable.\n"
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
