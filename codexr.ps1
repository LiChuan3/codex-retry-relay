# codexr: run the Codex CLI through the local capacity-retry relay (relay.py in this folder).
# Usage is identical to `codex`, e.g.  codexr --dangerously-bypass-approvals-and-sandbox
# The relay keeps running in the background after Codex exits and is reused next time.
$port = 18765
$dir = $PSScriptRoot
$pyw = Join-Path $env:USERPROFILE 'miniconda3\pythonw.exe'
if (-not (Test-Path $pyw)) { $pyw = (Get-Command pythonw -ErrorAction SilentlyContinue).Source }
if (-not $pyw) { $pyw = (Get-Command python -ErrorAction Stop).Source }

function Test-RelayPort {
    $c = New-Object System.Net.Sockets.TcpClient
    try { return ($c.ConnectAsync('127.0.0.1', $port).Wait(300) -and $c.Connected) }
    catch { return $false }
    finally { $c.Close() }
}

if (-not (Test-RelayPort)) {
    Start-Process -FilePath $pyw -ArgumentList @('-I', "`"$dir\relay.py`"") -WindowStyle Hidden
    for ($i = 0; $i -lt 25 -and -not (Test-RelayPort); $i++) { Start-Sleep -Milliseconds 200 }
    if (-not (Test-RelayPort)) {
        Write-Warning "Retry relay did not start (see $dir\relay.log). Running plain codex instead."
        & codex @args
        exit $LASTEXITCODE
    }
}

& codex -c "openai_base_url=http://127.0.0.1:$port/backend-api/codex" @args
exit $LASTEXITCODE
