# MCP Agent Hub

[![CI](https://github.com/theTd/mcp-agent-hub/actions/workflows/ci.yml/badge.svg)](https://github.com/theTd/mcp-agent-hub/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows%20x64-0078D4)
![Python (legacy and tests)](https://img.shields.io/badge/python-3.11%E2%80%933.14-3776AB)
![Rust](https://img.shields.io/badge/rust-MSVC%20toolchain-000000)
![Tauri](https://img.shields.io/badge/Tauri-2-FFC131)

## Rust runtime on this branch

The Windows x64 runtime runs the Hub, terminal service, MCP server, CLI, engine adapters, legacy importer, and desktop supervisor in Rust. Its [portable manifest](desktop/portable/payload.txt) embeds one program, `hub.exe`, plus the console and its resources. A clean machine needs WebView2 and zero Python/Node runtime. Each external engine still needs its own CLI and setup.

- [Build the runtime](docs/BUILDING.md) or [run the portable app](desktop/portable/README.zh-CN.md). Use a separate test directory and an unused loopback port.
- [Configure the service](docs/rust-runtime.md), [connect a parent agent](terminal-core/hub_runtime/src/cli/parent_guide.md) and [use the CLI](docs/rust-client.md).
- [Import a frozen copy of settings and history](docs/rust-import.md), [rehearse first-cutover rollback](docs/rust-rehearsal.md) and [check validation status](desktop/portable/VALIDATION.md).

Stage 5 legacy Python/PyO3 cleanup is complete on this branch (first-cutover rollback rehearsal remains pinned against the `01e4e76` Git baseline). Production cutover (Stage 6) is pending separate authorization.

## Architecture

MCP Agent Hub is a local, single-process **MCP server + web console + Windows desktop shell** that turns terminal AI coding agents into a controllable, observable, resumable worker pool. A parent agent connects over Streamable HTTP MCP, spawns workers by profile, and then waits on a long-poll URL; every worker runs in a real ConPTY terminal, so the hub can read the live TUI, answer approvals, steer a turn that is already running, and resume a session that has ended.

## Why Non-Headless?

Headless mode (`claude -p`, `codex exec`, one-shot prompts) throws away the parts of an agent session you need when work goes wrong. This hub keeps the interactive process and drives it:

- **See everything.** Watch the live TUI, or read a structured transcript of the same session — task, messages, tool calls with inputs and outputs, thinking, approvals, final answer.
- **Steer mid-turn.** Send a message into the running session instead of queueing a second job and losing the context of the first.
- **Answer what the engine asks.** Approval prompts, option lists and free-text questions reach the parent as structured requests and are answered in place, without restarting the session.
- **Resume afterwards.** Ended sessions keep their transcript and, where the engine has a revive recipe, can be resumed with their native conversation.
- **Reuse the native login.** Each CLI keeps its own credentials and session store; the hub does not proxy model traffic and holds no API keys for the engines.

```text
Parent MCP client (Codex / Claude / Doubao / any Streamable HTTP client)
  ├─ POST http://127.0.0.1:4444/mcp              19 MCP tools
  └─ GET  http://127.0.0.1:4444/api/wait/<id>    long-poll wait handle
                    │
                    ▼
hub.exe — Rust single binary (terminal-core/hub_runtime), 127.0.0.1:4444
  ├─ REST API /api/... · Web console / and /ui · static/ (xterm.js panes)
  ├─ Runtime & Engine Adapters (omp · kimi · agy · codex · claude · doubao · pwsh)
  │    ├─ SQLite store (WAL) ........... hub.db (sessions, events, wait handles, archive)
  │    ├─ Approval reviewer ............ L0–L4 gate + independent model
  │    └─ Per-session MCP bridge ....... hub.exe mcp --bridge (Doubao)
  ├─ conpty_session .................... ConPTY spawn, pipes, Job Objects, WS tickets
  └─ terminal_stream ................... VT parser, screen model, history ring
                    │
                    ▼
Real terminals: omp · kimi · agy · codex · claude · doubao · pwsh

Optional desktop shell (desktop/, Tauri 2): tray, native toasts, single instance,
Job Object lifecycle, splash/error recovery, standalone portable EXE mode.
```

One Rust `hub.exe` process serves the REST API, the console, the MCP endpoint, and the embedded terminal core, so there is no Python runtime, no message queue, and no second daemon to keep alive. Sessions, wait handles, receipts, and approval principles live in SQLite (WAL), so wait handles survive a hub restart.

## Supported Engines

| `agent_type` | CLI | Task delivery | Approval modes | Session MCP | Extra roots / compaction | Resume |
| --- | --- | --- | --- | --- | --- | --- |
| `omp` | OMP (Oh-My-Pi) | positional argv | `auto`¹, `ask`, `bypass`; approve-once prefixes | — | `--add-dir`; compaction in % or tokens | yes |
| `kimi` | Kimi Code | typed into the composer | `auto`¹, `ask`, `bypass` | — | `--add-dir`; — | yes |
| `agy` | Antigravity | `-i <task>` | `auto`¹, `ask`, `bypass`; approve-once prefixes | — | `--add-dir`; — | yes |
| `codex` | Codex CLI | positional argv | native `auto`, `ask`, `bypass` | native `mcp_servers`, `disabled_mcp_servers` (no full allow-list) | `--add-dir`; compaction in tokens | yes |
| `claude` | Claude Code | positional argv | native `auto`, `ask`, `bypass` | native `mcp_servers`, `disabled_mcp_servers`, `strict_mcp_config` | `--add-dir`; compaction in % | yes |
| `doubao` | Doubao CLI | typed into the composer | `auto`¹, `ask`, `bypass` | Per-session Hub bridge (`hub.exe mcp --bridge <bridge.json>`); `mcp_servers` + `strict_mcp_config`, no disable list | — | yes |
| `pwsh` | PowerShell 7 | typed into the shell | — | — | — | no |

¹ `auto` on these engines resolves to the hub-mediated `ask` mode: the engine has no native auto-approver, so risky actions come to the parent.

Notes:

- **Codex attaches to the daemon of its `CODEX_HOME`.** One `codex app-server daemon` serves every Codex window that resolves to the same `CODEX_HOME` (`~/.codex` by default), and the control socket lives under that home; the hub subscribes to it instead of starting a per-session app-server, so Codex threads are shared across the Codex windows of that home and stay resumable from an external TUI.
- **Doubao takes no native MCP flags.** Its TUI has no MCP argv, and it starts PowerShell through one shared background service, so per-session environment variables never reach a native MCP server. The hub starts a private per-session bridge with a single-session token (`bridge.json`), and the worker calls tools through `hub.exe mcp --bridge <bridge.json>`.
- **`auto_approve_once_prefixes` applies to `omp` and `agy` only.** The hub answers "approve once" — never "approve for the session" — when a high-risk command starts with a prefix that names the program's absolute path, and never for shell composition.
- **`pwsh` is an interactive shell, not an agent.** It has no agent completion, approval or resume semantics: the generic startup path types the supplied text into the terminal and presses Enter, but nothing reports a finished turn, no approval prompt is parsed, and an ended session cannot be resumed.
- **`extra_roots`** adds folders beyond `cwd` for read *and* write on `claude`, `codex`, `omp`, `kimi` and `agy`; drive roots, the user's home, credential folders, system folders and the hub's own data folder are refused.

## Quickstart

### Option A — Standalone Windows Portable EXE

Download `mcp-agent-hub-<version>-windows-x64-portable.exe` from GitHub Releases, or build it yourself with `pnpm build:portable` (see [Building](#building-desktop--portable-releases)). No repository checkout, no Python/Node runtime, and no administrator rights are required: the EXE embeds `hub.exe` and the static web console.

Microsoft Edge WebView2 Runtime must already be installed — the EXE does not carry it. `--portable-prepare-only` unpacks and verifies the embedded runtime without opening a window or starting a hub: it exits 0 on success, writes `portable\prepared.json`, and claims `portable\launch.json` only when no live instance owns that folder.

**Updates are automatic.** The portable shell reads the release feed (`latest.json`, every 360 minutes by default), downloads a newer build in the background, verifies its size and SHA-256 into `portable\updates\downloads`, and only then asks you once — tray entry, native toast and a console banner. The swap happens on the next **restart**: a cold launch (`--update-boot`) or `hub.exe restart` through the desktop update bridge apply it unattended while `auto_apply_on_restart` stays on, whereas the tray and Web Console upgrade actions each require OS-level native confirmation first. The shell stages the new EXE beside the target, records an attempt journal (`portable\updates\attempts\<restart_id>\journal.json`), boots the new build once against `ready.json`, and rolls back to `<exe>.bak` when it never becomes ready; a version that failed lands in `failed_versions` in `portable\updates\state.json` and is never applied again. See [docs/hub-restart.md](docs/hub-restart.md) and [docs/rust-client.md](docs/rust-client.md) for the journal phases, CLI receipts, and rollback rules.

### Option B — Build and Run from Source (Developer Mode)

Prerequisites: Windows x64 and a Rust MSVC toolchain (`cargo`).

```powershell
cargo build --release --locked --manifest-path terminal-core\Cargo.toml -p hub_runtime --bin hub
terminal-core\target\release\hub.exe serve
```

Then open the web console at <http://127.0.0.1:4444/>. See [docs/rust-runtime.md](docs/rust-runtime.md) for configuration options and [docs/rust-import.md](docs/rust-import.md) for importing data from an earlier Python Hub (`01e4e76`).

## Connecting an MCP Client & Parent Workflow

Register the hub as a Streamable HTTP MCP server. The exact wrapper key differs per client (`mcpServers`, `servers`, or a UI form); the transport and URL are the parts that matter:

```json
{
  "mcpServers": {
    "agent-hub": {
      "type": "http",
      "url": "http://127.0.0.1:4444/mcp"
    }
  }
}
```

The parent protocol is four steps:

1. **Discover.** Call `list_agent_profiles` and read `routing_guide_markdown`, each profile's `when_to_use`, and the `concurrency` brief. Use `discover_agent_models_and_thinking_levels` when you need the model and thinking-level catalog.
2. **Spawn.** Call `spawn_subagent(agent_type=..., task=..., leaf_worker=true)` — or `spawn_subagents(specs=[...])` for a group. Both return immediately with a `wait_handle` and a `wait_url`. `leaf_worker` is required on every spawn: `true` prepends a note telling the worker to do the job itself and never spawn subagents; `false` sends the task unchanged.
3. **Wait, and answer.** Run the built-in waiter as one background command (see [docs/rust-client.md](docs/rust-client.md) for all flags and exit codes):

   ```powershell
   hub.exe wait <wait_url>
   ```

   By default it re-waits internally in 600 s slices (`--slice-seconds`) and samples `GET /api/sessions?view=compact` between slices; a routine poll timeout never exits. It prints JSON and exits 0 on `ask`, `undelivered`, `done`, `failed`, `blocker_cleared` or `responded_multiple_handles`; 3 on a non-retryable HTTP error or an exhausted `--retry-seconds`; 4 with `stall_detected` after 1800 s (`--stall-seconds`) without progress; and 5 with `hard_cap_reached` after 10800 s (`--hard-cap-seconds`) total. Explicit `--max-seconds` (or `--no-auto-rewait`) keeps single-window mode, where exit 2 means still waiting. Pass several `wait_url` / `wh_...` handles to wait concurrently, or `--watch-absent` / `--watch-exists` / `--watch-cmd` to watch external blockers. Answer an `ask` with `hub.exe wait --respond-session <session_id> --request-id <request_id> --decision approve|approve_session|deny` (adding `--approval-principle "<one sentence>"` when `principle_required: true`), or with the MCP tools `respond_to_subagent` / `respond_to_subagents`. On a host with no background shell at all, `wait_for_hub(wait_handle, timeout_seconds=50)` is the fallback.
4. **Collect and close.** Call `collect_and_terminate(wait_handle)` to collect the final answers and close every finished session in one call, or `terminate_subagent(session_id)` for a single one. Completion alone leaves the session open; close what you started. A `final_response` longer than `max_chars` (default 3000) is atomically written in full to `<data_dir>/collected_finals/<session_id>.md`, returned with `full_path` and a head+tail preview so trailing conclusions survive (`truncated: true`, plus a hint to call `get_subagent_final_response`); if that write fails, the preview falls back to the first `max_chars`.

`leaf_worker=true` is advisory — nothing blocks a worker's hub tools. For Codex and Claude, also pass `disabled_mcp_servers=["agent-hub"]` to take those tools away.

### MCP Tools

| Group | Tool | Purpose |
| --- | --- | --- |
| Profiles | `list_agent_profiles` | Enabled profiles, routing guide and live concurrency; `view="full"` adds the engine catalog |
| Profiles | `discover_agent_models_and_thinking_levels` | The models and thinking levels each installed engine offers; `refresh=true` re-discovers the live catalogs instead of reading the cache |
| Spawn | `spawn_subagent` | Start one worker and return its wait handle at once |
| Spawn | `spawn_subagents` | Start a group and return one group wait handle (`all_settled` by default) |
| Spawn | `resume_subagent` | Resume a native conversation and return a new turn id plus its wait handle, reusing an existing one when the session has it |
| Spawn | `terminate_subagent` | Stop one worker; a mid-turn stop reports progress instead of an answer |
| Spawn | `collect_and_terminate` | Collect final answers and close sessions, by wait handle or by id list |
| Observe | `get_subagent_status_and_trace` | Compact status and pending-interaction snapshot, for diagnosis |
| Observe | `get_subagent_final_response` | Read the last answer without a wait handle |
| Observe | `list_active_sessions` | Live and queued sessions, each naming `spawned_by`; `mine=true` filters to yours |
| Observe | `list_archived_sessions` | Search the session archive |
| Observe | `read_subagent_screen` | Status, transcript summary and sanitized terminal output |
| Observe | `summarize_subagent_transcript` | Engine-aware summary of the session record |
| Steer | `send_to_subagent` | Deliver a message into a live session and return its wait handle; an ended resumable session is revived first |
| Steer | `respond_to_subagent` | Answer one request by `request_id`, or deliver ordinary feedback |
| Steer | `respond_to_subagents` | Answer up to 50 pending requests independently |
| Steer | `wait_for_hub` | Fallback long-poll inside an MCP call, for hosts with no background shell |
| Policy | `set_subagent_approval_rules` | Store bounded, session-scoped approve-once rules |
| Policy | `set_subagent_approval_reviewer` | Turn the model approval reviewer on or off for one live session |

User-facing CLI subcommands live in `hub.exe` itself (see [docs/rust-client.md](docs/rust-client.md)):

- `hub.exe wait` — parent waiter and responder described above (supports multiple wait handles and external blockers).
- `hub.exe mcp --bridge <bridge.json>` — drive a Doubao session's per-session MCP bridge (`ping`, `tools`, `call`, `batch`, `job`).
- `hub.exe restart` — `status` / `restart` / `replace-exe` for a portable deployment, in one JSON answer.
- `hub.exe import` — one-time import of settings and history from a frozen Python Hub (`01e4e76`) copy; see [docs/rust-import.md](docs/rust-import.md).

## Key Features

**Web console and desktop shell.** Tiled or single xterm.js panes alongside a structured transcript view that folds long entries, groups consecutive tool calls, and shows a context-window indicator with the compaction threshold marked on the ring. Approvals arrive as interactive cards with the same options the engine displayed. You also get a profile and routing-guide editor, model and model-group toggles, per-engine concurrency caps, and a searchable session archive. The Tauri shell adds a tray menu, native Windows toast notifications for waiting sessions, single-instance activation, Job Object lifecycle for the hub process, splash and error-recovery pages, a standalone portable EXE mode, and a portable self-updater: background check and download, native confirmation before the first swap, apply-on-restart through a known-good helper copy, and a verified rollback when the new build cannot boot.

**Approvals, optionally reviewed by a model.** Each session runs in `auto`, `ask` or `bypass` mode; `bypass` injects the engine's own full-bypass flag and is meant for disposable work. The optional approval reviewer is an independent model behind a layered gate: **L0** hard red lines (prompt injection, protected paths, path escapes) stop the reviewer from auto-approving and can only route the request to you, **L1** checks that the evidence and a single-use option exist at all, and **L2–L4** route the request to a deterministic auto-press, one bounded model review, or an escalation to you. L0 binds the reviewer, not you: it never blocks the parent or the console from answering that request themselves. An agent escalation — an ask entry carrying `principle_required: true` — is refused without a one-sentence `approval_principle` saying what you vouch for, which then becomes standing guidance for that session; a `deny` never needs one, and a console approval can proceed without one. This is **defense in depth, not a sandbox**: it narrows what reaches you, and it never replaces the engine's own permissions.

**Concurrency, queueing, auto-close and graceful restart.** Live turns are capped per engine and, on top of that, per model group (the aggregator prefix a model belongs to). A spawn that finds its bucket full is not silently refused: it becomes a queue ticket with an explicit "queued" status and its real session, turn and wait ids, so the handle settles once the launch really starts. Those tickets are recorded rows rather than a durable queue — a hub restart cancels every entry that never left the queue (`end_reason: hub_restarted`) and wakes its waiter, so nothing is quietly relaunched. Agent-started sessions are closed after 60 idle minutes (`subagent_idle_timeout_minutes`), timed from the end of a turn rather than from the last terminal output; running sessions, ones with an open approval or question, and console-started sessions are excluded, and a new turn resets the timer. `POST /api/hub/graceful-restart` is token-guarded: it snapshots the live sessions, atomically writes `resume_on_start.json`, stops the hub, and the next start revives every session whose engine has a revive recipe — skipping non-resumable engines such as `pwsh` — while existing wait handles keep working across the restart.

## Configuration

### Model accounts on Windows

In **Settings → 登录账号**, add a named Antigravity or Codex account. Choose **打开登录终端**
and complete sign-in in the official CLI on the Hub computer. Under **引擎与模型**, choose a
saved account next to a model, or leave **系统默认** to use the normal system login.
One Antigravity selection covers all effort levels of that model. The selection is captured
when a session is requested, including queued sessions. Resuming a session reuses its saved
selection. Existing sessions using the system default continue to follow that default.

* An extra account uses a private home under `~/.hub-accounts/<id>`. The official CLI owns
  its local login, token renewal and conversation history. Keep this directory private.
  Hub stores labels and bindings in `engine_accounts.json` under `HUB_DATA_DIR`.
  The settings API never returns tokens. The local status indicates a completed CLI login
  and the presence of its file. It does not check the remote session or quota.
* New launches and resumes copy the system CLI configuration, MCP configuration, and
  instruction files from an allowlist. Edit the originals. Changes to an account's local
  copies can be overwritten. Skills and selected rule directories link to the originals,
  so edits there affect all accounts. Workspace settings still come from the project.
  Third-party MCP servers may require separate authorization.
* Codex requires file-based CLI login and uses a separate `CODEX_HOME` and daemon per
  account. Before a new login, Hub checks for running and queued sessions and stops
  only that account's idle daemon to prevent reusing an old login. Antigravity uses an independent `USERPROFILE`, `--no-server` and
  `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=true`. Additional agy accounts automatically verify
  the installed runtime's isolated credential capability whenever the binary changes, and
  refuse incompatible runtimes without affecting the system account. Child tools that
  use Windows profile paths may require explicit settings. The Hub preserves common
  Cargo, rustup, npm and Go locations and expands home-relative MCP program paths.
* To pause an account, unbind its models first, then choose **停用**. The local files remain
  available for reactivation. Missing or disabled accounts block launch and resume.
  This feature does not provide an OS sandbox between processes running as the same user.

**Server (`hub.exe serve`)**

| Variable | Default | Meaning |
| --- | --- | --- |
| `HUB_PORT` | `4444` | Listen port; the bind address is always `127.0.0.1` |
| `HUB_DATA_DIR` | current directory / portable data dir | Where `hub.db`, briefs, logs and per-session run dirs live |
| `HUB_PROFILES_PATH` | `%APPDATA%\mcp-agent-hub\agent_profiles.json` | Profiles, routing guide and approval settings |
| `HUB_API_URL` | `http://127.0.0.1:<HUB_PORT>` | Base URL used in every `wait_url` the hub returns |
| `HUB_ALLOWED_HOSTS` | loopback names | Comma-separated extra `Host` names, for a reverse proxy; no `*` wildcard |
| `HUB_ALLOWED_ORIGINS` | same-origin pages | Comma-separated extra `Origin` values, for a reverse proxy; no `*` wildcard |
| `HUB_SHUTDOWN_TOKEN` | unset | Enables `POST /api/hub/shutdown` and `POST /api/hub/graceful-restart`; unset means 404 |

**Installed desktop shell**

| Variable | Meaning |
| --- | --- |
| `HUB_DESKTOP_HUB_EXE` | Path to the `hub.exe` binary the shell should run |
| `AGENT_HUB_PORT` | Port the shell asks the hub to use |

**Portable EXE**

`%APPDATA%\mcp-agent-hub-portable\config.json` accepts `port` plus the updater keys `auto_update` (`true`), `auto_download` (`true`), `auto_apply_on_restart` (`true`), `update_channel` (`"stable"`), `update_check_interval_minutes` (`360`, between 15 and 10080) and `update_feed_url` (`null`, otherwise an HTTPS `latest.json` URL of the canonical repository), for example `{"port": 4500, "auto_apply_on_restart": false}`. `desktop/portable/config.example.json` spells out those six updater defaults, and omitting any key uses its default. The hub listens on port `4444` unless `port` overrides it, and refuses to start with an error naming the current owner when that port is already occupied. The portable build keeps its own database, profiles and updater state under `%LOCALAPPDATA%\mcp-agent-hub-portable\portable\data` (`hub.db` and `agent_profiles.json`) and `%LOCALAPPDATA%\mcp-agent-hub-portable\portable\updates`.

**`agent_profiles.json`** — seeded on first run from a repository `agent_profiles.json` if one exists (that file is git-ignored), then owned by the console. A minimal annotated document (comments are for this README only):

```jsonc
{
  "global_routing_instructions": "Prefer the cheapest profile that fits the task.",
  "subagent_idle_timeout_minutes": 60,
  "concurrency": {
    "default": 6,                              // live turns per engine without its own cap
    "engines": { "claude": 4 },                 // per-engine cap
    "model_groups": { "claude": { "zenmux": 2 } }, // shared upstream channel, on top of the engine
    "max_queue": 200,
    "queue_timeout_sec": 0                      // 0 = a queued spawn waits indefinitely
  },
  "profiles": {
    "reviewer": {
      "id": "reviewer",
      "name": "Reviewer",
      "engine": "claude",
      "kind": "tui",
      "enabled": true,
      "when_to_use": "Read-only review of a diff."
      // Optional: default_model, default_thinking_level, command, args, env,
      // config_dir, startup_delay_sec, bypass_approvals, description.
    }
  }
}
```

`default_model` must be one of the models `list_agent_profiles` reports as enabled for that engine, and `default_thinking_level` one of that model's levels. A profile without them inherits the engine's discovered default.

## Building Desktop & Portable Releases

Prerequisites: Node.js 24 LTS, pnpm 10, a Rust MSVC toolchain, and Microsoft Edge WebView2 Runtime for running the shell.

**NSIS installer:**

```powershell
cd desktop
pnpm install --frozen-lockfile
pnpm build
```

**Standalone portable EXE:**

```powershell
cd desktop
pnpm install --frozen-lockfile
pnpm build:portable
```

`pnpm build:portable` compiles the Rust runtime (`hub.exe`, using `terminal-core/target`) and embeds it alongside the static web console into the portable EXE. Release linking defaults to one Cargo job; raise it on a strong machine:

```powershell
$env:CARGO_BUILD_JOBS = "16"
pnpm build:portable
```

Outputs land in `desktop/dist`: `mcp-agent-hub-<version>-windows-x64-portable.exe`, a `.sha256` sidecar, a `.privacy.json` report, and a `.zip` with the EXE, the Chinese notes and the example config. A privacy gate (`desktop/scripts/check-portable-privacy.mjs`) scans the source payload and then the built PE — build paths, user and machine names, credentials, and PE debug records — and refuses to publish when any check fails.

`VERSION` at the repository root is the single source of the SemVer version. `python tools/version_sync.py --check` proves every mirror agrees (`desktop/package.json`, `desktop/src-tauri/tauri.conf.json`, `desktop/src-tauri/Cargo.toml`, the three `terminal-core` crates `terminal_stream`, `conpty_session`, `hub_runtime`, and both `Cargo.lock` files); `--set 1.2.3` rewrites them together. A release is five files in `desktop/dist`: the four build outputs (`.exe`, `.exe.sha256`, `.exe.privacy.json`, `.zip`) plus `latest.json`. `python tools/portable_release.py manifest --dist desktop/dist --repo theTd/mcp-agent-hub` writes it (and probes `--print-build-info` against the version and hash), `validate` re-checks every field and hash, `check-tag --tag v1.2.3` refuses a tag that disagrees with `VERSION`, and `publish` uploads only after validating the downloaded assets.

Build on a normal interactive Windows desktop session. From an off-screen or headless session, `tauri-build`'s `build-script-build` can fail with `0xc0000142 (STATUS_DLL_INIT_FAILED)`: it statically links `shell32.dll` and `ole32.dll`, which cannot finish DLL initialization there. Use `WinSta0\Default` for release builds.

## Testing & CI

Rust workspace (`terminal_stream`, `conpty_session`, `hub_runtime`):

```powershell
cargo test --workspace --locked --manifest-path terminal-core/Cargo.toml
cargo test -p conpty_session --locked --manifest-path terminal-core/Cargo.toml --features test-hooks
cargo test -p terminal_stream --locked --manifest-path terminal-core/Cargo.toml
```

Desktop shell (set `HUB_DESKTOP_HUB_EXE` to a built `hub.exe` for the portable feature suite):

```powershell
cargo test --locked --manifest-path desktop/src-tauri/Cargo.toml
cargo test --locked --manifest-path desktop/src-tauri/Cargo.toml --features portable
```

Repository scripts & console tests:

```powershell
python tools/version_sync.py --check
python -m unittest discover -s . -t . -p "test_*.py" -v
node --test desktop/scripts/test-portable-privacy.mjs
node --test desktop/scripts/test-console-update.mjs
node desktop/scripts/check-portable-privacy.mjs
```

Two GitHub Actions workflows run this, both on Node.js 24 LTS and pinned to `checkout@v5`, `setup-node@v5`, `setup-python@v6`, `upload-artifact@v6` and `download-artifact@v7`. `.github/workflows/ci.yml` runs static checks (JavaScript/ESM syntax, privacy-gate unit tests, `version_sync.py --check`, root unittests, `test-console-update.mjs`, tracked JSON/YAML, and the portable payload manifest), `terminal_stream` on Linux, the Windows Rust workspace tests + `hub.exe` release build + portable privacy gate, and the desktop shell tests with and without the `portable` feature. `.github/workflows/release-portable.yml` builds the portable EXE on Windows, validates `VERSION` and privacy, writes `latest.json`, uploads artifacts, and publishes GitHub Releases on matching `v*` tags.

## Security & Trust Model

- **Loopback bind.** The server binds `127.0.0.1` only. On FastAPI's HTTP routes a `Host`/`Origin` guard rejects DNS-rebinding and cross-site requests; `HUB_ALLOWED_HOSTS` and `HUB_ALLOWED_ORIGINS` widen that for a reverse proxy and accept no `*` wildcard. The terminal WebSocket is served by a separate Rust listener on an ephemeral loopback port, which never trusts a browser header: it requires a session-bound, single-use ticket with a 30-second TTL, minted over the guarded HTTP routes.
- **No authentication on `/mcp`.** Any local process that can reach `127.0.0.1:<port>` can spawn, steer and terminate sessions. The `X-Agent-Hub-Caller-Token` header is attribution — it feeds `spawned_by` and `mine=true` — not access control.
- **Workers run as you.** Spawned agents inherit your account, your credentials and your CLI sessions. The hub provides no sandbox; each engine's own permission mode is what constrains it.
- **Stop, restart and update need a token.** `POST /api/hub/shutdown`, `POST /api/hub/graceful-restart` and `POST /api/hub/desktop-update/cli` require `x-hub-shutdown-token` and answer 404 when `HUB_SHUTDOWN_TOKEN` is unset, 403 when it is wrong. The CLI queue also refuses any request carrying an `Origin` header, so a page can read `GET /api/hub/desktop-update` but can never start a swap itself; the console's own update buttons (`POST /api/hub/desktop-update/request`) are same-origin and rate limited, and `GET /api/hub/desktop-update/restart-preview` needs the token too. The token is read once at start and removed from the environment, so no spawned agent inherits it.
- **The approval reviewer is defense in depth.** It is an extra check in front of the parent's attention, not a hard security boundary, and it is off by default.

## Known Limitations

- **Windows only.** ConPTY, Win32 Job Objects, DPAPI, WebView2 and `pwsh.exe` are Windows-specific; only the `terminal_stream` crate is platform-independent.
- **Parsing is coupled to TUI layouts.** Approval and prompt detection read the engines' terminal output, so an upstream CLI redesign can break detection until the parsers are updated.
- **Every engine must be installed and authenticated separately.** The hub never holds engine credentials.
- **Codex shares one daemon per `CODEX_HOME`.** Codex threads are visible to every Codex window that resolves to the same `CODEX_HOME` (`~/.codex` by default); a different home gets its own daemon and its own threads.
- **Portable EXE needs WebView2.** Microsoft Edge WebView2 Runtime must already be installed; no Python or Node runtime is needed.

## Documentation

| Document | Language | Contents |
| --- | --- | --- |
| [docs/BUILDING.md](docs/BUILDING.md) | [ZH] | Desktop and portable build prerequisites, outputs, session caveat |
| [docs/rust-runtime.md](docs/rust-runtime.md) | [ZH] | Rust Hub configuration, storage, engines, and runtime contract |
| [docs/rust-client.md](docs/rust-client.md) | [ZH] | `hub.exe` CLI (`serve`, `wait`, `mcp`, `restart`, `import`) |
| [docs/rust-import.md](docs/rust-import.md) | [ZH] | Importing settings and history from a frozen Python Hub copy |
| [docs/rust-rehearsal.md](docs/rust-rehearsal.md) | [ZH] | First-cutover failure rehearsal and rollback procedure |
| [desktop/portable/VALIDATION.md](desktop/portable/VALIDATION.md) | [EN/ZH] | Portable candidate build digests and Stage 1–5 verification record |
| [docs/hub-restart.md](docs/hub-restart.md) | [ZH] | Graceful restart, `resume_on_start.json`, wait-handle continuity, the v2 updater transaction and its rollback |
| [docs/approval-reviewer.md](docs/approval-reviewer.md) | [EN] | Reviewer configuration, the L0–L4 gate, principles, evidence sources |
| [docs/rust-terminal-core.md](docs/rust-terminal-core.md) | [EN] | Terminal core design, contracts, tickets, fixtures and corpus |
| [docs/subagent-cleanup.md](docs/subagent-cleanup.md) | [ZH] | Idle auto-close and session cleanup rules |
| [docs/transcript-view.md](docs/transcript-view.md) | [ZH] | Structured transcript view, context indicator, transcript API |
| [desktop/portable/README.zh-CN.md](desktop/portable/README.zh-CN.md) | [ZH] | Portable EXE: config, data locations, troubleshooting |

## License

Licensed under the [MIT License](LICENSE).

`xterm.js` and `@xterm/addon-fit` are vendored under `static/vendor/`, each with its MIT license file (`xterm-LICENSE.txt`, `addon-fit-LICENSE.txt`).
