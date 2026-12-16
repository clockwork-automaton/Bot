#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

# 从 .env 读环境变量（LLM_API_KEY 等），再启动 bot
if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

exec .venv/bin/python bot.py
