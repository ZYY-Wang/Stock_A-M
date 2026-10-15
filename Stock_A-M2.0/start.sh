#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

unset LARKSUITE_CLI_APP_ID
unset LARKSUITE_CLI_USER_ACCESS_TOKEN
unset LARKSUITE_CLI_BRAND

export STOCK_MONITOR_LARK_CLI="/home/tiger/XiaoWang_bot/.tools/lark-cli/lark-cli"
export STOCK_MONITOR_LARK_PROFILE="stock_am"
export STOCK_MONITOR_LARK_CHAT_ID="oc_561ded3cd4a5e67ba840514e92e9be17"
export STOCK_MONITOR_PUBLIC_URL="https://zh49hbbcao.merlin-devbox.bytedance.net"

exec "$ROOT/.venv/bin/python" -m stock_monitor.web \
  --root "$ROOT" \
  --host 0.0.0.0 \
  --port 8765
