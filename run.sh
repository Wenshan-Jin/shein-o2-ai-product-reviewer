#!/usr/bin/env bash
# 评委复跑统一入口：优先使用当前目录下的 .venv/bin/python，否则回退到 PYTHON 或 python3。
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUTF8=1
if [[ -x "$HERE/.venv/bin/python" ]]; then
  PY="$HERE/.venv/bin/python"
else
  PY="${PYTHON:-python3}"
fi
exec "$PY" "$HERE/cli.py" "$@"
