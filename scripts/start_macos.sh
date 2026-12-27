#!/bin/sh
set -eu

ROOT=$(CDPATH= cd "$(dirname "$0")/.." && pwd -P)
cd "$ROOT"
export PYTHONUTF8=1

PYTHON="$ROOT/.venv/bin/python"
if [ ! -x "$PYTHON" ]; then
    if ! command -v uv >/dev/null 2>&1; then
        echo "未找到 uv。请先安装 uv，再重新运行此脚本。" >&2
        exit 1
    fi
    echo "正在创建 Python 环境并安装依赖..."
    uv venv --python 3.12 "$ROOT/.venv"
    uv pip install --python "$PYTHON" -r "$ROOT/requirements.txt"
fi

exec "$PYTHON" "$ROOT/portable_main.py"
