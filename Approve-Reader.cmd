@echo off
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0desktop\approve-reader.ps1"
set "reader_result=%errorlevel%"
pause
exit /b %reader_result%
