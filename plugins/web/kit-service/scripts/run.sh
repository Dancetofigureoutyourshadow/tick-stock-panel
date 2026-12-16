#!/usr/bin/env bash
# Start the KiT forecasting service (default http://127.0.0.1:8817).
# Re-running it stops the previous kit-service instance first.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# Read one key from .env without executing it; explicit environment wins.
env_value() {
  local line
  line="$(grep -E "^[[:space:]]*$1=" .env 2>/dev/null | tail -n 1 || true)"
  line="${line#*=}"
  line="${line%$'\r'}"
  line="${line%\"}"; line="${line#\"}"
  line="${line%\'}"; line="${line#\'}"
  printf '%s' "$line"
}

: "${HOST:=$(env_value HOST)}"
: "${PORT:=$(env_value PORT)}"
: "${LOG_LEVEL:=$(env_value LOG_LEVEL)}"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8817}"
LOG_LEVEL="${LOG_LEVEL:-info}"
export HOST PORT LOG_LEVEL

# Only stop a process that is this checkout's uvicorn; never touch other apps.
pids="$(lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)"
for pid in $pids; do
  cmd="$(ps -o command= -p "$pid" 2>/dev/null || true)"
  cwd="$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' || true)"
  if [[ "$cwd" != "$ROOT" || "$cmd" != *"app.main:app"* ]]; then
    echo "端口 $PORT 被其他进程占用（PID $pid）：$cmd" >&2
    echo "本脚本只重启 kit-service，不会结束该进程；请换 PORT 或手动处理。" >&2
    exit 1
  fi
  echo "停止已在运行的 kit-service（PID $pid）..."
  kill "$pid" 2>/dev/null || true
  for _ in {1..20}; do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.25
  done
  if kill -0 "$pid" 2>/dev/null; then
    echo "进程未在 5s 内退出，强制结束（PID $pid）。" >&2
    kill -9 "$pid" 2>/dev/null || true
  fi
done

for _ in {1..20}; do
  lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1 || break
  sleep 0.25
done

PY="$ROOT/.venv/bin/python"
if [[ ! -x "$PY" ]]; then
  echo "未找到 $ROOT/.venv，先在本目录运行 uv sync。" >&2
  exit 1
fi

exec "$PY" -m uvicorn app.main:app \
  --host "$HOST" \
  --port "$PORT" \
  --log-level "$LOG_LEVEL"
