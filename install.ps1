<#
.SYNOPSIS
  Install or upgrade codex-retry-relay for the Codex CLI, desktop app and VS Code extension.

.DESCRIPTION
  1. Checks for Python 3 with the requests package (and zstandard + pillow for the picture handling).
  2. Starts the relay under its supervisor (restarts it after a crash or a hang) and registers
     the supervisor to start at logon (HKCU Run, no window).
  3. Adds one line at the top of ~/.codex/config.toml, after backing the file up:
       openai_base_url = "http://127.0.0.1:18765/backend-api/codex"  # added by codex-retry-relay
     Every Codex that reads this file - CLI, desktop app, VS Code extension - then uses the relay.
  4. Installs the `codexr` command into %APPDATA%\npm.

  Running it again upgrades a running relay. The old relay finishes the requests it is serving
  first, so no Codex turn is interrupted. Undo everything with uninstall.ps1.

.PARAMETER NoConfig
  Leave config.toml alone; only `codexr` will use the relay.
.PARAMETER NoAutostart
  Do not start the relay at logon.
.PARAMETER NoShims
  Do not install the `codexr` command.
#>
param([switch]$NoConfig, [switch]$NoAutostart, [switch]$NoShims)
$ErrorActionPreference = 'Stop'
$RelayDir = $PSScriptRoot
. (Join-Path $RelayDir 'common.ps1')
$RelayPy = Join-Path $RelayDir 'relay.py'

# 1. Python
$py = Find-RelayPython
if (-not $py) { throw 'Python 3 was not found. Install it (and then: pip install requests) and run this again.' }
$pyConsole = Join-Path (Split-Path $py) 'python.exe'
if (-not (Test-Path $pyConsole)) { $pyConsole = $py }
& $pyConsole -I -c 'import sys, requests; sys.exit(0 if sys.version_info >= (3, 8) else 1)' 2>$null
if ($LASTEXITCODE -ne 0) { throw "Python at $pyConsole needs version 3.8+ and the requests package: `"$pyConsole`" -m pip install requests" }
& $pyConsole -I -c 'import PIL, zstandard' 2>$null
if ($LASTEXITCODE -ne 0) { Write-Warning "Conversations with pictures will still be rejected often until you run: `"$pyConsole`" -m pip install zstandard pillow" }
$version = ([regex]::Match((Get-Content -Raw $RelayPy), 'VERSION = "([^"]+)"')).Groups[1].Value
Write-Host "codex-retry-relay $version, Python: $py"

# 2. Relay under its supervisor (takes over from an older relay once that one is idle)
$old = Get-RelayStatus
if (-not $old -and (Test-RelayPortOpen)) { throw "Port $RelayPort is used by another program. Free it and run this again." }
Start-RelaySupervisor $py $RelayDir
if ($old -and $old.name -eq $RelayName) {
    if ($old.version -ne $version -or -not $old.supervised) {
        $action = if ($old.supervised) { 'restart' } else { 'stop' }
        Write-Host "Asking the running relay $($old.version) (pid $($old.pid)) to $action once its $($old.active) request(s) finish..."
        Send-RelayControl $action
    }
} elseif ($old -and $old.pid) {
    Write-Host "Waiting for the running relay 1.x (pid $($old.pid)) to become idle before replacing it..."
    $deadline = (Get-Date).AddMinutes(30)
    while ($true) {
        $s = Get-RelayStatus
        if (-not $s) { break }
        if ($s.active -eq 0) {
            Start-Sleep -Milliseconds 150
            $s2 = Get-RelayStatus
            if ($s2 -and $s2.active -eq 0) { Stop-Process -Id $s.pid -Force -ErrorAction SilentlyContinue; break }
        }
        if ((Get-Date) -gt $deadline) { throw 'The old relay stayed busy for 30 minutes; run install.ps1 again later.' }
        Start-Sleep -Milliseconds 200
    }
}
$status = Wait-Relay { param($s) $s.name -eq $RelayName -and $s.version -eq $version -and $s.supervised } 1800
if (-not $status) { throw "The relay did not come up; see $RelayDir\relay.log" }
Write-Host "Relay running: pid $($status.pid), supervisor pid $($status.supervisor_pid)."

# 3. Start at logon
if (-not $NoAutostart) {
    Set-ItemProperty -Path $RunKey -Name $RunName -Value "`"$py`" -I `"$RelayPy`" --supervise"
    Write-Host "Starts at logon (HKCU Run: $RunName)."
}

# 4. codexr command
if (-not $NoShims) {
    $npmDir = $NpmDir
    if (Test-Path $npmDir) {
        $ps1 = "# codexr shim, written by codex-retry-relay install.ps1`r`n& `"$RelayDir\codexr.ps1`" @args`r`nexit `$LASTEXITCODE`r`n"
        $cmd = "@echo off`r`nrem codexr shim, written by codex-retry-relay install.ps1`r`npowershell -NoProfile -ExecutionPolicy Bypass -File `"$RelayDir\codexr.ps1`" %*`r`n"
        [IO.File]::WriteAllText((Join-Path $npmDir 'codexr.ps1'), $ps1, (New-Object Text.UTF8Encoding($false)))
        [IO.File]::WriteAllText((Join-Path $npmDir 'codexr.cmd'), $cmd, (New-Object Text.ASCIIEncoding))
        Write-Host "Installed the codexr command in $npmDir."
    } else {
        Write-Warning "$npmDir not found (is the Codex CLI installed with npm?); skipped the codexr command."
    }
}

# 5. config.toml
if ($NoConfig) {
    Write-Host 'Left config.toml unchanged (-NoConfig): only codexr uses the relay.'
} else {
    if (-not (Test-Path $CodexHome)) { New-Item -ItemType Directory -Path $CodexHome | Out-Null }
    $bytes = if (Test-Path $CodexConfig) { [IO.File]::ReadAllBytes($CodexConfig) } else { [byte[]]@() }
    $bom = $bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF
    $text = (New-Object Text.UTF8Encoding($false)).GetString($bytes)
    if ($bom) { $text = $text.Substring(1) }
    $nl = if ($text.Contains("`r`n")) { "`r`n" } else { "`n" }
    $top = @()
    foreach ($line in ($text -split "`r?`n")) { if ($line -match '^\s*\[') { break }; $top += $line }
    $existing = @($top | Where-Object { $_ -match '^\s*openai_base_url\s*=' })
    if ($existing.Count -gt 0) {
        if ($existing[0] -like "*$RelayBaseUrl*") {
            Write-Host "config.toml already points Codex at the relay."
        } else {
            Write-Warning "config.toml already sets: $($existing[0])"
            Write-Warning 'Left it unchanged, so the desktop app and VS Code will not use the relay. Remove that line and run install.ps1 again if you want them to.'
        }
    } else {
        $provider = @($top | Where-Object { $_ -match '^\s*model_provider\s*=' })
        if ($provider.Count -gt 0 -and $provider[0] -notmatch '"openai"') {
            Write-Warning "config.toml selects $($provider[0].Trim()); the relay only affects the built-in openai provider."
        }
        if ($bytes.Length -gt 0) {
            $backup = "$CodexConfig.bak-codex-retry-" + (Get-Date -Format 'yyyyMMdd-HHmmss')
            Copy-Item $CodexConfig $backup
            Write-Host "Backed up config.toml to $backup"
        }
        $new = "openai_base_url = `"$RelayBaseUrl`"  $RelayMarker" + $nl + $text
        [IO.File]::WriteAllText($CodexConfig, $new, (New-Object Text.UTF8Encoding($bom)))
        Write-Host "config.toml now points Codex at the relay."
    }
}

Write-Host ''
Write-Host 'Done. To use the relay everywhere:'
Write-Host '  - Codex desktop app: quit it completely (also from the tray) and open it again.'
Write-Host '  - VS Code: run "Developer: Reload Window".'
Write-Host '  - CLI: new codex / codexr sessions use it automatically.'
Write-Host "Status page: http://127.0.0.1:$RelayPort/__relay/"
