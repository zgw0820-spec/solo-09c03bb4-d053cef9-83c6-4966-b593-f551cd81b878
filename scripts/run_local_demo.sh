#!/usr/bin/env bash
# run_local_demo.sh — 不依赖 Docker，在本机直接启动“网页 + 两个工作器”。
# 工作器 debian12 使用宿主 gcc；若已运行 scripts/fetch_deb11_toolchain.py
# 准备好真实 Debian11 GCC10 包装器，则 debian11 工作器自动使用它。
#
# 用法: bash scripts/run_local_demo.sh [port]
# 停止: Ctrl-C（会一并关闭三个进程）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${1:-8000}"
LOG_DIR="${LOG_DIR:-/tmp/gsb-demo-logs}"
mkdir -p "$LOG_DIR"

if [ -x "$ROOT/.venv/bin/python" ]; then
  PY="$ROOT/.venv/bin/python"
else
  PY="$(command -v python3)"
  if ! "$PY" -c "import fastapi, uvicorn" 2>/dev/null; then
    echo "未找到 FastAPI。请先创建虚拟环境并安装依赖："
    echo "  python3 -m venv "$ROOT/.venv" && "$ROOT/.venv/bin/pip" install -r "$ROOT/web/requirements.txt""
    exit 1
  fi
fi

DEB11_CC="${DEB11_CC:-/tmp/gsb-dl/deb11-root/deb11-gcc}"
if [ -x "$DEB11_CC" ]; then
  DEB11_CC_EFF="$DEB11_CC"
  echo "[demo] Debian11 工作器使用真实 GCC10 工具链: $DEB11_CC"
else
  DEB11_CC_EFF="gcc"
  echo "[demo] 未发现 Debian11 工具链包装器，debian11 工作器将使用宿主 gcc（仅本机演示）"
  echo "       可运行: $PY $ROOT/scripts/fetch_deb11_toolchain.py"
fi

PIDS=()
cleanup() {
  echo; echo "[demo] 正在停止进程…"
  for p in "${PIDS[@]:-}"; do
    [ -n "$p" ] && kill "$p" 2>/dev/null || true
  done
  sleep 1
  for p in "${PIDS[@]:-}"; do
    [ -n "$p" ] && kill -9 "$p" 2>/dev/null || true
  done
}
trap cleanup INT TERM EXIT

echo "[demo] 启动 FastAPI 网页 on http://127.0.0.1:$PORT （日志 $LOG_DIR/web.log）"
( cd "$ROOT/web" && CANDIDATES_DIR="$ROOT/candidates" PYTHONUNBUFFERED=1 \
  "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
  >"$LOG_DIR/web.log" 2>&1 ) &
PIDS+=($!)

# 等待网页健康
for i in $(seq 1 40); do
  if "$PY" -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:$PORT/api/health',timeout=2).status==200 else 1)" 2>/dev/null; then
    break
  fi
  sleep 1
done

echo "[demo] 启动 worker-deb12（gcc）"
( WEB_BASE_URL="http://127.0.0.1:$PORT" PROFILE=debian12 WORKER_ID=local-deb12 \
  CC=gcc POLL_INTERVAL=1 PYTHONUNBUFFERED=1 PYTHONPATH="$ROOT/worker" \
  WORK_ROOT=/tmp/gsb-demo-runs \
  "$PY" "$ROOT/worker/agent.py" >"$LOG_DIR/worker-deb12.log" 2>&1 ) &
PIDS+=($!)

echo "[demo] 启动 worker-deb11（CC=$DEB11_CC_EFF）"
( WEB_BASE_URL="http://127.0.0.1:$PORT" PROFILE=debian11 WORKER_ID=local-deb11 \
  CC="$DEB11_CC_EFF" POLL_INTERVAL=1 PYTHONUNBUFFERED=1 PYTHONPATH="$ROOT/worker" \
  WORK_ROOT=/tmp/gsb-demo-runs \
  "$PY" "$ROOT/worker/agent.py" >"$LOG_DIR/worker-deb11.log" 2>&1 ) &
PIDS+=($!)

echo ""
echo "=============================================================="
echo " 网页:   http://127.0.0.1:$PORT"
echo " 日志:   $LOG_DIR/{web,worker-deb11,worker-deb12}.log"
echo " 打开页面后点「全部候选试跑（双端）」即可看到完整流程。"
echo " Ctrl-C 停止全部进程。"
echo "=============================================================="
wait
