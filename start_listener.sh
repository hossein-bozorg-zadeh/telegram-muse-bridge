#!/usr/bin/env bash
# OPTIONAL manual listener starter (guardian-style self-healing helper).
#
# The supported deployment is the systemd unit in systemd/ (see README);
# a watchdog/hook can call this script when the heartbeat goes stale.
# It is idempotent: if a listener for this tree is already running, it
# does nothing. TELEGRAM_BOT_TOKEN must already be in the environment
# (e.g. from a secret manager); this script never reads or writes it.
set -euo pipefail
umask 0077
BASE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$BASE/state/drafts"
chmod 700 "$BASE/state" "$BASE/state/drafts" 2>/dev/null || true

pattern="listener.py --config $BASE/local.json"
existing="$(pgrep -f "$pattern" | head -n1 || true)"
if [ -n "$existing" ]; then
  echo "listener already running pid $existing"
  exit 0
fi
setsid nohup python3 "$BASE/listener.py" --config "$BASE/local.json" \
  >> "$BASE/state/listener.log" 2>&1 < /dev/null &
echo "listener start requested pid $!"
