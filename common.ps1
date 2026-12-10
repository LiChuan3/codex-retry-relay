# Shared helpers for install.ps1, uninstall.ps1 and codexr.ps1 (dot-sourced). ASCII only:
# Windows PowerShell 5.1 reads BOM-less scripts in the ANSI code page.
$RelayName = 'codex-retry-relay'
$RelayPort = if ($env:CODEX_RELAY_PORT) { [int]$env:CODEX_RELAY_PORT } else { 18765 }
$RelayBaseUrl = "http://127.0.0.1:$RelayPort/backend-api/codex"
$RelayMarker = '# added by codex-retry-relay'
$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$RunName = 'CodexRetryRelay'
$CodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE '.codex' }
$CodexConfig = Join-Path $CodexHome 'config.toml'
$NpmDir = if ($env:CODEX_RELAY_NPM_DIR) { $env:CODEX_RELAY_NPM_DIR } else { Join-Path $env:APPDATA 'npm' }

function Find-RelayPython {
    # pythonw.exe runs without a console window; fall back to python.exe.
    $candidates = @(
        (Join-Path $env:USERPROFILE 'miniconda3\pythonw.exe'),
        (Join-Path $env:USERPROFILE 'anaconda3\pythonw.exe'),
        (Join-Path $env:LOCALAPPDATA 'miniconda3\pythonw.exe')
    )
    foreach ($c in $candidates) { if (Test-Path $c) { return $c } }
    foreach ($n in @('pythonw', 'python')) {
        $g = Get-Command $n -ErrorAction SilentlyContinue | Where-Object { $_.Source -notlike '*\WindowsApps\*' } | Select-Object -First 1
        if ($g) {
            $w = Join-Path (Split-Path $g.Source) 'pythonw.exe'
            if (Test-Path $w) { return $w }
            return $g.Source
        }
    }
    return $null
}

function Get-RelayStatus {
    try {
        $req = [Net.HttpWebRequest]::Create("http://127.0.0.1:$RelayPort/__relay/status")
        $req.Proxy = $null
        $req.Timeout = 3000
        $req.ReadWriteTimeout = 3000
        $resp = $req.GetResponse()
        try {
            $reader = New-Object IO.StreamReader($resp.GetResponseStream())
            return ($reader.ReadToEnd() | ConvertFrom-Json)
        } finally { $resp.Close() }
    } catch { return $null }
}

function Send-RelayControl([string]$Action) {
    $req = [Net.HttpWebRequest]::Create("http://127.0.0.1:$RelayPort/__relay/$Action")
    $req.Method = 'POST'
    $req.Proxy = $null
    $req.Timeout = 5000
    $req.ContentLength = 0
    $req.Headers.Add('X-Relay-Control', '1')
    $req.GetResponse().Close()
}

function Test-RelayPortOpen {
    $c = New-Object System.Net.Sockets.TcpClient
    try { return ($c.ConnectAsync('127.0.0.1', $RelayPort).Wait(500) -and $c.Connected) }
    catch { return $false }
    finally { $c.Close() }
}

function Start-RelaySupervisor([string]$Python, [string]$Dir) {
    # A second supervisor exits at once, so this is safe to call when one is already running.
    Start-Process -FilePath $Python -ArgumentList @('-I', "`"$(Join-Path $Dir 'relay.py')`"", '--supervise') -WindowStyle Hidden
}

function Wait-Relay([scriptblock]$Condition, [int]$Seconds = 20) {
    $end = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $end) {
        $s = Get-RelayStatus
        if ($s -and (& $Condition $s)) { return $s }
        Start-Sleep -Milliseconds 300
    }
    return $null
}
