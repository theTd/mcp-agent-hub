# Agent Hub for parent agents

Run `hub` from a shell with `HUB_API_URL` and `HUB_TOKEN` set. Never put the token in a command, URL, brief or file, and never hand it to a worker.

## Wait

Spawning, sending, resuming and answering return `wait_handle` and `wait_url` at once. Wait with ONE background command:

    hub wait <wait_url|handle> [more handles] [--watch-absent PATH] [--watch-exists PATH] [--watch-cmd CMD]

It waits again by itself, also through a Hub restart. The first result ends it, and `other_wait_urls` lists what is still open: start a new wait on those. Do not poll sessions, and do not wrap it in a loop.

| Exit | Meaning | Next |
| --- | --- | --- |
| 0 | `ask`, `undelivered`, `done`, `failed` or `blocker_cleared` on stdout | Act on `state`. `failed` and `outcome: error` also exit 0 |
| 2 | `--max-seconds` is over, still waiting | Wait again |
| 3 | Refused, unreachable for `--retry-seconds` (300), `respond_error` or `unconfirmed` | Read stderr, and stdout if present. Do not repeat the command blindly |
| 4 | `stall_detected`: no progress for `--stall-seconds` (1800) | Inspect that worker once: `hub screen SID` |
| 5 | `hard_cap_reached` after `--hard-cap-seconds` (10800) | Decide whether to go on |

If the Hub came back on another port, use the handle, not the old URL.

An `undelivered` wake reports messages that did not reach the worker. Inspect each `message_id` with `hub receipt ID` and keep waiting on the original handle. A paused dispatch stays queued. A session marked `needs_takeover` requires the desktop owner to hand it off before anyone can answer.

On `review_pending`, retry the identical dispatch with the same ID later. The receipt may be absent during review. A `routing_audit_rejected` receipt is final (both `WARNING` and `HIGH_RISK` rejections can be overridden). If an override is justified, use a new ID and keep each task unchanged except for the one-use `review_token` from `rejected_specs` and a specific `routing_override_reason` on rejected tasks. Only the first rejection includes these tokens. Never log them or put them in a brief.

## Answer

An `ask` lists every open request. Answer them all, then the same command keeps waiting:

    hub wait <wait_url> --respond-session SID --request-id RID --command-id ID --decision approve

- `--decision` is `approve` (this request only), `deny` or `approve_session`. Questions take `--option-index N` (from 1) or `--answer TEXT`. Name the answer with one of them; a `--deny-reason` alone is also a denial.
- `approve_session` lets the engine run the same thing again without asking, until its session ends. Use it only when this request lists it in `options` and you accept the whole scope in `details.session_scope`. Otherwise use `approve`. If it is refused, nothing was approved: read the request again and decide anew.
- Every denial needs a concrete `--deny-reason`. On a denial `--custom-input` may stand in for it; if both are given they must say the same thing. The reason is recorded, and reaches the worker where its engine takes one.
- With `principle_required: true`, both approval and denial need `--approval-principle`, one sentence on what is allowed or forbidden and why.
- `incomplete_command: true` can only be denied.
- Several answers: `--respond-file FILE` (`-` is stdin) or `--respond-json JSON`, an object, a list or `{"responses": [...]}`, at most 50, with one `--command-id` for the batch. Each entry has `session_id`, `request_id` and the fields above in snake_case.

`command_id` is yours: a new ID for each new command, the same ID only for an identical one. On `unconfirmed`, run `hub receipt ID`. Never send the answer again under a new ID. Check each batch result separately. An archive with unresolved delivery cannot be resumed or deleted. Check the native evidence before deciding whether fresh work is safe.

## Look and finish

- While a worker runs, only wait. Do not read its screen, transcript or log files. Inspect it after exit 4, or when an error has no clear cause.
- `done` carries `final_response`. Judge the deliverables, then close the worker with `collect_and_terminate`. Results stay readable: `hub archive SID`.
- Idle settled workers auto-close after the configured idle timeout (default 60m); close finished workers promptly instead of waiting for auto-close.
- Commands from a shell: `hub command` reads one JSON object from stdin. MCP tools from a shell: `hub mcp tools agent-hub`, `hub mcp call agent-hub TOOL --file args.json`.
