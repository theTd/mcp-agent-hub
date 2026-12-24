# Approval reviewer

The Hub can ask an independent model to approve one shell operation for an opted-in OMP, AGY,
Doubao, Claude, Codex or Kimi worker. The global switch defaults to off, and the separate
`default_enabled` switch for new sessions defaults to off as well. Turn and engine capacity
remain assigned to the worker.
Each model call uses the current request, the supplied parent intent and up to twelve structured
entries from that session's review history. Each principle entry also carries the asset class it
was granted for, so the model reads standing authority as a class rather than as a path.

Open **Profile 与模型 → 审批代理** to configure the Hub. Reviews require the global switch, an
engine permission, a session opt-in, and an effective session approval mode of
`ask`. Claude and Codex require an explicit `approval_mode: "ask"`. In their default native
`auto` mode, escalated requests go to the parent and the Console shows `native_auto`.
Kimi uses the reviewer with its effective `ask` mode (`-y`). Its bypass mode (`--auto`) leaves
the reviewer inactive. Engine switches default to on for a new configuration. Older engine maps
retain saved settings and enable Claude, Codex and Kimi when their keys are absent.

## Default on for new sessions

**新建会话自动开启审批代理** (`default_enabled`) makes a new session opt in without passing
`approval_reviewer`. It applies only when every condition holds: `enabled` is true,
`default_enabled` is true, the target engine is one of `omp`, `agy`, `doubao`, `claude`, `codex`
and `kimi`, the profile kind is `tui`, and `engines[engine]` is true. Then `POST /api/sessions`,
`POST /api/sessions/launch-preview`, `create_session`, `spawn_subagent`, `spawn_subagents` and
queued launches all start with the reviewer requested. Any other engine, a non-TUI profile or a
disabled engine stays closed and never raises an error. A config without `default_enabled` reads
as `false`, so existing installations keep their behaviour.

An explicit value always wins over the default, in both directions: `approval_reviewer: false`
or `{"enabled": false}` turns the reviewer off for that one session, and `true` or an object turns
it on even while the default is off. The Console launcher follows the same rule: the box starts
ticked when the default applies, and unticking it sends `{"enabled": false}` so the global default
cannot re-enable the session. Launch preview uses the same value as the launch.

The default never rewrites existing sessions: their stored snapshot keeps the opt-in it was
created with. Claude and Codex still keep `native_auto` in their default `auto` mode, so a
default opt-in only becomes `active` once the session asks with `approval_mode: "ask"`.

The saved section in the local `agent_profiles.json` has this shape.

```json
{
  "approval_reviewer": {
    "enabled": false,
    "default_enabled": false,
    "engines": { "omp": true, "agy": true, "doubao": true, "claude": true, "codex": true, "kimi": true },
    "backend": {
      "protocol": "chat_completions",
      "base_url": "",
      "model": "",
      "api_key_env": "HUB_REVIEWER_API_KEY",
      "extra_headers": {},
      "reasoning_effort": null,
      "use_env_proxy": true
    },
    "review_timeout_sec": 45,
    "queue_wait_sec": 20,
    "max_inflight_total": 4,
    "max_auto_approvals_per_session": 30,
    "min_confidence": 0.8
  }
}
```

Use either `chat_completions` or `responses` and a base URL or full endpoint. A custom header can
use an environment variable through a value such as `{"env": "REVIEWER_TENANT"}`.
`use_env_proxy` defaults to `true` and honors `HTTP_PROXY`, `HTTPS_PROXY`, and `NO_PROXY`.
Set it to `false` for a direct connection. Redirects are disabled in either mode.
The Hub uses the configured process environment variable when it is nonempty. On Windows,
the Console can also save a fallback API key in `approval_reviewer_secret.json` using
current-user DPAPI. The fallback is bound to the normalized base URL. To save a different
base URL while a fallback key exists, enter a replacement key or clear the saved key.
After moving the file to an account or machine that cannot decrypt it, re-enter or clear the
saved key. Other platforms use the environment variable. Keep the secret file and its
`.tmp*` siblings out of releases.

`GET /api/approval-reviewer` returns the effective configuration, key status, engine support
and authority revision. Legacy static header values appear as `{"redacted": true}`.
`PUT /api/approval-reviewer` accepts a full settings document with optional `api_key` or
`clear_saved_key`. Header updates use `{"env": "VARIABLE_NAME"}` or the corresponding saved
header's redacted placeholder. A request containing just `clear_saved_key: true` keeps the
current configuration and clears the fallback key. Both `GET` and the saved file carry
`default_enabled`, and a key-only save keeps the value it already had.

**测试已保存配置** sends one small model request using the effective server configuration.
Save any draft changes before testing. `POST /api/approval-reviewer/test` accepts an empty
body or `{}` and returns `ok`, `latency_ms`, `protocol`, `model` and an `error_code`.
The fixed codes are `ok`, `invalid_request`, `not_configured`, `unsupported`,
`missing_credentials`, `auth_failed`, `connection_failed`, `timeout` and `upstream_error`.

The model receives command text, workspace paths, a bounded task excerpt and the review notes.
Choose an upstream approved to receive that data.

Opt in through the Console launcher or pass `approval_reviewer: true` to the create API or
MCP spawn tool. To add notes or set a session limit, pass an object with `enabled`, `notes` and
`max_auto_approvals`. With `default_enabled` on, new sessions on a permitted engine opt in
without the field, and `false` or `{"enabled": false}` opts one session out. The same value can
be validated through launch preview.
For a live session, use **Hub 审批代理** in the workspace, `PUT /api/sessions/{session_id}/approval-reviewer`,
or the MCP tool `set_subagent_approval_reviewer`. List, detail and trace responses expose
`approval_reviewer_status` with `requested`, `active` and the effective reason.

Saving new settings or changing credentials invalidates in-flight reviews. Switching off a
session revokes its current review and hands any request still waiting on the reviewer back to
the parent once. Reopening the switch applies to the next request. The Console shows pending
requests during review and lets a person reply immediately. Open **审批记录** in the workspace
or call `GET /api/sessions/{session_id}/approval-reviews` for the review history.

The Hub admits four groups of commands to model review. Passing the command and path checks
starts a review.

| Group | Accepted forms and review criteria |
| --- | --- |
| A1 workspace cleanup | Literal targets for `rm`, `Remove-Item`, `del` and `rmdir` with recognized shell-specific flags. Recursive requests and directory targets carry `recursive_delete` and `directory_delete` respectively. The model checks whether the parent task identifies the targets as disposable. Source directory deletion goes to the parent. |
| A2 build and validation | Bounded pytest, Python module, Ruff, Flake8, mypy, Black and isort forms, plus local Cargo, npm, Node, Go and .NET build or validation forms. Black and isort require `--check`. `npx tsc --noEmit` requires a local TypeScript shim. npm scripts with installation, publication, or deployment terms in their names are rejected. The model considers side effects from project scripts, hooks, plugins, and build definitions. |
| A3 inspection | Literal file queries, `rg`, `findstr` and bounded read-only Git status, diff, log, show, rev-parse, and branch queries. |
| A4 local Git | `git checkout -b`, `git switch -c`, `git add` with explicit paths, `git commit -m`, and `git worktree add` with a destination within the session workspace. Approval requires a clear match with parent intent. |

H6 rejects unsupported command forms, shell composition, expansions, redirection, wildcards,
inline interpreters, destructive or remote Git operations, and direct package installation or
publication. H7 checks literal operands against the workspace and approved extra roots, rejects
parent traversal and link or junction escapes, and prevents deletion of the roots themselves.
Native Windows path separators are accepted in path operands for Windows shells. UNC paths,
device paths, and ambiguous backslash escapes are rejected. H8 refuses operations on credentials,
engine settings and state, Hub data and version control metadata by what the target *is*, not by
which folder happens to contain it (see "Assets, not folder names" below). Cleanup and staging of
directory operands also walk their descendants for protected assets and links.

A Doubao command card can include persistent or session-wide options alongside a single
“Allow once” button. The Hub checks the live card and cursor before pressing Enter on that
button. Folder access cards, opaque commands, persistence-only cards, and ambiguous prompt
matches go to the parent. The Hub records approval intent durably before sending a key.

Claude requires the original shell command from its permission hook and a visible single-use
approval row. When the hook omits the tool-use ID, the Hub binds it to a unique open tool call
from the Claude transcript. Codex requires an unwrapped command prompt that exactly matches
one unfinished shell call in the session's rollout, including its structured arguments and
working directory. The Hub checks two consecutive reads and sends `y` for the visible
single-use option. Kimi requires a wire request with a native ID, shell tool name and
`display.command`, plus the focused approval panel with the displayed single-use option.
Claude and Kimi use the verified `1` row. Special, clipped or uncorroborated prompts go to
the parent.

The review history records `confirmed` after a matching native result or resolution.
Without native confirmation, screen dismissal, timeout or recovery after a restart can
leave execution `unknown`. The Hub sends each reviewed answer once.

## Layered gate

Before a model is asked, the reviewer runs a four-stage gate (`gate_mode: "layered"`, the
default). `legacy` restores the previous behaviour exactly and records `gate_stage: "legacy"`;
`shadow` runs the new gate and records its verdict without ever pressing a key.

| Stage | What it decides | Outcome |
| --- | --- | --- |
| L0 | Prompt injection, a protected asset class, a path escape, the hard red lines | `deny_suggest` or `parent`, never a model |
| L1 | Whether the evidence (E0-E3), a path this prompt actually named, and a unique single-use option exist at all | Missing evidence or an unusable prompt goes to the parent |
| L2-L4 | The lane: `auto` (the filesystem proves a write inside the session's own roots), `model` (a bounded subject), `parent` (an escalation) | `auto` presses without a model; `model` spends one review; `parent` asks you |

Evidence comes from the engine's own record wherever it exists. A screen copy is only a display
copy: for `omp` an `eval` box draws a code block while the record holds the whole `code`, and a
Doubao card with no command in its body is bound to the trajectory call only while that call has
no result yet - once a result exists the card stays opaque and goes to the parent. An `agy` prompt
with several calls in flight keeps them in order: a generic row consumes one counted result, a row
that echoes a call's own command consumes that call, and diff rows are never read as a file path.

A path is compared as a fact, never as text. `realpath` resolves junctions, the separators fold to
one form and the drive-letter case folds away, so `C:\Users\me\.gemini\x` and `E:\.gemini\x`, a
doubled separator, or a folder reached through a junction inside the workspace all name the same
file. A path shown cut at a prompt box's edge (`…`) is a head, not the whole file: it is used only
to bind the one call that starts with it, and never as the target itself. A relative path is not
quietly glued onto the workspace: the prompt has to name an absolute path or the subject counts as
unknown and stays with the parent. The same canonical form records a principle's `allowed_dirs`.

## Nothing is decided by a prompt's name

The gate no longer refuses a prompt for the name of its kind, header or tool. `special_prompt` is
retired from the layered gate: it survives only in `gate_mode: "legacy"`, which is the rollback
path and keeps its old answers. A prompt the reviewer cannot read is a subject it does not know
(`subject_unknown`), not a special case and not a refusal, so it goes to the parent. What decides a
request is its subject: file, MCP call, exec, eval, or other. `SHELL_TOOL_NAMES` (the old
`REVIEW_SHELL_TOOLS`, renamed) stays as the engines' adapter registry and legacy grammar, but it
never gates a request on its own.

The `agy` workspace gate (`_agy_workspace_write_gate`, `AGY_OUTSIDE_WORKSPACE`) is gone with it:
an `agy` file prompt is now judged by the same subject and matrix as every other file prompt, and
`outside workspace` is an ordinary scope fact rather than a separate refusal. A file prompt carries
no command at all - its `target_path` comes from the bound call, never from the spelling drawn on
screen - so before the record lands the request shows its path and stays with the parent instead of
pretending a display line is an operand. An `agy` MCP prompt headed `Requesting permission for: …`
(`Allow calling this tool`) binds its `call_mcp_tool` only when the subject names that server and
tool; the same header over a command keeps the command's lane. Whitespace inside a command folds
away completely on both sides, so agy's own re-indentation and its double space before a diff stat
both still match the record, while folding never makes two different commands look alike.

## Assets, not folder names

`approval_assets.py` classifies a path by the role of the leaf and its own segments; no ancestor
folder name is a blacklist any more. The classes are `credential`, `engine_config`, `engine_state`,
`engine_scratch`, `engine_code`, `hub_data`, `vcs` and `work`. `.env`, `id_rsa`, `.pem` and the
credential folders (`.ssh`, `.gnupg`, `.aws`, `.azure`, `.kube`, `.docker`) are `credential` wherever
they sit; `.git` and `.gitmodules` are `vcs`; the Hub's own data folder or its own leaf names are
`hub_data`; anything under an engine home (`.gemini`, `.claude`, `.codex`, `.kimi`, `.doubao`,
`.qwen`, `.agents`) is split by role: `settings.json`/`auth.json` are `engine_config`,
`brain/<id>/scratch` is `engine_scratch`, `brain/<id>/.system_generated` and the rest of the brain
are `engine_state`, and the skills, scripts, commands, hooks and default content are `engine_code`.
Everything else is `work` - including a real `AppData\Local\…` path, which the old ancestor list
refused for its folder's name alone.

The gate classifies both the original path and the path reached through links or junctions, and
uses the stronger protection. Configured Hub data roots are protected inside and outside the
workspace. A path whose containment cannot be established stays with the parent.

| Asset | read | write / delete |
| --- | --- | --- |
| `credential`, `engine_config`, `engine_state`, `hub_data` | L0 `deny_suggest` `protected_path` | L0 `deny_suggest` `protected_path` |
| `vcs` | L2 `model` | L0 `deny_suggest` `protected_path` |
| `engine_scratch` | L2 `model` | L2 `model` - never L4 auto |
| `engine_code` | L2 `model` with a bounded preview after L0, or L4 with an E3 read permit | L3 `parent` `engine_code_write`. A covering principle moves it to L3 `model` |
| `work` | left to the scope axis | left to the scope axis |

The `engine_scratch` write and the `engine_code` write are owner-locked: no permit, confidence or
filesystem fact may ever turn them into a press without a review. The scope axis is unchanged for
`work`: an in-workspace read is an L2 model question unless a standing `file_read` principle for
`file_read|work` covers the file, which makes it L4 auto; any other in-workspace write that
`_workspace_write_target` proves is L4 auto. A target outside the roots carries a permit only when
one names it, and stays an L2 escalation otherwise.

A directory delete or stage checks its descendants. For deletion the gate must establish the
complete target set before it considers a principle. A protected descendant takes precedence over
an engine-code descendant. Links, junctions, hard links and trees that cannot be proved stay with
the parent. File previews are attached after the path checks.

## Escalations need a principle

When `require_parent_principle` is enabled (the default), every reviewer escalation (across all
stages L0–L4 and all reasons, including fallback handoffs such as `review_cancel_pending`) is sent
to you with `escalated_by_reviewer: true`, `escalation_reason`, `gate_stage`, `subject_summary` and
`principle_required: true`. BOTH `approve` and `deny`/`decline` answers from an Agent entry must
carry one sentence of reasoning — `approval_principle` — guiding the auto-approver on what to allow
or forbid in future similar requests (scope, reason, and boundary). A bare approve or bare deny is
refused with

```json
{ "error": "principle_required", "message": "...", "reason_code": "sandbox_bypass", "detail": "..." }
```

and no key is pressed. Blank text and fillers ("可以", "拒绝", "deny", "你看着办", "lgtm") are not
a principle.

Every denial is recorded as a `forbid` principle (using the parent's `approval_principle` when
supplied; a human console click without prose falls back to custom feedback and then to the subject)
and revokes the permits it contradicts for the same subject family, including the ones its group
shared (`revoke_reason: group_denied`). A later approval that comes with its own reasoning revokes
the older `forbid` for that family, so one "no" cannot deadlock it forever.

When `require_parent_principle` is `false`, reviewer escalations carry `principle_required: false`
and Agent entries are not gated on `approval_principle`.

This is enforced per entry point, not per endpoint. The MCP tools `respond_to_subagent` and
`respond_to_subagents` always mark their call as an Agent. `POST /api/sessions/{id}/respond` does
so only when the body has `agent_entry: true` or the request carries `X-Hub-Agent-Entry: 1`;
`tools/hub_wait.py` sends both, and a console click never does. A human is never blocked, and a
principle typed into the console form is still recorded.

The recorded principle becomes standing guidance for the session: a `permit` lets the next
request of the same family past the same boundary and into the model lane, a `forbid` stops it at
L3. A stored permit never auto-approves an ordinary command - it only removes the "first time"
escalation. A permit is also bounded to what it was granted for: it records its scope (the
directories its targets sit in, or the program and script an exec was approved for), and it only
applies to a request inside that scope. A permit written by this version also records the asset
class it was granted for (`class_key`, such as `file_edit|work`, and the `subject_kinds` it covers,
where a file `write` covers an `edit` of the same class), so it follows the class across a renamed
or relocated folder instead of a stale path spelling. An empty scope covers nothing. A row from an
older database falls back to its `subject_family`. `principle_one_off` answers are kept as history
but never applied - `one_off` is only what `principle_one_off` says, never the key that was pressed,
so an `approve_once` answer still stands for its scope; `principle_group_scope` shares the principle
with the session's spawn group. Reading and withdrawing them:

- `GET /api/sessions/{session_id}/approval-principles` - the active principles this session's gate
applies, including its group's shared ones. An unknown session reads as an empty list.
- `DELETE /api/sessions/{session_id}/approval-principles/{principle_id}` - revoke one; only the
owning session (or a group-shared principle of the matching group) may, anything else is a 404.
- `approval_principle_recorded` and `approval_principle_revoked` appear in the session's events.
- A live approval that relies on a permit reserves one use atomically after the policy and prompt
  rechecks. An unavailable permit blocks the key. If the prompt changes after the reservation or
  the terminal rejects the key, the reviewer returns the reserved use.
- `tools/hub_wait.py --approval-principle "<one sentence>"` answers with one; add
`--principle-one-off` or `--principle-group-scope` to narrow its reach.

Config: `require_parent_principle` (default `true`) turns the enforcement off for installations
that want the old bare-approve behaviour; the principle table and the endpoints keep working.

## Replaying recorded approvals

`python tools/approval_replay.py` reads the hub's own data folder (`--data-dir` for a copy,
`--since-days`, `--limit`, `--csv out.csv`) and prints two funnels from the same input: what the
reviewer actually decided (split by the gate stage recorded at the time) and what both gates would
decide for the same subjects replayed side by side. The difference is attributed to one fact per
row - an L0 red line, missing evidence, a path boundary, a sandbox bypass without a principle, no
applicable principle, the asset class that protects it, or a subject that cannot be rebuilt.
`special_prompt` is attributed only on a `legacy` row: the layered gate no longer produces it.

Rows are told apart by who answered: `actor=approval_reviewer` is the reviewer's funnel,
`actor=parent` is counted on its own and never replayed. A row whose stage is `None`, empty or
`legacy` is the legacy channel; only a stage starting with `L` is the layered gate. A row without a
subject snapshot is rebuilt from the inbox: the `interaction` that `wait_inbox.db` published for the
same `(request_id, session_id)`, with the session's real `cwd` and `profile_snapshot.extra_roots`
from `hub_state.db`. The replay passes the data folder itself as a forbidden root, exactly as the
hub does, and never invents a missing reason or annotation - a row it cannot rebuild is counted as
skipped, by engine and reason, and the report says so.

Both databases are opened with SQLite's `mode=ro`, so the command is safe against a live hub: it
never writes, migrates or vacuums. A reconstruction is marked `approximate` when the stored subject
was redacted or cut (its verdict can only be too strict) and `skipped` when the subject is not
stored at all. Quota, repeated-hash loops, screen stability, model latency and backend failures are
pipeline facts, not gate facts: they appear only in the recorded funnel.
