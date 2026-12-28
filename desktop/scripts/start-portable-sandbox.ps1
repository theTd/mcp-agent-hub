# Check a portable candidate in a clean, offline Windows Sandbox that belongs to this run alone.
# A copy of the EXE is mapped read-only; the guest can write only to this run's output directory:
# machine.json, checks.json, processes.json, screenshots and, last, done.json. No command lines. If
# something failed, trace.json has the app's exit code, what it left behind and its last log lines.
# The guest shuts its own machine down at the end, so nothing here ever stops a sandbox.
#   -PrepareOnly  write everything and print the .wsb path; no Sandbox window opens
#   -KeepOpen     leave the machine running after the checks, to look around by hand
# Exit code: 0 all checks passed, 1 some failed or the guest gave up, 2 no result in time.
[CmdletBinding()]
param(
    [string]$Exe = '',
    [switch]$PrepareOnly,
    [switch]$KeepOpen,
    [ValidateRange(1, 60)][int]$TimeoutMinutes = 15
)
$ErrorActionPreference = 'Stop'
$desktop = Split-Path -Parent $PSScriptRoot
if (-not $Exe) {
    $version = [IO.File]::ReadAllText((Join-Path (Split-Path -Parent $desktop) 'VERSION')).Trim()
    $Exe = Join-Path $desktop "dist/mcp-agent-hub-$version-windows-x64-portable.exe"
}
if (-not (Test-Path -LiteralPath $Exe -PathType Leaf)) { throw "No portable EXE at $Exe. Build it first." }
$sandbox = Join-Path $env:SystemRoot 'System32\WindowsSandbox.exe'
if (-not $PrepareOnly) {
    if (-not (Test-Path -LiteralPath $sandbox -PathType Leaf)) { throw 'Windows Sandbox is not turned on. Enable it in "Turn Windows features on or off" first.' }
    $open = @(Get-Process -Name 'WindowsSandbox','WindowsSandboxClient','WindowsSandboxRemoteSession','vmmemWindowsSandbox' -ErrorAction SilentlyContinue)
    if ($open) { throw 'A Windows Sandbox is already open. This run uses only its own and touches no other: close that one first.' }
}
# The .wsb needs a plain Windows path, without a slash in it.
$root = [IO.Path]::GetFullPath((Join-Path $desktop ('src-tauri/target/sandbox-' + [guid]::NewGuid().ToString('N'))))
$inputDir = Join-Path $root 'input'
$outputDir = Join-Path $root 'output'
New-Item -ItemType Directory -Path $inputDir,$outputDir -Force | Out-Null
Copy-Item -LiteralPath $Exe -Destination (Join-Path $inputDir 'AgentHub.exe')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'sandbox-guest.ps1') -Destination $inputDir
# Of the original: the guest compares it with the copy it is about to run.
$digest = (Get-FileHash -LiteralPath $Exe -Algorithm SHA256).Hash.ToLowerInvariant()
$inputXml = [Security.SecurityElement]::Escape($inputDir)
$outputXml = [Security.SecurityElement]::Escape($outputDir)
$guestArgs = "-Sha256 $digest" + $(if ($KeepOpen) { ' -KeepOpen' })
$config = @"
<Configuration>
  <Networking>Disable</Networking>
  <VGpu>Disable</VGpu>
  <AudioInput>Disable</AudioInput>
  <VideoInput>Disable</VideoInput>
  <ClipboardRedirection>Disable</ClipboardRedirection>
  <PrinterRedirection>Disable</PrinterRedirection>
  <MemoryInMB>4096</MemoryInMB>
  <MappedFolders>
    <MappedFolder><HostFolder>$inputXml</HostFolder><SandboxFolder>C:\TestInput</SandboxFolder><ReadOnly>true</ReadOnly></MappedFolder>
    <MappedFolder><HostFolder>$outputXml</HostFolder><SandboxFolder>C:\TestOutput</SandboxFolder><ReadOnly>false</ReadOnly></MappedFolder>
  </MappedFolders>
  <LogonCommand><Command>powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File C:\TestInput\sandbox-guest.ps1 $guestArgs</Command></LogonCommand>
</Configuration>
"@
$wsb = Join-Path $root 'startup.wsb'
[IO.File]::WriteAllText($wsb, $config)
Write-Host "Sandbox configuration: $wsb"
Write-Host "Results: $outputDir"
if ($PrepareOnly) { return }

Start-Process -FilePath $sandbox -ArgumentList "`"$wsb`"" -WindowStyle Hidden
$done = Join-Path $outputDir 'done.json'
$deadline = (Get-Date).AddMinutes($TimeoutMinutes)
while (-not (Test-Path -LiteralPath $done) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 5 }
if (-not (Test-Path -LiteralPath $done)) {
    $begun = Test-Path -LiteralPath (Join-Path $outputDir 'checks.json')
    Write-Host "No result after $TimeoutMinutes minutes. That Sandbox may still be running: close it yourself."
    Write-Host $(if ($begun) { 'The guest stopped halfway, after the last entry of checks.json.' } else { 'The guest never began: it did not start, or it refused the machine it was on.' })
    exit 2
}
Start-Sleep -Seconds 1
$result = Get-Content -LiteralPath $done -Raw -Encoding UTF8 | ConvertFrom-Json
$result.failed | ForEach-Object { Write-Host "FAIL $_" }
Write-Host "$($result.checks) checks, $(@($result.failed).Count) failed, $(if ($result.completed) { 'ran to the end' } else { 'gave up early' })"
exit ([int](-not $result.completed -or @($result.failed).Count -gt 0))
