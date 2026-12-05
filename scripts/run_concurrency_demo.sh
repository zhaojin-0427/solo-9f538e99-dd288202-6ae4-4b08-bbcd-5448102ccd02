#!/usr/bin/env bash
# 启动一个带“确定性慢搜索缝隙”的本地服务，跑 scripts/demo_concurrency.py。
#
# 为什么需要 PLAN_SEARCH_DELAY_SECONDS：内置三张演示图的穷举在毫秒级，
# 直接打 wait_timeout 很难稳定触发；设置该环境变量后，每轮同图搜索开算前
# 先等待指定秒数（仅测试/演示缝隙，生产不设置即为零延迟）。
#
# 用法：
#   bash scripts/run_concurrency_demo.sh
# 可调变量：PORT（默认 8011）、PY（默认 python3）、
#           PLAN_SEARCH_DELAY_SECONDS（默认 1.2）、CONCURRENCY_DB（默认 data/concurrency_check.db）
set -euo pipefail
cd "$(dirname "$0")/.."

PORT="${CONCURRENCY_PORT:-8011}"
PY="${PY:-python3}"
DELAY="${PLAN_SEARCH_DELAY_SECONDS:-1.2}"
DB_REL="${CONCURRENCY_DB:-data/concurrency_check.db}"
DB_ABS="$(cd "$(dirname "$DB_REL")" && pwd)/$(basename "$DB_REL")"
LOG="/tmp/museum-concurrency-uvicorn-${PORT}.log"

# 干净的自检库，保证会话计数与计数断言可重复
rm -f "$DB_ABS" "$DB_ABS-journal" "$DB_ABS-wal" "$DB_ABS-shm"

echo "启动并发自检服务：$PY -m uvicorn app.main:app --host 127.0.0.1 --port $PORT"
echo "  PLAN_SEARCH_DELAY_SECONDS=$DELAY  SIGN_DB_PATH=$DB_ABS"
echo "  日志：$LOG"

SIGN_DB_PATH="$DB_ABS" PLAN_SEARCH_DELAY_SECONDS="$DELAY" \
  "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
  >"$LOG" 2>&1 &
SRV_PID=$!

cleanup() {
  kill "$SRV_PID" 2>/dev/null || true
  wait "$SRV_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# 等待健康检查（最多 ~20s），用 Python 标准库探测，不依赖 curl
ready=0
for _ in $(seq 1 40); do
  if CONC_PORT="$PORT" "$PY" -c '
import json, os, urllib.request
port = os.environ["CONC_PORT"]
url = "http://127.0.0.1:" + port + "/api/v1/health"
try:
    with urllib.request.urlopen(url, timeout=2) as r:
        raise SystemExit(0 if json.loads(r.read()).get("status") == "ok" else 1)
except Exception:
    raise SystemExit(1)
'; then
    ready=1
    echo "服务已就绪。"
    break
  fi
  sleep 0.5
done

if [ "$ready" -ne 1 ]; then
  echo "服务未就绪，最后 30 行日志：" >&2
  tail -n 30 "$LOG" >&2 || true
  exit 1
fi

"$PY" scripts/demo_concurrency.py "http://127.0.0.1:${PORT}"
