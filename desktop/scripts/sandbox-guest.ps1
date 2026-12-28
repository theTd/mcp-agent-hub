# Runs only inside the disposable, offline test VM. ASCII only: Windows PowerShell 5.1 reads a file
# without a BOM in the system code page. The logon command starts it; -KeepOpen leaves the machine on.
param([string]$Sha256 = '', [switch]$KeepOpen)
$ErrorActionPreference = 'Stop'
$source = 'C:\TestInput\AgentHub.exe'
$out = 'C:\TestOutput'
# Every other machine is refused here, before the first write, click or finally block. The account is
# that of the process token, not of the environment, and the folders are this run's two mappings.
$account = [Security.Principal.WindowsIdentity]::GetCurrent().Name -split '\\' | Select-Object -Last 1
if ($account -ne 'WDAGUtilityAccount') { throw 'This script is for Windows Sandbox only.' }
if ($PSCommandPath -ne 'C:\TestInput\sandbox-guest.ps1' -or $Sha256 -cnotmatch '^[0-9a-f]{64}$') { throw 'Only the logon command of start-portable-sandbox.ps1 starts this script.' }
if (-not (Test-Path -LiteralPath $source -PathType Leaf) -or -not (Test-Path -LiteralPath $out -PathType Container)) { throw 'The folders of this run are not mapped.' }
if (Get-ChildItem -LiteralPath $out -Force) { throw 'The output folder already holds something.' }
# Asking for write access changes nothing. A sharing violation would not prove a read-only mapping.
try { [IO.File]::Open($source, 'Open', 'ReadWrite', 'ReadWrite').Close(); $locked = $false }
catch { $locked = $_.Exception.GetBaseException().HResult -ne 0x80070020 }
if (-not $locked) { throw 'The input folder is not mapped read-only.' }

[Net.WebRequest]::DefaultWebProxy = $null
$checks = [Collections.ArrayList]@()
$secrets = @()
$completed = $false
$appBase = Join-Path $env:LOCALAPPDATA 'mcp-agent-hub-rust-portable'
$logs = Join-Path $appBase 'logs'
$portableBase = Join-Path $env:LOCALAPPDATA 'mah-r'
$portable = Join-Path $portableBase 'portable'
$preferences = Join-Path $env:APPDATA 'mcp-agent-hub-rust-portable'
function Save($name, $value) {
    $text = ConvertTo-Json -InputObject $value -Depth 6
    foreach ($secret in $secrets) { $text = $text.Replace($secret, '<token>') }
    [IO.File]::WriteAllText((Join-Path $out $name), $text)
}
function Check([string]$name, [bool]$ok, $detail = $null) {
    [void]$checks.Add([ordered]@{ name = $name; ok = $ok; detail = $detail })
    Save 'checks.json' $checks
}
function Wait-For([scriptblock]$condition, [int]$seconds, [switch]$WhileRunning) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        if ($WhileRunning -and $app.HasExited) { return }
        try { $value = & $condition } catch { $value = $null }
        if ($value) { return $value }
        Start-Sleep -Milliseconds 500
    }
}
function Ask([string]$path, [string]$token, [string]$body) {
    $request = [Net.HttpWebRequest]::Create("http://127.0.0.1:$port$path")
    $request.Timeout = 10000; $request.AllowAutoRedirect = $false
    if ($token) { $request.Headers['Authorization'] = "Bearer $token" }
    if ($body) {
        $request.Method = 'POST'; $request.ContentType = 'application/json'
        $bytes = [Text.Encoding]::UTF8.GetBytes($body)
        $stream = $request.GetRequestStream(); $stream.Write($bytes, 0, $bytes.Length); $stream.Close()
    }
    try { $response = $request.GetResponse() } catch [Net.WebException] { $response = $_.Exception.Response }
    if (-not $response) { return @{ status = 0; body = '' } }
    $reader = New-Object IO.StreamReader($response.GetResponseStream(), [Text.Encoding]::UTF8)
    try { return @{ status = [int]$response.StatusCode; body = $reader.ReadToEnd() } } finally { $reader.Close(); $response.Close() }
}
function Command([string]$action, $target, $payload) {
    $body = [ordered]@{ v = 1; command_id = 'sandbox-' + [guid]::NewGuid().ToString('N'); action = $action; payload = $payload }
    if ($target) { $body.target = $target }
    (Ask '/api/commands' $token (ConvertTo-Json $body -Depth 6 -Compress)).body | ConvertFrom-Json
}
function Open-Shell([string]$title) {
    # A nonempty pwsh task becomes -Command. Only the title belongs in the session list.
    $opened = Command 'spawn_subagent' $null @{ agent_type = 'pwsh'; title = $title; task = ''; leaf_worker = $false }
    if ($opened.state -ne 'accepted') { throw "No shell session: $($opened.state) $($opened.error)" }
    $opened.session_id
}
# A pane as the console opens it: one ticket, one socket, the hub's own origin. $null when refused.
function Open-Pane([string]$url, [string]$origin) {
    $socket = New-Object Net.WebSockets.ClientWebSocket
    if ($origin) { $socket.Options.SetRequestHeader('Origin', $origin) }
    try {
        if ($socket.ConnectAsync([uri]$url, [Threading.CancellationToken]::None).Wait(10000)) { return $socket }
    } catch { }
    $socket.Dispose()
}
function Type-Text($socket, [string]$text) {
    $frame = [Text.Encoding]::UTF8.GetBytes((ConvertTo-Json @{ type = 'input'; data = $text } -Compress))
    $all = New-Object ArraySegment[byte] -ArgumentList @(,$frame)
    [void]$socket.SendAsync($all, 'Text', $true, [Threading.CancellationToken]::None).Wait(10000)
}
function Ticket([string]$session) { (Ask "/api/sessions/$session/terminal-ticket" $token '{}').body | ConvertFrom-Json }
function Screen([string]$session) { ((Ask "/api/sessions/$session/screen" $token).body | ConvertFrom-Json).screen }

# The program's own command line. It only asks: the app does the work and may ask the person first.
function Hub-Cli([string]$credential, [string[]]$words) {
    $env:HUB_API_URL = "http://127.0.0.1:$port"; $env:HUB_TOKEN = $credential
    try {
        $answer = & $hubExe @words | Out-String
        @{ code = $LASTEXITCODE; receipt = $(if ($answer.Trim()) { $answer | ConvertFrom-Json }) }
    } finally { $env:HUB_API_URL = $null; $env:HUB_TOKEN = 'foreign-credential-0001' }
}
function Brief($seen) { "exit $($seen.code): $($seen.receipt.state) $($seen.receipt.code)" }
# Read back only the submitted ID. A receipt can explain a CLI failure, never turn it into success.
function Preview-Failure($seen) {
    $detail = [ordered]@{ exit = $seen.code; lookup = 'unavailable' }
    try {
        $reply = Ask '/api/commands/sandbox-preview-0001' $token
        $detail.lookup = $reply.status
        if ($reply.status -eq 200) {
            $r = $reply.body | ConvertFrom-Json
            if ($r.command_id -ceq 'sandbox-preview-0001' -and $r.op -ceq 'preview') {
                $detail.state = @('accepted','previewed','refused','failed','unconfirmed') | Where-Object { $_ -ceq $r.state }
                $detail.reason = @('hub_changed','update_busy','update_state_unavailable','key_reuse','no_staged_update') | Where-Object { $_ -ceq $r.code }
            }
        }
    } catch { $detail.lookup = 'unreadable' }
    $detail
}
# Holding the handle keeps the exit code readable and the process this very one until the end.
function Start-App { $started = Start-Process -FilePath $exe -WindowStyle Normal -PassThru; [void]$started.Handle; $started }
function Shells { Get-CimInstance Win32_Process -Filter "ParentProcessId=$($first.pid) AND Name='powershell.exe'" }

# What a person sees and clicks, through UI Automation.
function U([string]$escaped) { [regex]::Unescape($escaped) }
function Named($from, [string]$pattern) {
    $all = [Windows.Automation.Condition]::TrueCondition
    foreach ($item in $from.FindAll('Descendants', $all)) { try { if ($item.Current.Name -match $pattern) { $item } } catch { } }
}
# Shell windows have no $owner here. A question or menu counts only if it belongs to the app itself.
function Top-Window([string]$class, $owner, [string]$title) {
    $all = [Windows.Automation.Condition]::TrueCondition
    foreach ($item in [Windows.Automation.AutomationElement]::RootElement.FindAll('Children', $all)) {
        try {
            $view = $item.Current
            if ($view.ClassName -eq $class -and (-not $owner -or $view.ProcessId -eq $owner) -and $view.Name -match $title) { return $item }
        } catch { }
    }
}
# By class: a debug build has a console window as well.
function App-Window { Top-Window 'Tauri Window' $app.Id }
function Console-Window {
    $window = App-Window
    if ($window -and -not $window.Current.IsOffscreen -and $window.Current.NativeWindowHandle -and
        -not ($labels | Where-Object { -not (Named $window $_) })) { $window }
}
function Click($element, [switch]$Right, [double]$Across = 0.5) {
    $box = $element.Current.BoundingRectangle
    if ($element.Current.IsOffscreen -or $box.Width -le 0 -or $box.Height -le 0) { throw 'No visible click target.' }
    $moved = [Guest.Mouse]::SetCursorPos([int]($box.X + $box.Width * $Across), [int]($box.Y + $box.Height / 2))
    if (-not $moved) { throw 'The pointer cannot be moved: this machine has no active desktop.' }
    Start-Sleep -Milliseconds 300
    foreach ($flag in $(if ($Right) { 8, 16 } else { 2, 4 })) { [Guest.Mouse]::mouse_event($flag, 0, 0, 0, [UIntPtr]::Zero) }
    Start-Sleep -Seconds 1
}
function Visible($from, $pattern) {
    if ($from) { Named $from $pattern | Where-Object { -not $_.Current.IsOffscreen -and $_.Current.BoundingRectangle.Width -gt 0 } | Select-Object -First 1 }
}
function Show-Terminal {
    $listName = U '^\u4f1a\u8bdd\u5217\u8868$'
    if (-not (Visible (App-Window) $listName)) {
        $toggle = Visible (App-Window) $labels[2]
        if ($toggle) { Click $toggle }
    }
    $row = Wait-For {
        $list = Visible (App-Window) $listName
        if ($list -and (Named $list 'sandbox-shell-two')) {
            Named $list 'sandbox-shell-one' | Where-Object {
                ($_.Current.ControlType -eq [Windows.Automation.ControlType]::ListItem -or $_.Current.Name -eq 'sandbox-shell-one') -and
                    -not $_.Current.IsOffscreen -and $_.Current.BoundingRectangle.Width -gt 0
            } | Select-Object -First 1
        }
    } 30
    Check 'the window lists both shells' ([bool]$row)
    Screenshot 'session-list.png'
    if (-not $row) { return }
    # Stay clear of the hover actions at the right edge of the option, including Terminate.
    Click $row -Across 0.2
    $heading = U '^sandbox-shell-one \u7684\u66f4\u591a\u64cd\u4f5c$'
    $button = Wait-For {
        $window = App-Window
        if (Visible $window $heading) { Visible $window (U '^\u7ec8\u7aef$') }
    } 15
    if (-not $button) { return }
    Click $button
    # xterm hides its painted rows from UIA. Check its input and the live PTY separately.
    if (Wait-For { Named (App-Window) '^Terminal input$' } 20) {
        Start-Sleep -Seconds 2
        $window = App-Window
        if ((Visible $window $heading) -and (Named $window '^Terminal input$') -and (Screen $one) -match 'HUB_42') {
            Screenshot 'terminals.png'
            return $true
        }
    }
}
# New icons start behind the chevron, which only opens the flyout: the next call finds the icon in it.
# The dash is part of the tooltip. Without it, the button of the open window would match.
function Tray-Icon {
    foreach ($class in 'Shell_TrayWnd', 'TopLevelWindowForOverflowXamlIsland') {
        $bar = Top-Window $class
        $icon = if ($bar) { Named $bar (U '^MCP Agent Hub \u2014 ') | Where-Object { -not $_.Current.IsOffscreen } | Select-Object -First 1 }
        if ($icon) { return $icon }
    }
    $chevron = Named (Top-Window 'Shell_TrayWnd') (U '(?i)hidden icons|\u9690\u85cf\u7684\u56fe\u6807') | Select-Object -First 1
    if ($chevron) { Click $chevron }
}
function Screenshot([string]$name) {
    $area = [Windows.Forms.SystemInformation]::VirtualScreen
    $bitmap = New-Object Drawing.Bitmap $area.Width, $area.Height
    $graphics = [Drawing.Graphics]::FromImage($bitmap)
    $graphics.CopyFromScreen($area.Location, [Drawing.Point]::Empty, $area.Size)
    $bitmap.Save((Join-Path $out $name)); $graphics.Dispose(); $bitmap.Dispose()
}
function Hub-Gone([int]$id) {
    $listeners = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    -not ($listeners | Where-Object Port -eq $port) -and -not (Get-Process -Id $id -ErrorAction SilentlyContinue | Where-Object Name -eq 'hub')
}
function Launch-Record { Get-Content (Join-Path $portable 'launch.json') -Raw | ConvertFrom-Json }
function Owns-Hub($record) {
    if (-not $record.pid -or $app.HasExited) { return $false }
    $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$($app.Id) AND Name='hub.exe'")
    $children.Count -eq 1 -and $children[0].ProcessId -eq $record.pid -and -not $app.HasExited
}
# An app that has ended starts no hub any more, so nobody waits for it.
function Ready-Hub([int]$except) {
    Wait-For { $r = Launch-Record; if ($r.pid -ne $except -and (Owns-Hub $r)) {
        $keys = Get-Content (Join-Path $portable 'private\hub-profile.json') -Raw | ConvertFrom-Json
        $script:port = $r.port; $script:token = $keys.token; $script:parent = $keys.clients[0].token
        $script:secrets = @($script:secrets + $keys.token + $keys.clients[0].token | Where-Object { $_ } | Select-Object -Unique)
        if ((Ask '/health' $keys.token).status -eq 200 -and -not $app.HasExited) { $r } } } 120 -WhileRunning
}
function Reopen($previous, $reason) {
    $script:app = Start-App
    $record = Ready-Hub $previous.pid
    $window = if ($record) { Wait-For { Console-Window } 60 -WhileRunning }
    $ok = $window -and (Owns-Hub $record)
    Check "the app starts again after $reason" $ok $(if ($app.HasExited) { 'exit 0x{0:x8}' -f $app.ExitCode }
        elseif (-not $record) { 'no fresh, healthy child hub' } elseif (-not $window) { 'no visible console' }
        elseif (-not $ok) { 'lost child hub' })
    if (-not $ok) { Screenshot 'failure.png'; return }
    Screenshot "after-$($reason.Split(' ')[-1]).png"
    $record
}
function Kill-Owned($record) {
    if (-not $app.HasExited -and (Console-Window) -and (Owns-Hub $record) -and -not $app.HasExited) {
        try { $app.Kill(); return $app.WaitForExit(15000) }
        catch [InvalidOperationException] { return $false } # It exited before the kill.
    }
    return $false
}
function Start-Count {
    @(Select-String -LiteralPath "$logs\hub.log","$logs\desktop.log" -Pattern 'desktop shell: starting hub on|app start: pid' -Encoding UTF8).Count
}
function Test-Rebuild($record) {
    $oldHandle = (Console-Window).Current.NativeWindowHandle
    $icon = Wait-For { Tray-Icon } 30 -WhileRunning
    if (-not $icon -or -not $oldHandle) { return $false }
    Click $icon -Right
    $rebuild = Wait-For { Visible (Top-Window '#32768' $app.Id) (U '^\u91cd\u5efa\u63a7\u5236\u53f0\u7a97\u53e3$') } 10 -WhileRunning
    if (-not $rebuild) { return $false }
    $starts = Start-Count
    Click $rebuild
    Screenshot 'rebuild-transition.png'
    $new = Wait-For { if (-not [Guest.Mouse]::IsWindow($oldHandle)) { Console-Window } } 60 -WhileRunning
    if (-not $new) { return $false }
    $newHandle = $new.Current.NativeWindowHandle
    Start-Sleep -Seconds 2
    $same = Launch-Record
    $running = @(Get-CimInstance Win32_Process -Filter "Name='Agent Hub.exe' OR Name='hub.exe'")
    $ok = $starts -gt 0 -and (Start-Count) -eq $starts -and $running.Count -eq 2 -and (Owns-Hub $record) -and
        $same.pid -eq $record.pid -and $same.port -eq $record.port -and
        (Ask '/health' $token).status -eq 200 -and $newHandle -ne $oldHandle -and (Console-Window).Current.NativeWindowHandle -eq $newHandle
    if ($ok) { Screenshot 'rebuilt.png' }
    $ok
}
# The app and everything below it, without command lines.
function App-Tree($processes) {
    $tree = @($app.Id)
    do {
        $known = $tree.Count
        $tree = @($processes | Where-Object { $tree -contains $_.ProcessId -or $tree -contains $_.ParentProcessId } | ForEach-Object { $_.ProcessId })
    } while ($tree.Count -gt $known)
    $processes | Where-Object { $tree -contains $_.ProcessId } | Select-Object ProcessId, ParentProcessId, Name, WorkingSetSize
}
# Where a failed run stood. The log lines lose everything long enough to be a key. Of a crash report
# only the program, the faulting module, the exception code and the offset are kept, of a window only
# its class and program.
function Trace {
    Start-Sleep -Seconds 3 # Windows files a crash report a moment after the exit.
    $lines = @(if ($app) { Get-Content -LiteralPath "$logs\desktop.log", "$logs\hub.log" -Tail 12 -Encoding UTF8 -ErrorAction SilentlyContinue })
    $crashes = @(Get-WinEvent -FilterHashtable @{ LogName = 'Application'; ProviderName = 'Application Error'; Id = 1000 } -ErrorAction SilentlyContinue |
        Where-Object { $_.Properties[0].Value -in 'Agent Hub.exe', 'hub.exe', 'msedgewebview2.exe' } | Select-Object -First 5)
    [ordered]@{
        app_started = [bool]$app
        app_exit_code = "$(if ($app -and $app.HasExited) { '0x{0:x8}' -f $app.ExitCode })"
        processes = @(if ($app) { App-Tree @(Get-CimInstance Win32_Process) })
        present = @(
            'logs\desktop.log', 'logs\hub.log' | Where-Object { Test-Path -LiteralPath "$appBase\$_" }
            'portable\resources', 'portable\private\hub-profile.json', 'portable\data', 'portable\launch.json' |
                Where-Object { Test-Path -LiteralPath "$portableBase\$_" }
        )
        windows = @(try {
            foreach ($item in [Windows.Automation.AutomationElement]::RootElement.FindAll('Children', [Windows.Automation.Condition]::TrueCondition)) {
                "$($item.Current.ClassName) of $((Get-Process -Id $item.Current.ProcessId).Name)"
            }
        } catch { })
        window_data = @(Get-ChildItem $env:LOCALAPPDATA -Directory -Filter 'local.mcp-agent-hub.*' | ForEach-Object { $_.Name })
        crashes = @($crashes | ForEach-Object { ($_.Properties[0, 3, 6, 7] | ForEach-Object { $_.Value }) -join ' ' })
        log = @($lines | ForEach-Object { $_ -replace '[\w+/=-]{32,}', '<removed>' })
    }
}

try {
    [Console]::OutputEncoding = New-Object Text.UTF8Encoding $false
    Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes, System.Windows.Forms, System.Drawing
    Add-Type -Namespace Guest -Name Mouse -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
[DllImport("user32.dll")] public static extern bool IsWindow(IntPtr window);
[DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
[DllImport("user32.dll")] public static extern void mouse_event(uint flags, uint x, uint y, uint data, UIntPtr extra);
'@
    # Otherwise clicks and screenshots miss their place on a scaled screen.
    [void][Guest.Mouse]::SetProcessDPIAware()

    # No -Force and no overwriting: something that is already there ends the run.
    $target = Join-Path $env:USERPROFILE ('Desktop\' + [char]0x4E2D + [char]0x6587 + ' test')
    New-Item -ItemType Directory -Path $target | Out-Null
    $exe = Join-Path $target 'Agent Hub.exe'
    [IO.File]::Copy($source, $exe)
    # The Store alias python.exe is a zero-byte stub, not an interpreter.
    $python = @(Get-Command python.exe,py.exe,uv.exe -ErrorAction SilentlyContinue | Where-Object { (Get-Item $_.Source).Length -gt 0 })
    $online = @([Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() |
        Where-Object { $_.OperationalStatus -eq 'Up' -and $_.NetworkInterfaceType -notin 'Loopback', 'Tunnel' } | ForEach-Object { $_.Description })
    Save 'machine.json' ([ordered]@{
        os = [Environment]::OSVersion.VersionString
        webview = @(Get-ChildItem 'C:\Program Files (x86)\Microsoft\EdgeWebView\Application' -ErrorAction SilentlyContinue).Name
        exe_sha256 = (Get-FileHash $exe -Algorithm SHA256).Hash.ToLowerInvariant()
    })
    Check 'the EXE is the one the host sent' ((Get-FileHash $exe -Algorithm SHA256).Hash -eq $Sha256)
    Check 'the machine has no Python' ($python.Count -eq 0) $python.Count
    Check 'the machine is offline' ($online.Count -eq 0) $online
    Check 'the machine has no Visual C++ runtime' (-not (Test-Path (Join-Path $env:SystemRoot 'System32\vcruntime140.dll')))
    $existing = @($appBase, $portableBase, $preferences | Where-Object { Test-Path -LiteralPath $_ })
    Check 'the product was never on this machine' ($existing.Count -eq 0)
    if ($checks | Where-Object { -not $_.ok }) { throw 'This is not the expected machine or EXE, so the program was not started.' }
    if (-not (Wait-For { Top-Window 'Shell_TrayWnd' } 120)) { throw 'The desktop never appeared, so the program was not started.' }

    # Leftovers of the Python editions: the candidate must neither read nor change them.
    $old = Join-Path $env:LOCALAPPDATA 'mcp-agent-hub-portable\portable\data\hub_state.db'
    $oldConfig = Join-Path $env:APPDATA 'mcp-agent-hub-portable\config.json'
    foreach ($file in $old, $oldConfig) { New-Item -ItemType Directory -Path (Split-Path $file) | Out-Null; [IO.File]::WriteAllText($file, '{"port":1}') }
    $env:AGENT_HUB_REPO = 'E:\old-hub'; $env:AGENT_HUB_PORT = 'invalid'; $env:HUB_TOKEN = 'foreign-credential-0001'

    $app = Start-App
    $first = Ready-Hub 0
    Check 'the first start reaches a working hub' ([bool]$first) $first.port
    if (-not $first) { throw 'The hub never became ready.' }
    Check 'the launch record points to the short data directory' ($first.data_dir -eq (Join-Path $portable 'data'))
    Check 'portable files and logs have separate roots' ((Test-Path -LiteralPath "$portable\.mcp-agent-hub-rust-v1" -PathType Leaf) -and
        (Test-Path -LiteralPath $logs -PathType Container) -and -not (Test-Path -LiteralPath "$appBase\portable"))
    # The console's own buttons, so neither the splash nor an empty page passes.
    $labels = (U '^\u641c\u7d22$'), (U '^\u8bbe\u7f6e$'), (U '^\u663e\u793a\u6216\u9690\u85cf\u4f1a\u8bdd\u680f$')
    $shown = Wait-For { Console-Window } 60 -WhileRunning
    Start-Sleep -Seconds 3
    Screenshot 'main-window.png'
    Check 'the window shows the console' ([bool]$shown) $(if (-not $shown) { $window = App-Window; @($labels | Where-Object { -not $window -or -not (Named $window $_) }) })

    foreach ($path in '/health','/api/sessions','/api/profiles') {
        Check "$path refuses a caller without the token" ((Ask $path).status -eq 401)
        Check "$path refuses a wrong token" ((Ask $path 'synthetic-token-wrong').status -eq 401)
    }
    $page = Ask '/'
    Check 'the console page is served and carries no token' ($page.status -eq 200 -and -not $page.body.Contains($token))
    Check 'the desktop calls exist only inside the window' ((Ask '/api/hub/desktop-update/status' $token).status -eq 404)
    $programs = @(Get-ChildItem $portable -Recurse -File | Where-Object { $_.Extension -match '^\.(exe|dll|py|pyc|pyd|whl|ps1|cmd|bat)$' } | ForEach-Object { $_.Name })
    Check 'hub.exe is the only program that was unpacked' ($programs.Count -eq 1 -and $programs[0] -eq 'hub.exe') $programs
    $rules = (Get-Acl (Join-Path $portable 'private')).Access
    Check 'the private directory is open to this user and SYSTEM only' ($rules.Count -eq 2 -and -not ($rules | Where-Object IsInherited))
    $dataRules = (Get-Acl (Join-Path $portable 'data')).Access
    Check 'the data directory has the same private access' ($dataRules.Count -eq 2 -and -not ($dataRules | Where-Object IsInherited) -and
        -not (Compare-Object $rules $dataRules -Property IdentityReference,FileSystemRights,AccessControlType,InheritanceFlags,PropagationFlags))

    $one = Open-Shell 'sandbox-shell-one'
    $two = Open-Shell 'sandbox-shell-two'
    $startup = Wait-For {
        $screens = (Screen $one), (Screen $two)
        if ($screens[0] -match 'PS [A-Z]:\\' -and $screens[1] -match 'PS [A-Z]:\\') { $screens }
    } 60
    Check 'both shells reach their prompt' ($startup.Count -eq 2)
    Check 'neither shell reports a startup command error' ($startup.Count -eq 2 -and
        -not ($startup -match 'CommandNotFoundException|CategoryInfo|FullyQualifiedErrorId|ParserError'))
    $origin = "http://127.0.0.1:$port"
    $ticket = Ticket $one
    Check 'the owner may type into a shell' ($ticket.input -eq $true -and -not $ticket.url.Contains($token)) $ticket.input
    $pane = Open-Pane $ticket.url $origin
    if ($pane) { Type-Text $pane "'HUB_' + (6 * 7)`r" }
    Check 'typed text runs in the terminal' ([bool]($pane -and (Wait-For { (Screen $one) -match 'HUB_42' } 20)))
    Check 'it does not reach the other terminal' (-not ((Screen $two) -match 'HUB_42'))
    Check 'a ticket works once' (-not (Open-Pane $ticket.url $origin))
    $ticket = Ticket $one
    $swapped = $ticket.url.Replace($ticket.session_instance, (Ticket $two).session_instance)
    Check 'a ticket does not open another session' ($swapped -ne $ticket.url -and -not (Open-Pane $swapped $origin))
    Check 'a ticket does not work from another page' (-not (Open-Pane (Ticket $one).url 'http://127.0.0.1:1'))
    if ($pane) { $pane.Dispose() }
    $terminal = try { Show-Terminal } catch { $terminalError = $_.Exception.GetBaseException().GetType().Name; $false }
    Check 'the selected shell opens in xterm with HUB_42 in its live screen' ([bool]$terminal) $terminalError
    if (-not $terminal) { Screenshot 'terminal-failure.png' }
    Check 'each shell is a process of the hub' (@(Shells).Count -eq 2)
    foreach ($session in $one, $two) { [void](Command 'terminate_subagent' @{ session_id = $session } @{}) }
    Check 'closed shells leave no process behind' ([bool](Wait-For { -not (Shells) } 20))

    $second = Start-App
    Check 'a second launch hands over and exits' ($second.WaitForExit(20000) -and $second.ExitCode -eq 0 -and -not $app.HasExited -and (Console-Window))
    Screenshot 'handover.png'
    Check 'the second launch keeps the same hub' ((Launch-Record).pid -eq $first.pid)

    # Command lines are only looked at. None leaves the machine.
    $processes = @(Get-CimInstance Win32_Process)
    Save 'processes.json' @(App-Tree $processes)
    Check 'no process runs Python' (-not ($processes | Where-Object Name -match '^(python|pythonw|py|uv|pip)'))
    Check 'no command line carries a token' (-not ($processes | Where-Object { $line = $_.CommandLine; $line -and ($secrets | Where-Object { $line.Contains($_) }) }))
    Check 'the hub is a child of the app' (($processes | Where-Object ProcessId -eq $first.pid).ParentProcessId -eq $app.Id)

    $receipt = Ask '/api/commands' $token '{"v":1,"command_id":"sandbox-restart-0001","action":"restart","payload":{}}'
    Check 'an idle hub accepts a restart' ($receipt.status -eq 200) $receipt.status
    $restarted = Ready-Hub $first.pid
    Check 'the app starts a new hub on the same port' ($restarted -and $restarted.port -eq $first.port -and -not $app.HasExited) $restarted.port
    $state = Wait-For { $r = (Ask '/api/commands/sandbox-restart-0001' $token).body | ConvertFrom-Json; if ($r.state -eq 'restarted') { $r.state } } 20
    Check 'the new hub settles the restart receipt' ($state -eq 'restarted') $state

    $hubExe = @(Get-ChildItem (Join-Path $portable 'resources') -Recurse -File -Filter 'hub.exe')[0].FullName
    # HTTP and the restart receipt can precede HubMode::Owned. Only then does the desktop accept a preview.
    $readyLine = "hub ready on port $($restarted.port) (hub pid $($restarted.pid))"
    $ready = $restarted -and (Wait-For {
        Select-String -LiteralPath "$logs\desktop.log" -SimpleMatch -Pattern $readyLine -Quiet -Encoding UTF8
    } 60 -WhileRunning) -and (Owns-Hub $restarted)
    Check 'the desktop is ready for requests from the restarted hub' $ready
    if (-not $ready) { return }
    $prior = Launch-Record
    try { $seen = Hub-Cli $token 'restart','--command-id','sandbox-preview-0001','--dry-run' 2>$null }
    catch { $seen = @{ code = 'cli_error' } }
    $previewed = $seen.code -eq 0 -and $seen.receipt.state -eq 'previewed' -and $seen.receipt.result.would -eq 'restart'
    Check 'the command line previews a restart' $previewed $(if ($previewed) { 'exit 0: previewed' } else { Preview-Failure $seen })
    $seen = Hub-Cli $parent 'restart','--command-id','sandbox-parent-0001','--no-auto-upgrade'
    Check 'an ordinary client may not restart' ($seen.code -eq 3) (Brief $seen)
    # Another file of the same product: a byte after the end changes the digest, not the program.
    $other = Join-Path $env:USERPROFILE 'other.exe'
    [IO.File]::Copy($exe, $other)
    $file = [IO.File]::Open($other, 'Append'); $file.WriteByte(0); $file.Close()
    $seen = Hub-Cli $token 'restart','--command-id','sandbox-replace-0001','--replace',$other,'--no-wait'
    $dialog = Wait-For { Top-Window '#32770' $app.Id (U '^\u4f18\u96c5\u91cd\u542f\u5e76\u5347\u7ea7$') } 60
    Screenshot 'replace-question.png'
    Check 'a replacement asks the person at the machine' ([bool]$dialog) (Brief $seen)
    if ($dialog) { $dialog.GetCurrentPattern([Windows.Automation.WindowPattern]::Pattern).Close() }
    $state = Wait-For { $r = (Ask '/api/commands/sandbox-replace-0001' $token).body | ConvertFrom-Json; if ($r.state -eq 'cancelled') { $r.state } } 20
    Check 'closing the question cancels it' ($state -eq 'cancelled') $state
    Check 'neither the preview, the client nor the question changed anything' ((Launch-Record).pid -eq $prior.pid -and (Get-FileHash $exe -Algorithm SHA256).Hash -eq $Sha256)
    $seen = Hub-Cli $token 'restart','--command-id','sandbox-cli-0001','--no-auto-upgrade','--timeout-seconds','90'
    Check 'the command line restarts the hub and sees it settled' ($seen.code -eq 0 -and $seen.receipt.state -eq 'restarted') (Brief $seen)
    $now = Ready-Hub $prior.pid
    $seen = Hub-Cli $token 'restart','--command-id','sandbox-cli-0001','--no-auto-upgrade','--timeout-seconds','30'
    Check 'the same command is not carried out twice' ($now -and $seen.code -eq 0 -and (Launch-Record).pid -eq $now.pid)
    Start-Sleep -Seconds 5
    Screenshot 'after-restart.png'

    $icon = Wait-For { Tray-Icon } 30
    Check 'the tray shows the icon with the session counts' ([bool]$icon) $(if ($icon) { $icon.Current.Name })
    if (-not $icon) { throw 'No tray icon, so its menu and the normal exit cannot be checked.' }
    Click $icon -Right
    $menu = Wait-For { Top-Window '#32768' $app.Id } 10
    Screenshot 'tray-menu.png'
    $items = @(if ($menu) { Named $menu '\S' })
    $quit = $items | Where-Object { $_.Current.Name -match (U '^\u9000\u51fa') } | Select-Object -First 1
    Check 'the tray menu offers an offline upgrade and the exit' ([bool]($quit -and ($items | Where-Object { $_.Current.Name -match 'EXE' }))) @($items | ForEach-Object { $_.Current.Name })
    $current = Launch-Record
    if ($quit) { Click $quit }
    $left = $app.WaitForExit(30000)
    Check 'the exit ends the app by itself' ($left -and $app.ExitCode -eq 0) $(if ($left) { $app.ExitCode })
    if (-not $left -or $app.ExitCode -ne 0) { return }
    $gone = [bool](Wait-For { Hub-Gone $current.pid } 15)
    Check 'the exit ends the hub and frees the port' $gone
    if (-not $gone) { return }

    $again = Reopen $current 'an exit'
    if (-not $again) { return }
    $archived = foreach ($session in $one, $two) {
        $reply = Ask "/api/archive/$session" $token
        $archive = if ($reply.status -eq 200) { $reply.body | ConvertFrom-Json }
        $archive.archived -eq $true -and $archive.session_id -eq $session
    }
    Check 'the closed shells are in the archive' ($archived.Count -eq 2 -and $archived -notcontains $false) $archived
    $gone = (Kill-Owned $again) -and (Wait-For { Hub-Gone $again.pid } 15)
    Check 'the hub does not outlive a killed app' $gone
    if (-not $gone) { return }
    $recovered = Reopen $again 'a kill'
    if (-not $recovered) { return }

    $texts = @(Get-ChildItem -LiteralPath $logs -File) + @(Get-Item -LiteralPath (Join-Path $portable 'launch.json'))
    Check 'no log or launch record carries a token' (-not ($texts | Where-Object { $text = [string](Get-Content $_.FullName -Raw); $secrets | Where-Object { $text.Contains($_) } }))
    Check 'the Python editions were left alone' ([IO.File]::ReadAllText($old) -eq '{"port":1}' -and [IO.File]::ReadAllText($oldConfig) -eq '{"port":1}')
    # Last: a broken WebView rebuild must not prevent the exit/relaunch experiment.
    $rebuilt = Test-Rebuild $recovered
    Check 'tray rebuild replaces the console and keeps a single app and the same healthy hub' $rebuilt
    if (-not $rebuilt) { Screenshot 'rebuild-failure.png' }
    $completed = $true
} catch {
    Check 'the script ran to its end' $false ([ordered]@{ error = $_.Exception.Message; line = $_.InvocationInfo.ScriptLineNumber })
    Screenshot 'failure.png'
} finally {
    $failed = @($checks | Where-Object { -not $_.ok } | ForEach-Object { $_.name })
    if ($failed) { try { Save 'trace.json' (Trace) } catch { Save 'trace.json' $_.Exception.Message } }
    Save 'done.json' ([ordered]@{ completed = $completed; failed = $failed; checks = $checks.Count })
    # Only the app started above is ended, then this machine is asked, not forced, to shut down.
    if (-not $KeepOpen) {
        if ($recovered) { [void](Kill-Owned $recovered) }
        Start-Sleep -Seconds 5
        Stop-Computer
    }
}
