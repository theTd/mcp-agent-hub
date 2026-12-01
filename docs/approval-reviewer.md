# Approval reviewer

The Hub can ask an independent model to approve one shell operation for an opted-in OMP, AGY,
Doubao, Claude, Codex or Kimi worker. The global switch defaults to off, and the separate
`default_enabled` switch for new sessions defaults to off as well. Turn and engine capacity
remain assigned to the worker.
Each model call uses the current request, the supplied parent intent and up to eight structured
entries from that session's review history.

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
device paths, and ambiguous backslash escapes are rejected. H8 protects `.git`, credentials,
engine settings, and Hub data. Cleanup and staging of directory operands also check their
descendants for protected entries and links.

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
