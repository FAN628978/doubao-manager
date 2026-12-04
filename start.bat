@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0"

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "scripts\start_service.ps1"
set "serviceExit=%errorlevel%"
if errorlevel 1 pause
exit /b %serviceExit%
