# Rust Hub 行为清单与首个端到端契约

阶段 1 依据 `01e4e76` 静态核对。[VERSION](../VERSION) 和三个终端 crate、桌面包均为 `1.3.7`。实际发布包、匹配客户端、旧版实测及切换演练以独立记录为准。下表是待验证行为，不能据此判定阶段通过。阶段 1–5 只用隔离 profile、数据目录和随机回环端口，正式切换另属阶段 6。

**规模基线**　统一采用 [切换基线](rust-cutover.md) 的 139,646 行手写生产代码，其中 Python 为 73,731 行。

## 引擎与终端

父 Agent 和控制台共用启动解析、派发、追问、终止和历史服务。旧版默认开启七个内置 profile。Rust 服务按受信配置启用引擎，便携包首次启动只配置 `pwsh`。七种引擎仍全部必验。六个 Agent 均迁移 `ask`、`bypass`、原生对话恢复和按引擎开关的 Hub 审批评审。只有 Codex、Claude 的 `auto` 用原生审核，其余解析为 `ask`。恢复保留显式会话覆盖，否则取当前 profile。拒绝不支持的会话 MCP、额外根和压缩阈值组合。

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

核对点为 [session_manager.py](../session_manager.py) 的 `_builtin_profiles`、`resolve_launch`、`create_session`、`build_resume_launch`，以及 `session_mcp_config.py`、`spawn_extra_roots.py`、`compaction_threshold.py`、`test_native_records.py`、`test_completion_state.py`。额外根最多 8 个。启动、出队和恢复均检查工作目录和额外根的真实位置与受保护目录，拒绝经过联接或符号链接的路径。上下文用量覆盖前述五个支持额外根的引擎，未知值显示未知。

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

**审批归属**　按 [test_approval_deny_reason.py](../test_approval_deny_reason.py)、[test_hub_v2_commands.py](../test_hub_v2_commands.py) 和 `respond_to_interaction` 核对。Agent 批准不完整命令先返回 `incomplete_command_cannot_approve`。实际启用评审并要求原则时，L0–L4 升级均要求 Agent 在批准或拒绝时提交有效 `approval_principle`，包括影子评审、后端不可用、评审槽满及自动答复确定未写入。原生自动审批模式、未启用评审的规则或普通提问本身不产生此要求。所有 Agent 拒批另需具体 `deny_reason` 或等效 `custom_input`。缺项依次报 `principle_required`、`deny_reason_required`，均不按键。人工卡片两项可选，普通问题不套用拒批规则。保留拒绝记录、一次性/会话/组原则及冲突撤销。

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

- **3A 引擎**　服务生成绑定 `{task_id,session_id,session_instance,turn_id}`。终端按实例隔离，观察结果携带完整绑定，写库还要匹配原修订。OMP 首轮仅开放 bash，模式 ask 或 auto 均映射 write，评审关闭。现场 `omp.exe` 由启动器派生。接受启动进程本身，或已核验父子关系、映像名和创建时间的直属 `omp.exe`。卡片记录 root_pid 和 native_pid，确认时将日志 PID 留存到会话以便崩溃核实。原生请求与可见焦点、框体和选项一致才发布卡片，批准还须核对完整工具调用。提交输入意图后再次核验。引擎确认要求原生会话、日志进程、调用、命令和实际决定一致，完成还须工具结果和原生终止消息。拒绝理由入审计并回传给引擎，见阶段 3A 的“拒绝理由”。
- **3B 客户端**　`GET /api/commands/C1` 取原回执，`GET /api/wait/{handle}?timeout=25` 取最新状态。创建回执为 `accepted`，含完整绑定、wait_handle 和当前地址生成的 wait_url。等待结果为 waiting、ask、unconfirmed、undelivered、done 或 failed。Codex 存活的同轮异步问题可在 done 后唤醒 ask，答复待证时返回 unconfirmed，最终文本和完成时间不变。MCP `list_subagents` 可传 `session_id` 精确筛选当前可见会话。ask 的 requests 含 session_id、request_id、tool、command、options、option_digest、principle_required。焦点、命令或选项变更须换 request_id。`incomplete_command:true` 仅允许带理由拒绝，批准返回 403 `incomplete_command_cannot_approve`。批准用 `{"decision":"approve"}`。已提交的启动和关闭意图可能先返回 starting 或 closing，结算后分别为 accepted 或 failed、closed。答复回执的 delivery 为 unconfirmed、confirmed 或 failed。回执的 revision、status 和 error 为命令最后提交时的会话快照，命令成败看 state，当前会话状态另查 wait。input_count 累计成功入队的非空终端写入次数，崩溃窗口内仅代表已落库下限。例如拒绝一次后另行粘贴反馈并按回车，确认回执和 approval_resolved 各显示当时的 1，完成和归档时为 3，实际审批只有一次。旧回执保留当时的计数。未知送达时只查回执和证据，禁止重放。重启换端口后沿用句柄。权限按配置的 actor 映射，命令体不接受 actor、程序路径或环境覆盖。
- **3C 配置与历史**　隔离运行库 `runtime.db` 的 user_version 为 1，写者独占数据目录。归档 `GET /api/archive/S` 在关闭后可读，来源标识属于库。seq 在库内单调递增，revision 在会话内连续，at_ms 为 UTC 毫秒。下列字段摘录依次展示答复回执、归档事件和后续导入的审批设置，样例标识均为占位。导入样例独立于启动配置，尚无生产导入端点。

```jsonl
{"v":1,"command_id":"C2","state":"confirmed","delivery":"confirmed","session_id":"S","request_id":"R","revision":5,"status":"running","input_count":1}
{"v":1,"source_instance":"DB","session_id":"S","task_id":"T","session_instance":"I","turn_id":"U","revision":8,"archived":true,"status":"done","final_response":"HUB_DENIED","events":[{"source_instance":"DB","object_id":"S","seq":5,"revision":5,"kind":"approval_resolved","at_ms":1790000000000,"binding":{"session_id":"S","task_id":"T","session_instance":"I","turn_id":"U"},"payload":{"request_id":"R","call_id":"A","approved":false,"input_count":1}}]}
{"v":1,"agent_type":"omp","approval_mode":"ask","mode_source":"profile","approval_reviewer":false,"rules":[{"rule_id":"L","scope":"session","session_id":"S","argv":["echo","HUB_OK"],"remaining":1}],"principles":[{"principle_id":"P","scope":"session","session_id":"S","text":"只读操作"}],"audit":[{"request_id":"R","command_id":"C2","decision":"deny","deny_reason":"不执行这条命令","at_ms":1790000000000}]}
```

正常次序为 `spawn_accepted → started → approval_requested → answer_claimed → approval_resolved → turn_ended → close_requested → archived`。状态、事件和回执同事务，提交后通知。错误如 `{"v":1,"code":"key_reuse","error":"key_reuse","message":"key_reuse","retryable":false}`，HTTP 409，MCP 为 isError，CLI 非零退出。同一 actor 和命令号重试只接受相同内容。省略默认值与显式使用默认值等价，所有入口拒绝重复 JSON 键。例外是 `approval_mode`（省略表示跟随 profile，与显式 `ask` 不同）和 `approval_reviewer`（省略或 `null` 表示继承全局 `default_enabled`，与显式 `false` 不同），同号互换均为 `key_reuse`。跨主体查询返回 404。请求体上限 1 MiB，超限返回 413。阶段 2 单服务同时最多 128 个请求、64 个长等待者、32 个在管终端，满载返回可重试 503。任何契约变更先改行为样例，再联测相关入口。

## 阶段 3A 共享接口（冻结）

在阶段 2 契约上扩展，C1/C2/C3、回执、等待与归档字段不变。改动先更新本节样例。

**受信配置**　仅服务端读取。`profiles` 的键即 `agent_type`。阶段 2 的顶层 `omp` 仍可读，等价于名为 `omp` 的 profile 加固定夹具参数，两者不可同名。`args` 是受信附加参数，覆盖审批、会话目录或恢复的参数会使配置无效。

```json
{"v":1,"actor":"desktop","token":"<随机私密凭据>","clients":[],"profiles":{"pwsh":{"engine":"pwsh","enabled":true,"executable":"C:/Program Files/PowerShell/7/pwsh.exe","cwd":"W:/isolated/work","home":"W:/isolated/home"},"omp":{"engine":"omp","enabled":true,"executable":"W:/isolated/omp.exe","cwd":"W:/isolated/work","home":"W:/isolated/home","model":"fixture/hub-echo","models":["fixture/hub-echo"],"path":["C:/Program Files/Git/cmd"],"env":{},"args":[],"loopback_proxy":null,"max_concurrency":null,"bypass_approvals":false,"roots":["W:/isolated/other"],"mcp_servers":{}}},"approval":{"review":{},"agent":null},"concurrency":{"default":4,"max_queue":100,"queue_timeout_sec":0,"engines":{"omp":4},"model_groups":{"omp":{"fixture":2}}},"limits":{"terminals":128,"requests":256,"waiters":128}}
```

顶层 `actor` 是受信所有者（桌面），可查看和操作全部会话，独占 `configure`、`restart` 和交互终端 `pwsh`。`clients` 只见自己的会话。回执始终按提交者和命令号保存。

- `cwd` 是默认目录，调用方另选的 `cwd` 和 `extra_roots` 须在 `cwd` 或 `roots` 之内，先解析链接再比较，否则 400 `cwd_not_allowed`，不会自动信任。
- `mcp_servers` 只用于 Claude 和豆包，可写 `url`、`headers` 或 `command`、`args`、`env`。其他引擎从自己的 `home` 读取，写在这里会使配置无效。
- profile 另可写 `name`、`description`、`when_to_use`、`thinking_level`、`disabled_models`，前三项只供选型时阅读。
- `approval.review` 是评审限额，见 [策略说明](../terminal-core/hub_runtime/src/policy/README.md)。`approval.agent` 是担任评审的 profile，留空则评审类请求一律问人。
- 生效顺序为配置文件、已导入的旧设置、`configure`，后者覆盖前者。导入只改文件里已有且引擎相同的 profile，从不新增。导入未完成时启动失败，错误为 `import_incomplete`。某一部分无法采用时为 `imported_<部分>_invalid`，例如 `imported_routing_invalid`。不起作用的旧设置列在 `GET /api/settings` 的 `not_applied`。
- 工作目录不得位于 Hub 数据目录或任何账号目录之内，也不得包含存有令牌的 `--profile` 文件，否则同上拒绝。
- `extra_roots` 可被引擎整个写入，因此更严：须为带盘符的绝对路径，去重后不含工作目录，最多 8 个。它不得包含上述目录和文件，也不得与系统目录、`home` 内存放登录或程序状态的目录（如 `.ssh`、`.codex`、`AppData`）重叠，或包含整个 `home`。
- 启动排队的会话和恢复会话前，目录、模型、开关和绕过权限会再核对一次。目录此时成了链接，或 profile 换了引擎（409 `profile_changed`），都不会启动。

**引擎开关、账号和指引**　顶层可选字段，与导入和 `configure` 用同一结构，由 [routing.rs](../terminal-core/hub_runtime/src/routing.rs) 统一判断。

```json
{"engines":{"codex":{"enabled":true,"disabled_models":["gpt-old"],"enabled_models":[],"disabled_model_groups":[],"model_notes":{"gpt-x":"适合难题"}}},
"accounts":{"accounts":{"a1":{"engine":"codex","name":"主号","enabled":true,"home":"W:/isolated/codex-a1"}},"bindings":{"codex":{"gpt-y":"a1"}},"pools":{"codex":["default","a1"]},"policies":{"codex":{"gpt-x":"round_robin"}},"weights":{"codex":{"a1":2}},"cooldown_minutes":15},
"routing":{"revision":1,"active":"day","items":[{"id":"day","name":"日常","instructions":"先用 codex"},{"id":"spare","name":"备用","instructions":"先用 kimi"}],"policy":{"projects":{"W:/isolated/other":"spare"},"fallbacks":{"day":"spare"},"fallback_minutes":60}},
"idle_timeout_minutes":0}
```

- 账号只支持 Codex 和 AGY，`home` 是该登录自己的目录，只能写在配置文件里。Hub 只传目录，不读其中内容。导入的账号没有 `home`，补上之前不可用。与文件中另一引擎的账号同名时不采用。`default` 是 profile 自带的登录。
- 选登录的次序为模型绑定、账号池、`default`。池策略有 `round_robin`、`weighted_random`、`usage_balanced`，最后一种结合近期原生用量和在途轮次，证据过期回到轮询。
- 引擎报告额度用尽后，该登录休息 `cooldown_minutes`，AGY 按模型分别计算。仅本轮引擎错误可以触发 AGY 额度处理，冷却仅作用于本轮显式选择的模型。模型未知时不扩大为整账号冷却。终端中的提示可能来自工具输出，单靠画面得到的 `screen_notice` 只用于诊断，不计额度也不切换路由。AGY 启动和绑定只识别 low、medium、high、xhigh 后缀，显式 thinking_level 优先。重启后从本地数据库恢复 Codex 的用量读数，过期读数不参与均衡。旧冷却的 minimal 和 max 仍按基础模型计算。旧 Hub 尚未到期的冷却（导入的 `usage.cooldowns`）按原时间继续有效。不会自动重跑失败的一轮。池中全部休息或停用时为可重试的 503 `accounts_exhausted`。固定账号停用时为 409 `account_unavailable`，不换号。
- 指引先匹配最长项目目录，再用 `temporary`，最后用 `active`。所用指引的账号在 `fallback_minutes` 内用尽过，就改给 `fallbacks` 中的备用。指引是给父 Agent 的文字，不强制选型。
- 派生 profile 的模型下线后停用，所有者可改选或移除。模板缺失、引擎变更或同名冲突时隔离旧引用，不继承新程序权限。登录和指引在派发时定下并随会话保存，恢复时沿用。排队后启动、发消息和恢复前都重查开关，已停用则拒绝，不会换成别的。
- 开关、冷却和轮转位置都来自数据库，重启后仍有效。

**HTTP**　全部带 Bearer。静态资源例外，它不含凭据，仅校验 Host、Origin。

| 入口 | 结果 |
| --- | --- |
| `GET /api/sessions?limit=200&offset=0&after=SEQ&timeout=25` | `{v,seq,total,sessions:[会话]}`，活动在前。带 `after` 时等到有更新的事件或超时。可按 `archived`、`agent_type`、`session_id`、`q`（标题或任务）、`since`、`until`（毫秒）筛选，`total` 是筛选后的总数。所有者的列表末尾接导入的历史 |
| `GET /api/sessions/{sid}/events?after=SEQ&limit=200` | 该会话的运行轨迹 |
| `GET /api/profiles?cwd=DIR` | `{v,profiles:[{id,engine,enabled,available,reason,name,description,when_to_use,model,models,model_notes,thinking_level,capabilities,running,queued,limit}],concurrency,load,routing}`，不含路径、参数和环境。`routing` 是此目录现用的指引 `{id,name,source,revision,until_ms,instructions}` 或 null，`source` 为 `global`、`temporary`、`project`、`fallback` |
| `GET /health` | `{ok:true,v:1}`。所有者另见 `socket_dropped_bytes`：本次启动以来，各终端连接因读得太慢而丢掉的字节总数，断开后不减，与历史淘汰量无关。以 `--desktop` 启动时，所有者还可见 `desktop:true` |
| `GET /api/desktop/summary?after=SEQ&timeout=25` | 仅所有者，其他身份 403 `owner_only`。`{v,seq,counts,waits}`：未归档会话的计数，以及所有者自己的会话在等的请求，不含标题、任务或路径。长轮询同 `/api/sessions` |
| `GET /api/settings` | 仅所有者。`{v,settings,not_applied,load}`，`settings` 与 `configure` 同结构。账号带 `state`（`ready`、`disabled`、`home_undeclared`、`home_missing`）和 `resting`，不含目录和评审后端 |
| `GET /api/approvals?limit&offset&since&until&agent_type&session_id` | 跨会话的审批审计 `{v,total,decisions,totals}`，`totals` 按来源、决定和状态计数。客户端只见自己的会话 |
| `GET /api/sessions/{sid}/screen` | `{session_id,session_instance,screen,screen_rev}` |
| `POST /api/sessions/{sid}/terminal-ticket` | `{url,session_instance,expires_at,input}`。30 秒单次票据，沿用 Core WS 帧，绑定页面来源和终端实例。`input:false` 由 Core 强制只读，Agent 终端一律如此，输入改走命令。只有所有者的 `pwsh` 为 `input:true`。会话换实例后重新取票 |
| `GET /api/sessions/{sid}/approvals` | 该会话的审批设置、原则、评审和审计记录 |
| `GET /api/wait/{handle}` | 单会话同阶段 2。组句柄 `wg_…` 见下 |
| `GET /api/archive/{sid}` | 含归档时的终端尾屏 `terminal`，无可靠快照时为 null |
| `GET /api/dispatch-pauses` | 仅所有者，含各暂停范围的独立修订 |
| `GET/PUT /api/routing-critic`、`POST /api/routing-critic/probe` | 仅所有者，查看、更新路由评审配置或探测后端，不返回密钥 |
| `GET /api/sessions/{sid}/routing-review?turn_id=…` | 按会话权限查询该轮评审，无记录为 null |
| `GET /api/sessions/{sid}/transcript`、`GET /api/sessions/{sid}/git` | 读取原生轮次摘要，或由所有者按需读取 Git 状态 |

会话对象在阶段 2 字段上增加 `agent_type`（profile id）、`engine`、`model`、`read_only`、`resumable`、`exit_code`、`queue`（`{ticket,messages,position}` 或 null，`messages` 为排队消息数）、`title`、`route`（派发时的指引）、`error_detail`（引擎的错误原文，最多 1024 字）、`notice`（不影响结果的提示，如降级，或断链后第几次续接 `{relink,at_ms}`）。列表另含 `task`、`cwd`、`thinking_level`、`approval_mode`、`created_at_ms`、`updated_at_ms`、`ended_at_ms`，所有者另见 `owner` 和 `account`。`status` 新增 `queued`。`paused` 表示暂停新派发和出队。`needs_takeover:true` 时不接受新答复，已认领的仍等原生证据。归属变化后单句柄重新鉴权，组中有成员不可见则整组不可见。对仍在途或已被新卡替换的未确认答复，最终文本不能证明送达，也不能据此开始新轮。移交取消原排队消息并清理其唤醒，未领卡在 `handoff` 或 `needs_takeover` 事件用 `previous_request_id` 与 `request` 关联新号。未送达消息仅由命令本人消费。终端退出即停止草稿核验，未证实的清空仍记 `unconfirmed`，不阻塞新终端。

排队消息确定未送达时，等待返回 `{"state":"undelivered","messages":[{"session_id":"S","message_id":"C","reason":"account_unavailable"}]}`。同一等待句柄取走一次，先处理未答请求。消息通知不表示轮次结束，继续等原句柄并核对消息回执。

MCP `initialize` 的 `instructions` 是 [parent_guide.md](../terminal-core/hub_runtime/src/cli/parent_guide.md)。`list_agent_profiles` 接受 `cwd`，`list_subagents` 接受上面的筛选项。

**命令**　仍为 `{v,command_id,action,target,payload}`。

| action | target → payload | 说明 |
| --- | --- | --- |
| `spawn_subagent` | 无 → C1 字段加下方可选项 | 满载时回执 `queued`，启动后转 `accepted` 或 `failed`。5 秒内未启动完返回 `starting`，凭 `wait_handle` 继续等，勿换命令号重派 |
| `spawn_subagents` | 无 → `{tasks:[C1 payload],mode:"all"\|"any"}` | 先整批校验。成员命令号为 `C1.0`、`C1.1`…，返回 `members` 和组句柄。成员可能仍是 `starting` 或 `queued` |
| `create_wait_group` | 无 → `{handles:[…],mode}` | 组合已有句柄 |
| `send_to_subagent` | `{session_id}` → `{text}` | 空闲时开新轮，运行中排到本轮之后。回执 `queued → accepted/failed/cancelled` |
| `resume_subagent` | `{session_id}` → `{text}` | 进程仍在则同上，否则凭已核实的 `native_session` 起新实例。旧终端或适配器还在收尾时，等它结束才启动，此间不占排队名额，可用 `cancel_queue` 取消，回执同派发 |
| `clear_session_draft` | `{session_id}` → `{expected_revision}` | 仅所有者。空闲 Codex 明确有草稿时列表标 `can_clear_draft`。复核当前输入框后按一次 Ctrl+C，持续确认清空才回 `cleared`。状态变化回 409 `stale`，无法确认时保留 `unconfirmed`，不可重发 |
| `cancel_queue` | `{session_id}` → `{}` | 只取消未启动的会话或消息，否则 409 `not_queued` |
| `interrupt_subagent` | `{session_id}` → `{}` | 由引擎提供按键或原生中断。有未决审批时 409 `answer_required`。`accepted` 只表示已受理，以这一轮的 `interrupted` 为准。引擎此刻还接不了（如消息正在输入）时，Hub 先记下，能接时只发送一次，事件 `input_ended` 带 `kept:true`。这一轮先结束则作废 |
| `respond_to_subagent` | `{session_id,request_id}` → 答复 | 下列恰选一种：`decision`、`option_index`（从 1 起）、`answer`、`custom_input`。只能选卡片 `options` 中的项，`approve_session` 也只在引擎写明其范围并列出时可用，永久授权从不提供。Agent 拒绝须带 `deny_reason`，要求原则时批准须带 `approval_principle`，否则 403。所有者和引擎自己的提问不受此限 |
| `respond_to_subagents` | 无 → `{answers:[{session_id,request_id,…}]}` | 最多 50 项，成员命令号同上，返回逐项 `results`，坏项不影响其他项。同一身份先原子预留全部成员号，冲突时整批返回 409 `key_reuse`。逐项失败为 `rejected` 或 `failed`。中断后未受理项为 `not_accepted`。同号重试只读原回执，也可查 `GET /api/commands/{id}` |
| `configure_approvals` | `{session_id}` → `{approval_reviewer,gate_mode,rules,auto_approve_once_prefixes,revoke_principles}` | 字段均可选，只改本会话 |
| `pause_dispatch`、`resume_dispatch` | `{scope_kind,scope_id}` → `{expected_revision}` | 仅所有者，首次为 0。scope 取 all、actor:名称、profile:名称、engine:名称，task 取服务端 task_id |
| `release_control`、`handoff`、`delete_archive` | `{session_id}` → `{expected_revision,owner?}` | 仅所有者，取最新会话修订。接管时 owner 必须已获信任。删除仅限无在途操作的本地归档，保留去重键 |
| `configure` | 无 → `{profiles,concurrency,approval,engines,accounts,routing,idle_timeout_minutes}` | 仅所有者，按字段合并并持久化，`null` 删除，不改配置文件。停用会取消其排队项，原因在 `error_detail`。改 `routing` 须带当前 `revision`，否则 409 `revision_conflict`，回执含新的 `routing_revision`。临时指引写 `routing.temporary:{id,minutes}`。profile 只能改 `enabled`、`model`、`thinking_level`、`disabled_models`、`max_concurrency` 和三项说明，可用 `create_profile`、`remove_profile` 管理派生模板。账号可改 `name`、`enabled`，另有 `accounts.add` 和 `accounts.clear_cooldown`，不可指定程序、密钥或登录目录 |
| `restart` | 无 → `{}` | 仅所有者。未用 `--supervised` 启动为 409 `restart_unsupervised`，有未结束轮次为 409 `busy`。回执 `restarting`，`sessions` 列出全部未归档会话的 `{session_id,status}`，进程以 75 退出。新进程恢复完成后同一回执为 `restarted`，每项改为 `{session_id,state}`：状态未变为 `kept`，否则（含丢了排队消息的）为 `lost` |
| `desktop` | 无 → `{op,auto_upgrade,exe,sha256,staged}` | 仅所有者，`op` 为 `restart`、`preview` 或 `replace`，见下文“桌面管道” |

以下命令用不同命令号提交。暂停范围与会话修订分别核对。

```jsonl
{"v":1,"command_id":"P1","action":"pause_dispatch","target":{"scope_kind":"scope","scope_id":"actor:parent"},"payload":{"expected_revision":0}}
{"v":1,"command_id":"P2","action":"resume_dispatch","target":{"scope_kind":"scope","scope_id":"actor:parent"},"payload":{"expected_revision":1}}
{"v":1,"command_id":"H1","action":"release_control","target":{"session_id":"S"},"payload":{"expected_revision":4}}
{"v":1,"command_id":"H2","action":"handoff","target":{"session_id":"S"},"payload":{"expected_revision":5,"owner":"agent-b"}}
{"v":1,"command_id":"K1","action":"clear_session_draft","target":{"session_id":"S"},"payload":{"expected_revision":7}}
{"v":1,"command_id":"D1","action":"delete_archive","target":{"session_id":"S"},"payload":{"expected_revision":12}}
```

开启路由评审后，同号同规格仍在评审时返回 503 `review_pending`，此时回执查询可能为 404。可稍后用原命令号和原内容重试。整批被拒返回 409 `routing_audit_rejected`，回执为 `rejected`，重启后仍有效。首个拒绝响应仅向原提交者返回各被拒项的一次性 `review_token`，回执和重试均省略。确需覆盖时换新命令号，保留原规格并在被拒项补上该凭据及具体 `routing_override_reason`。不可将凭据写入 brief 或日志。

派发可选项：`title`（最多 200 字，默认取任务首行）、`model`、`thinking_level`、`cwd`、`approval_mode`、`approval_reviewer`。`auto_approve_once_prefixes` 仅支持 OMP 和 AGY。下列只有部分引擎支持，其余返回 400 `setting_unsupported`，不会静默忽略。

| 选项 | Claude | Codex | OMP | 豆包 | AGY、Kimi |
| --- | --- | --- | --- | --- | --- |
| `mcp_servers`：`{名称:{url,headers}}`，调用方不能给命令 | 是 | 是 | 否 | 是 | 否 |
| `strict_mcp_config`：只用本次给出的服务器 | 是 | 否 | 否 | 是 | 否 |
| `disabled_mcp_servers` | 是 | 是 | 否 | 否 | 否 |
| `extra_roots` | 是 | 是 | 是 | 否 | 是 |
| `compaction_threshold`：`{unit,value}`，`percent` 为 1–99，`tokens` 至少 1000 | `percent` | `tokens` | 两者 | 否 | 否 |

`approval_mode` 为 `ask`、`auto` 或 `bypass`。`auto` 只有 Claude 和 Codex 支持，其他引擎按 `ask` 运行。显式 `bypass` 须 profile 允许，否则 403 `bypass_not_allowed`。省略时由 profile 决定：`bypass_approvals` 为真即 `bypass`，否则 Claude 与 Codex 为 `auto`、其他引擎为 `ask`，恢复和排队启动时按当时的 profile 重算。会话和审计记的都是实际运行的模式。

错误码保持具体，HTTP、MCP 和 CLI 一致。除上文外还有 400 `model_not_allowed`，409 `profile_disabled`、`engine_disabled`、`model_disabled`、`account_unavailable`、`preset_in_use`，503 `queue_full`。

**终端交互**　AGY、Kimi 的中断在按键前重读屏幕，面板上不猜测按键，只有要求传播的尺寸变化才调整终端并重看。Kimi 和 AGY 在 ask 模式下仍会遵守用户自己配置的 allow 规则（AGY 同时以 `agentMode: "auto"` 运行，仅钳制 `toolPermission: "always-proceed"` 以防静默全放行），可能免出 Hub 卡。可查 capabilities.user_rules_can_skip_hub_cards。AGY 拒绝可能同时取消同批工具，理由是否送达单独看反馈回执。

**拒绝理由**　引擎自己的拒绝框能带理由时随答复送出，否则等本轮结束，由 Hub 另开一轮告知，内容只说明拒绝和理由（事件 `feedback_started`）。引擎报告了理由的下落时，答复回执另有 `feedback`，为 `pending`、`delivered`、`failed` 或 `unconfirmed`，与 `delivery` 分开，失败不重发。调用方新发的消息排在它之后。

**断链续接**　引擎与自己的服务断开时，Hub 只凭适配器的证据自动续接，目前只有豆包会报告。

- `retryable:true`：提示已送达，没有未结操作。Hub 用原会话续接，只发一句“从断开处继续”。
- `unsent:true`：回车确定没有发出，记录里也没有这段文字。Hub 由新进程重新送出同一段文字，这时可以还没有会话标识。
- 两者都没有：不自动续接，原因在 `error_detail`，由调用方核对后决定。
- 答复、按键、拒绝理由和已送达的任务从不重发。

- 间隔 1.5、5、15 秒，调用方每说一次话最多 3 次，同一会话 30 分钟内最多 6 次。多个会话同时断开时，相隔至少 2 秒逐个启动。
- 等待期间状态仍为 `waiting`，原 `wait_handle` 一直有效。次数用完，或还有未确认的答复时，本轮以 `service_link_lost` 失败，可手动恢复。
- 等待期间调用方可以 `interrupt_subagent`、终止或自己发 `resume_subagent`，之后不再自动续接。Hub 重启也会结束等待。
- 旧进程退出后才启动新进程。

组等待返回 `{v,wait_handle,mode,state,requests,members:[会话等待结果]}`。任一成员待审批即为 `ask`，优先于其他成员完成，未答时每次都重现。`all` 等全部结束，`any` 有一个结束即 `done`。成员失败不改变组的 `done`，须逐项检查 `outcome`。

**启动参数**　`hub serve` 加可选 `--assets DIR`（该目录含 `index.html`，另映射到 `/static/`）、`--supervised`。`--shutdown-on-stdin-close` 位置不限。桌面应用再加 `--desktop`，它必须与前两项同用，缺一即报用法错误。

**桌面管道**　`--desktop` 把标准输入输出变成 Hub 与桌面之间的专用管道，每行一个 JSON，最长 16 KiB，格式见 [desktop.rs](../terminal-core/hub_runtime/src/desktop.rs)。

- `desktop` 命令先记回执 `accepted`，再作为一行写到 stdout。同号同内容只返回回执，不会再发，省略的默认值视为相同。没有桌面、桌面已断开或已有 8 条未读时为 409 `desktop_unavailable`，不留回执，可用原命令号重试。命令号最长 120 字符。
- 桌面从 stdin 逐行报告进展，只能改动所有者的 `desktop` 回执。过长、不完整或无关的行一律忽略。终态不再变，只有 `unconfirmed` 可由之后的确切结果改写。
- 写管道失败的请求记为 `unconfirmed`。Hub 重启时未到终态的也是，由桌面补报。
- 读写各用一个线程，桌面不读也不会拖住 HTTP 或会话。关闭 stdin 仍是停止信号，之前的报告先保存。
- 管道句柄不可继承，Hub 自己的标准输入输出改接 `NUL`，所以子进程拿不到管道。

**引擎**　见 [Adapter](../terminal-core/hub_runtime/src/engines/mod.rs)，每个引擎导出 `create() -> Box<dyn Adapter>`。

- 环境由 `engines::environment(profile, 实例目录)` 从零构建，不继承 Hub 环境，再加引擎自己的变量。
- `observe` 只报原生证据，绑定不符整份丢弃。未落库的事实由服务端保留重试，适配器不必重发。`request` 除身份字段外由服务端生成 `request_id`、`at_ms`、`held` 和 `advice`。
- 文件变更通知不可靠：写入方不关闭文件时，Windows 可能迟报或不报新行。有轮次的引擎必须用 `poll` 定时复查。
- `watches_screen` 为假时不渲染屏幕，也不因输出而观察。
- `input` 先落库再写一次，按轮次和全文去重。确定一个字节都没写进终端时撤销这条记录（事件 `engine_input_refused`），并以 `extra` 的 `{"action":"input_refused"}` 告知适配器，旧按键随即作废，只有重新看过屏幕才能再提议。需要先粘贴后回车时分两次给出，回显稳定后再给 `"\r"`。
- 消息可能仍留在输入框时，在 `error` 旁报 `draft:true`。服务端结束该进程并取消其排队消息，会话可恢复，不会在旧文字后面接着输入。进程已不能再用时报 `gone:true`，服务端同样结束它，但不影响续接。
- `native_session` 首次出现即固定为该会话的续接标识。恢复时 `spawn` 含 `native_session` 和 `native_instance`（首个实例目录名），适配器须拒绝接到其他对话。
- 进程自行退出时，未结束的一轮会用最后一屏再观察一次（`pid` 为 0）。只采用其中的 `error`、`trace` 和 `unsent`，不凭它认定完成、批准或会话标识。
- 重新送出 `unsent` 的文字时，`spawn.relaunch_of` 是上一个实例的目录名，适配器须先据此确认那段文字没有送达，再输入。
- `recover` 前由 `engines::for_recovery` 创建适配器。只有这时才传入受信 profile，取自当前配置，不取自记录。profile 已删除、停用、换了引擎或模型被停用时传 `null`，适配器只能读本地记录。
- 恢复时读不到引擎记录会再试几次，仍读不到就按 `interrupted` 结束并在事件中注明，不阻止 Hub 启动。
- `close` 在自己的线程运行，不耽误其他会话。它返回之前，同一会话不会启动新进程。Hub 退出时各会话并行关闭。
- `extra` 收到 `{"action":"interrupt"}`，返回 `{"input":"…"}` 或已由原生接口处理的 `{}`。此刻接不了时返回 `WouldBlock`，服务端稍后再问。

`hub audit --replay` 按请求重算策略。新归档中，工作区内无路径参数、无规则和原则、无近期决定的简单命令可附最小化判定依据。仅当主体、分类、阶段和理由吻合才计作已验证。旧档及证据不足的场景列出缺项，无法确定时返回 `undetermined`。不重放模型或输入。

**审批策略**　`policy::evaluate(settings, context, request) -> {action,reason,rule_id?}`，`action` 为 `approve`、`deny` 或 `ask`，其余按 `ask`。服务端只对完整请求采用 `approve`，且与人工答复走同一次占用、投递和原生确认。

- 启用评审或前缀后，新请求先由策略处理，此时等待方看不到它（`held`）。策略答不了才公开，并在 `advice` 写明原因。人可以抢先答复。
- 评审是 `approval.agent` 的一次派发，归内部主体所有，占用并发名额，客户端不可见。它一旦申请或用过工具，评审即作废并转人。超时、被拒、模型故障或重启同样转人，从不重发，原因写入 `advice` 和审计。
- 评审会话必须没有任何工具，由引擎参数强制并经原生记录核实，不靠提示词。目前只有 Claude 能做到，它在固定的空目录 `runs/review` 中运行。`approval.agent` 用其他引擎时，请求一律转人，原因为 `reviewer_not_isolated`。这个标记只由服务端设置，调用方写入会被拒绝。
- 策略依据当前这一轮的任务或追问判断。换轮、追问和恢复后，旧意图和旧评审都不再有效。答复者的身份取自登录凭据，不看请求内容。
- 引擎在确认前换了卡片时，旧答复记为 `unconfirmed`，不会再按键，也不会让原则生效或退还预算。
- `principle_group_scope:true` 使原则在同一次 `spawn_subagents` 派出的会话间共享，单独派发的会话没有组。
- `hub audit --replay` 用 `hub_runtime::replay::evaluate` 重算导出的记录，只读。记录中没有当时的规则、预算和路径事实，缺少依据的一律标为 `undetermined`。
- 数据库版本为 4，审批账本、登录用量与业务状态在同一事务提交。用量行保留一周。

### 引擎状态

“实测”指真实 CLI 经 Hub 服务运行，模型为本机桩，不涉及账户和外网。

| 引擎 | 批准、拒绝 | 中断 | 关闭后续接 | 说明 |
| --- | --- | --- | --- | --- |
| OMP | 实测 | 实测 | 实测 | 另测多轮、并发、崩溃恢复和评审 |
| PowerShell 7 | 不适用 | 实测 | 不支持 | 仅所有者可用，实测 84 个并开 |
| Claude、Kimi、AGY | 实测 | 实测 | 实测 | 各一条主流程，更多项由适配器自测 |
| Codex | 实测 | 实测 | 实测 | 另测额度用尽、换登录和备用指引，以及 Hub 崩溃后从守护进程读回结果。首次启动守护进程常超过 5 秒 |
| 豆包 | 实测（真实 CLI 2.41.1 + 模拟 CLI） | 实测（真实 CLI 2.41.1 + 模拟 CLI） | 实测（多轮 `assignment.md` + 模拟恢复） | 已完成离线未登录边界（18/18）与真实账号实测：`AskUserQuestion` 选答与 `trajectory.jsonl` 回执、`ask_risky` 不透明卡 403 防盲批 + `deny`/`◇ Reject · Handled`/`[Hub Feedback]` 投递、终止前 `Esc` 回收共享服务子进程、模型自主 `hub mcp --bridge` 与桥接回收 |

### 已知限制

- 豆包的 MCP 连接随会话关闭。另有多个 CLI 共用的后台服务，Hub 目前不能证明自己独占该服务。即使本地队列为空，检测到服务降级后也会跳过自动停服并记录原因（`external_exclusivity_unproven`），保持 fail-closed（经阶段 5 确认不作为阻塞项）。
- 豆包 CLI 2.41.1 在 `--permission-mode ask_risky` 下对高风险命令仅绘制自然语言安全提问（审批前不在屏幕或 `trajectory.jsonl` 中展示原始命令行），Hub 按既有防盲批红线标为 `incomplete_command: true` 并拒绝自动批准（HTTP 403 `incomplete_command_cannot_approve`），仅允许带理由 `deny`（并由 `◇ Reject · Handled` 确认后送出 `[Hub Feedback]`）；完整结构化 `AskUserQuestion` 卡与显式路径/命令卡可正常审批。
- AGY 和 Kimi 的 `ask` 会为写文件、改文件和命令出卡片，工作区内外相同，由两个适配器各自对真实 CLI 验证。AGY 的只读命令和工作区外的读取也会出卡片。Kimi 用户自己的 `allow` 规则仍会免卡片放行。
- AGY 拒绝一项会同时取消同一步里的其他调用。拒绝是否成立与反馈是否送达分别判断。`feedback` 按原生证据返回 delivered、failed 或 unconfirmed，未确认时不要重发。
- 窗口太小、卡片显示不全时只能拒绝。子 Agent 的页面打开时，AGY 和 Kimi 不接受中断。 AGY 的子任务请求如果连拒绝选项也显示不下，`input_refused` 会记录 `helper_hidden`，回执显示 `failed` 和放大终端的提示。这种拒绝没有输入，卡片仍可答复。相同命令号只会取回原回执。
- 本地受信配置可启用 `routing_critic` 和 `approval.review.backend`。需要认证时仅接受本机显式授权的协议及地址。未接纳的旧配置列在 `not_applied`。路由评审后端故障留痕放行，审批评审故障转人工。
- OMP 的命令框被截断或命令含多行时只能拒绝，不能批准。
- OMP 会话结束时会结束它启动的全部进程，包括脱离终端的后台进程。旧版不会。
- `restart` 前须先结束所有轮次和打开的 `pwsh`，否则为 409 `busy`。空闲会话的终端会关闭，可续接。
- 没有向策略提供 MCP 工具标注，相应请求问人。
- 豆包的追问、恢复和续接文字前有 `[Hub Turn: …]`，用于核对轮次。它不提供 `approve_session`。
- OMP 的规则和前缀按它自己的写法比较路径，如 `C:/work`，不是 `C:\work`。

### 复验

在 `terminal-core` 运行单元测试，其余在仓库根目录运行。`TEMP`、`TMP` 须指向工作树内的隔离目录，`AppData` 下的临时目录会使一项策略测试失败。

```bash
cargo test -p hub_runtime --offline --locked -j 2
cargo test -p conpty_session --features test-hooks --offline --locked -j 2
cargo build -p hub_runtime --bin hub --offline --locked -j 2
python -I -B -X utf8 tools/rust_dispatch.py          # engines choices turns shell queue crash recover policy
python -I -B -X utf8 tools/rust_dispatch.py load     # 84 个终端、60 个长等待，单独运行
python -I -B -X utf8 tools/runtime_e2e.py
python -I -B -X utf8 tools/rust_cli_smoke.py
python -I -B -X utf8 tools/rust_doubao_test.py       # 模拟 CLI
```

`engines` 需要本机装有四个 CLI，`engines:kimi` 只测一个。`choices` 和 `recover` 需要 Codex。各用例的文件在 `.local-build/service` 下自动清理。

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

**复验**　在 `terminal-core` 用隔离 TEMP/TMP 执行 `cargo build --locked --offline -p hub_runtime --bin hub` 和 `cargo test --locked --offline -p hub_runtime -- --test-threads=1`。标为 `ignored` 的检查分别需要合成输入、真实引擎或父测试进程。只通过相应夹具按名称运行。PowerShell 7 终端往返单独执行 `cargo test --locked --offline -p hub_runtime --lib -- --ignored --exact pwsh::tests::terminal_round_trip`。真实引擎须使用空白测试目录和隔离的本地模型。Kimi、AGY 的适配器矩阵还要求宿主外部断网。

回到仓库根运行 `python -I -B -S -X utf8 tools/runtime_e2e.py --hub <hub.exe>`。已有 MCP 2.x 时可加 `--sdk <受信的 site-packages>`，直接载入指定目录，跳过 `.pth` 启动钩子。两种方式都用本机 [OMP 夹具](../tools/omp_fixture.py)。用 `tools/rust_dispatch.py --hub <hub.exe> <用例>` 可对同一份发布档逐项复验。模拟豆包和 Codex 的本机 HTTPS 检查使用 [临时证书](../tools/rust_tls_fixture.py)，可用 `--openssl <openssl.exe>` 指定已核验的工具。

**实测边界**　PowerShell 终端往返、退出和进程回收为真实进程。两种 MCP 入口各跑批准与拒绝，每轮两个 CLI 并发重试同一答复。`fx.verify()` 核验一次原生询问和处理、工具结果、`HUB_OK` 或 `HUB_DENIED`，服务重启后核对同一组八条事件。故障注入由 Rust 测试子进程用文件模拟终端接收，在转交前、转交后、日志 PID 不符、原生记录落盘后、确认已提交但终态未提交五个场景直接退出保留 SQLite WAL。标准入口另测异键抢答、丢弃应答后重连、超载和长等待停机。旧轮次、旧进程、日志错误和 SQLite 事务回滚用内部测试验证。

**首审回归记录**　同一套 HTTP/MCP 检查在修复前七项失败，修复后七项通过，覆盖重复 Origin、重复 JSON 键、默认值重试、命令号、两端超时参数和确认修订。额外在隔离库用 SQLite 触发器分别拒绝真实启动与归档事件，解除后各只提交一次。监督管道关闭释放 64 个长等待，独立控制台启用 Ctrl+C 后也可中断单个长等待，均在服务重启前核对归档。截断长命令取仓库终端实录，多行命令和观察器失效由 Rust 测试构造。input_count 计量 Core 写入成功次数，终端实际处理由 OMP 原生记录交叉核对。

**依赖核查**　[锁文件](../terminal-core/Cargo.lock) 固定 axum 0.8.9、Tokio 1.54.1、reqwest 0.12.28、rusqlite 0.40.2 和 bundled SQLite。Windows 目标离线构建，`cargo tree -p hub_runtime` 不含 PyO3。
