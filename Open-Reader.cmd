@echo off
cd /d "%~dp0"
set "LR_PY=%USERPROFILE%\.local\share\latex-reader\.venv\Scripts\python.exe"
if not exist "%LR_PY%" (
  powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0install.ps1" -Mode Standalone
  if errorlevel 1 (
    pause
    exit /b 1
  )
)
"%LR_PY%" -X utf8 desktop\reader.py %*
if errorlevel 1 pause
