#!/usr/bin/env bash
# Continuous local operation: one incremental run per LOOP_PERIOD_S (default hourly), settings re-read from .env.
#   nohup scripts/loop.sh > logs/loop.log 2>&1 &
set -uo pipefail
cd "$(dirname "$0")/.."
export OUTPUT_DIR="$PWD/output" LOG_DIR="$PWD/logs"
while true; do
  set -a; . ./.env; set +a
  PERIOD="${LOOP_PERIOD_S:-3600}"
  t0=$(date +%s)
  ts=$(date +%Y%m%d_%H%M%S)
  echo "[loop] $ts starting run"
  .venv/bin/python -m crawler.main > "logs/run_$ts.log" 2>&1
  echo "[loop] exit=$? $(tail -2 "logs/run_$ts.log" | tr '\n' ' ')"
  wait_s=$(( PERIOD - ($(date +%s) - t0) ))
  [ "$wait_s" -gt 60 ] || wait_s=60
  sleep "$wait_s"
done
