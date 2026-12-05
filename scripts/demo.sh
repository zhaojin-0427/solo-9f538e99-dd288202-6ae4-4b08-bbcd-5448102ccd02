#!/usr/bin/env bash
# 对已启动的服务（默认 http://127.0.0.1:8000）跑完整演示自检。
# 启动服务示例：
#   docker compose up --build        # 或
#   uvicorn app.main:app --port 8000
set -euo pipefail
cd "$(dirname "$0")/.."
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
python3 scripts/demo_flow.py "$BASE_URL"
