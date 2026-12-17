#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

unset LARKSUITE_CLI_APP_ID
unset LARKSUITE_CLI_USER_ACCESS_TOKEN
unset LARKSUITE_CLI_BRAND
unset STOCK_MONITOR_LARK_CLI
unset STOCK_MONITOR_LARK_PROFILE
unset STOCK_MONITOR_LARK_CHAT_ID
unset STOCK_MONITOR_PUBLIC_URL

exec "$ROOT/.venv/bin/python" -m stock_monitor.web \
  --root "$ROOT" \
  --host :: \
  --port 11807 \
  --auto-refresh-seconds 0
