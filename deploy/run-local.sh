#!/usr/bin/env bash
# 本地起服务：payment-stub(18081) + order-api(18080)
# 用法：
#   bash deploy/run-local.sh
#   PYTHON_BIN=/path/to/python bash deploy/run-local.sh   # 指定解释器
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"

# 默认用 conda 环境 aeon-operator-env；没有则回退到项目 venv
PYTHON_BIN="${PYTHON_BIN:-$HOME/miniconda3/envs/aeon-operator-env/bin/python}"
if [ ! -x "$PYTHON_BIN" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then
    PYTHON_BIN="$ROOT/.venv/bin/python"
  else
    echo "[run-local] 未找到可用的 Python，请先创建环境："
    echo "  conda create -y -n aeon-operator-env python=3.11"
    echo "  \$HOME/miniconda3/envs/aeon-operator-env/bin/python -m pip install -r requirements.txt"
    exit 1
  fi
fi
echo "[run-local] python: $PYTHON_BIN ($("$PYTHON_BIN" -V 2>&1))"

mkdir -p logs data
export DB_URL="${DB_URL:-sqlite+aiosqlite:///$ROOT/data/order.db}"
export PAY_URL="${PAY_URL:-http://127.0.0.1:18081/pay}"

echo "[run-local] DB_URL=$DB_URL"
echo "[run-local] PAY_URL=$PAY_URL"

"$PYTHON_BIN" -m uvicorn payment_stub.app:app \
  --host 127.0.0.1 --port "${STUB_PORT:-18081}" > logs/payment-stub.log 2>&1 &
STUB_PID=$!

"$PYTHON_BIN" -m uvicorn app.main:app \
  --host 127.0.0.1 --port "${API_PORT:-18080}" > logs/order-api.log 2>&1 &
API_PID=$!

echo "[run-local] pid: stub=$STUB_PID api=$API_PID"
echo "[run-local] logs: $ROOT/logs/{payment-stub,order-api}.log"
echo "[run-local] stop: kill $STUB_PID $API_PID"

trap 'kill $STUB_PID $API_PID 2>/dev/null || true' INT TERM
wait
