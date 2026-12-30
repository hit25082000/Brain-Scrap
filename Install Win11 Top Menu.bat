@echo off
setlocal
net session >nul 2>&1
if errorlevel 1 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
cd /d "%~dp0"
".venv\Scripts\python.exe" -m brain_scrap --install-win11-menu
if errorlevel 1 (
    echo ERROR: Brain-Scrap Windows 11 top menu installation failed.
) else (
    echo SUCCESS: Brain-Scrap Windows 11 top menu installed.
)
pause
