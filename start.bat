@echo off
setlocal
"%SystemRoot%\System32\chcp.com" 65001 >nul 2>nul
set "PYTHONUTF8=1"
cd /d "%~dp0"

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "scripts\start_service.ps1"
set "serviceExit=%errorlevel%"
if errorlevel 1 pause
exit /b %serviceExit%
