# codexr: run the Codex CLI through codex-retry-relay. Same arguments as `codex`, e.g.
#   codexr --dangerously-bypass-approvals-and-sandbox
# Starts the relay (under its supervisor) if it is not running. If it cannot be started,
# Codex is run against chatgpt.com directly so it still works.
$RelayDir = $PSScriptRoot
. (Join-Path $RelayDir 'common.ps1')

$status = Get-RelayStatus
if (-not $status) {
    $py = Find-RelayPython
    if ($py) {
        Start-RelaySupervisor $py $RelayDir
        $status = Wait-Relay { param($s) $true } 10
    }
}
if (-not $status) {
    Write-Warning "codex-retry-relay is not running (see $RelayDir\relay.log). Running codex without it."
    & codex -c 'openai_base_url=https://chatgpt.com/backend-api/codex' @args
    exit $LASTEXITCODE
}
& codex -c "openai_base_url=$RelayBaseUrl" @args
exit $LASTEXITCODE
