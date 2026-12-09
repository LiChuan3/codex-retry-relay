@echo off
rem Put this file in %APPDATA%\npm (or any folder on PATH) so `codexr` works from cmd.
powershell -NoProfile -ExecutionPolicy Bypass -File "%USERPROFILE%\.codex-retry\codexr.ps1" %*
