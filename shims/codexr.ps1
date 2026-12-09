# Put this file in %APPDATA%\npm (or any folder on PATH) so `codexr` works from PowerShell.
& "$env:USERPROFILE\.codex-retry\codexr.ps1" @args
exit $LASTEXITCODE
