# Build the single portable EXE: the Tauri shell with the Rust hub.exe and the console embedded.
# Python runs repository tools here; none of it is packaged.
# $env:HUB_DESKTOP_HUB_EXE = <absolute path> packages an already built, trusted hub.exe instead of
# compiling terminal-core.
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
Set-StrictMode -Version Latest
foreach ($module in @('Microsoft.PowerShell.Management','Microsoft.PowerShell.Utility')) {
    Import-Module (Join-Path $PSHOME ("Modules/" + $module + "/" + $module + '.psd1')) -ErrorAction Stop
}

$desktopDir = Split-Path -Parent $PSScriptRoot
$target = "x86_64-pc-windows-msvc"
$previousTargetDir = $env:CARGO_TARGET_DIR
$previousBuildJobs = $env:CARGO_BUILD_JOBS
$previousRustFlags = $env:CARGO_ENCODED_RUSTFLAGS
$previousHubExe = $env:HUB_DESKTOP_HUB_EXE
$previousReleaseDebug = $env:CARGO_PROFILE_RELEASE_DEBUG
$stagingDir = $null
$pendingZip = $null

Push-Location -LiteralPath $desktopDir
try {
    if ($env:OS -ne "Windows_NT") {
        throw "The portable release must be built on Windows."
    }

    $repoDir = Split-Path -Parent $desktopDir
    # Get-Command can return several application matches (toolcache Python plus the WindowsApps
    # alias); an array stringifies to "a b" and breaks "& $python", so take the first single path.
    $python = if ($env:PYO3_PYTHON -and (Test-Path -LiteralPath $env:PYO3_PYTHON -PathType Leaf)) {
        $env:PYO3_PYTHON
    } else {
        @(Get-Command python.exe -CommandType Application -ErrorAction Stop)[0].Source
    }
    & $python (Join-Path $repoDir 'tools/version_sync.py') --check
    if ($LASTEXITCODE -ne 0) { throw 'Version parity check failed.' }
    # -Raw plus Trim keeps the version a single line even if the file gains a trailing newline.
    $version = (Get-Content -LiteralPath (Join-Path $repoDir 'VERSION') -Raw -Encoding UTF8).Trim()
    $repoSlug = if ($env:GITHUB_REPOSITORY) { $env:GITHUB_REPOSITORY } else { 'theTd/mcp-agent-hub' }
    # Keep the output deterministic even when the caller has a different Cargo target directory.
    $env:CARGO_TARGET_DIR = Join-Path $desktopDir "src-tauri/target"
    # Release linking can be expensive; default to a single Cargo job on this workstation.
    if (-not $env:CARGO_BUILD_JOBS) { $env:CARGO_BUILD_JOBS = "1" }
    $sysroot = (& rustc --print sysroot).Trim()
    if ($LASTEXITCODE -ne 0) { throw 'Cannot locate compiler sysroot.' }
    $cargoRoot = if ($env:CARGO_HOME) { $env:CARGO_HOME } else { Join-Path $env:USERPROFILE '.cargo' }
    # A clean machine has no Visual C++ runtime, so both programs carry theirs. Cargo gives these flags
    # to the named --target only: build scripts and procedural macros stay as they are.
    $flags = @('-Ctarget-feature=+crt-static','-Cdebuginfo=0','-Clink-arg=/PDBALTPATH:%_PDB%',
        "--remap-path-prefix=$repoDir=/src", "--remap-path-prefix=$cargoRoot=/cargo",
        "--remap-path-prefix=$sysroot=/toolchain", "--remap-path-prefix=$env:USERPROFILE=/build-user")
    $env:CARGO_ENCODED_RUSTFLAGS = $flags -join [char]31
    $env:CARGO_PROFILE_RELEASE_DEBUG = '0'
    if ($env:HUB_DESKTOP_HUB_EXE) {
        if (-not [IO.Path]::IsPathRooted($env:HUB_DESKTOP_HUB_EXE)) { throw 'HUB_DESKTOP_HUB_EXE must be an absolute path.' }
        $hubExe = $env:HUB_DESKTOP_HUB_EXE
    } else {
        & cargo build --release -p hub_runtime --bin hub --target $target --manifest-path (Join-Path $repoDir 'terminal-core/Cargo.toml') --target-dir (Join-Path $repoDir 'terminal-core/target') --locked
        if ($LASTEXITCODE -ne 0) { throw 'Hub build failed.' }
        $hubExe = Join-Path $repoDir "terminal-core/target/$target/release/hub.exe"
        $env:HUB_DESKTOP_HUB_EXE = $hubExe
    }
    if (-not (Test-Path -LiteralPath $hubExe -PathType Leaf)) { throw "No hub.exe at $hubExe." }
    $hubHash = (Get-FileHash -LiteralPath $hubExe -Algorithm SHA256).Hash.ToLowerInvariant()
    Write-Host "Packaging hub.exe $hubHash from $hubExe"
    # Wave 0 console bundle: rebuild the deterministic static/dist pair that ships in the payload
    # instead of trusting whatever a previous local build left behind.
    $consoleUiDir = Join-Path $repoDir 'console-ui'
    & pnpm.cmd --dir $consoleUiDir install --frozen-lockfile
    if ($LASTEXITCODE -ne 0) { throw "console-ui dependency install failed (exit $LASTEXITCODE)." }
    & pnpm.cmd --dir $consoleUiDir build
    if ($LASTEXITCODE -ne 0) { throw "console-ui build failed (exit $LASTEXITCODE)." }
    # The desktop splash renders from the same tokens as the console; a stale copy is theme drift.
    $tokensSource = Join-Path $repoDir 'static/css/tokens.css'
    if (-not (Test-Path -LiteralPath $tokensSource -PathType Leaf)) {
        throw 'static/css/tokens.css is missing; the Wave 0 design tokens must exist before packaging.'
    }
    $splashTokens = Join-Path $repoDir 'desktop/splash/tokens.css'
    Copy-Item -LiteralPath $tokensSource -Destination $splashTokens -Force
    $tokensHash = (Get-FileHash -LiteralPath $tokensSource -Algorithm SHA256).Hash
    $splashHash = (Get-FileHash -LiteralPath $splashTokens -Algorithm SHA256).Hash
    if ($tokensHash -cne $splashHash) {
        throw 'desktop/splash/tokens.css is not byte-identical to static/css/tokens.css.'
    }
    & node.exe scripts/check-portable-privacy.mjs
    if ($LASTEXITCODE -ne 0) { throw 'Source privacy gate failed. No release was published.' }
    & pnpm.cmd exec tauri build --no-bundle --target $target --features portable --config src-tauri/tauri.portable.conf.json -- --locked
    if ($LASTEXITCODE -ne 0) { throw "Tauri build failed (exit $LASTEXITCODE)." }

    $exe = Join-Path $env:CARGO_TARGET_DIR "$target/release/mcp-agent-hub-desktop.exe"
    if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
        throw "The build did not produce $exe."
    }
    # The privacy gate scanned this file and build.rs embedded it: both must have seen the same bytes.
    if ((Get-FileHash -LiteralPath $hubExe -Algorithm SHA256).Hash.ToLowerInvariant() -cne $hubHash) {
        throw 'hub.exe changed during the build. No release was published.'
    }

    $outputDir = Join-Path $desktopDir "dist"
    New-Item -ItemType Directory -Path $outputDir -Force | Out-Null
    $stagingDir = Join-Path $outputDir ("portable-staging-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $stagingDir | Out-Null
    $privacyReport = Join-Path $stagingDir 'privacy.json'
    & node.exe scripts/check-portable-privacy.mjs --exe $exe --report $privacyReport
    if ($LASTEXITCODE -ne 0) { throw 'EXE privacy gate failed. No release was published.' }
    $archiveName = "mcp-agent-hub-$version-windows-x64-portable.zip"
    $archivePath = Join-Path $outputDir $archiveName
    $pendingZip = Join-Path $outputDir ([guid]::NewGuid().ToString("N") + ".zip")

    # Explicit allowlist: no repository, venv, config.json, database, logs, or credentials.
    Copy-Item -LiteralPath $exe -Destination (Join-Path $stagingDir "MCP Agent Hub.exe")
    Copy-Item -LiteralPath "portable/README.zh-CN.md" -Destination $stagingDir
    Copy-Item -LiteralPath "portable/config.example.json" -Destination $stagingDir
    $payload = @("MCP Agent Hub.exe", "README.zh-CN.md", "config.example.json")
    $payloadPaths = @($payload | ForEach-Object { Join-Path $stagingDir $_ })
    Compress-Archive -LiteralPath $payloadPaths -DestinationPath $pendingZip -CompressionLevel Optimal
    Move-Item -LiteralPath $pendingZip -Destination $archivePath -Force
    $singleExe = Join-Path $outputDir "mcp-agent-hub-$version-windows-x64-portable.exe"
    Copy-Item -LiteralPath $exe -Destination $singleExe -Force
    Copy-Item -LiteralPath $privacyReport -Destination ($singleExe + '.privacy.json') -Force
    $hash = (Get-FileHash -LiteralPath $singleExe -Algorithm SHA256).Hash.ToLowerInvariant()
    [IO.File]::WriteAllText(($singleExe + '.sha256'), ($hash + '  ' + (Split-Path -Leaf $singleExe) + "`n"))
    Write-Host "Portable EXE: $singleExe"
    Write-Host "Optional ZIP with documentation: $archivePath"
    & $python (Join-Path $repoDir 'tools/portable_release.py') manifest --dist $outputDir --repo $repoSlug
    if ($LASTEXITCODE -ne 0) { throw 'Portable release manifest verification failed.' }
    Write-Host "Update manifest: $(Join-Path $outputDir 'latest.json')"
}
finally {
    # Only remove the unique staging directory created above, after checking its absolute parent.
    if ($stagingDir -and (Test-Path -LiteralPath $stagingDir)) {
        $resolvedStaging = [IO.Path]::GetFullPath($stagingDir)
        $expectedParent = [IO.Path]::GetFullPath((Join-Path $desktopDir "dist"))
        if ((Split-Path -Parent $resolvedStaging) -eq $expectedParent -and
            (Split-Path -Leaf $resolvedStaging) -match '^portable-staging-[0-9a-f]{32}$') {
            Remove-Item -LiteralPath $resolvedStaging -Recurse -Force
        }
    }
    if ($pendingZip -and (Test-Path -LiteralPath $pendingZip)) {
        Remove-Item -LiteralPath $pendingZip -Force
    }
    $env:CARGO_TARGET_DIR = $previousTargetDir
    $env:CARGO_BUILD_JOBS = $previousBuildJobs
    $env:CARGO_ENCODED_RUSTFLAGS = $previousRustFlags
    $env:CARGO_PROFILE_RELEASE_DEBUG = $previousReleaseDebug
    $env:HUB_DESKTOP_HUB_EXE = $previousHubExe
    Pop-Location
}
