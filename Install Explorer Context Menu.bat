@echo off
setlocal
cd /d "%~dp0"
echo Brain-Scrap Explorer context menu
echo 1. Install or re-register "Enviar para Segundo Cérebro"
echo 2. Remove the context menu entry
choice /c 12 /n /m "Choose 1 or 2: "
if errorlevel 2 (
  ".venv\Scripts\python.exe" -m brain_scrap --uninstall-explorer-menu
) else (
  ".venv\Scripts\python.exe" -m brain_scrap --install-explorer-menu
)
pause
