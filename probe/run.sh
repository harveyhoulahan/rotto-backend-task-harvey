#!/usr/bin/env bash
# Runs the budgeted probe. Expects the proxy in env vars; never echoes them.
#   export PROXY_HOST=... PROXY_PORT=7777 PROXY_USERNAME=... PROXY_PASSWORD=...
#   ./probe/run.sh            # all boards (plan: 8 Reed / 13 LinkedIn / 11 Indeed requests)
#   ./probe/run.sh --dry-run  # print the plan only
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -z "${PROXY_URL:-}" ] && [ -z "${PROXY_HOST:-}" ]; then
  echo "PROXY_URL or PROXY_HOST/PROXY_USERNAME/PROXY_PASSWORD not set; nothing requested." >&2
  exit 1
fi
exec .venv/bin/python probe/probe.py "$@"
