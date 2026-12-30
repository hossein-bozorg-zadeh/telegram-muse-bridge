#!/usr/bin/env bash
# Update helper: backup -> tests -> (optional) restart, rollback on failure.
# DRY-RUN BY DEFAULT. Usage: ./update.sh [--apply] [--restart-cmd "..."]
# It never touches local.json/state contents, never prints secrets,
# and never pulls code by itself — update the files first (git pull /
# copy), then run this to verify safely.
set -euo pipefail
cd "$(dirname "$0")"
APPLY=0; RESTART_CMD=""
while [ $# -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --restart-cmd) RESTART_CMD="${2:-}"; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac; shift
done
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP="backups/bridge-$STAMP.tgz"
echo "plan: backup code (no state/local.json) -> $BACKUP"
echo "plan: run offline tests: python3 -m unittest discover -s tests"
[ -n "$RESTART_CMD" ] && echo "plan: restart: $RESTART_CMD"
echo "plan: on test failure, restore backup (rollback)"
if [ "$APPLY" != 1 ]; then
  echo "dry-run only; rerun with --apply to do it"; exit 0
fi
mkdir -p backups
tar --exclude=state --exclude=local.json --exclude=conversation.md \
    --exclude=downloads --exclude=backups --exclude=__pycache__ \
    -czf "$BACKUP" .
echo "backup: $BACKUP"
if ! python3 -m unittest discover -s tests; then
  echo "tests FAILED — rolling back from $BACKUP" >&2
  tar -xzf "$BACKUP"
  echo "rolled back; fix the update and retry" >&2
  exit 1
fi
echo "tests OK"
if [ -n "$RESTART_CMD" ]; then
  echo "restarting: $RESTART_CMD"
  bash -c "$RESTART_CMD"
fi
echo "update verified ✅ (backup kept at $BACKUP)"
