@echo off
setlocal
"%SystemRoot%\System32\chcp.com" 65001 >nul 2>nul
set "PYTHONUTF8=1"
cd /d "%~dp0"

set "UV_UNMANAGED_INSTALL=%CD%\.tools\uv"
set "PATH=%UV_UNMANAGED_INSTALL%;%PATH%"
where uv.exe >nul 2>nul
if errorlevel 1 (
  echo 正在安装项目所需的 uv...
  powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference = 'Stop'; Invoke-RestMethod 'https://astral.sh/uv/install.ps1' | Invoke-Expression"
  if errorlevel 1 goto :fail
)

if not exist ".venv\Scripts\python.exe" (
  echo 正在准备 Python 3.12 并创建项目虚拟环境...
  uv.exe venv --python 3.12 .venv
  if errorlevel 1 goto :fail
)

uv.exe pip install --python ".venv\Scripts\python.exe" --default-index "https://pypi.tuna.tsinghua.edu.cn/simple" -r requirements.txt
if errorlevel 1 goto :fail
".venv\Scripts\python.exe" scripts\install_chrome.py --if-missing
if errorlevel 1 goto :fail

if /i not "%~1"=="--startup" (
  echo [OK] 环境已就绪。双击 start.bat 启动管理台。
  pause
)
exit /b 0

:fail
echo [ERROR] 环境准备失败，请检查上方报错，修复后重新运行 setup.bat。
if /i not "%~1"=="--startup" pause
exit /b 1
