# 单 EXE 便携版交付记录

## 2.0.0 全量 Rust 重写（阶段 1–6 完成，已现网部署验收）

日期：2026-12-28～2026-12-29。开发分支：`feat/rust-runtime-1227`（基线 `01e4e76`，合并至 `master` 并发布 `v2.0.0`）。

### 最终成对便携候选包（P9）

构建目录（未入库）：`.local-build/pack/runs/83083bdce54e4ce2864a64fa9810ad58/`（于 `WinSta0\Default` 离线构建，隐私门禁与自探针均通过）。

- `hub.exe` SHA-256：`f733170d0ff3f90f7d877a4618991502e1c9c7f7194e06a07b5601666d3eadc6`
- `Desktop A`（`A/mcp-agent-hub-1.3.7-windows-x64-portable.exe`）SHA-256：`be17000b9bbceb9ff17db22099966e78ea92cc723e1f5fa00488a56c046c85e3`
- `Desktop B`（`B/mcp-agent-hub-1.3.7-windows-x64-portable.exe`）SHA-256：`c04690b95fabbfffd9553608bdd17662d72707831eed06ee5c40c85fedeaa6aa`
- `payload_id`：`7ec539fd42837fe3fbcb0e75541e98ccda25b712187a1a1ba174e85b6ef1ab38`
- 载荷规模：**23 项成员，0 个 Python/PowerShell 旧运行时文件**；静态 CRT 链接（无外部 VC++ 运行时依赖），仅需系统 WebView2。
- Wave 0 前端产物：`static/dist/wave0.mjs`（`70fd9626c247bba5c52640fe3bbd0ba5836e475515ac5b9a12797ffd0d4615f8`）、`static/dist/wave0.css`（`f31be39764ac058b30cbd8f067339c262851ec2280a2cbdb290df93f066deda2`）。

### 代码规模与阶段 5 清理统计（`count-scope.py`）

- 生产代码总计：**104,585 行**（较 `01e4e76` 基线 **139,655 行**净减 **35,070 行 / −25.1%**）。
- Python 生产代码：**0 行**；PowerShell 生产代码：**0 行**；旧运行时独有代码：**0 行**。
- 已移除根目录 162 个旧 Python 模块/测试、`terminal-core/hub_terminal_core`（PyO3 扩展）、`Start-AgentHub.ps1`、`desktop/portable/{bootstrap.ps1,requirements.in,requirements.lock,runtime.json}` 及 8 个退役工具脚本；保留 5 个活跃单测与 `01e4e76` 首切回滚演练能力（通过 `git cat-file blob` 按需隔离暂存）。

### 最终 P9 验证记录

- 便携载荷与隔离检查（`desktop/scripts/test-portable-payload.py --package-only`）：**12/12 通过**。
- Rust CLI 冒烟（`tools/rust_cli_smoke.py`）：**12/12 通过**。
- 豆包模拟套件（`tools/rust_doubao_test.py`）：**18/18 + `after: ok` 通过**。
- 运行时端到端（`tools/runtime_e2e.py` raw + `--sdk`）：**7/7 + 2/2 通过**。
- 历史数据导入与旧版实机排空重启演练（`tools/test_rust_import.py --rehearsal`）：**17/17 通过**。
- 首切失败回滚演练（`tools/test_rust_cutover.py`）：**8/8 通过**（`unfinished`、`approval`、`uncollected`、`import`、`selfcheck`、`entry`、`precommit`、`committed`）。
- Cargo 全量套件（`cargo fmt --check`、workspace `--lib` 跳过 `https_never_becomes_plain_text`、`--bins`、`--test '*'`、`conpty_session --features test-hooks`）：**全绿**；`desktop/src-tauri` 常规与 `--features portable`：**234/234 通过**。
- 仓库静态与前端门禁：`tools/version_sync.py --check`、根单测 **47/47**、`test-portable-privacy.mjs` **23/23**、`test-console-update.mjs` **43/43**、`console-ui` `tsc --noEmit` + `vitest` **968/968** 全绿。
- 实机真账号 **Doubao CLI 2.41.1**（隔离临时 Hub `127.0.0.1:0`，不动现用 `127.0.0.1:4444`）：**4/4 通过**
  - Case 1：工作区外风险操作 `incomplete_command: true` → HTTP 403 `incomplete_command_cannot_approve` → `deny` → 主代理原生 `trajectory.jsonl` 安全拒执回执 → `[Hub Feedback]` → `FEEDBACK_DENIED_OK`（目标目录完好）。
  - Case 2：中文标题 `"请选择环境"` `AskUserQuestion` 选中 `production`（验证 UTF-8 修复与主代理精确解析匹配）→ Turn 1 `CHOSEN:production` → Turn 2 续聊 `FOLLOWUP_OK_241`。
  - Case 3：`terminate_subagent` 触发无同意风险的 `cancel_before_kill`（仅发 `Esc`、跳过缓存帧、统一总超时上限）终止共享服务 `doubao.exe --type=service` 下的脱管 `pwsh.exe`（PID `14448`）并归档。
  - Case 4：模型触发 `hub.exe mcp --bridge` 返回不可伪造的上游 profile `probe_93b4_upstream`，干净轨迹回复且桥接文件与回环端口回收。
- 阶段 4 性能基准（P6 对比 `01e4e76`）与视觉门禁：均已由用户审批定案（D5 共享服务空闲自动回收维持 fail-closed 不纳入阶段 5 阻塞门槛；P6 实拍视觉签收通过）。

### 独立复核记录

- **R1（`codex-758362da`，`codex/gpt-6.3-astra` / `medium`）**：审出 4 项阻塞缺陷（B1 屏幕伪造回执、B2 后置原生归属与精确匹配、B3 `assignment.md` 归属/边界/截断锚点、B4 终止路径不得发 `Enter`）与 5 项非阻塞项（NB1–NB5）。
- **R2（`doubao-034c2ec6`，`DS/max`）**：确认 **B4 与 NB1–NB5 全部 PASS**，检出 `engines/doubao/` 内 4 项窄范围缺陷（中文标题 UTF-8 切片 panic、`Screen::fate` 正文伪造、`Record.calls` 跨轨迹键冲突与 `open_calls`/绑定态子串匹配、`is_main_assignment` 与 `apply()` 子代理抢绑）。
- **第 2 轮收口**：上述 4 项均在 `engines/doubao/{screen,record,mod,tests}.rs` 内窄范围修复并附先败后过回归单测（`engines::doubao::` 80/80 PASS），随后重建 **P9** 完成全量门禁与 4/4 实机真账号 Doubao 2.41.1 复验（含中文 `"请选择环境"` 实机通过）。

### 阶段 6 现网切换与实机验收（2026-12-29）

- 停旧版 1.3.7 Python 便携版前确认活跃会话 0、待写 0；持旧 `data.lock` 冻结完整离线回退包（含旧 EXE、Roaming 配置、数据与客户端配置原件），原 12.36 GB 旧库只读留存未改动。
- 切换部署 P9 Rust 便携版监听 `127.0.0.1:4444`（经 `explorer.exe` 常驻 `WinSta0\Default`）、NTFS 受限 `private\hub-profile.json`（7 引擎原生 `.exe`、完整模型目录、9 套路由预设 rev 63、AGY 主号、并发 `doubao: 15 / codex: 25`、内存直迁 DPAPI 外部评审密钥）、Windows 开机自启与 3 处 MCP 客户端（Antigravity、Codex、OMP）Bearer 鉴权，并落盘持久提交标记。
- 实机验证：`/health`（`desktop: true, ok: true`）、无凭据 `401`、父端 `/api/settings` `403 owner_only`、`/api/routing-critic/probe` `ok: true`；现网 MCP 派发真实 `doubao` 任务通过 `routing_critic`（`verdict: "MATCH"`）、经 `hub.exe wait` 取回结果并归档；执行 `hub.exe restart --no-auto-upgrade` 托管优雅重启后归档完整保留、活跃会话 0（零重派），Antigravity MCP 实连通过。

### 限制与已知项

- 宿主机 Schannel TLS 联调单测 `https_never_becomes_plain_text` 依规则在批量回归中显式跳过。
- 本机阶段 6 实机切换使用了 P9 预发候选二进制（`1.3.7` 阶段产物）；`v2.0.0` 正式便携版由 GitHub Actions `release-portable.yml` 从带签名的 `v2.0.0` 提交干净构建并发布。

---

## 历史记录：0.1.0 便携版原型

日期：2026-11-10。开发分支：`codex/portable-release`。

## 成品

- `desktop/dist/mcp-agent-hub-0.1.0-windows-x64-portable.exe`
- 大小：5,526,016 字节；PE Machine：`0x8664`（x64）。
- SHA-256：`bfe2c7f69b8cc368ce2ecf79686302fd7095bc2a1d0ba1f445b3e2077d11b211`
- 成品、缓存及测试输出由 Git 忽略。ZIP 只有 EXE、中文说明和空白示例配置三项，不包含 Python、个人配置、数据库或凭据。
- EXE 内置 Hub 代码与前端。使用系统 WebView2，优先使用本机兼容的 CPython 3.11～3.14；没有时下载固定 CPython 3.12.13 并校验 SHA-256。
- 便携版使用独立应用身份和 AppData，不读取安装版配置、profiles 或仓库覆盖。默认端口冲突时选择 4445～4544，不连接外部 Hub。

## 当前版本验证

- Rust 回归测试：43 通过，4 项原有真实 Hub 测试保持忽略。
- Python 数据与代码分离测试：3 通过。
- 隐私扫描器回归测试：4 通过，覆盖 UTF-8、UTF-16、扫描分块边界、凭据及 CodeView/PDB 路径。
- 发布门禁：38 项明确列出的资源及实际 x64 EXE 扫描通过；检查构建机目录、用户名、机器名、凭据和 PE 调试记录。旧版 EXE 被门禁拒绝，当前成品通过。
- 实际 EXE 集成测试通过：旧安装版配置及环境变量隔离、内嵌仓库不可被覆盖、端口自动避让、显式占用端口报错、中文空格路径、移动重命名、有效缓存离线启动、Python 下载目录未创建。
- 解出的 Hub 集成测试通过：独立端口与数据、离线 xterm 资源、ConPTY、worker/poll 入口、worker bridge MCP 初始化、Claude hook 日志和正常退出。
- 非 portable Release 配置 `cargo check --locked` 通过；未重新生成 NSIS 安装器。

引导脚本的前序回归结果仍适用于未修改的下载与依赖准备逻辑：显式 Python 3.12 和自动探测 3.14 可用；模拟无 Python 时实际下载固定运行时并核对哈希；错误哈希拒绝就绪；依赖网络失败不触发 Python 下载，修复网络后可重试；中断下载可重试；失效锁指纹可修复；低磁盘阈值测试能阻止下载。中断和低磁盘测试分别使用限速与阈值调整的测试副本。

## 验证限制

最新干净 Windows Sandbox 确认没有 Python，系统 WebView2 可用；便携版内嵌启动页完成加载并进入依赖准备。用户按 Escape 停止了界面自动化，最终主界面、托盘和单实例 GUI 验收尚未完成。前序沙箱曾遇到 GitHub 直连超时，补入运行时缓存的测试不计作无缓存首次启动通过。

测试使用隔离 AppData、数据目录和端口，没有停止已有安装版 Hub。AI CLI 仍需由目标电脑用户自行安装、登录。

## 修改范围

- 便携构建、应用身份与端口选择、内嵌资源和引导环境。
- 逐文件资源清单、编译路径重映射、发布前隐私门禁及哈希记录。
- 后端 `HUB_DATA_DIR` 数据分离及 Claude hook 路径适配。
- 本地 xterm 资源和许可证，支持缓存后的离线前端启动。
- 中文使用说明、配置示例、自动化回归和可重复的 Sandbox 测试脚本。
