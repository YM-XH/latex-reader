@echo off
cd /d "%~dp0"
"%USERPROFILE%\.local\share\latex-reader\.venv\Scripts\python.exe" -X utf8 desktop\reader.py %*
if errorlevel 1 pause
