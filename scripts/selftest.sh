#!/usr/bin/env bash
# 一键自测：pytest 单元/接口测试 + 启动真实服务 + HTTP 端到端冒烟。
# 用法：bash scripts/selftest.sh [端口]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PORT="${1:-${SELFTEST_PORT:-18000}}"
BASE="http://127.0.0.1:${PORT}"

echo "=================================================================="
echo "[1/4] Python 单元 + Flask 接口测试 (pytest)"
echo "=================================================================="
python3 -m pytest tests/ -q

echo
echo "=================================================================="
echo "[2/4] 启动临时服务 python run.py (${BASE})"
echo "=================================================================="
PORT="$PORT" HOST=127.0.0.1 python3 run.py >"/tmp/etcd-assistant-selftest-${PORT}.log" 2>&1 &
SRV_PID=$!
cleanup() { kill "$SRV_PID" 2>/dev/null || true; wait "$SRV_PID" 2>/dev/null || true; }
trap cleanup EXIT

# 等待健康检查（curl 自带重试，避免固定 sleep）
curl -sf --retry 30 --retry-connrefused --retry-delay 1 "${BASE}/api/health" >/dev/null

echo
echo "=================================================================="
echo "[3/4] HTTP 端到端冒烟 (scripts/http_smoke.py)"
echo "=================================================================="
python3 scripts/http_smoke.py "${BASE}"

echo
echo "=================================================================="
echo "[4/4] 流式回执冒烟：慢回执 + 交错操作 (scripts/stream_smoke.py)"
echo "=================================================================="
python3 scripts/stream_smoke.py "${BASE}"

echo
echo "SELFTEST ALL PASSED (port ${PORT})"
