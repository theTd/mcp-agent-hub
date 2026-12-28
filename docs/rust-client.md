# Rust 客户端

`hub` 的命令行部分取代 `hub_wait.py`、`hub_mcp_cli.py`、`hub_graceful_restart.py` 和 `approval_replay.py`。它只是 HTTP 客户端，规则都在服务端，接口见 [rust-runtime.md](rust-runtime.md)。Rust 便携包只带新入口。旧脚本留在仓库及旧版回退包，直至阶段 5 满足移除条件。

给父 Agent 的说明是 `hub guide` 的输出，源文件为 [parent_guide.md](../terminal-core/hub_runtime/src/cli/parent_guide.md)。

## 连接

设置 `HUB_TOKEN`，再设置 `HUB_API_URL` 或传 `--hub http://127.0.0.1:PORT`。两者同时给出时必须是同一地址。只接受带端口的 `127.0.0.1` 地址，wait URL 必须属于同一地址，否则不发请求。令牌不能作为参数传入。`hub mcp` 在父级模式下遵守同样的规则；有桥凭据时拒绝 `--hub`，不会把桥令牌发到别处。

## 用法

```text
hub wait wh_a wh_b --watch-absent W:\locks\phone.lock
hub wait wh_a --respond-session SID --request-id RID --command-id C2 --decision approve
hub wait --command-id C3 --respond-file answers.json
hub receipt C3
hub screen SID
hub audit --replay --csv approvals.csv
hub restart --command-id R1
hub restart --command-id R2 --dry-run --replace D:\new\AgentHub.exe
hub mcp call fs read_file --arg path=README.md
```

`answers.json`，整批共用一个命令号：

```json
[{"session_id":"s1","request_id":"r1","decision":"approve"},
 {"session_id":"s2","request_id":"r2","decision":"deny","deny_reason":"只允许改 docs/"}]
```

**等待**　多个句柄和条件同时等，第一个有结果的结束命令，其余列在 `other_wait_urls`。连接断开、429、502、503、504、无效 JSON 和 `superseded` 会在 `--retry-seconds` 内退避重试，其他 4xx 立即失败。

**条件**　`--watch-absent`、`--watch-exists`、`--watch-cmd` 每 `--watch-poll-seconds`（10）检查一次。命令由 `cmd.exe` 执行，单次最多 30 秒，不继承 Hub 令牌。每次检查结束都会终止它启动的全部进程，因此不能用它启动后台程序。

**答复**　先提交，成功后才等待。批量中有一项失败时返回 `respond_error` 和逐项回执，不再等待，已成功的项不会撤回。结果不确定时返回 `unconfirmed`，只查回执，不重发。

每项用 `decision`、`option_index`、`answer` 或 `custom_input` 之一命名答复，多选时不发请求。`deny_reason` 只属于拒绝：只给 `deny_reason` 等同 `deny`；拒绝时 `custom_input` 可代替 `deny_reason`，两者同时出现时文本必须相同。可能由服务端选项决定的（如 `option_index` 是否指向拒绝项）交给服务端判断，本地规则与 `contract::Answer::choose` 一致。

**本会话批准**　请求的 `options` 列出 `approve_session` 时才可用，范围见 `details.session_scope`，目前只有 Codex 的部分请求提供。它在引擎的这个会话内有效，不是永久规则。

```text
hub wait wh_a --respond-session SID --request-id RID --command-id C4 --decision approve_session
```

是否可用由服务端按当前请求核对，CLI 只在明确写出时发送，不会改成 `approve` 重试。请求没有提供时为 400 `invalid`，已换成别的请求时为 409 `stale`，已答复时为 409 `already_resolved`，三种都没有批准任何内容，退出 3。`unconfirmed` 只查原命令号的回执。

**停滞**　按会话修订号和屏幕修订号判断，最多每 600 秒取样一次。排队中或读不到屏幕的会话不算停滞。

**审计**　只读，按会话归档列出每个审批的请求、答复、策略当时的意见、确认和缺失证据。省略会话号时导出全部已归档会话，含导入的旧记录。CSV 不覆盖已有文件。未认领的卡片在移交（`handoff`、`needs_takeover`）时若轮换了 `request_id`，`hub audit` 按事件里的 `previous_request_id` 把那张未决卡片的行（含请求时间、`tool`、`command` 与重放基线）承接到新号，不会移动已答复、已确认或别的卡片的行。

**重算**　`hub audit --replay` 在本机用生效的 Rust 策略重新判定归档中的请求，不读磁盘、不调用模型、不写 Hub。

- `replay_lane` 为 `auto`、`model`、`parent`、`deny_suggest` 或 `undetermined`。
- 当时的路径事实、会话根目录和设置没有记录，列在 `replay_missing`。结论依赖它们时为 `undetermined`，因此目前能确定的主要是红线拒绝和请求本身不完整。
- 固定假设写在 `replay.assumed`：开启评审、分层策略，没有规则、原则和已用预算。结果只说明策略本身，不等于当时应有的答复。
- 旧 Hub 的记录没有保存原始请求，一律为 `undetermined`。
- 服务库公开 `policy` 之前，此选项返回 `replay_unavailable`。

## 重启与替换

| 命令 | 作用 |
| --- | --- |
| `hub restart --command-id R` | 重启。桌面启动的 Hub 会顺便装上已下载的更新 |
| `… --no-auto-upgrade` | 只重启，不升级 |
| `… --staged` | 换成桌面已下载并校验的更新 |
| `… --replace EXE [--sha256 HEX]` | 换成本地磁盘上的程序，由本机用户在弹窗中确认 |
| `… --dry-run` | 只预览，可加 `--staged`、`--replace` 或 `--no-auto-upgrade` |

普通重启先读 `GET /health`：`desktop:true` 时交给桌面，否则由 `--supervised` 的 Hub 自行重启。其余选项只有桌面能做，桌面不可用时直接报 `desktop_unavailable`，不会改成普通重启。

命令只发送一次。之后断线、换版本或回滚，都只查同一命令号的回执。整条命令共用 `--timeout-seconds`（300），`--no-wait` 在受理后返回。

| 结果 | 退出码 |
| --- | --- |
| `previewed`、`restarted`、`replaced`，且没有丢失会话 | 0 |
| 超时，`restart_unverified` | 2 |
| `refused`、`failed`、`cancelled`、`rolled_back`、`unconfirmed`，或有会话未恢复（`sessions_lost`，列在 `lost`） | 3 |

`result.sessions` 为 `null` 表示 Hub 没有报告逐会话结果，此时退出 0 不代表会话都已恢复，请用 `hub sessions` 核对。事后用 `hub receipt R` 查询，失败和部分失败同样退出 3，完整回执在标准输出。

**MCP**　存在 `HUB_BRIDGE_URL` 和 `HUB_BRIDGE_TOKEN`，或给出 `--bridge FILE`（`{"hub_url":"…","token":"…"}`）时，访问本会话自己的 MCP 服务器。凭据只有一半时报错，不会改用父级令牌。都没有时访问父级 `/mcp`，用 `HUB_API_URL` 或 `--hub` 指定地址（二者冲突时拒绝），服务器名固定为 `agent-hub`。桥凭据与 `--hub` 同时给出时拒绝，不会组合使用。

## 退出码

| 码 | `wait` 与其他命令 | `hub mcp` |
| --- | --- | --- |
| 0 | 有结果。`failed`、`outcome:error` 也是 0，须看 `state` | 有应答，须看 `isError` |
| 1 | — | 失败 |
| 2 | 时间窗已过，或 `restart_unverified` | 用法错误，或作业仍在运行 |
| 3 | 错误、`respond_error`、`unconfirmed`、重启失败或部分失败 | — |
| 4 | `stall_detected` | — |
| 5 | `hard_cap_reached` | — |

结果是标准输出上的一行 JSON。错误在标准错误，`respond_error` 和 `unconfirmed` 的完整内容仍在标准输出。

## 从旧脚本迁移

| 旧 | 新 |
| --- | --- |
| `hub_wait.py URL…` | `hub wait URL…`，另需 `HUB_TOKEN` |
| 裸句柄默认端口 4444 | 必须给出地址 |
| `--no-auto-rewait`、`--auto-rewait` | 只用 `--max-seconds` 决定是否有时间窗 |
| `--slice-seconds`、`--liveness-interval`、`--poll-seconds`、`--sessions` | 取消，由客户端自行安排 |
| 批量答复每项一个命令号 | 整批一个 `--command-id`，成员号为 `ID.0`、`ID.1`… |
| 答复多个会话后返回 `responded_multiple_handles` | 直接同时等待这些句柄 |
| `hub_mcp_cli.py …` | `hub mcp …` |
| `hub_graceful_restart.py status` | `hub receipt ID`、`hub sessions` |
| `hub_graceful_restart.py restart [--no-auto-upgrade]` | `hub restart`，选项相同，另需 `--command-id` |
| `replace-exe EXE`、`replace-exe --staged` | `hub restart --replace EXE`、`hub restart --staged` |
| `--portable-root`、`--target-exe`、`--session-id`、`--no-continue`、`--resume-crashed` | 取消。目标由桌面决定，会话恢复由新 Hub 决定 |
| `approval_replay.py` | `hub audit --replay`。只用现行策略重算，不再对比旧策略 |

## 会话级 MCP 接口

`hub mcp` 向 `POST /api/bridge` 发送下列内容，凭据为 `Bearer HUB_BRIDGE_TOKEN`。未用到的字段省略：

```json
{"v":1,"action":"call","server":"fs","tool":"read_file","arguments":{"path":"README.md"},"timeoutMs":60000,"waitMs":30000}
```

| `action` | 字段 |
| --- | --- |
| `list` | — |
| `ping`、`tools` | `server` |
| `call` | `server`、`tool`、`arguments`、`waitMs`、`timeoutMs` |
| `batch` | `calls:[{server,tool,arguments,timeoutMs}]`、`waitMs` |
| `job` | `job`、`waitMs` |
| `cancel` | `job` |

应答含 `ok`。失败为 `{"ok":false,"error":{"kind","message"}}`。未完成为 `{"ok":true,"status":"running","job":"…"}`，之后用 `job` 取回。令牌只对应一个会话，服务端不得接受父级令牌。

## 测试

```text
python -I -B -X utf8 tools/rust_cli_smoke.py --hub PATH\hub.exe [用例…]
```

脚本用随机回环端口上的模拟端点驱动真实的 `hub.exe`，不需要 Hub、引擎或账号，数秒内完成。它只证明客户端行为，不证明服务端实现了这些接口。单元测试在 `src/cli/` 内，随 `cargo test -p hub_runtime --bin hub` 运行。
