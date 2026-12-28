# 构建桌面版

## Windows 便携版 EXE

便携版使用 Tauri/Rust 构建，入口脚本在 `desktop/scripts/build-portable.ps1`。在 Windows PowerShell 中执行：

```powershell
cd desktop
pnpm install --frozen-lockfile
pnpm build:portable
```

构建分两步：先把 `terminal-core` 的 `hub.exe` 编译到 `terminal-core/target/x86_64-pc-windows-msvc/release`，再连同控制台页面嵌入桌面壳。
两者使用同样的路径重映射，并用 `-Ctarget-feature=+crt-static` 静态链接 C 运行库，因此目标机器不需要 VC++ 运行库。编译都带 `--target`，这些参数不影响构建脚本和过程宏。

嵌入的文件以 `desktop/portable/payload.txt` 为准，`hub.exe` 是其中唯一的程序，
门禁会拒绝任何 Python 文件、安装引导或启动 Python 的入口。

已有可信的 release `hub.exe` 时，可以用绝对路径指定，跳过第一步。它也必须经过路径重映射并静态链接 C 运行库，否则通不过隐私门禁：

```powershell
$env:HUB_DESKTOP_HUB_EXE = "W:\build\hub.exe"
pnpm build:portable
```

构建脚本本身会用 Python 检查版本号和生成发布清单，成品不包含也不需要 Python。

需要 Node.js、pnpm、Rust MSVC 工具链和 Windows WebView2 开发环境。首次构建会编译 Rust 依赖，后续构建会使用 `desktop/src-tauri/target` 的增量缓存。

构建要在正常的交互式 Windows 桌面会话（`WinSta0\Default`）里运行。离屏或无头会话里，`tauri-build` 生成的 `build-script-build` 可能以 `0xc0000142 (STATUS_DLL_INIT_FAILED)` 失败：它静态链接了 `shell32.dll`、`ole32.dll`，在那种会话里无法完成 DLL 初始化。

默认构建使用一个 Cargo 任务以控制资源占用；机器资源充足时可以提高并行度：

```powershell
$env:CARGO_BUILD_JOBS = "16"
pnpm build:portable
```

成品写入 `desktop/dist`：

- `mcp-agent-hub-<version>-windows-x64-portable.exe`
- 同名 `.sha256` 校验文件
- 同名 `.privacy.json` 隐私门禁报告
- 同名 `.zip`（EXE、中文说明和示例配置）

构建会先扫描源码资源和 `hub.exe`，完成后再扫描 EXE：构建路径、用户名、机器名、凭据、PE 调试记录，以及导入表里是否还有外部 C 运行库。任一检查失败都不会发布成品。

检查成品（无窗口、独立目录和端口，不碰正在使用的 Hub）：

```powershell
python -B desktop/scripts/test-portable-payload.py --exe desktop/dist/mcp-agent-hub-<version>-windows-x64-portable.exe
```

在断网的干净 Windows Sandbox 里检查首次启动、首屏、鉴权、终端、单实例、重启、托盘和退出：

```powershell
desktop/scripts/start-portable-sandbox.ps1
```

脚本会打开一个沙箱窗口，最多等 15 分钟（`-TimeoutMinutes`），检查完沙箱自行关机。全部通过时退出码为 0，有失败为 1，超时为 2。已有沙箱打开时拒绝运行，不会动它。加 `-PrepareOnly` 只生成配置，加 `-KeepOpen` 检查后保留沙箱。

候选包以只读方式映射，结果和截图写入 `desktop/src-tauri/target/sandbox-<编号>/output`。检查期间不要操作沙箱窗口，托盘检查会使用沙箱内的鼠标。

## 普通安装版

仍可在 `desktop` 目录执行：

```powershell
pnpm install --frozen-lockfile
pnpm build
```

这条命令生成原有 Tauri/NSIS 安装版；需要单文件便携 EXE 时使用 `pnpm build:portable`。
