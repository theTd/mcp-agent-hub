# 首次切换故障演练

这是 Windows 开发测试。按 [冻结手册](rust-cutover.md) 在工作树私有目录模拟便携版，入口固定指向这一目录。输入为只读的公开程序、依赖和可选候选文件。脚本没有安装、接入现用服务或发布的选项。生产服务、导入、命令与等待均由 Rust 执行。旧进程和测试驱动才使用 Python。

## 复跑

在工作树根用 PowerShell 7 运行。用 [旧包复跑说明](rust-cutover.md#离线复跑与阶段-5-接口) 中同一组 `$python`、`$resources`、`$packages`，分别指向基础 CPython 3.14.7 x64、固定 PAYLOAD_ID 的公开程序目录、锁定的 site-packages。保留基线 Git manifest 对象，准备好 `PATH` 中的 `omp.exe`。不运行安装器。

下例每次只运行一种构建。保留 `$hub = $null` 使用默认 debug。复测 release 时取消下一行的注释。若验收已解包候选，将该行改为工作树内解包所得 `hub.exe` 的完整路径。只使用已核实来源的文件，不传安装目录、桌面 EXE 或在用实例。

```powershell
$hub = $null
# $hub = Join-Path $PWD.Path 'terminal-core\target\x86_64-pc-windows-msvc\release\hub.exe'
$dir = New-Item -ItemType Directory -Path ".local-build/cutover-tmp-$PID" -ErrorAction Stop
$prior = $env:TEMP, $env:TMP, $env:PYTHON_DOTENV_DISABLED
try {
    $env:TEMP = $env:TMP = $dir.FullName
    $env:PYTHON_DOTENV_DISABLED = '1'
    if ($env:TEMP -ne $dir.FullName -or $env:TMP -ne $dir.FullName -or $env:PYTHON_DOTENV_DISABLED -ne '1') {
        throw "隔离环境不匹配"
    }
    if ($null -eq $hub) {
        & $python -I -B -S -X utf8 tools/test_rust_cutover.py --resources $resources --packages $packages
    } else {
        & $python -I -B -S -X utf8 tools/test_rust_cutover.py --resources $resources --packages $packages --hub $hub
    }
    if ($LASTEXITCODE) { throw "演练失败" }
} finally {
    $env:TEMP, $env:TMP, $env:PYTHON_DOTENV_DISABLED = $prior
    if (-not (Get-ChildItem -LiteralPath $dir.FullName -Force)) { Remove-Item -LiteralPath $dir.FullName }
}
```

默认串行。追加 `--case 名称` 可单独复验一行。成功须退出码 0，完整矩阵还须有 8 条 PASS。旧夹具的独立运行和单元测试命令见冻结手册。临时目录与 OMP 夹具自动清理，保留控制台的构建摘要、用例和结果即可。切勿保存临时授权、终端会话或命令正文。

省略 `--hub` 时读取 `terminal-core/target/debug/hub.exe`。指定路径须为本工作树内的普通文件，拒绝相对路径、`..`、重解析点及备用数据流。脚本只复制这个文件，核对输入复制前后的 SHA-256 和副本摘要。候选目录中的其他资源、配置、数据库均不参与启动。每次运行的程序、数据、工作目录和 OMP 夹具均留在唯一的 `.local-build/cutover-*` 临时目录内。导入、服务及 CLI 使用该目录内已核对摘要的副本。

用 `--case precommit` 可单独核对构建、运行期互斥和两份旧包。成功的 Rust MCP 握手须返回 `serverInfo.name = agent-hub`，并且编译时版本与工作树 `VERSION` 一致。提前拒绝的用例没有成功握手，不能单独证明版本。版本相同的 debug 和 release 用实际文件摘要区分。

## 测什么

只读 Git 对象 `01e4e76:desktop/portable/payload.txt` 确定 94 个文件，核对旧包整体摘要。依赖只按对应 requirements.lock 的 69 项和各自 RECORD 取文件，排除站点启动脚本、缓存和站点目录外的路径，校验摘要和版本。测试控制进程仍使用工作树测试脚本、隐藏窗口辅助函数和 JobTree。旧服务另以 `-I -B -S` 启动。工作树内的模块搜索路径只允许落在本次启动的旧包内，`server.py`、`tools/hub_wait.py` 和本机扩展须来自该包的 `legacy` 子目录。旧服务自报版本须为 1.3.7，进程、目录和端口须与实际启动一致。复用外部基础解释器和标准库。等待后代进程清零再收回目录。这里验证了导入来源和启动路径，未在文件系统层禁止所有源码读取。

先启动隔离旧 Hub，A 在真实 ConPTY 等待批准，B 排队。沿用旧夹具的调用方停发中间件，队满、出队、空闲各拦 10 次新请求，按请求编号放行审批并取回两轮结果。关停后逐一比对会话、轮次、句柄、结果编号、内容、审批和收件箱。保留同一份停写种子，每组单独注入，未完成本组回退核对前不换种子。

| 用例 | 注入与判据 |
| --- | --- |
| unfinished | 旧库增加一项未结束的 V2 任务。Rust 按会话拒绝 |
| approval | 旧库增加一项开放的 V2 请求。Rust 按会话拒绝 |
| uncollected | A 已标已读，父端丢失这轮领取记录。导入拒绝，旧服务重启后从原句柄重新领取 |
| import | 只破坏送入导入器的配置副本。导入失败，以上四组均实际启动 Rust 服务并要求返回 `import_incomplete` |
| selfcheck | 旧目录已经退出活动路径，隔离自检副本的配置无效。实际服务拒启 |
| entry | 同一服务用正确凭据成功握手，再按候选 MCP 注册中的错误凭据请求，须返回 401 |
| precommit | 旧包移走、新包未发布时切换进程直接退出。先在独立回退目录派发，再恢复原路径并重新派发 |
| committed | 已发布时切换进程直接退出，独立重启只走 Rust。完成新单、审批和归档后再杀服务，重启核验不重放 |

前七组每次先逐文件核验旧包和配置，再经模拟桌面配置启动旧服务。用匹配 MCP SDK 握手、列工具、派发新的 R，执行旧包 `tools/hub_wait.py`，要求得到 `done-R` 并在两个旧库核对三个不同的会话、句柄、结果和各自轮次。既有 A、B 不得重新启动。旧引擎为合成程序，审批登记及完成上报由测试夹具调用旧接口。调用方身份由夹具提供，不扫描宿主的其他进程。每单一轮，复用同一等待句柄的多轮导入另见 `tools/test_rust_import.py`。

`precommit` 在 `active` 缺席期间，把停写的 `backup` 整包复制到 `rollback-pkg`，核对路径、摘要、修改时间和文件链接数，只把合成引擎路径改指该包自己的脚本。回退包使用独立的锁、依赖、主目录和两库。原地派发、领取、停机对账后，要求 `active` 仍不存在且备份不变。随后恢复 `active`，两次 R 的会话、句柄和结果编号均须不同。该检查包含在原用例中，完整矩阵仍输出 8 条 PASS。

## 提交点和观察范围

- 模拟环境用 `prepare.lock`、`updates/apply.lock` 和 `data.lock`。模拟旧壳和切换进程都取 `data.lock`。以私有硬链接让 Rust 的 `File::try_lock` 实际争用同一文件，须拒绝启动。新库也在待发布目录用 `hub.lock` 验证冲突。旧版裸 Python 进程不认壳锁，不能据此声称已封住实际旁路。
- Rust 自检服务和发布后的模拟服务就绪后，再以同一程序、配置和数据目录、独立随机端口启动第二个服务。要求退出码 3、标准输出为空、错误为 `data_in_use`。原服务须仍通过认证健康检查并能继续处理请求。
- 只导入快照，核对输入摘要、配置、历史与逐轮交付证明。自检和入口探测用待发布目录的单独副本。提交前活动路径为空，新库尚无 `runtime.db`。候选目录包含已刷盘的 `commit.json`，记录旧版标识、备份位置、新程序摘要和导入报告。将候选目录同卷改名为 `active` 是模拟的唯一提交点。未发布的记录不生效。恢复进程不接收故障名称，依据活动路径和记录决定方向，状态矛盾时失败。此处模拟进程突然死亡，未测试物理断电与磁盘写缓存。
- 原入口是三份合成的 `desktop.json`、`mcp.json` 和 `cli.json`。测试启动器读取程序、数据目录和受信配置，客户端按动态回环端口消费地址和命令。移走旧包后实际执行原脚本路径须报文件不存在。未操作或验证真实 Tauri、注册表、快捷方式、托盘、更新助手、实际客户端配置、跨进程缓存或系统级停发。
- 提交后使用本机真实 OMP 和无账号回环模型桩。用 SQLite 触发器中止一次真实派发事务，核对 HTTP 503、查询回执 404、会话及事件零行、运行目录为空。解除注入后同号 MCP 派发，CLI 等待，丢弃 HTTP 审批答复后查回执，同号重试。核对一次原生处理、工具结果和 HUB_OK。终止服务后从原入口重启，先验证 `wait_url` 对应本次端口与原句柄，再按同一命令号复查会话、句柄、审批、八个事件、原生日志及会话全文，备份文件摘要及修改时间不变。
- `commit.json` 由演练驱动读写，Rust 自身只校验导入就绪等运行前提。八组未覆盖矛盾目录布局、损坏标记或导入失败后原目录重试。审批在途崩溃另见阶段 2/4 的测试。正式阶段 4 还需候选包联调和性能复测，阶段 5 需用最终包复跑并核对所有引擎、入口和无 Python 环境。不得用于实际切换。
