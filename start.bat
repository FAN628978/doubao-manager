@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0"

where uv >nul 2>nul
if errorlevel 1 (
  echo [ERROR] 未找到 uv，请先安装 uv 并将其加入 PATH。
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo 正在使用 uv 创建 Python 虚拟环境...
  uv venv .venv
  if errorlevel 1 goto :fail
)

uv run --no-project --python ".venv\Scripts\python.exe" python -c "import fastapi, uvicorn, playwright, multipart, PIL" >nul 2>nul
if errorlevel 1 (
  echo 正在使用 uv 安装 Python 依赖...
  uv pip install --python ".venv\Scripts\python.exe" -r requirements.txt
  if errorlevel 1 goto :fail
)

if not exist data mkdir data

uv run --no-project --python ".venv\Scripts\python.exe" python scripts\install_chrome.py --if-missing
if errorlevel 1 (
  echo [ERROR] 项目专用 Chrome 安装失败，未启动服务。
  pause
  exit /b 1
)

rem 只结束本项目的旧服务，等待退出后再启动
powershell.exe -NoProfile -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "$pythonPath = (Resolve-Path '.venv\Scripts\python.exe').Path;" ^
  "$uvicornArgs = '\s-m\s+uvicorn\s+app:app\s+--app-dir\s+src\s+--host\s+127\.0\.0\.1\s+--port\s+8765\s*$';" ^
  "$listenerQuery = @{ Namespace = 'root/StandardCimv2'; ClassName = 'MSFT_NetTCPConnection'; Filter = 'LocalPort = 8765 AND State = 2 AND (LocalAddress = ''127.0.0.1'' OR LocalAddress = ''0.0.0.0'')' };" ^
  "foreach ($ownerId in ((Get-CimInstance @listenerQuery).OwningProcess | Sort-Object -Unique)) {" ^
  "  $process = Get-CimInstance Win32_Process -Filter ('ProcessId = ' + $ownerId);" ^
  "  if (!$process) { continue };" ^
  "  $parent = Get-CimInstance Win32_Process -Filter ('ProcessId = ' + $process.ParentProcessId);" ^
  "  if ($process.CommandLine -notmatch $uvicornArgs -or $pythonPath -notin ($process.ExecutablePath, $parent.ExecutablePath)) { throw ('Port 8765 is in use by another process (PID ' + $ownerId + ').') };" ^
  "  Write-Host ('Stopping the previous Doubao Account Desk instance (PID ' + $ownerId + ')...');" ^
  "  $service = Get-Process -Id $ownerId;" ^
  "  Stop-Process -InputObject $service -Force;" ^
  "  if (!$service.WaitForExit(10000)) { throw ('Timed out waiting for PID ' + $ownerId + ' to exit.') };" ^
  "};" ^
  "if (Get-CimInstance @listenerQuery) { throw 'Port 8765 is still in use.' }"
if errorlevel 1 (
  echo [ERROR] 无法释放 8765 端口，未启动服务。
  pause
  exit /b 1
)

start "Doubao Account Desk" cmd /c "timeout /t 2 >nul & start http://127.0.0.1:8765"
echo Doubao Account Desk 正在启动：http://127.0.0.1:8765
echo 关闭本窗口即可停止本地服务。
uv run --no-project --python ".venv\Scripts\python.exe" python -m uvicorn app:app --app-dir src --host 127.0.0.1 --port 8765
pause
exit /b %errorlevel%

:fail
echo.
echo [ERROR] 启动失败，请检查 uv、Python 环境和网络后重试。
pause
exit /b 1
