@echo off
setlocal
cd /d "%~dp0"
set /p "EXTID=Chromium extension ID: "
"%~dp0.venv\Scripts\python.exe" -m brain_scrap.desktop.native_host --register "%EXTID%"
if errorlevel 1 (
  echo Registration failed. Check that the Brain-Scrap virtual environment is installed.
  pause
  exit /b 1
)
echo Brain-Scrap auto-launch is registered for Chrome, Edge, Brave, Chromium, and Comet.
pause
