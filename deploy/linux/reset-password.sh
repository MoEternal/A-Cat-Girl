#!/usr/bin/env bash
set -Eeuo pipefail
cd -- "$(dirname -- "$0")"
if [[ ! -x .venv/bin/python ]]; then
    echo "未找到运行环境，请先启动一次一只猫娘。" >&2
    exit 1
fi
exec .venv/bin/python -m catgirl.auth
