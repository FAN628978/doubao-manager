#!/bin/sh
set -eu

ROOT=$(CDPATH= cd "$(dirname "$0")/.." && pwd -P)
cd "$ROOT"
export PYTHONUTF8=1

UV_DIR="$ROOT/.tools/uv"
if [ -x "$UV_DIR/uv" ]; then
    PATH="$UV_DIR:$PATH"
    export PATH
fi
if ! command -v uv >/dev/null 2>&1; then
    if ! command -v curl >/dev/null 2>&1; then
        echo "未找到 uv 或 curl。请先安装 uv，再重新运行此脚本。" >&2
        exit 1
    fi
    echo "正在安装项目所需的 uv..."
    mkdir -p "$UV_DIR"
    curl --fail --location --silent --show-error https://astral.sh/uv/install.sh |
        UV_UNMANAGED_INSTALL="$UV_DIR" /bin/sh
    PATH="$UV_DIR:$PATH"
    export PATH
fi

PYTHON="$ROOT/.venv/bin/python"
if [ ! -x "$PYTHON" ]; then
    echo "正在准备 Python 3.12 并创建项目虚拟环境..."
    uv venv --python 3.12 "$ROOT/.venv"
fi

echo "正在安装项目依赖..."
uv pip install --python "$PYTHON" --default-index "https://pypi.tuna.tsinghua.edu.cn/simple" -r "$ROOT/requirements.txt"
echo "正在检查项目专用 Chrome..."
"$PYTHON" "$ROOT/scripts/install_chrome.py" --if-missing

exec "$PYTHON" "$ROOT/portable_main.py"
