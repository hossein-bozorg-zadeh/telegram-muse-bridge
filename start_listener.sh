#!/usr/bin/env bash
# OPTIONAL manual listener starter / guardian self-healing helper.
#
# The supported deployment is the systemd unit (systemd/ + watchdog);
# this is a manual fallback a watchdog/hook can call. TELEGRAM_BOT_TOKEN must already be in the environment
# (e.g. from a secret manager); this script never reads or writes it.
#
# Guardian rule: a heartbeat older than 90s ALWAYS triggers an automatic
# restart first, however old it is — a hung listener process must not
# block recovery (a >600s heartbeat once only woke the agent and the bot
# never came back). A fresh heartbeat (<=90s) with a running listener is
# left alone. Only processes whose cmdline contains this tree's
# listener.py are ever killed. The listener's single-instance lock makes
# a race with systemd's Restart=always safe (the loser exits).
# TG_BRIDGE_DRY_RUN=1 prints the decision without killing/starting.
set -euo pipefail
umask 0077
BASE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$BASE/state/drafts"
chmod 700 "$BASE/state" "$BASE/state/drafts" 2>/dev/null || true

MAX_AGE="${TG_BRIDGE_HEARTBEAT_MAX_AGE:-90}"
DRY_RUN="${TG_BRIDGE_DRY_RUN:-0}"
pattern="$BASE/listener.py"

heartbeat_age() {
  python3 - "$BASE/state/heartbeat.json" <<'PY' 2>/dev/null || echo 999999
import json, sys, time
try:
    ts = float(json.load(open(sys.argv[1]))["ts"])
    print(max(0, int(time.time() - ts)))
except Exception:
    print(999999)
PY
}

listener_pids() {
  local pid
  for pid in $(pgrep -f "$pattern" 2>/dev/null || true); do
    # Verify the cmdline really is this tree's listener before trusting it.
    if tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -qF "$pattern"; then
      echo "$pid"
    fi
  done
}

age="$(heartbeat_age)"
pids="$(listener_pids)"

if [ -n "$pids" ] && [ "$age" -le "$MAX_AGE" ]; then
  echo "listener already running pid $(echo "$pids" | head -n1) heartbeat_age=${age}s"
  exit 0
fi

if [ -n "$pids" ]; then
  echo "stale heartbeat age=${age}s (>${MAX_AGE}s): restarting listener pid(s) $(echo "$pids" | tr '\n' ' ')"
  if [ "$DRY_RUN" = "1" ]; then
    echo "dry-run: would restart stale listener"
    exit 0
  fi
  # shellcheck disable=SC2086
  kill -TERM $pids 2>/dev/null || true
  for _ in 1 2 3 4 5; do
    [ -z "$(listener_pids)" ] && break
    sleep 1
  done
  remaining="$(listener_pids)"
  if [ -n "$remaining" ]; then
    # shellcheck disable=SC2086
    kill -KILL $remaining 2>/dev/null || true
    sleep 1
  fi
elif [ "$DRY_RUN" = "1" ]; then
  echo "dry-run: would start listener heartbeat_age=${age}s"
  exit 0
fi

setsid nohup python3 "$BASE/listener.py" --config "$BASE/local.json" \
  >> "$BASE/state/listener.log" 2>&1 < /dev/null &
echo "listener start requested pid $! heartbeat_age=${age}s"
