# Hub 重启与会话恢复

Hub 停止时仍在运行的会话会被中断。优雅重启把「停 Hub → 拉起新 Hub → 恢复会话」做成一个动作，并保证主 Agent 的等待不会被这次重启判成失败。

## 入口

- **托盘菜单**（桌面版）：有暂存更新时菜单项是「优雅重启并升级到 v{版本}…」，否则是「优雅重启 Hub（保留会话）」。桌面壳识别计划内重启，不弹错误页，自动拉起新 Hub。
- **`tools/hub_graceful_restart.py`**（便携版自带，标准库，Python 3.8+）：`status`、`restart`、`replace-exe` 三个子命令，输出一个 JSON。
- **HTTP**：`POST /api/hub/graceful-restart` 与 `GET /api/hub/restart-status`。
- **桌面更新桥**（v2 桌面壳）：`GET /api/hub/desktop-update`、`POST /api/hub/desktop-update/request`（控制台按钮）、`GET /api/hub/desktop-update/restart-preview` 和 `POST /api/hub/desktop-update/cli`（CLI 队列）。有桥时 CLI 优先走它，由桌面壳自己完成换 EXE 的事务（见下文「桌面更新桥」）。

重启接口与停止接口一样校验 `x-hub-shutdown-token`：没启用 token 返回 404，token 无效 403。**不提供无鉴权的重启入口**。Web 控制台的「重启并升级…」只发 `POST /api/hub/desktop-update/request`（`action: "prompt"`）；真正动手前，桌面壳会以 token 调 `GET /api/hub/desktop-update/restart-preview` 取存活会话数放进确认框，确认后把 `expected_live_session_count` 一起提交，数量对不上就 409、什么都不停。

## 重启做了什么

`POST /api/hub/graceful-restart` 的请求体（字段都可选）：

```json
{
  "mode": "hub",
  "restart_id": "可选 uuid，省略时服务端生成",
  "continue_unfinished_turns": true,
  "resume_crashed": false,
  "session_ids": ["可选显式列表"],
  "continue_session_ids": ["可选显式列表"],
  "continue_text": "可选覆盖文案",
  "expected_live_session_count": 3
}
```

`mode` 只能是 `hub`（默认）或 `replace-exe`，其他值 400。Hub 已经在关闭/重启中时返回 `409 {"detail": "Hub 已在关闭或重启中"}`。

`expected_live_session_count` 是可选的乐观校验（非负整数）：传了就必须与快照时的存活会话数一致，否则返回 `409 {"code": "live_session_count_changed", "expected_live_session_count": 3, "actual_live_session_count": 4}`，而且**什么都不写、不停止**。桌面壳先用 `/restart-preview` 把人数放进确认框给人看，确认后带上这个数字提交，避免顺手重启了用户没看到的会话；不传的调用方保持原有行为。

应答是 **202**，且在应答发出之前已经完成快照和落盘：

1. 同步快照当前存活会话（`{sid: {"engine": …, "status": …}}`，状态是它真实的 `running` / `completed` / `waiting_parent`，不是一律 `interrupted`）；
2. 原子写入 `<data_dir>/resume_on_start.json`（临时文件 + `os.replace`）；
3. 标记这次停止是计划内重启；
4. 后台任务执行优雅关停（和 Ctrl+C 同一条路径），先归档、唤醒长轮询，再结束 HTTP/MCP。

```json
{
  "ok": true, "restart_id": "…", "mode": "hub",
  "pid": 12345, "port": 4444, "started_at": "…",
  "sessions": {"codex-…": {"engine": "codex", "status": "running"}},
  "session_count": 1
}
```

旧的 `POST /api/hub/shutdown` 保持最终停止的语义；带 JSON body 且 `for_restart` 为 `true` 时，走与上面完全相同的准备路径（200，同样的 payload）。不带这个字段的请求（包括空 body）与以前一样是最终停止。

## 会话怎么恢复

下次启动时 Hub 取走 `resume_on_start.json`（改名为 `resume_on_start.taken.json`，只用一次），等端口打开后逐个恢复：

- **默认只恢复发起重启时存活的会话**。历史 `crashed` 会话不会因为一次重启被拉起来（`live_only_opt_in_crashed`）：只有显式列在 `session_ids` 里，或传 `resume_crashed: true`（扫描库里的 `crashed` 行），才会尝试恢复，并且仍要求引擎有恢复配方。
- 更早一次启动已归档为「已中断」、之后没人恢复过的会话，被列名时也会恢复。
- 停止时回合没做完的终端类 Agent（状态 `starting` / `running` / `waiting_parent`）恢复后收到一条继续消息；空闲的（`completed`）不带消息。消息内容可用 `continue_text` 覆盖，`continue_unfinished_turns: false` 则一律不发。
- 引擎不支持自动恢复（`pwsh`、`generic`）的会话记为一个 **skip**，不算失败。
- 恢复期间，除 `/health`、`/api/hub/info`、`/api/hub/shutdown`、`/api/hub/graceful-restart`、`/api/hub/restart-status` 以外的请求先等最多 30 秒；`/api/wait/` 长轮询改为返回 503 + `Retry-After` 让调用方重试。
- 每个会话的结果写进 `<data_dir>/resume_on_start.result.json`（`ok`、`continued`、`status_at_stop`，失败有 `error`）。

### 等待句柄跨重启有效

`wait_handle` 在重启前后始终有效：

- 计划内重启不会把等待结算成失败：Hub 启动时修掉 inbox 里残留的 `hub_shutdown` 事件，句柄保持有效，恢复后的会话照常往里报告。
- 恢复失败的会话会主动发一个 `restart_resume_failed` 错误事件，父 Agent 立刻被唤醒，而不是一直等一个永远不会回报的 worker。
- `tools/hub_wait.py` 对 503/`superseded` 等重启期应答本来就会重试，所以父 Agent 的等待命令不需要重跑。

## 状态：`GET /api/hub/restart-status`

只读，不需要 token，**不含任何密钥**；豁免关停 gate 与恢复 gate，Hub 正在停止或恢复时也答得出来。

```json
{
  "ok": true,
  "phase": "idle | stopping | resuming | ready | failed",
  "restart_id": "…", "mode": "hub", "requested_at": 1795470000.0,
  "started_at": "…", "port": 4444, "pid": 12345,
  "target_count": 3, "resumed_count": 3, "skipped_count": 0, "failed_count": 0,
  "result": null
}
```

- `idle`：冷启动，没有 `resume_on_start.json`（即使磁盘上留着上一次的 result 文件也仍是 `idle`）。
- `stopping`：重启请求已被接受，Hub 正在停。
- `resuming`：新 Hub 正在执行恢复，四个计数实时更新。
- `ready`：全部目标都有答案且没有失败（skip 可以大于 0）。
- `failed`：有会话恢复失败，或这一趟恢复没跑完。`result.sessions` 列出每个会话的明细。

## `tools/hub_graceful_restart.py`

便携版 payload 自带，纯标准库，绕过系统代理，只输出一个 UTF-8 JSON。退出码：`0` 正常（skip 不算失败），`2` 重启完成但有会话没恢复，`1` 拒绝或失败。

### `status`

```powershell
python tools\hub_graceful_restart.py status [--portable-root PATH] [--port N]
```

只读，什么都不改。输出 `launch.json`（**脱敏：只报 `shutdown_token_set`，绝不打印 token**）、`/api/hub/info`、`/health`、`/api/hub/restart-status`、`/api/sessions`（会话总数与活跃列表）、仍然有效的 `restart_plan.json`，最近一次 `resume_on_start.result.json` / `restart_plan.result.json`，以及 `desktop_update`——`GET /api/hub/desktop-update` 的摘要（`available` 加桥报的字段：`supported`、`activity`、`current_version`、`available_version`、`staged_version`、`stage_id`、`auto_apply_eligible`、`checked_at`、`error_code` 等）；没有桥时是 `{"available": false}`。

### `restart`

```powershell
python tools\hub_graceful_restart.py restart [--no-continue] [--resume-crashed] `
    [--session-id SID] [--timeout-seconds 300] [--no-wait] [--no-auto-upgrade]
```

1. 读 `<portable_root>/launch.json`（`port`、`pid`、`creation_time`、`app_pid`、`app_creation_time`、`data_dir`、`shutdown_token`）；
2. 发现未过期的 `restart_plan.json` 就拒绝，先不动任何东西；
3. `GET /api/hub/desktop-update` 决定走哪条路：只有 404 或 `supported: false` 才算「没有桥」；连不上、读超时、5xx、或 200 但不是桥的 JSON 都直接退出 1——探测没有答案不等于没有桥，**绝不因此回退旧路径、也绝不停止 Hub**；
   - `supported: true`：交给桌面更新桥。`restart_plan.json` 由壳写（CLI 不写），把 `operation="restart"` 排进 `POST /api/hub/desktop-update/cli`；有已暂存且 `auto_apply_eligible` 的更新就带 `candidate`，壳先升级再重启；`--no-auto-upgrade` 强制 `candidate: null`，只做普通重启。之后按回执和日志等待结果。
   - 没有桥，或**第一次** POST `/cli` 就返回 404：走旧路径。写 `<portable_root>/restart_plan.json`（`mode="hub"`，有效期 600 秒），桌面壳 `watch()` 据此知道这是计划内重启；再 `POST /api/hub/graceful-restart`（带 token），请求失败就删掉刚写的 plan 并返回 1。注意：如果第一次 POST 是超时、重试时才 404，说明命令可能已经排进旧壳的队列，这时 CLI 报错让你去 `status` 核对，不会盲目再发一次重启。
4. 不传 `--no-wait` 时等到结果：走桥的按回执与 attempt 日志（见下文「CLI 的回执与等待」），旧路径等旧 Hub 退出、新 Hub 起来（`started_at` 变了），再轮询 `/api/hub/restart-status` 到 `ready`/`failed`（默认超时 300 秒）。旧路径完成后删掉自己写的 plan。

两条路的输出都有 `route`（`desktop-update-cli` / `legacy`）、`auto_upgraded`、`from_version`、`to_version`、`rolled_back` 与 `restart_id`。

### `replace-exe`

```powershell
python tools\hub_graceful_restart.py replace-exe <new_exe> [--target-exe PATH] `
    [--sha256 HEX] [--portable-root PATH] [--no-continue] [--resume-crashed] `
    [--session-id SID] [--timeout-seconds 600] [--dry-run] [--staged]
```

`<new_exe>` 也可以写成 `--new-exe PATH`。`--staged` 与本地 EXE 二选一。

**预检全部在停止任何东西之前完成，任何一项失败都立即退出、绝不停止旧 Hub：**

1. 新 EXE 必须存在；算 SHA-256，与 `--sha256` 比对，没传就找 `<new_exe>.sha256` 自动对账；
2. 运行 `<new_exe> --print-build-info`，必须是 `portable: true` 且输出的 `exe_sha256` 与文件一致（`--skip-build-probe` 仅测试用）；
3. 要替换的 EXE 默认按 `app_pid` 用 `QueryFullProcessImageNameW` 查真实路径（可用 `--target-exe` 覆盖）；拒绝新旧同一个文件，拒绝 `desktop\dist\` 里的构建产物；
4. 没有未过期的 `restart_plan.json`；
5. `--dry-run`（旧路径）只打印通过预检的计划并退出 0，不写文件、不碰进程；走桥时 `--dry-run` 由壳校验，会临时暂存/复核文件并写回执，但不换文件、不停 Hub。

**有桌面更新桥时**（`GET /api/hub/desktop-update` 的 `supported: true`）：预检照旧在本地跑完，然后只把 `operation="replace-exe"` 排进 `/cli`，文件由桌面壳暂存、校验、替换和回滚——CLI 不做 `ReplaceFileW`，也不写 `restart_plan.json`。`--target-exe` 在 v2 里指向正在运行的那份 EXE（壳按它定位目标）；不传就按 `app_pid` 查。`--dry-run` 让壳只走一遍校验（回执 `phase: "dry_run_ok"` 即退出 0），但校验本身仍可能**临时暂存并复核文件、写一条 CLI 回执**——它不是「什么都不碰」，只是不会换 EXE、不会停 Hub。`--staged` 不需要本地 EXE：直接升级壳已经下载好的暂存包，`stage_id` 与 `staged_version` 就是上面那个 GET 报的；没有桥时 `--staged` 直接报错，因为它只存在于 v2 事务里。

**执行阶段（旧路径，`/cli` 返回 404 时）：**

1. 算旧 EXE 的 SHA-256；把新 EXE 复制成目标同目录、同卷的 `.hub-update-<nonce>.exe` 并复核 SHA-256；再复制成 `%TEMP%\hub-update-helper-<nonce>.exe`；
2. 原子写 `<portable_root>/restart_plan.json`（`mode="replace-exe"`）；
3. `POST /api/hub/graceful-restart`（`mode="replace-exe"`）；失败就清理暂存文件、helper 和 plan 后报错；
4. 用 `ShellExecuteW` 拉起 helper（脱离 Agent 的 Job Object，父进程结束也不会被带走），参数 `--apply-update "<plan.json>"`；
5. 轮询 `restart_plan.result.json`（读 `message`、`detail`、`error` 三个字段里的原因）+ `/api/hub/info` + `/api/hub/restart-status`（默认最多 600 秒，覆盖首次建 venv），核对新 Hub 的 `started_at` 变了、目标 EXE 的 SHA-256 已是新值，输出最终 JSON；通过后删掉自己写的 plan（`restart_plan.result.json` 保留作为记录）。

**这条旧路径只适用于「新 EXE 自己支持 v1 计划」的构建。** 预检已经跑过 `<new_exe> --print-build-info`；只要它报的 `update_plan_versions` 里没有 `1`、却有 `2`（纯 v2 构建），CLI 在暂存之前就拒绝——v2 助手读不了 v1 的 `restart_plan.json`，把它当助手拉起来等于把 Hub 停掉后没人能换回文件。`--skip-build-probe` 会跳过这项检查，仅供测试。

helper 等待旧 Hub 退出后 `ReplaceFileW`；替换失败会回滚，旧文件保留为 `<target_exe>.bak`。

### `restart_plan.json` 字段

旧路径的这份计划放在 `<portable_root>/restart_plan.json`，`version: 1`，由 CLI 写：

| 字段 | 含义 |
|---|---|
| `version` | 1 |
| `restart_id` | 与请求里的 id 一致 |
| `mode` | `hub` 或 `replace-exe` |
| `requested_at` / `expires_at` | 写入时间与该计划的有效期（600 秒） |
| `port` | Hub 端口 |
| `app_pid` / `app_creation_time` | 桌面 App 进程与它的创建时间 |
| `hub_pid` / `hub_creation_time` | 旧 Hub 进程与它的创建时间 |
| `data_dir` | Hub 数据目录 |
| `target_exe` | 被替换的旧 EXE |
| `old_exe_sha256` / `new_exe` / `new_exe_sha256` | 换 EXE 的校验信息 |
| `staged_exe` | 目标同卷的暂存文件 |
| `backup_exe` | 旧 EXE 的备份路径 |

v2 桌面壳写 `version: 2` 的计划，位置是 `<portable_root>/updates/attempts/<restart_id>/restart_plan.json`（不是 `<portable_root>/restart_plan.json`，那份只属于 v1 旧路径）。这一份由壳自己写、自己删，CLI 不碰；它在 v1 的字段上追加：

| 字段 | 含义 |
|---|---|
| `source` | 这次升级的来源：`cold`（冷启动 `--update-boot`）、`tray`（托盘重启）、`toast`（通知）、`console`（控制台按钮）、`cli`（`desktop-update/cli`） |
| `from_version` / `to_version` | 升级前后的 SemVer |
| `stage_id` | 暂存包 id；这次应用的是已下载的暂存包时非空（cli/console 的 `candidate`/`prompt`、冷启动与托盘应用暂存时都一样） |
| `new_exe_bytes` | 新 EXE 的字节数，与暂存清单对账 |
| `expected_payload_id` | 试运行必须报出的 payload id |

## 桌面更新桥（v2 桌面壳）

`desktop_update_bridge.py` 把桌面壳的自动更新状态暴露给控制台和 CLI，全部只在本机回环上：

| 路由 | 方法 | 用途 |
|---|---|---|
| `/api/hub/desktop-update` | GET | 只读状态，任何人可读，不含密钥 |
| `/api/hub/desktop-update/request` | POST | 控制台按钮：`check`（检查更新）或 `prompt`（确认应用一个已暂存的 stage，带 `stage_id` + `version`）；只接受 Hub 自己页面的同源请求，按动作限流（check 30 秒、prompt 5 秒） |
| `/api/hub/desktop-update/restart-preview` | GET | 带 token 的预览：`{"live_session_count": n}`，给桌面壳的重启确认框用；CLI 不直接用它，人数由壳自己补上 |
| `/api/hub/desktop-update/cli` | POST | CLI 队列：`restart` / `replace-exe`，由桌面壳执行并写回执 |

控制台那条路只认 Hub 自己页面的 `Origin`（并发的 check/prompt 分别限流），CLI 那条路要 `x-hub-shutdown-token`（没启用 token 返回 404，token 不对 403）并且**拒绝任何带 `Origin` 的请求**：浏览器页面能读状态、点自己的按钮，但不能替别的进程升级。`/cli` 还逐项校验操作、`dry_run`、候选 stage、路径和哈希，未知字段直接 400。

GET 的应答写自 `updates/status.json`：

```json
{
  "schema_version": 1, "bridge_id": "32-hex",
  "supported": true, "current_version": "1.2.3",
  "activity": "idle | checking | available | downloading | verifying | staged | applying | backoff | failed | rolled_back | recovery_required | unsupported",
  "available_version": "1.3.0", "staged_version": null,
  "stage_id": "32-hex", "received_bytes": 0, "total_bytes": 0,
  "auto_apply_eligible": false, "checked_at": "2026-12-08T00:00:00Z", "error_code": null
}
```

`supported: false` 表示这台 Hub 没有便携版更新目录（例如源码模式）：CLI 这时走旧的重启路径。

### 一次 `replace-exe` 事务

v2 的壳不再让 CLI 自己换文件；CLI 只把命令排进队列，事务由壳执行：

1. **计划**：壳写 `<portable_root>/updates/attempts/<restart_id>/restart_plan.json`（`version: 2`），CLI 不写这份文件，也不写 `<portable_root>/restart_plan.json`；
2. **日志**：`<portable_root>/updates/attempts/<restart_id>/journal.json`，阶段依次 `prepared → authorized → swapping → booting → committed`；失败走 `rolling_back → rolled_back`；收不了场就是 `recovery_required`；
3. **换文件**：先等 Hub 与桌面 App 的进程身份退出、释放 WebView2 profile 单例锁，再用 `ReplaceFileW` 把旧 EXE 改名成 `<target>.bak`，把新字节放到目标名；
4. **试运行**：用新 EXE 拉起一个试用进程，等它写出 `<attempt>/ready.json`（`restart_id`、App/Hub 的 `pid` + `creation_time`、`version`、`exe_sha256`、`payload_id`、`port`、`ready_at`）。写不出来就回滚；
5. **提交**：复核目标 EXE 的 SHA-256 等于计划里的 `new_exe_sha256`，写 `committed`，删掉 `.bak` 与 `restart_plan.json`；
6. **失败版本**：任何失败或回滚都会往 `updates/state.json` 的 `failed_versions` 记一条「去掉 build metadata 的 SemVer → `{sha256, code, restart_id, failed_at}`」，这个版本以后不再自动应用、不再自动下载，手动 `replace-exe` 同一版本也会被拒（`failed_update_version`）；要恢复只能等一个修复后的新版本；
7. **应用锁**：`updates/apply.lock` 一次只允许一个事务；第二个请求拿不到锁直接失败，不会有两个壳同时换文件。

升级助手是**当前这份已知可运行的 EXE 的副本**，v2 把它放在这次事务自己的目录里：`<portable_root>/updates/attempts/<restart_id>/helper.exe`（v1 旧路径才是 `%TEMP%\hub-update-helper-<nonce>.exe`）。它不是新构建：新构建再坏也换不掉自己；回滚时它负责把 `<target>.bak` 换回去，并用 `--update-rollback <restart_id>` 把旧版本拉起来。

### CLI 的回执与等待

`POST /api/hub/desktop-update/cli` 的请求体：

```json
{"request_id": "32-hex", "command": {
  "operation": "restart | replace-exe",
  "no_auto_upgrade": false, "dry_run": false,
  "candidate": {"stage_id": "…", "version": "1.3.0"},
  "local_exe": "C:\\…\\new.exe", "target_exe": "C:\\…\\old.exe", "sha256": "…",
  "continue_unfinished_turns": true, "resume_crashed": false, "session_ids": null
}}
```

202 表示已排队；`replayed: true` 说明这个 `request_id` 之前已经收下，旧回执一并带回。同一个 `request_id` 重发是幂等的：网络超时后 CLI 就是这么重试的，绝不会变成两个命令。

壳把结果写成 `<portable_root>/updates/cli/<request_id>.result.json`：

```json
{
  "schema_version": 1, "request_id": "…", "ok": true,
  "mode": "hub | replace-exe", "operation": "restart | replace-exe", "dry_run": false,
  "auto_upgraded": true, "from_version": "1.2.3", "to_version": "1.3.0",
  "restart_id": "…", "stage_id": "…",
  "phase": "accepted | dry_run_ok | completed | rejected | failed | rolled_back | recovery_required",
  "rolled_back": false, "error_code": null, "error": null,
  "plan_path": "…", "target_exe": "…", "new_exe_sha256": "…",
  "session_count": 2, "updated_at": "…"
}
```

`restart` 在 `supported: true` 时的规则：

- 有已暂存且 `auto_apply_eligible` 的更新（`stage_id` 与 `staged_version` 都在）就带 `candidate` 提交，壳先升级再重启；`--no-auto-upgrade` 强制 `candidate: null`，只做普通重启；
- `mode: "replace-exe"` 的回执：**先**等 attempt 日志到 `committed`（每轮先读日志；`rolled_back` / `failed` / `recovery_required` 立刻结束等待），日志里的 `restart_id` 必须就是这次的回执 id；**然后**复核目标 EXE 的 SHA-256 等于 `new_exe_sha256`（已知时），**最后**才等 `/api/hub/restart-status` 到终态、且 `restart_id` 完全对得上，才报 `auto_upgraded: true`。试用进程在日志还停在 `booting` 时就能答 `ready`，但它随时可能被助手回滚，所以那个 `ready` 不算数；
- `mode: "hub"` 的回执：等 `restart-status`（`restart_id` 必须完全对得上，没有 id 的终态不算答案）；`auto_upgraded: false`。回执自己的 `phase: "failed"` 不直接定案——Hub 的终态说 `ready` 就是退出 0，说 `failed` 就是退出 2；
- 回执 `rejected` / `rolled_back` / `recovery_required`：退出 1；`mode: "hub"` 的 `failed` 走上面的 Hub 终态（退出 0 或 2），Hub 一直不答才是退出 1；
- `--no-wait`：POST 拿到 202 才算「已排队」并退出 0（`auto_upgraded` 没有回执时是 `null`，`--no-auto-upgrade` 时是 `false`）；POST 超时又等不到回执则退出 1、`phase: "unconfirmed"`，明确告诉你**这次请求是否排队无法确认**——绝不当成已排队；`mode: "hub"` 的回执若已经是 `failed`，`--no-wait` 也返回 2；
- 超时退出 1：日志还没到 `committed` 时 `auto_upgraded` 是 `null`（没有结果）；已经 `committed` 且 SHA-256 复核通过时是 `true`（EXE 确实换了，只是没等到 Hub 恢复）；
- `/cli` **第一次** POST 就返回 404（旧壳没有这条通道）：回落到 `POST /api/hub/graceful-restart` 的旧流程，输出里 `auto_upgraded: false`，`from_version` 与 `to_version` 都是当前版本。

`--timeout-seconds` 是**整条命令**的一个截止时间：探测、POST、等回执、等日志、等 Hub 恢复共用它，不会每一步各给一份。

每个终态 JSON 都有顶层 `phase`；失败时的 `error_code` 用稳定码而不是原始阶段名——日志里的 `rolled_back` / `failed` / `recovery_required` 分别报成 `update_rolled_back` / `update_failed` / `update_recovery_required`，另有 `exe_hash_mismatch`、`resume_failed`、`update_timeout`、`restart_timeout`、`queue_unconfirmed`、`restart_id_missing`；助手/日志自己的原因保留在 `journal_error`（v2）或 `plan_error`（v1）里。

## 回滚

- 重启（`hub` 模式）不需要回滚：没有文件被改。
- 换 EXE 失败在预检阶段：什么都没动。
- 换 EXE 在请求/助手阶段失败：CLI 清理暂存文件、helper 和 plan，旧 EXE 不变。
- helper 已经替换但新 Hub 起不来：**先**用这次事务里那份已知可运行的好副本续跑——
  `<updates>/attempts/<restart_id>/helper.exe --recover-update <restart_id>`
  ——它在目标是坏 EXE 时仍然可执行，会按日志把 `.bak` 换回去并拉起旧版本；只有它也不在了，才手动用 `<target_exe>.bak` 换回旧 EXE，再照常启动桌面版。CLI 的最终 JSON 里 `exe_replaced: false` 时也会提示备份位置。
- v2 事务在换文件之前失败（校验不过、旧进程没退出）：只写日志、清理暂存，旧 EXE 原样不动。
- v2 换完文件但试运行没过：助手自己会把 `<target>.bak` 换回去并记 `rolled_back`；它没做到时用同一条 `helper.exe --recover-update <restart_id>` 续跑，再不行才手动换回 `.bak`。这个版本同时进入 `failed_versions`。
- v2 连 `.bak` 都丢了或哈希对不上：`recovery_required`，CLI 退出 1，`updates/state.json` 的 `activity` 也是它；先跑 `<exe> --recover-update <restart_id>`，它会把这次事务续跑完（包括找出并校验残留的 `.bak`），仍不行才按日志人工处理。
- 数据库只在 Hub 停止期间才可能需要回滚；那会丢掉备份之后的记录，先问 owner。

## 排查

- `GET /api/hub/restart-status` 停在 `stopping`：旧 Hub 没有安静退出，看 `hub.log` 末尾有没有 Traceback；桌面壳在等 Hub 进程结束。
- 停在 `resuming` 超过 30 秒：某个会话恢复卡住；`resume_on_start.result.json` 里有每个会话的答案，`failed_count > 0` 时按会话用 `resume_subagent` 单独恢复。
- 托盘「优雅重启 Hub（保留会话）」报「已在关闭或重启中」：上一次重启还没结束，等它完成或看日志，不要强杀进程再点。
- 换 EXE 报 `desktop\dist`：从构建目录直接运行的那份 EXE 不升级，先部署到正式位置。
- 控制台的升级按钮灰着：先看 `GET /api/hub/desktop-update` 的 `activity`、`error_code` 和 `checked_at`；`failed_versions` 里有的版本不会再自动下载或应用（手动 `replace-exe` 也拒绝），`recovery_required` 必须先人工处理。
- 升级后 Hub 起不来、CLI 说 `recovery_required`：先跑
  `<portable_root>\updates\attempts\<restart_id>\helper.exe --recover-update <restart_id>`
  ——这是那次事务保留的已知可运行副本，目标 EXE 已经坏掉它也照样能执行；它会读 `journal.json` 的 `phase`/`error` 继续收场。它不在了，再看日志、把 `.bak` 换回旧 EXE。
- 升级一直停在 `booting`：新 EXE 写不出 `ready.json`，多半是新构建的 bootstrap 失败；看 `logs\bootstrap.log` 与 `logs\desktop.log`。试运行默认最多等 120 秒（bootstrap 还在推进时放宽到 300 秒），等不到就回滚。

## Host / Origin 校验

Hub 只服务本机页面和本机客户端：`Host` 必须是 `127.0.0.1`、`localhost` 或 `[::1]`（端口任意，且只允许一个），带 `Origin`
的请求必须来自 Hub 自己的页面（同协议、同端口，且只允许一个非空值），否则 HTTP 返回 403、WebSocket 在握手中被拒。没有
`Origin` 的请求（MCP 客户端、桌面端、`wait_url`）不受影响。在 Hub 前面套代理时，启动前设置
`HUB_ALLOWED_HOSTS=hub.example`、`HUB_ALLOWED_ORIGINS=https://hub.example` 之后再启动；主机条目写成
`host[:port]` 均可（端口被忽略），空条目或写错的条目会在启动时打一条警告后被丢弃，不支持 `*`；两个变量都只在第一个
请求前读取一次。被拒的请求在 `hub.log` 里每个 `(Host, Origin)` 组合每分钟最多一行、全局每分钟最多 20 行，超出的部分在
下一个时间窗用一行 `N refusals not logged` 汇总；行内只有规范化后的主机/来源和经过 `%r` 转义的路径，没有查询串。

## Hub 不再接受连接时

Windows 上，客户端在连接被接受前断开（WinError 64），曾经会让 asyncio 关闭 Hub 的监听端口，而 Hub 进程照常运行：已经打开的连接还能用，新连接全被拒绝。`windows_accept_guard.py` 让 Hub 在接受连接失败后继续监听：连续失败时等待逐步加长（最长 1 秒）后重试，日志只记第一次和此后每第 100 次。

桌面端每 5 秒检查一次自己启动的 Hub：进程还在、但端口连续 3 次没有在监听时，显示错误，不会自动结束 Hub。点「重试」会先停掉旧 Hub 再启动新的，不会出现两个 Hub 同时使用一份数据库。
