#!/usr/bin/env bash
# DRAFT installer for the Telegram bridge listener systemd unit.
#
# Safety properties:
# - Dry-run by default: prints the plan and changes nothing.
#   Pass --apply only after reviewing README.md and with user approval.
# - Never snapshots tokens or session environment variables into any
#   file. The bot token belongs in a chmod-600 EnvironmentFile outside
#   the repo (see the unit file), never in git.
set -euo pipefail

UNIT_SRC="$(cd "$(dirname "$0")" && pwd)/tg-bridge-listener.service"
UNIT_DST="/etc/systemd/system/tg-bridge-listener.service"
APPLY=0
[ "${1:-}" = "--apply" ] && APPLY=1

echo "Plan:"
echo "  install $UNIT_SRC -> $UNIT_DST"
echo "  systemctl daemon-reload"
echo "  systemctl enable --now tg-bridge-listener.service"
echo "  verify: systemctl status tg-bridge-listener.service"
echo "          python3 $(dirname "$UNIT_SRC")/../worker.py heartbeat"

if [ "$APPLY" -ne 1 ]; then
  echo "Dry run only. Re-run with --apply to execute (requires approval)."
  exit 0
fi

# Refuse to proceed if the unit somehow contains secret-looking material.
if grep -Ev '^\s*#' "$UNIT_SRC" | grep -Eiq '(token|password|secret)\s*=|proxy.*://[^ ]*:[^ ]*@'; then
  echo "Refusing: unit file appears to contain secret material." >&2
  exit 1
fi

install -m 0644 "$UNIT_SRC" "$UNIT_DST"
systemctl daemon-reload
systemctl enable --now tg-bridge-listener.service
systemctl --no-pager status tg-bridge-listener.service || true
