#!/usr/bin/env bash
set -euo pipefail

export MUSIC_DIR="${MUSIC_DIR:-/music}"
export DATA_DIR="${DATA_DIR:-/data}"
export STATIC_DIR="${STATIC_DIR:-/app/static}"
export NCM_API_HOST="${NCM_API_HOST:-127.0.0.1}"
export NCM_API_PORT="${NCM_API_PORT:-3000}"
export KG_API_HOST="${KG_API_HOST:-127.0.0.1}"
export KG_API_PORT="${KG_API_PORT:-3001}"

mkdir -p "$MUSIC_DIR" "$DATA_DIR" || true

# Background supervisor for built-in NetEase API with exponential backoff
start_ncm_supervisor() {
  local backoff=2
  local failures=0
  while true; do
    if [ "$failures" -ge 5 ]; then
      echo "[entrypoint] Built-in NetEase API crashed 5 times; pausing NetEase service."
      break
    fi
    echo "[entrypoint] Starting built-in NetEase API on ${NCM_API_HOST}:${NCM_API_PORT}..."
    http_proxy="" https_proxy="" HTTP_PROXY="" HTTPS_PROXY="" no_proxy="*" NO_PROXY="*" \
      node /app/ncm-api/server.js || true
    failures=$((failures + 1))
    sleep "$backoff"
    backoff=$((backoff * 2))
  done
}

# Background supervisor for built-in KuGou Music API (MakcRe/KuGouMusicApi)
start_kg_supervisor() {
  local backoff=2
  local failures=0
  while true; do
    if [ "$failures" -ge 5 ]; then
      echo "[entrypoint] Built-in KuGou API crashed 5 times; pausing KuGou service."
      break
    fi
    echo "[entrypoint] Starting built-in KuGou API on ${KG_API_HOST}:${KG_API_PORT}..."
    (cd /app/kg-api && \
      http_proxy="" https_proxy="" HTTP_PROXY="" HTTPS_PROXY="" no_proxy="*" NO_PROXY="*" \
      platform="lite" HOST="${KG_API_HOST}" PORT="${KG_API_PORT}" \
      node app.js) || true
    failures=$((failures + 1))
    sleep "$backoff"
    backoff=$((backoff * 2))
  done
}

if [ -f "/app/ncm-api/server.js" ] && command -v node >/dev/null 2>&1; then
  start_ncm_supervisor &
fi

if [ -f "/app/kg-api/app.js" ] && command -v node >/dev/null 2>&1; then
  start_kg_supervisor &
fi

# Start main FastAPI service (serves REST API, SSE, Audio Range streaming, and Vue SPA)
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8080}" --app-dir /app/backend
