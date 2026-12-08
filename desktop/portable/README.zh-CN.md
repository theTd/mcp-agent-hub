# MCP Agent Hub 单 EXE 便携启动版

双击 `mcp-agent-hub-<版本>-windows-x64-portable.exe` 即可启动。EXE 内置 Hub 后端、前端和资源，不依赖源码仓库，不内置 Python 安装包，无需管理员权限。

## 首次启动

1. 检查本机 Python，优先使用显式配置的解释器、有效缓存，以及 Python Launcher、PATH、注册表和已安装 uv 能找到的本地解释器。探测 uv 时禁止自动下载。
2. 验证 CPython、x64 和创建隔离环境的能力；当前锁定依赖支持 Python 3.11～3.14，更新的版本需待依赖兼容验证后加入支持清单。
3. 使用兼容的本机 Python 创建 Hub 专用环境；不向系统 Python 安装包，不修改系统 PATH。
4. 仅当没有兼容的本机解释器时，下载固定的 CPython 3.12.13 独立运行时，校验 SHA-256 后展开到 AppData，不执行系统安装。
5. 安装经过哈希校验的锁定依赖后启动 Hub。后续启动复用环境；准备完成后可离线启动桌面和本地 Hub，AI 服务仍可能需要网络。

首次下载失败时，启动页显示原因，可以修复网络或配置后点击“重试”。网络错误不会触发额外的 Python 下载。已有有效缓存会保留；没有完整缓存时不能保证离线首次启动。

## 运行要求

- Windows x64，系统已有 Microsoft Edge WebView2 Runtime。本包不携带 WebView2。
- 首次准备可能访问 PyPI 和 GitHub 上 Astral python-build-standalone 的固定发布文件。支持标准代理环境变量；不会跳过 TLS 或哈希验证。
- AI CLI 仍需自行安装和登录，EXE 不携带 CLI、凭据或个人会话。

## 配置与数据

默认不需要填写仓库或 Python 路径。EXE 可以随意移动，以下数据留在当前电脑：

- 桌面配置：`%APPDATA%\mcp-agent-hub-portable\config.json`。
- 日志：`%LOCALAPPDATA%\mcp-agent-hub-portable\logs`，包括 `desktop.log`、`hub.log`、`bootstrap.log`。
- 内嵌程序资源、隔离 Python 环境、下载缓存：`%LOCALAPPDATA%\mcp-agent-hub-portable\portable`。
- 更新状态、暂存包、升级日志与 CLI 回执：上述 `portable\updates`（`state.json`、`downloads\`、`attempts\<restart_id>\`、`cli\<request_id>.result.json`）。
- 便携版数据库、运行配置：上述 `portable\data` 目录。
- Hub profiles：上述 `portable\data\agent_profiles.json`，不读取安装版的 profiles。
- Hub 只接受本机 `Host`（`127.0.0.1`、`localhost`、`[::1]`，端口任意；重复或缺失的 `Host` 一律拒绝）和本机页面发来的 `Origin`（同一端口；空值、`null`、重复值一律拒绝），其他请求 403。要在前面套反向代理时，用 `HUB_ALLOWED_HOSTS`（逗号分隔，`host[:port]`，端口部分会被忽略）和 `HUB_ALLOWED_ORIGINS`（逗号分隔的完整 origin，如 `https://hub.example` 或 `https://hub.example/`）把代理加进白名单；写错的条目会在启动时打一条警告后丢弃，不支持 `*` 通配，两个变量默认只允许本机。
- AI CLI 登录和历史：由各 CLI 按原有方式管理。

Hub 端口默认 `4444`，`config.json` 的 `port` 可以改。**端口被占用时直接报错并指出占用者：不会往后换端口，也不会连接那个端口上已有的 Hub**（便携版始终只跑自己的内嵌 Hub）。`config.json` 的启动字段只有可选的 `python`、`port` 两个，例如 `{"port":4500}`；`config.example.json` 不是空对象，它把下文「自动更新」里那六个更新字段的**默认值**都写了出来（`auto_update`、`auto_download`、`auto_apply_on_restart` 为 `true`，`update_channel` 为 `"stable"`，`update_check_interval_minutes` 为 `360`，`update_feed_url` 为 `null`），照抄即可，删掉哪个字段都等同于用它的默认值。默认端口仍是 `4444`，解释器仍自动探测。

便携版始终使用内嵌 Hub。旧 `repo_dir`、`AGENT_HUB_REPO`、`AGENT_HUB_PYTHON`、`AGENT_HUB_PORT` 不影响便携版；不读取或迁移安装版配置、数据库和 profiles。

明确指定的 Python 不可用时会报错，请修正或删除 `python` 覆盖后重试。解释器被卸载、依赖变化或缓存损坏时会重新准备环境。程序不会自动迁移旧仓库中的会话数据库。

## 自动更新

便携版会自己检查新版本并在后台下载，只在要停下来换 EXE 的时候才向你确认一次。

1. **检查**：默认每 6 小时读一次官方发布清单 `latest.json`。清单里有 `version`（SemVer）、`tag`、`channel`、`platform`、`published_at`，以及 `exe` 的 `name`、`url`、`bytes`、`sha256`。只有比当前版本新、同一 `channel`、且不在 `failed_versions` 里的版本才可用。
2. **下载**：`auto_download` 打开时，发现新版本就在后台下到 `portable\updates\downloads\`（`<stage_id>.part` 边下边核对字节数，完整后校验 SHA-256 再提升为 `<stage_id>.exe`），两样都通过才算 `staged`。下载失败只记录原因，不挡使用，下次检查会重试。
3. **通知**：发现新版本、下载完成、升级开始、升级结束（成功/失败/回滚）都会出现在托盘提示、Windows 原生通知和控制台顶部的 banner 里。点「稍后」只记住你不想现在装，不会伪造下一次检查时间；之后仍可从托盘「检查更新」或控制台顶栏的「检查更新」再来。
4. **换 EXE**：真正的替换只发生在**重启**时，并且要求 `auto_apply_on_restart` 为 `true`（关掉就只能手动应用）：
   - 冷启动：正常启动时若发现可用的暂存包，桌面壳会先拉起一个「已知可运行」的 helper 副本并让出自己，由 helper 换好 EXE 再拉起新版本；
   - 托盘菜单：有暂存包时是「优雅重启并升级到 v{版本}…」，没有包时是「优雅重启 Hub（保留会话）」；选带升级的那项会先弹一次原生确认，确认后交给 helper；
   - 控制台顶栏「重启并升级…」：向 `POST /api/hub/desktop-update/request` 发 `action: "prompt"` 加 `stage_id`/`version`，确认弹窗仍由桌面壳出；
   - CLI `restart`：走桌面更新桥的 `/cli`，带 `candidate` 时由桌面壳先升级再重启；`--no-auto-upgrade` 明确拒绝这一趟的升级。
   - 换完文件后，helper 用 `<新 EXE> --update-boot <restart_id>` 试运行新版本；它启动 Hub 并写出 `ready.json` 才算成功，写不出来就回滚到 `<exe>.bak`，再用 `--update-rollback <restart_id>` 把旧版本拉起来。日志在 `portable\updates\attempts\<restart_id>\journal.json`，计划是同一目录下的 `restart_plan.json`（`version: 2`），helper 是同一目录下的 `helper.exe`——它是**当前这份已知可运行 EXE 的副本**，目标 EXE 坏掉时它仍然能跑。
5. **失败与回滚**：`journal.json` 记录 `phase`（`prepared` → `authorized` → `swapping` → `booting` → `committed`，失败走 `rolling_back` → `rolled_back`）与 `error`；试运行写不出 `ready.json` 就用 `<exe>.bak` 回滚。失败过的版本按「去掉 build metadata 的 SemVer」记进 `portable\updates\state.json` 的 `failed_versions`，之后自动检查、下载、重启应用都会跳过它，**同一个版本连手动 `replace-exe` 也会被拒（`failed_update_version`）**；要恢复就等一个修复后的新版本，或用**托盘菜单**（只在托盘里，控制台没有这一项）的「手动选择 EXE 升级…」指向那个新 EXE。

控制台与 CLI 看的是同一份状态：`GET /api/hub/desktop-update` 的 `activity`（`idle`、`checking`、`available`、`downloading`、`verifying`、`staged`、`applying`、`backoff`、`failed`、`rolled_back`、`recovery_required`，没有便携版更新目录时是 `unsupported`）、`available_version`、`staged_version`、`auto_apply_eligible` 和 `error_code`。CLI `status` 里的 `desktop_update` 就是它的摘要。

`config.json` 里与更新有关的字段都可省略：

| 字段 | 默认 | 含义 |
|---|---|---|
| `auto_update` | `true` | 关掉后不再自动检查与下载；托盘或控制台的「检查更新」仍可手动触发 |
| `auto_download` | `true` | 发现新版本后自动在后台下载 |
| `auto_apply_on_restart` | `true` | 重启时自动应用已暂存的更新；关掉后重启不会自动换 EXE，需要你显式应用（控制台顶栏「重启并升级…」，或 `hub_graceful_restart.py replace-exe --staged`——后者要求桌面更新桥在线） |
| `update_channel` | `"stable"` | 只接受同 channel 的清单（`stable` / `prerelease`） |
| `update_check_interval_minutes` | `360` | 自动检查间隔，15–10080 分钟 |
| `update_feed_url` | `null` | 自定义清单地址：必须 HTTPS 且指向本仓库的 `latest.json`；`null` 表示官方地址 |

## 桌面行为与排查

安装版和便携版使用独立的单实例身份、通知和开机启动注册，可同时运行。重复打开便携版只激活便携版窗口。关闭窗口会隐藏到托盘，退出请使用托盘菜单。移动 EXE 后需要重新设置已启用的开机启动。

启动失败时先看错误页和 `bootstrap.log`。下载或安装失败请检查网络、代理和磁盘余量；端口被其他程序占用时修改端口。缺少 WebView2 时请安装微软的系统 WebView2 Runtime。升级相关问题先看 `portable\updates\state.json` 与 `updates\attempts\<restart_id>\journal.json`；状态是 `recovery_required` 时，先跑 `<portable>\updates\attempts\<restart_id>\helper.exe --recover-update <restart_id>`（这是那次事务保留的已知可运行副本，目标 EXE 坏了也能执行），它不在了再手动把 `.bak` 换回旧 EXE。

可运行 `EXE --portable-prepare-only` 只准备、检查环境而不打开窗口或启动 Hub；成功退出码为 0，结果记录在 `portable\prepared.json`、`portable\launch.json`，故障记录在日志中。该诊断方式不会停止已有 Hub。

## 从源码构建

在 `desktop` 目录运行 `pnpm install --frozen-lockfile`，再运行 `pnpm build:portable`。
输出单 EXE 到 `desktop/dist`，同时提供带说明和示例配置的可选 ZIP。打包不下载或携带 Python；首次运行按上述规则准备环境。默认单个 Cargo 编译任务，可通过 `CARGO_BUILD_JOBS` 调整。

完整的构建前置条件、并行编译设置、产物清单和普通安装版命令见仓库 [`docs/BUILDING.md`](../../docs/BUILDING.md)。

构建使用逐文件资源清单和路径重映射；发布前扫描原始资源及 EXE 的 ASCII、UTF-8、UTF-16 和 PE 调试记录，拒绝构建机路径、用户名、机器名及凭据。扫描未通过不更新发布文件。成品旁提供 `.privacy.json` 和 `.sha256` 检查记录。

`pnpm build` 继续生成原有 NSIS 安装版。源码后端未指定 `HUB_DATA_DIR` 时仍使用原数据位置；该变量可将数据库和运行配置放到独立目录。
