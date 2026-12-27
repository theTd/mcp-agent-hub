# Rust Hub 行为清单与首个端到端契约

阶段 1 依据 `01e4e76` 静态核对。[VERSION](../VERSION) 和三个终端 crate、桌面包均为 `1.3.7`。实际发布包、匹配客户端、旧版实测及切换演练以独立记录为准。下表是待验证行为，不能据此判定阶段通过。阶段 1–5 只用隔离 profile、数据目录和随机回环端口，正式切换另属阶段 6。

**规模基线**　统一采用 [切换基线](rust-cutover.md) 的 139,646 行手写生产代码，其中 Python 为 73,731 行。

## 引擎与终端

父 Agent 和控制台共用启动解析、派发、追问、终止和历史服务。七个内置 profile 默认开启，实际启用集须由隔离对照确认。六个 Agent 均迁移 `ask`、`bypass`、原生对话恢复和按引擎开关的 Hub 审批评审。只有 Codex、Claude 的 `auto` 用原生审核，其余解析为 `ask`。恢复保留显式会话覆盖，否则取当前 profile。拒绝不支持的会话 MCP、额外根和压缩阈值组合。

| 使用者 / 去向 | 启动、转接与保留范围 | 可观察断言 |
| --- | --- | --- |
| 终端用户 → 保留 `conpty_session`、`terminal_stream` | ConPTY、进程和控制台归属、VT/Unicode、历史环、输入、尺寸、WS 票据和重放 | 30 秒单次票据过期或复用失败。重连先重放后增量，慢窗丢帧隔离。尺寸按 `propagate` 应用，迟到退出码只补同一实例 |
| `pwsh` → 保留交互终端 | 就绪后键入。无模型、审批、Agent 轮次完成或原生恢复 | 输出可读，退出码可查，关闭回收本控制台子进程，独立服务存活 |
| `omp` → Rust 适配器 | 位置参数、独立 session 目录、额外根、百分比或 token 阈值。YAML 策略和 TS 事件转接保留 | 请求、屏幕框、原生日志按 call 对齐，只出现一张卡。已处理旧行不重问，尾扫与实时流只结算一次 |
| `kimi` → Rust 适配器 | 就绪后键入、额外根、会话级思考环境、原生目录 | 缓存过期按问题选择，锁被占用时拒绝恢复，流式片段合并，迟到结束行不串轮 |
| `agy` → Rust 适配器 | `-i`、模型等级后缀、额外根、账号隔离、brain 或会话库 | 命令、文件、MCP 卡绑定当前调用。后台任务未结束不报完成，配额与普通错误分开，恢复到错误对话时报错 |
| `codex` → Rust 适配器 | 按 CODEX_HOME 共享 daemon，创建或恢复线程再接 TUI，保留显式远端启动分支。额外根、token 阈值、原生 MCP 增删，无 strict | 订阅、rollout 和线程归属一致。异步问题晚于完成仍可答。仅绑定当前原生 turn 才能中断，关闭一窗不杀共享服务 |
| `claude` → Rust 适配器及钩子 | 位置参数和 UUID、目录信任、额外根、百分比阈值、原生 MCP 增删及 strict | ask 下 PreToolUse 策略生效，auto 只转 PermissionRequest。钩子和画面合并，恢复核对会话文件 |
| `doubao` → Rust 适配器和会话连接池 | `-C` 优先、就绪后键入、按 cwd 和会话 ID 恢复。MCP 代理支持添加和 strict，拒绝禁用列表 | 轨迹、导出或经确认的屏幕结果可追溯。断链有重试上限和降级提示，取消、服务回收与恢复互斥，后续轮不重放首条 |

核对点为 [session_manager.py](../session_manager.py) 的 `_builtin_profiles`、`resolve_launch`、`create_session`、`build_resume_launch`，以及 `session_mcp_config.py`、`spawn_extra_roots.py`、`compaction_threshold.py`、`test_native_records.py`、`test_completion_state.py`。额外根最多 8 个，校验实际路径和受保护目录。上下文用量覆盖前述五个支持额外根的引擎，未知值显示未知。

## 跨模块保留、合并与迁移

以 [server.py](../server.py) 的 19 个 MCP 工具、HTTP 路由及随包调用方为索引。入口名可改，所有启用项及下列承诺能力均必验。可选或拟退役项在阶段 5 前未获明确排除也按必验处理。

| 使用者和旧入口 | 去向 | 验证场景 |
| --- | --- | --- |
| 父 Agent · `list_agent_profiles`、`discover_agent_models_and_thinking_levels` | 保留 Streamable HTTP MCP，合并目录、启动预览和路由指南 | compact/full/routing、刷新、cwd、模型组和单模型开关一致。有效模型、思考等级、来源、容量与启动回执相符 |
| 调度者 · `routing_presets.py` | 迁移版本化预设、临时切换、撤销和额度回退 | 最长项目目录优先于临时和全局，只对匹配修订的配额事件回退一跳。排队至归档保留派发时预设，过期编辑冲突 |
| 父 Agent · `spawn_subagent`、`spawn_subagents` | 单批合并到派发命令。校验 leaf_worker、任务或 brief、cwd、参数、环境及 profile | 叶子提示只加一次，禁用 Hub MCP 另行生效。返回成员标识和等待句柄，记录 spawned_by，长 brief 关闭时清理 |
| 路由评审 · `routing_critic*.py` | 仅审核开启后有工作的 Agent 新派发，保留配置、探测、审计和按轮查询 | WARNING/HIGH_RISK 在占槽、入队、写 brief 前拒绝整批。相同调用者和规格加一次性凭据及理由才可覆盖。未启动退回资格，通过项短缓存，评审故障留痕放行。控制台、续发不重复审核 |
| 调度者 · `concurrency_policy.py`、`engine_accounts.py`、`account_usage.py` | 保留引擎与组双上限、分组轮转、票据、超时、禁用取消。Codex/AGY 保留绑定、轮询、加权和用量均衡 | 等审批仍占槽，完成释放，空窗免占。满载 Agent 可排队，控制台有任务时拒绝。排队转启动不换号。冷却成员跳过，固定账号不改投，用量过期回轮询，忙时禁止重登 |
| 控制方 · `hub_v2_commands.py`、`hub_v2_events.py`、`hub_v2_reads.py` | 保留命令查询、按 scope/task 暂停恢复、取消队列、条件消息、中断、终止、答复、交接及快照/增量/对象读取 | 授权覆盖动作、目标和全部范围。暂停跨重启，阻止所涉新派发和出队，在途继续。无主或失主显式待接管，移交同步未决请求。分页固定水位，越权不可见，游标失效重同步 |
| 父 Agent · `send_to_subagent`、`resume_subagent` | 合并在线插话、追问和已结束会话唤醒，保留输入回执与草稿恢复 | 区分已粘贴、未确认、原生确认和确定失败。粘贴后弹卡不再按 Enter，同一原生记录只确认一次。恢复复核 profile、账号、模式、cwd 和原生引用 |
| 父 Agent · `respond_to_subagent`、`respond_to_subagents`、控制台审批卡 | 共用选项、自由回答、批准一次/本会话、拒绝和反馈。批量逐项回执 | 界面选项变化、请求过期、扩大授权均无输入，不选永久授权。坏项不吞好项。拒绝理由内联或确认后追加，反馈失败单列 |
| 父 Agent · `set_subagent_approval_rules`、`set_subagent_approval_reviewer` | 先匹配有界 argv 规则和 OMP/AGY 绝对路径前缀，再交独立评审。保留预算、原则、审计与撤销 | 组合命令不匹配前缀。自动仅批本次。原生 auto、bypass 和 shadow 下 Hub 评审不按键。评审持有时不唤醒父方，证据不足、超时、故障升级，人工抢答使迟到裁决失效 |
| 父 Agent · `wait_for_hub`、`wait_inbox.py` | 合并长轮询、会话组和 MCP 等待，保留 all/any、合并询问窗口和换轮重绑 | 超时仍 waiting，新连接取代旧连接。未答 ask 重现并优先于组完成，undelivered 唤醒但不结束。计划重启续等，真实停止与恢复失败可区分 |
| 排障者 · `list_active_sessions`、`get_subagent_status_and_trace`、`read_subagent_screen`、`summarize_subagent_transcript` | 合并状态、工具、结构化记录、摘要和净化屏幕视图 | mine 只返回本方，队列和启动中可见。工具输入输出配对，原生答案优先，部分文本、重连和错误不冒充答案 |
| 父 Agent · `get_subagent_final_response`、`collect_and_terminate`、`terminate_subagent` | 保留单取、批量收尾和空闲回收 | 默认跳过运行和排队项，主动中断返回进度。长答案保留全文路径和首尾预览。仅回收空闲 Agent，无未决交互，手动关闭竞态只归档一次 |
| 历史用户 · `list_archived_sessions`、历史及 archive API | 保留搜索、分页、详情、终端历史、删除与恢复入口 | 仅归档遇重新运行返回冲突。关闭重启后仍能查终态、答案、记录与恢复障碍。可读历史不依赖可恢复性 |

**审批归属**　按 [test_approval_deny_reason.py](../test_approval_deny_reason.py)、[test_hub_v2_commands.py](../test_hub_v2_commands.py) 和 `respond_to_interaction` 核对。Agent 批准不完整命令先返回 `incomplete_command_cannot_approve`。升级且 `principle_required` 时批准和拒绝都要有效 `approval_principle`。所有 Agent 拒批另需具体 `deny_reason` 或等效 `custom_input`。缺项依次报 `principle_required`、`deny_reason_required`，均不按键。人工卡片两项可选，普通问题不套用拒批规则。保留拒绝记录、一次性/会话/组原则及冲突撤销。

## 客户端与包边界

| 使用者 / 旧载体 | 去向 | 可观察断言 |
| --- | --- | --- |
| 父 Agent · `tools/hub_wait.py`、`agent_guidance.py` | 迁移 `hub wait`，同步指南、URL、批答、多个句柄和文件/命令观察 | 先答一次再续等，断线不重投。首个就绪列出余项。JSON 退出码 0 为可处理结果（含 failed），2 单窗未完，3 请求或答复失败，4 停滞，5 总时限 |
| Doubao · `tools/hub_mcp_cli.py` | 迁移 `hub mcp list/ping/tools/call/batch/job`，会话级 HTTP/stdio 连接池 | 跨会话访问拒绝，超时可查任务、取消或读取长输出，结束释放连接。与父 MCP 入口分离 |
| 运维 · `tools/hub_graceful_restart.py`、桌面桥 | 迁移 `hub restart` 的状态、重启、替换和禁用自动升级选项。桌面负责替换 | 相同请求取同一回执。校验失败不替换，须核对新实例 ready 和逐会话恢复结果，部分失败可定位 |
| 复核者 · `tools/approval_replay.py` | 合并到 Rust 只读审批审计/导出 | 合成记录重算分类和 CSV，标注证据缺失，不写运行库、不调用模型 |
| 控制台 · `static/js`、`console-ui/src` | 保留工作区、分屏/只读墙、命令面板、快捷启动、输入、审批、记录/差异、检查器、主题、设置和更新。业务判断归 Rust | 卡片和待办计数同源，切页不重复发消息。按版本增量刷新，展示上下文、变更文件与 Git 状态。预设导入导出和比较、账号、并发、模型、两种评审、MCP 连接片段均可回读 |
| 桌面用户 · `desktop/src-tauri` | 保留单实例、托盘、自启动、监督、通知、启动页、WebView 恢复、更新校验和确认 | 只终止自有进程。桌面遥测只含计数及新增控制台等待标识和类型，Agent 等待不弹窗，跨源和代理头拒绝 |
| 打包者 · `payload.txt` 94 项 | 根目录 59 个 Python 模块、4 个 Python 工具及 Claude 钩子并入 Rust。6 个策略文件中保留两份 Claude JSON、OMP YAML/TS 和评审提示。20 项静态资源随展示层重建并保留第三方许可 | Claude 模板不再引用 Python，OMP 扩展只转事件。清单逐项查缺失与多余，干净环境无需 Python 即可启动和调用随包工具 |
| 启动者 · 清单中 5 个 desktop 文件及源码入口 | `hub serve` 替换 server.py 和启动脚本，更新随包说明。退役 .pyd、bootstrap.ps1、requirements.lock 和 Python runtime.json | 移除重复运行时和依赖准备。退役工具仅给迁移提示，不恢复 DSH、旧 worker 回报或桌面窗口附加，不清除用户历史 |

## 阶段 2 公共契约 v1

只在隔离数据目录启动 `hub serve --listen 127.0.0.1:0 --profile <文件> --data-dir <目录>`。Windows 父进程若禁止 Ctrl+C，子进程也会继承该设置。监督进程可在最后追加 `--shutdown-on-stdin-close` 并持有专用输入管道。关闭管道与 Ctrl+C 都会停止接单、解除长轮询、回收终端并归档。首行 `{"v":1,"base_url":"http://127.0.0.1:49152"}` 中的端口由系统分配。受信配置示例中的路径、凭据和模拟上游端口均须替换。凭据仅供本机入口验证，不进入引擎环境、命令或历史。`clients` 可追加独立身份，actor 与凭据均不可重复。

```json
{"v":1,"actor":"parent","token":"<随机本地凭据>","clients":[{"actor":"other","token":"<其他随机本地凭据>"}],"omp":{"executable":"W:/isolated/omp.exe","cwd":"W:/isolated/work","home":"W:/isolated/home","model":"fixture/hub-echo","loopback_proxy":"http://127.0.0.1:49153"}}
```

`POST /mcp` 使用无状态 Streamable HTTP。父方以 Bearer 初始化、列工具并调 `spawn_subagent`，参数为 C1 的 payload 加 command_id。MCP 将答复的 session_id、request_id 放入目标，其余业务字段归 payload。命令号长度 1–128 字节，限 ASCII 字母、数字及 `._:-`，拒绝 `.` 与 `..`。HTTP 直接 `POST /api/commands`，CLI 用同源 `HUB_API_URL`、`HUB_TOKEN`，`hub command` 从标准输入读其中一个对象。

```jsonl
{"v":1,"command_id":"C1","action":"spawn_subagent","payload":{"agent_type":"omp","task":"Run echo HUB_OK once and report its result.","leaf_worker":true,"approval_mode":"ask","approval_reviewer":false}}
{"v":1,"command_id":"C2","action":"respond_to_subagent","target":{"session_id":"S","request_id":"R"},"payload":{"decision":"deny","deny_reason":"不执行这条命令"}}
{"v":1,"command_id":"C3","action":"collect_and_terminate","target":{"session_id":"S"},"payload":{}}
```

- **3A 引擎**　服务生成绑定 `{task_id,session_id,session_instance,turn_id}`。终端按实例隔离，观察结果携带完整绑定，写库还要匹配原修订。OMP 首轮仅开放 bash，模式 ask 或 auto 均映射 write，评审关闭。现场 `omp.exe` 由启动器派生。接受启动进程本身，或已核验父子关系、映像名和创建时间的直属 `omp.exe`。卡片记录 root_pid 和 native_pid，确认时将日志 PID 留存到会话以便崩溃核实。原生请求与可见焦点、框体和选项一致才发布卡片，批准还须核对完整工具调用。提交输入意图后再次核验。引擎确认要求原生会话、日志进程、调用、命令和实际决定一致，完成还须工具结果和原生终止消息。当前拒绝理由入审计，转发反馈和多轮续发属后续引擎工作。
- **3B 客户端**　`GET /api/commands/C1` 取原回执，`GET /api/wait/{handle}?timeout=25` 取最新状态。创建回执为 `accepted`，含完整绑定、wait_handle 和当前地址生成的 wait_url。等待结果为 waiting、ask、unconfirmed、done 或 failed。ask 的 requests 含 session_id、request_id、tool、command、options、option_digest、principle_required。焦点、命令或选项变更须换 request_id。`incomplete_command:true` 仅允许带理由拒绝，批准返回 403 `incomplete_command_cannot_approve`。批准用 `{"decision":"approve"}`。已提交的启动和关闭意图可能先返回 starting 或 closing，结算后分别为 accepted 或 failed、closed。答复回执的 delivery 为 unconfirmed、confirmed 或 failed。回执的 revision、status 和 error 为命令最后提交时的会话快照，命令成败看 state，当前会话状态另查 wait。input_count 累计本进程已成功排入终端写队列的审批次数，崩溃窗口内仅代表已落库下限。未知送达时只查回执和证据，禁止重放。重启换端口后沿用句柄。权限按配置的 actor 映射，命令体不接受 actor、程序路径或环境覆盖。
- **3C 配置与历史**　隔离运行库 `runtime.db` 的 user_version 为 1，写者独占数据目录。归档 `GET /api/archive/S` 在关闭后可读，来源标识属于库。seq 在库内单调递增，revision 在会话内连续，at_ms 为 UTC 毫秒。下列字段摘录依次展示答复回执、归档事件和后续导入的审批设置，样例标识均为占位。导入样例独立于启动配置，尚无生产导入端点。

```jsonl
{"v":1,"command_id":"C2","state":"confirmed","delivery":"confirmed","session_id":"S","request_id":"R","revision":5,"status":"running","input_count":1}
{"v":1,"source_instance":"DB","session_id":"S","task_id":"T","session_instance":"I","turn_id":"U","revision":8,"archived":true,"status":"done","final_response":"HUB_DENIED","events":[{"source_instance":"DB","object_id":"S","seq":5,"revision":5,"kind":"approval_resolved","at_ms":1790000000000,"binding":{"session_id":"S","task_id":"T","session_instance":"I","turn_id":"U"},"payload":{"request_id":"R","call_id":"A","approved":false,"input_count":1}}]}
{"v":1,"agent_type":"omp","approval_mode":"ask","mode_source":"profile","approval_reviewer":false,"rules":[{"rule_id":"L","scope":"session","session_id":"S","argv":["echo","HUB_OK"],"remaining":1}],"principles":[{"principle_id":"P","scope":"session","session_id":"S","text":"只读操作"}],"audit":[{"request_id":"R","command_id":"C2","decision":"deny","deny_reason":"不执行这条命令","at_ms":1790000000000}]}
```

正常次序为 `spawn_accepted → started → approval_requested → answer_claimed → approval_resolved → turn_ended → close_requested → archived`。状态、事件和回执同事务，提交后通知。错误如 `{"v":1,"code":"key_reuse","error":"key_reuse","message":"key_reuse","retryable":false}`，HTTP 409，MCP 为 isError，CLI 非零退出。同一 actor 和命令号重试只接受相同内容。省略默认值与显式使用默认值等价，所有入口拒绝重复 JSON 键。跨主体查询返回 404。请求体上限 1 MiB，超限返回 413。阶段 2 单服务同时最多 128 个请求、64 个长等待者、32 个在管终端，满载返回可重试 503。任何契约变更先改行为样例，再联测相关入口。

## 后续扩展边界

以下为完整迁移目标，阶段 2 仅覆盖上面的单引擎首轮契约。

在 `terminal-core/hub_runtime` 使用单 crate，lib 加一个 `hub.exe`。保留 [workspace](../terminal-core/Cargo.toml) 的 release unwind，单独构建 `-p hub_runtime`，不依赖 `hub_terminal_core` 或桌面 abort 配置。一个 `serve` 进程持有 axum HTTP/MCP 和 Core 自带的临时 WS 端口。同步 SQLite 与阻塞终端调用离开 Tokio 请求线程，等待不持事务或终端锁。

**入口**　`/mcp` 和 `POST /api/commands` 共用命令处理器。客户端通过 `GET /api/wait/{handle}`、`GET /api/commands/{id}`、`GET /api/archive/{sid}` 分别等待结果、查回执和查历史。只绑定回环，校验对端、Host 和 Origin，敏感响应禁止缓存。测试 profile 为父客户端和 CLI 关联同一稳定主体。保留会话身份撤销，禁止凭进程归属重新获得已撤销权限。

| 独占写入边界（相对新 crate） | 交接内容 |
| --- | --- |
| 服务端 · workspace 清单及锁、`src/{lib,main,contract}.rs`、状态机、store、HTTP/MCP、终端接线 | 独占业务写入、授权、调度、序号和数据库迁移版本。将已校验的命令交给同一处理器，向调用方投影回执、查询和事件 |
| 引擎 · `src/engines/` 及策略 | 输入启动快照、屏幕修订、原生记录和当前绑定。输出启动计划、观察事件、待核验的输入计划和原生证据。不得写业务表或自行重试审批 |
| 客户端 · `src/cli/`、控制台及桌面 | 消费公共类型和 HTTP。桌面拥有启动与升级记录，WebView 只呈现和转发。CLI 不直读业务库 |
| 迁移 · `src/import/` | 只读旧数据副本，输出带版本的配置、审批和历史记录及校验清单，由 store 事务导入。重复导入不增行，未知版本或损坏报告并停止发布新库 |

1. **标识和归属**　`task_id` 标识一次派发，`session_id` 贯穿会话，重建进程换 `session_instance`，新工作轮换 `turn_id`。队列提前分配标识和 `queue_ticket`。服务从受信入口确定 actor 和角色，保留 parent、owner、responder、scope 与 owner_revision。缺失父归属标记 needs_owner，失主标记 needs_takeover。授权接管后才恢复答复资格。wait_handle 只定位成员及目标轮次。
2. **命令和回执**　逻辑输入为 `{v, command_id, action, target, expected, payload}`。创建无目标，其余按动作校验实例、轮次、修订和有效期。先鉴权再按 `(actor, command_id)` 查重，比较规范化输入摘要，覆盖动作、目标和前置条件。相同返回原回执或当前进度，不同返回 409 key_reuse。MCP 重连沿用业务标识，不用连接号或 JSON-RPC id 去重。回执含 command_id、状态、对象标识、修订、结果或结构化错误，支持按调用方查询。
3. **状态和事件**　独立 SQLite（WAL、FULL），单写者同事务更新对象、回执、等待索引和事件，提交后唤醒。每条事件有 `source_instance, seq, object_id, revision, kind, binding, payload`。同库重启保持来源与单调序号，重建库换来源。快照带水位，断线按水位之后补读，过滤后允许跳号。订阅后复查避免漏唤醒。存储忙或失败不得先报告成功。
4. **状态转换**　先提交唯一启动意图，再启动进程。重启先核实实例，未知不重复启动。会话排队、启动、存活、结束和归档独立于轮次。当前绑定的引擎证据才可结算 `answered/error/aborted`，同轮最多一次。未报结果即意外退出为失败。已结算后退出不覆盖答案。异步问题可独立未决，换轮使旧请求失效并更新所有相关开放句柄。
5. **答复**　ask 带逻辑 request_id、种类、完整主体或缺失标记、选项和动作、授权范围及必填项。request_id 绑定实例、轮次、请求修订与 option_digest，变更作废旧卡。屏幕与原生别名归并。校验 responder 和绑定后，人工、Agent、规则、评审竞争同一请求唯一提交权。先提交输入意图，再按实例串行复核焦点并交付一次，凭原生证据确认。确定零输入可释放并允许新命令。交付前后崩溃且无法判定的保持 `unconfirmed`，可查询和核实，禁止自动重发。
6. **错误与等待**　HTTP 400 参数，401/403 身份、权限或策略，404 不可见，409 过期、版本冲突或已答，410 游标需重同步，503 暂不可用。MCP 和 CLI 保留相同 `code, message, retryable`。轮询超时正常返回 waiting，done 仍须检查每项 outcome，故障携带分类与是否可重试。答复连接中断先查回执。

**迁移交接 v1**　从 `agent_profiles.json`、`engine_accounts.json`、`account_usage.db` 保留 profiles、引擎/模型开关、并发、账号池和绑定、用量与冷却、路由预设及评审、空闲回收。从配置和 `hub_state.db` 保留审批模式来源、规则余量、评审设置（legacy/shadow/layered）、原则作用域及执行审计。历史合并主库、`wait_inbox.db` 与关联文件，保留标识、派发快照、原生引用、结束原因、结果及来源、消息/工具/事件、等待和命令记录。核对分表计数、引用、样本全文与 zlib 终端历史（旧行回退纯文本）。密钥独立保护，快照与导出不得含明文。旧任务先收尾，不迁活进程、不重放旧指令、不双写。

## 首个真实用例与风险

1. 参照 [selftest.rs](../terminal-core/conpty_session/src/bin/selftest.rs) 的 cmd.exe 样例。直接用 `Core::new`、`spawn(SpawnRequest)` 启动真实 `pwsh -NoProfile`，采用 `ConPtyConsole`。用 `write` 发送 `'HUB_' + (6 * 7)`，核对 `screen` 出现 `HUB_42`，再验证 resize 和自然退出码。另起一例验证 kill 后附属子进程为零，drain 收到退出记录才 retire。
2. 按上面的隔离参数启动服务。父客户端初始化 `/mcp`，发现工具后调 `spawn_subagent(command_id=C1, agent_type=omp, leaf_worker=true, task=…, approval_mode=ask, approval_reviewer=false)`。真实 OMP 连接本机合成上游，测试策略额外要求对 `echo HUB_OK` 询问。
3. 创建返回 task/session/instance/turn、wait_handle 和 wait_url。执行 `hub wait <wait_url>` 取 ask，再用 `hub wait <wait_url> --respond-session <sid> --request-id <rid> --decision approve --command-id C2` 答复并等结果。校验实际输入一次、对应请求被引擎确认、原生结束证据和最终文本。MCP 收集关闭，重启后按会话查历史和全文。
4. 同输入重试 C1/C2、同键改内容、并发抢答、旧轮迟到、拒绝缺理由、断线重取、交付两侧故障注入分别断言任务数、实际输入次数、唯一终态、错误码和重启后回执。对照 `test_hub_desktop_api.py`、`test_hub_v2_commands.py`、`test_wait_inbox.py`、`test_hub_persistence.py`。

**风险**　[Core](../terminal-core/conpty_session/src/core.rs) 的 write 成功只表示排入队列。`socket_input` 可直接写 PTY，`DrainRecord` 没有业务实例号。需按实例隔离终端 ID，交互期间统一仲裁原始输入与卡片答复，验证并发仅一次输入、旧窗和迟到退出不影响新实例。旧 HTTP 的 `agent_entry` 标记不能单独证明人工身份。

**复验**　在 `terminal-core` 用隔离 TEMP/TMP 执行 `cargo build --locked --offline -p hub_runtime --bin hub` 和 `cargo test --locked --offline -p hub_runtime -- --include-ignored --test-threads=2`。回仓库根运行 `python -I -B -X utf8 tools/runtime_e2e.py`。如已有 MCP 2.x，可用对应解释器加 `--sdk [受信 site-packages 路径]` 复验 SDK 派发。两种运行均使用本机 [OMP 夹具](../tools/omp_fixture.py)，无须外部模型或账户。

**实测边界**　PowerShell 终端往返、退出和进程回收为真实进程。两种 MCP 入口各跑批准与拒绝，每轮两个 CLI 并发重试同一答复。`fx.verify()` 核验一次原生询问和处理、工具结果、`HUB_OK` 或 `HUB_DENIED`，服务重启后核对同一组八条事件。故障注入由 Rust 测试子进程用文件模拟终端接收，在转交前、转交后、日志 PID 不符、原生记录落盘后、确认已提交但终态未提交五个场景直接退出保留 SQLite WAL。标准入口另测异键抢答、丢弃应答后重连、超载和长等待停机。旧轮次、旧进程、日志错误和 SQLite 事务回滚用内部测试验证。

**首审回归记录**　同一套 HTTP/MCP 检查在修复前七项失败，修复后七项通过，覆盖重复 Origin、重复 JSON 键、默认值重试、命令号、两端超时参数和确认修订。额外在隔离库用 SQLite 触发器分别拒绝真实启动与归档事件，解除后各只提交一次。监督管道关闭释放 64 个长等待，独立控制台启用 Ctrl+C 后也可中断单个长等待，均在服务重启前核对归档。截断长命令取仓库终端实录，多行命令和观察器失效由 Rust 测试构造。input_count 计量 Core 写入成功次数，终端实际处理由 OMP 原生记录交叉核对。

**依赖核查**　[锁文件](../terminal-core/Cargo.lock) 固定 axum 0.8.9、Tokio 1.54.1、reqwest 0.12.28、rusqlite 0.40.2 和 bundled SQLite。Windows 目标离线构建，`cargo tree -p hub_runtime` 不含 PyO3。
