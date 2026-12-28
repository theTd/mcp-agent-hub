# MCP Agent Hub 单 EXE 便携版（Rust 候选）

双击 `mcp-agent-hub-<版本>-windows-x64-portable.exe` 即可启动。EXE 内含桌面壳、`hub.exe` 和控制台页面，不需要 Python、VC++ 运行库、源码仓库或管理员权限，也不会下载或安装任何运行环境，首次启动可以断网。

## 运行要求

- Windows x64，系统已有 Microsoft Edge WebView2 Runtime。本包不携带 WebView2。
- AI CLI 需自行安装和登录，EXE 不携带 CLI、凭据或个人会话。AI 服务本身仍需要网络。

## 数据位置

EXE 可以随意移动，数据留在当前电脑，与 Python 版（`mcp-agent-hub-portable`）和安装版的目录、端口、通知和开机启动注册完全分开，可以同时运行，也不会读取或迁移它们的数据：

- 桌面配置：`%APPDATA%\mcp-agent-hub-rust-portable\config.json`
- 日志：`%LOCALAPPDATA%\mcp-agent-hub-rust-portable\logs`（`desktop.log`、`hub.log`）
- 便携版运行目录为 `%LOCALAPPDATA%\mah-r\portable`。其中包括
  - `resources\<内容标识>`：展开后的 `hub.exe` 和页面，启动时逐字节核对，损坏时重新展开
  - `private\hub-profile.json`：Hub 配置和本机访问凭据，仅当前用户和 SYSTEM 可读。**不要外发或提交**
  - `data`：会话数据库、归档和托管账号的私有目录。仅当前用户和 SYSTEM 可访问，**不要外发或提交**
  - `launch.json`：当前 Hub 的进程与端口记录，不含凭据
  - `updates`：更新状态、暂存包和升级日志

首次启动会创建带归属标记的运行目录。若 `mah-r` 已存在且无法确认属于本便携版，启动会停止。请核对原目录的用途，不要删除、接管目录或复制标记。旧版设置与历史沿用原迁移流程。

Windows 下，Codex 托管账号要求解析后的 `data` 绝对路径（含盘符）不超过 **58 个 UTF-8 字节**，中文按实际字节计。控制套接字上限为 107 字节，已为账号目录和固定后缀预留 49 字节。超限时添加账号会返回 `account_home_too_long`，不会写入该账号。自定义部署可选择更短、具有相同访问保护的本地数据目录。启动服务和本地登录必须共用同一个 `--data-dir`。已有数据请先停服并按迁移流程处理，移动 EXE 不会缩短数据目录。

## 配置

`config.json` 可以不存在，`config.example.json` 是更新相关字段的默认值，端口可以自己加：

| 字段 | 默认 | 含义 |
|---|---|---|
| `port` | `4455` | Hub 端口。被占用时报错并指出占用者，不会换端口，也不会连接那个端口上的程序 |
| `auto_update` | `false` | 自动检查新版本。候选版默认不联网 |
| `auto_download` | `false` | 发现新版本后自动下载 |
| `auto_apply_on_restart` | `true` | 下次启动应用时，自动换上已下载并校验过的版本 |
| `update_channel` | `"stable"` | `stable` 或 `prerelease` |
| `update_check_interval_minutes` | `360` | 自动检查间隔，15–10080 分钟 |
| `update_feed_url` | `null` | 自定义清单地址，必须是 HTTPS 且指向本仓库的 `latest.json` |

引擎在 `private\hub-profile.json` 的 `profiles` 里配置，首次启动只生成使用系统 PowerShell 的 `pwsh`。

## 访问控制

Hub 只监听 `127.0.0.1`，每个接口都要求本机凭据，不写入网址、命令行、环境变量或日志。`private\hub-profile.json` 里有两种：

| 字段 | 谁用 | 权限 |
|---|---|---|
| 顶层 `token` | 桌面壳，以及你本人运行 `hub restart` 时 | 全部会话、设置、重启和替换程序 |
| `clients` 里 `parent` 的 `token` | 父 Agent 和它的命令行 | 只能看到和操作它自己启动的会话 |

父 Agent 一律用 `parent` 的凭据：

- MCP：`http://127.0.0.1:<port>/mcp`，请求头 `Authorization: Bearer <parent 的 token>`
- 命令行：设置 `HUB_API_URL=http://127.0.0.1:<port>` 和 `HUB_TOKEN=<parent 的 token>` 后运行 `hub.exe`

早先生成的配置没有 `clients` 时不会自动补上。退出应用后加入 `"clients":[{"actor":"parent","token":"<至少 16 个随机字符>"}]`，不要与顶层 `token` 相同。

控制台窗口不持有这两种凭据，只拿到本次运行有效的窗口凭据，Hub 重启后自动更换。用普通浏览器打开时需要手动填写。

## 桌面行为

- 重复打开只会激活已有窗口。关闭窗口会隐藏到托盘，退出请用托盘菜单，Hub 和它启动的会话随之结束。
- 桌面壳异常结束时，Windows 会一并结束 Hub 进程树。应用只会结束自己启动的 Hub，包括上次意外留下的那一个。
- 「优雅重启」在还有未完成的轮次时会被 Hub 拒绝，不会中断它们。
- 移动 EXE 后需要重新设置开机启动。

## 升级

**离线升级**　托盘菜单「手动选择 EXE 升级…」，在弹出的对话框里选本机的新版 EXE。不需要联网，也不受已跳过版本的限制。选中的文件必须是本软件的便携版、更新协议相同、不是曾经升级失败的版本，核对期间不能被其他程序修改。不符合的文件不会替换现有程序。

**关闭自动升级**　检查和下载默认就是关闭的。再把 `auto_apply_on_restart` 设为 `false`，已下载的版本也只在手动确认后才会替换。改动在下次启动应用后生效。托盘的「优雅重启」只重启 Hub，从不替换程序。

**命令行**　`hub.exe` 在 `resources\<内容标识>` 下，用顶层 `token`：

| 命令 | 作用 |
|---|---|
| `hub restart --command-id R1` | 重启。有已下载的更新且 `auto_apply_on_restart` 为 `true` 时一并换上 |
| `… --no-auto-upgrade` | 只重启，不升级 |
| `… --staged` | 换上已下载并校验的更新 |
| `… --replace EXE [--sha256 HEX]` | 换成本机磁盘上的 EXE |
| `… --dry-run` | 只预览，不运行候选文件，也不改任何东西 |

同一命令号只执行一次，结果用 `hub receipt R1` 查询。

从本机文件升级时，无论来自托盘还是命令行，都要先在本机弹窗里核对路径、版本和 SHA-256 并确认。确认之前不会运行这个文件。网页和 AI 会话不能指定要替换的文件。

除自动应用外，替换 EXE 只发生在确认后的重启过程中。原 EXE 先保留为 `<exe>.bak`，新版本必须真正启动 Hub 并就绪才算成功，否则自动换回旧版本，日志在 `portable\updates\attempts\<restart_id>\journal.json`。状态是 `recovery_required` 时，运行同一目录下的 `helper.exe --recover-update <restart_id>`。

Python 版与 Rust 版之间不能互相升级：两者的更新协议不同，会在替换文件之前拒绝。

## 排查

启动失败时先看错误页和日志。端口被占用时修改 `port`；缺少 WebView2 时安装微软的 WebView2 Runtime。

`EXE --portable-prepare-only` 只展开并核对资源，不打开窗口、不启动 Hub、不占用端口，成功时退出码为 0。

## 从源码构建

见仓库 [`docs/BUILDING.md`](../../docs/BUILDING.md)。
