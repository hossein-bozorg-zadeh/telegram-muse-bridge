#!/data/data/com.termux/files/usr/bin/bash
# pishi-bale-termux.sh — Android Termux sender/receiver 🐱
# Install once:   pkg install python
#                 termux-setup-storage   (so downloads land in ~/storage/downloads/pishi)
# Usage:
#   ./pishi-bale-termux.sh                      menu (1 send, 2 receive)
#   ./pishi-bale-termux.sh send file.pdf        asks destination: 1 Bale 2 Telegram 3 both
#   ./pishi-bale-termux.sh send --to telegram ~/storage/downloads/file.pdf
#   ./pishi-bale-termux.sh receive              receiver -> ~/storage/downloads/pishi
#   ./pishi-bale-termux.sh decrypt "ENC2:..."   decrypt mandatory mirror message
# Token is asked once and stored in ~/.config/pishi-bale (0600), never in this script.
set -uo pipefail
trap 'echo; echo "❌ کنسل شد"; exit 130' INT
HERE="$(cd "$(dirname "$0")" && pwd)"
if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 لازم است؛ نصبش می‌کنم…" >&2
  pkg install -y python || { echo "نصب نشد؛ دستی بزن: pkg install python" >&2; exit 1; }
fi
if [ ! -d "$HOME/storage/downloads" ]; then
  echo "ℹ️ برای ذخیره در دانلودهای گوشی یک بار بزن: termux-setup-storage" >&2
fi
exec python3 "$HERE/pishi_bale.py" "$@"
