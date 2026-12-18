@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\update.ps1" %*
set "reader_result=%errorlevel%"
pause
exit /b %reader_result%
