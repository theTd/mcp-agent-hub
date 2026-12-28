# Rust 首次切换核对单

基线 `01e4e76`（1.3.7，Windows x64）。阶段 1 已在旧便携资源的隔离副本上跑通两单收尾及重启复查。未访问在用服务、真实配置或历史。**旧版没有全局“只停新单、继续清队列”开关。调用入口不能全部停发或父端收件无法确认，均推迟切换。** 阶段 6 另需阶段 5 通过和上线授权。

## 本次验收决定

- 2026-12-28 `sandbox=allow-sandbox-only`（保留默认建议）。只在本次断网实测中允许 Windows Sandbox 使用系统管理的临时磁盘。关闭后检查回收。如不允许这项例外，须改用其他干净的离线 Windows 环境。
- 2026-12-28 `doubao=keep-doubao`（更改默认建议）。保留豆包在七种必验引擎中，未采用默认关闭并排除的方案。真实派发、审批、MCP 连接回收未通过时保留旧实现和回退包，不切换。

## 找到真正的入口

下文 `P` = `%LOCALAPPDATA%\mcp-agent-hub-portable\portable`，`C` = `%APPDATA%\mcp-agent-hub-portable`。具体部署的 EXE 位置由用户选择，不能从仓库推定。

| 入口 | 旧版行为与切换核对 |
| --- | --- |
| 便携 EXE / 快捷方式 / 托盘 | Tauri `local.mcp-agent-hub.portable` → `portable_runtime.rs` 校验并解包到 `P\resources\<PAYLOAD_ID>` → Windows PowerShell `bootstrap.ps1` → `owned_hub.rs` 在该目录以 `P\venvs\<key>\Scripts\pythonw.exe`（缺失时 `python.exe`）启动解包的 `server.py`，纳入关闭即终止的 Job。更新源码工作树不会更新该实例。 |
| 本机端口 | `C\config.json` 的 `port`，默认 4444。便携版忽略 `repo_dir` 和 `AGENT_HUB_REPO/PYTHON/PORT`，占用时拒启。壳设置 `HUB_PORT`、`HUB_API_URL`，服务只绑 `127.0.0.1`。用 `/api/hub/info` 的版本、PID、port、repo 和监听归属对照启动记录；终端经 `/api/sessions/{id}/terminal-ticket` 另取随机回环 WS 端口。 |
| MCP / 父 Agent | Streamable HTTP `http://127.0.0.1:<port>/mcp`，控制台在 `/`。README 与 `session_mcp_config.py` 默认 `agent-hub`，`console-ui/src/settings/types.ts` 示例为 `sub-agent-hub`。逐一核对客户端别名、项目及账号覆盖、禁用列表、缓存连接和自动化配置；调用方标识只用于归属。更新 `agent_guidance.py` 生成的绝对路径、工具说明和父端脚本，重新加载并检查实际工具列表。 |
| 随包工具 | `tools/hub_wait.py` 等待、答复，保留完整 wait URL（裸句柄或答复默认 4444，非默认端口显式给 `--hub`），MCP 回退 `wait_for_hub`。豆包通过 `session_mcp_bridge.py` 生成的 `hub_mcp_cli.py` 命令访问会话 MCP 池。另有 `hub_graceful_restart.py`、审批审计 `approval_replay.py`、Claude 的 `claude_pre_tool_hook.py`。替换工具时同步检查调用模板、策略和退出码。 |
| 源码 / 安装版 | `Start-AgentHub.ps1` 直接用仓库 `.venv\Scripts\python.exe server.py`，数据默认在源码根，profiles 默认在 `%APPDATA%\mcp-agent-hub`。非便携 Tauri 读 `mcp-agent-hub-desktop` 配置和 `AGENT_HUB_*` 覆盖。单独盘点这些旁路与旧解包目录直启命令，不能靠桌面单实例约束它们。 |

**排他边界**（`desktop/src-tauri/src/{main,hub_config,portable_runtime,owned_hub,update_store}.rs`）。普通窗口使用 Tauri 单实例插件。`P\prepare.lock` 只串行化准备，壳启动服务前对 `P\data.lock` 用 `File::try_lock` 持有排他锁；`P\launch.json` 记录壳和子进程 PID、创建时间、解释器与路径等，含敏感字段，不复制到证据中。锁文件存在不代表已持锁。`--portable-prepare-only` 和更新助手先于插件运行，可能改写环境或恢复旧进程；同时控制 `P\updates` 的应用事务（`apply.lock`）、已暂存自动升级、重试和旧快捷方式。直接启动的 Python 不取上述数据锁。

## 验证停发和收尾

1. **先证实范围限制。** `server.py` 的 `POST /api/v2/commands` 需要配置的 V2 Bearer 授权（默认空）。`pause_dispatch` / `resume_dispatch` 按 `expected_revision` 修改并持久化 `scope` 或 `task`，用 `GET /api/v2/dispatch-pauses` 回读。`hub_v2_commands.py::dispatch_scopes` 仅匹配范围、任务或父任务；`session_manager.py::_check_dispatch`、`_try_reserve` 影响新建、恢复、出队，不终止已运行进程。回执的 `uncovered_dispatchers=[]` 是常量。隔离复用 `test_hub_v2_commands.py::test_pause_restart_and_dequeue`，验证重启后 P 拒绝且留队、Q 可启动、恢复 P 后出队。另验运行中审批和结果可领取。关引擎会影响恢复，优雅重启写 `resume_on_start.json` 后停进程，均不能代替排空。
2. **在所有调用入口停发。** 记录截止点和已接收的任务、轮次、排队票据及父端。停父调度器、定时器、批量重试、子 Agent 再派发、控制台快捷启动和终端新输入，覆盖 MCP spawn/send/resume、HTTP sessions/message/input/resume、V2 send_message 和既有连接。只放行旧单必要的收尾、按 request_id 的审批/问答、等待与取回。保持旧队列可运行，不新增会卡住它的范围暂停；已有暂停须尊重原意。仅在隔离演练中设同组并发 1、队列 1，让 A 等审批、B 排队，停发后从各入口尝试 C。答复 A，确认 B 出队，再试 C，验证有空位时仍拦住 C、旧单依序完成且只执行一次。
3. **逐单销账。** 对照调用方清单与 `GET /api/sessions` 的 live、queued、并发和队列深度，覆盖预留、启动中、恢复中和待审批。该响应的历史最多 50 条。核对未决命令、未交付消息和每个等待结果，按任务、轮次、请求或结果 ID 与父端落地记录匹配。`wait_inbox_events.consumed` 可在响应送达前写入；断线后须核对父端，不能仅凭队列为零、HTTP 200 或已读放行。无法证明清零就保持旧版。

### 阶段 1 隔离实测（2026-12-27）

| 验证对象 | 观察与边界 |
| --- | --- |
| 旧源码范围暂停 | `test_hub_v2_commands.py::test_pause_restart_and_dequeue` 通过。隔离 SQLite 恢复暂停后，P 拒绝新建、已排队的 P 留队，Q 可调度，恢复 P 后按 Q、P 顺序调用启动逻辑，范围修订号为 2。测试重建管理器并替代 PTY 和队列启动，不代表真实进程重启后还能续跑队列。旧服务启动会取消遗留排队票据。 |
| 旧包真实服务与客户端 | 按基线 `desktop/portable/payload.txt` 的 Git blob 仅复制 94 项，按旧 `build.rs` 算法校验 PAYLOAD_ID。CPython 3.14.7 x64，随包环境中 69 项适用依赖版本符合锁文件。两次独立进程各自绑定随机回环端口，核对服务 1.3.7、PID、路径、端口、程序来源、隔离环境、profile、并发及队列上限。旧 FastAPI/Uvicorn、终端扩展和同包 `tools/hub_wait.py` 的等待与答复函数均实际运行。 |
| 收尾 | 关闭引擎发现。HTTP 创建 A（200），A 等父端审批时 B 排队（202）。并发 1、队列 1。夹具调用旧内部接口建等待句柄、登记合成审批、上报合成完成事件。父端按 request_id 允许，A 的真实 ConPTY 子进程读到 `Allow` 才写结果。A 完成释放槽位，B 按原会话及轮次出队。两次启动按 A、B 各一次，取回 `done-A`、`done-B` 后逐个关闭并归档。 |
| 停发 C | A 等审批且队满、B 已出队、空槽三个时点，各试 HTTP 新建、输入、消息、恢复、普通答复，V2 send_message 和 MCP 单派、批派、发送、恢复。**30 次 403 全来自夹具的 HTTP 中间件**，只额外放行一次匹配的审批 POST。MCP/V2 使用代表性请求体，在握手、鉴权和参数校验前被拦截。未验证生产入口封锁、真实 MCP 长连接、终端 WS 或桌面快捷入口。 |
| 领取及关停 | `/api/sessions` 可能先于归档写入返回，实测立即检查曾失败，夹具增加旧写入器 flush 后核对。Uvicorn 正常结束 lifespan 并关闭监听。两次停机均只读核对 SQLite，2 条归档、2 个 done 句柄、1 条审批和 2 条完成事件，逐项匹配父端保存的会话、轮次、请求、结果与内容。第二次启动沿用旧句柄取回同一结果，零重派。未启动桌面壳或验证壳关闭协议。 |

### 离线复跑与阶段 5 接口

在有基线 Git 对象的工作树运行。下列 PowerShell 变量分别指向配套的本机基础解释器 `$python`、只含公开程序输入的 `P\resources\64d8cc7e841352e86df6c09e379927b4cb56a5e76f149073196ffaa491f0aae5` 目录 `$resources` 和同 ABI 的 `P\venvs\<key>\Lib\site-packages` 目录 `$packages`。不调用 bootstrap 或安装依赖。范围暂停用例在另配 pytest 的隔离旧源码环境运行，需同包终端扩展可导入。

```powershell
& $python -I -B -S -X utf8 tools/legacy_rehearsal.py --resources $resources --packages $packages
& $python -B -S -X utf8 -m unittest test_legacy_rehearsal -v
# 仅在上述隔离旧源码测试环境
python -B -X utf8 -m pytest -p no:cacheprovider -q test_hub_v2_commands.py::test_pause_restart_and_dequeue
```

阶段 5 从 `tools.legacy_rehearsal` 导入 `fixture`，使用 `with fixture(resources, packages) as work:`（参数均为 Path）。进入时旧服务已退出，`work/legacy` 是独立旧程序，`work/data` 为停写的合成数据和 profile，`work/parent.json` 为领取记录。仅把数据副本交给新程序，输出放 `work/candidate`，在块内处理预期失败并停止新写入者。

正常离开时，夹具先比对窗口前后 `work/data` 全部文件的相对路径和 SHA-256，再核对父端回执。任一不符或异常外抛都会跳过重启并清理。实测修改冻结库无关表、新增 WAL 侧车文件均被拦截，只写候选副本可复启旧包。两次快照无法检测期间发生后又完全还原的写入，仍需落实停写与排他锁。

`legacy_rehearsal.py` 与 `runtime_contract.py` 共用 Windows JobTree。子进程加入独立的关闭即终止 Job 后才能运行测试，退出、超时或中断时先结束该 Job 的进程树并等待活动进程归零，再清理各自的临时目录。已验证持有文件的孙进程超时回收、旧包 ConPTY 启动后父端中断回收。夹具复用外部解释器和只读依赖，尚未验证实际 Rust 导入失败、桌面 EXE、环境备份还原或入口切换事务。

**其余验收待执行。** 按旧版与新版配对记录种子、输入、并发上限、时序、脱敏输出、审批归属、结果、归档及重启后行数与关联。覆盖允许、拒绝、超时、断线重连、正常/异常退出，空闲、单任务、满槽、排队、队满拒绝各档保留耗时分位、吞吐、进程树 CPU、峰值工作集和句柄。模拟结果与真实引擎验收分列。源码默认启用策略覆盖 codex、claude、omp、kimi、agy、doubao、pwsh，实际开关未读取，先全列必验（含共享 daemon、桥接、原生审批、终端、引擎支持的恢复、路由和账号）。已退役 dsh 只核历史，不重跑清理。审计回放若移出随包工具将影响离线复核，未经阶段 5 前明确豁免仍须验收。

## 冻结、导入和唯一提交点

1. 清零后正常退出旧壳，确认旧写入者、监听、更新助手和自动重启均停止。控制原入口，取得并持续持有旧版认可的 `P\data.lock`，阻止准备和更新并发；锁冲突、来源不明或期间有新单则停止迁移，交回旧版收尾。复核冻结清单、截止点和父端回执。
2. 同一停写窗口保留独立可启动旧 EXE、resources、解释器来源与环境（含 venv、environment.json）、`C\config.json`、`ui-theme.json`、入口配置及完整数据。壳把 `HUB_DATA_DIR` 指到 `P\data`，`HUB_PROFILES_PATH` 指到其中的 `agent_profiles.json`。对 `hub_state.db`、`wait_inbox.db` 和存在的 `account_usage.db` 做一致性快照（SQLite backup 或停写后保全 WAL 等伴随文件）。核对 `engine_accounts.json`、外部 `.hub-accounts`、引擎历史引用和受保护配置的可用性，不导出凭据。
3. 只读冻结副本，Rust 首次导入到独立新目录。按版本、表及主键集合、记录数、规范化内容摘要和引用关系对账，检查 SQLite 完整性；覆盖会话、消息、工具、审批与原则、V2 事件/回执/暂停、wait_handles 与 inbox、路由和配置。重跑无重复，不消费旧重启请求、桥接文件或未决命令。隔离副本走真实入口审批、取回、归档、重启和中断恢复；生产只做配置及只读核验。
4. 停发期间成套切换启动和调用配置，核实旧入口退出活动路径。独立于旧 EXE 更新日志，持久记录版本、备份位置、对账结果及提交标记。**标记持久化前**禁生产写入，失败或中断则整套恢复旧程序、环境、数据和调用配置。**标记持久化后**才接单，只向前修复，禁自动回滚旧库。验旧历史可查、新单审批取回归档、重启数据仍在且旧任务零重派。

## 构建与规模基线

- 本工作树检查时无 `.venv`、两处 `hub_terminal_core.pyd`、两套 node_modules 或 Cargo target。旧源码需根目录 PyO3 扩展，`desktop/src-tauri/build.rs` 按 `desktop/portable/payload.txt` 嵌入 94 项，93 项已跟踪，唯一生成输入为 `desktop/portable/hub_terminal_core.pyd`（缺失可指定 `HUB_DESKTOP_TERMINAL_CORE_ARTIFACT`）。旧便携需 WebView2、ConPTY、外部引擎 CLI，优先复用 x64 CPython 3.11–3.14，否则下载固定 3.12.13，按 `requirements.lock` 校验安装；显式 Python 无效即失败。
- Rust 直接复用 `terminal_stream`、`conpty_session`，替换 PyO3、Python 服务启动/进程识别、引导安装和随包工具。WebView 仅展示，OMP 仅转接。同步改 `payload.txt`、`build.rs`、`desktop/scripts/build-portable.ps1`、隐私扫描和版本镜像。验干净离线环境无需仓库、Python、pip、Node 或下载即可启动 Hub 和自带工具，外部引擎依赖单列。
- `.github/workflows/ci.yml` 保留 UI 类型、测试、打包差异、静态文件、版本、隐私、Linux 流、Windows 核心含 test-hooks 和 Tauri 双模式检查。替换 PyO3 上传下载链，迁移 Python 行为测试；现有 unittest discovery 不执行上述 pytest 函数。`release-portable.yml` 用 Node 24、pnpm 10 双冻结锁、Python 3.12、Rust MSVC。保留 tag/提交、`--print-build-info`、摘要及 `tools/portable_release.py` 校验。核对 `desktop/dist` 下版本化 EXE、`.exe.sha256`、`.exe.privacy.json`、ZIP（MCP Agent Hub.exe、中文说明、示例配置）、`latest.json`；此阶段不发布。

按 `git ls-tree -r --name-only 01e4e76` 枚举，用 `git cat-file --batch` 读该提交 blob，UTF-8 `splitlines()` 计物理行，含注释空行。手写生产合计 **139,646** 行。配置、锁文件、文档、图标和样本不计。

| 类别 | 生产 | 测试 | 其他开发/构建 |
| --- | ---: | ---: | ---: |
| Python | 73,731 | 67,030 | 4,379 |
| Rust | 25,977 | 13,758 | 1,243 |
| 前端与 OMP 转接 | 39,687 | 20,899 | 664 |
| PowerShell | 251 | 123 | 187 |

生产 Python 取清单 64 个 `.py`。Rust 取两树 `src`，排除 `src/bin`；测试含 `tests/`、`owned_hub_live_tests.rs`、`test_hooks.rs`、从首个顶格 `#[cfg(test)]` 紧接 `mod` 或 `#[path` 至文件尾（7,876 行，零散测试辅助仍随源文件计）。前端取 `console-ui/src`、`static`、`desktop/splash` 和 OMP 的 ts/tsx/js/mjs/css/html。PowerShell 取启动器及 bootstrap。其余测试取根 `test_*.py`、`capture_cmdline_parity.py`、`console-ui/test`、`desktop/scripts/test-*`，余项归开发。另列生成/镜像 955 行（`static/dist` 32、splash tokens 242、`width.rs` 20–495 与 498–702 两表 681），第三方 `static/vendor` 代码 226 行。
