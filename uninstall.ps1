<#
.SYNOPSIS
  Undo install.ps1: remove the config.toml line, the logon entry and the codexr command,
  then stop the relay once it is idle.

.PARAMETER KeepRunning
  Leave the relay running until the next logoff, so Codex windows that are still open keep
  working until you restart them.
.PARAMETER Purge
  Also delete the relay's log and state files (the code stays; delete the folder yourself).
#>
param([switch]$KeepRunning, [switch]$Purge)
$ErrorActionPreference = 'Stop'
$RelayDir = $PSScriptRoot
. (Join-Path $RelayDir 'common.ps1')

# 1. config.toml
if (Test-Path $CodexConfig) {
    $bytes = [IO.File]::ReadAllBytes($CodexConfig)
    $bom = $bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF
    $text = (New-Object Text.UTF8Encoding($false)).GetString($bytes)
    if ($bom) { $text = $text.Substring(1) }
    $nl = if ($text.Contains("`r`n")) { "`r`n" } else { "`n" }
    $lines = $text -split "`r?`n"
    $keep = @($lines | Where-Object { -not ($_ -match '^\s*openai_base_url\s*=' -and ($_ -like "*$RelayMarker*" -or $_ -like "*`"$RelayBaseUrl`"*")) })
    if ($keep.Count -ne $lines.Count) {
        $backup = "$CodexConfig.bak-codex-retry-" + (Get-Date -Format 'yyyyMMdd-HHmmss')
        Copy-Item $CodexConfig $backup
        [IO.File]::WriteAllText($CodexConfig, ($keep -join $nl), (New-Object Text.UTF8Encoding($bom)))
        Write-Host "Removed the relay line from config.toml (backup: $backup)."
    } else {
        Write-Host 'config.toml has no relay line.'
    }
}

# 2. Logon entry
if (Get-ItemProperty -Path $RunKey -Name $RunName -ErrorAction SilentlyContinue) {
    Remove-ItemProperty -Path $RunKey -Name $RunName
    Write-Host 'Removed the logon entry.'
}

# 3. codexr command
foreach ($f in @('codexr.ps1', 'codexr.cmd')) {
    $p = Join-Path $NpmDir $f
    if ((Test-Path $p) -and ((Get-Content -Raw $p) -match 'codex-retry')) { Remove-Item $p; Write-Host "Removed $p" }
}

# 4. Stop the relay once idle
if ($KeepRunning) {
    Write-Host 'Relay left running until you log off (-KeepRunning).'
} else {
    $s = Get-RelayStatus
    if ($s -and $s.name -eq $RelayName) {
        Write-Host "Stopping the relay (pid $($s.pid)) once its $($s.active) request(s) finish..."
        Send-RelayControl 'stop'
    } elseif ($s -and $s.pid) {
        Write-Host "Waiting for the relay 1.x (pid $($s.pid)) to become idle..."
        while ($true) {
            $s = Get-RelayStatus
            if (-not $s) { break }
            if ($s.active -eq 0) { Stop-Process -Id $s.pid -Force -ErrorAction SilentlyContinue; break }
            Start-Sleep -Milliseconds 300
        }
    }
    $end = (Get-Date).AddMinutes(30)
    while ((Test-RelayPortOpen) -and (Get-Date) -lt $end) { Start-Sleep -Milliseconds 300 }
    if (Test-RelayPortOpen) { Write-Warning 'The relay is still busy; it will stop after its last request.' } else { Write-Host 'Relay stopped.' }
}

if ($Purge) {
    foreach ($f in @('relay.log', 'relay.log.1', 'supervisor.lock', 'supervisor.pid')) {
        $p = Join-Path $RelayDir $f
        if (Test-Path $p) { Remove-Item $p -ErrorAction SilentlyContinue }
    }
    Write-Host 'Deleted the log and state files.'
}

Write-Host ''
Write-Host 'Restart the Codex desktop app and reload VS Code so they talk to chatgpt.com directly again.'
