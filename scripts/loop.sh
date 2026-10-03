#!/usr/bin/env bash
# Continuous local operation: one incremental run after another, settings from .env.
#   nohup scripts/loop.sh > logs/loop.log 2>&1 &
set -uo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
export OUTPUT_DIR="$PWD/output" LOG_DIR="$PWD/logs"
INTERVAL="${LOOP_INTERVAL_S:-300}"
while true; do
  ts=$(date +%Y%m%d_%H%M%S)
  echo "[loop] $ts starting run"
  .venv/bin/python -m crawler.main > "logs/run_$ts.log" 2>&1
  echo "[loop] exit=$? $(tail -2 "logs/run_$ts.log" | tr '\n' ' ')"
  sleep "$INTERVAL"
done
