#!/bin/bash
# pishi-bale.sh — فرستنده و گیرندهٔ فایل از راه بله، برای مک 🐱
#
# استفاده:
#   ./pishi-bale.sh send file.pdf [file2 ...]   ارسال به بله + تلگرام حسین
#   ./pishi-bale.sh file.pdf                    همان send (کشیدن فایل روی اسکریپت)
#   ./pishi-bale.sh receive                     گیرنده: فایل‌های بات بله → ~/Downloads/pishi
#   ./pishi-bale.sh receive --once              فقط یک بار چک کن
#   ./pishi-bale.sh                             منو
#
# گیرنده فقط اینترنت بله لازم دارد (بدون اینترنت بین‌المللی هم کار می‌کند).
# فایل بزرگ تکه‌تکه می‌آید (.part001...) + مانیفست؛ خودکار سرهم و sha256 چک می‌شود.
# نکته: getUpdates گیرنده با لیسنر سرور رقابت دارد؛ وقتی منتظر فایلی اجراش کن، بعد Ctrl+C.
#
# توکن‌ها داخل این فایل نیستند؛ بار اول پرسیده و در ~/.config/pishi-bale/ با مجوز 600 ذخیره می‌شوند.
set -uo pipefail

BALE_CHAT="333333333"      # چت خصوصی حسین در بله
TG_CHAT="111111111"         # چت خصوصی حسین در تلگرام
CFG="$HOME/.config/pishi-bale"; mkdir -p "$CFG"; chmod 700 "$CFG"
DEST="$HOME/Downloads/pishi"
PARTS="$DEST/.parts"

# ---------- توکن ----------
get_token() { # $1=نام فایل توکن  $2=نام قدیمی (سازگاری)  $3=متن پرسش
  if [ ! -s "$CFG/$1" ] && [ -n "$2" ] && [ -s "$CFG/$2" ]; then
    cp "$CFG/$2" "$CFG/$1"; chmod 600 "$CFG/$1"
  fi
  if [ ! -s "$CFG/$1" ]; then
    printf '%s' "$3" >&2; read -rs t; echo >&2
    [ -n "$t" ] || { echo "توکن خالی است" >&2; exit 1; }
    printf '%s' "$t" > "$CFG/$1"; chmod 600 "$CFG/$1"
  fi
  cat "$CFG/$1"
}

# ---------- ارسال ----------
pick_files() { # انتخاب فایل با پنجرهٔ مک، هر مسیر یک خط
  osascript -e 'set fs to choose file with prompt "فایل‌ها رو انتخاب کن 🐱" with multiple selections allowed' \
            -e 'set out to ""' -e 'repeat with f in fs' \
            -e 'set out to out & POSIX path of f & linefeed' -e 'end repeat' -e 'return out' 2>/dev/null
}
notify() { osascript -e "display notification \"$1\" with title \"پیشی بله 🐱\"" >/dev/null 2>&1 || true; }

cmd_send() {
  if [ "$#" -lt 1 ]; then
    local picked; picked="$(pick_files)"
    [ -n "$picked" ] || { echo "لغو شد" >&2; exit 1; }
    local files=(); while IFS= read -r l; do [ -n "$l" ] && files+=("$l"); done <<< "$picked"
    set -- "${files[@]}"
  fi
  local bale_token tg_token f
  bale_token="$(get_token bale-token bale_token 'توکن بات بله: ')"
  tg_token="$(get_token tg-token tg_token 'توکن بات تلگرام (برای فوروارد به تلگرام): ')"
  for f in "$@"; do
    [ -f "$f" ] || { echo "پیدا نشد: $f" >&2; continue; }
    echo "📤 بله: $f"
    if curl -fsS -F "chat_id=$BALE_CHAT" -F "document=@$f" \
        -F "caption=📎 از مک: $(basename "$f")" \
        "https://tapi.bale.ai/bot${bale_token}/sendDocument" >/dev/null; then
      echo "✅ بله رسید"; notify "✅ رسید بله: $(basename "$f")"
    else
      echo "❌ بله نرسید: $f" >&2
    fi
    echo "📤 تلگرام: $f"
    if curl -fsS -F "chat_id=$TG_CHAT" -F "document=@$f" \
        -F "caption=📎 از مک (از راه بله): $(basename "$f")" \
        "https://api.telegram.org/bot${tg_token}/sendDocument" >/dev/null; then
      echo "✅ تلگرام رسید"
    else
      echo "❌ تلگرام نرسید (شاید اینترنت بین‌المللی قطع است): $f" >&2
    fi
  done
}

# ---------- دریافت ----------
TOKEN=""; API=""
OFFSET_FILE="$CFG/receive-offset"; SEEN="$CFG/receive-seen"

download_file() { # $1=file_id $2=dest
  local path
  path=$(curl -fsS "$API/getFile?file_id=$1" | python3 -c 'import sys,json;print(json.load(sys.stdin)["result"]["file_path"])') || return 1
  curl -fsS -o "$2" "https://tapi.bale.ai/file/bot${TOKEN}/${path}"
}

try_reassemble() { # هر مانیفست کامل را سرهم کن
  python3 - "$PARTS" "$DEST" <<'PY'
import hashlib, json, os, sys
parts_dir, dest = sys.argv[1], sys.argv[2]
for mf in sorted(os.listdir(parts_dir)):
    if not mf.endswith(".manifest.json"): continue
    try: m = json.load(open(os.path.join(parts_dir, mf)))
    except Exception: continue
    names = [f'{m["name"]}.part{i:03d}' for i in range(1, m["parts"]+1)]
    if not all(os.path.exists(os.path.join(parts_dir, n)) for n in names):
        got = sum(os.path.exists(os.path.join(parts_dir, n)) for n in names)
        print(f'⏳ {m["name"]}: {got}/{m["parts"]} تکه رسیده'); continue
    out = os.path.join(dest, m["name"]); h = hashlib.sha256()
    with open(out, "wb") as f:
        for n in names:
            data = open(os.path.join(parts_dir, n), "rb").read()
            h.update(data); f.write(data)
    if h.hexdigest() == m["sha256"]:
        print(f'✅ سرهم شد و چک‌سام درسته: {out}')
        for n in names: os.remove(os.path.join(parts_dir, n))
        os.remove(os.path.join(parts_dir, mf))
    else:
        print(f'❌ چک‌سام {m["name"]} نمی‌خونه؛ تکه‌ها نگه داشته شدن')
        os.remove(out)
PY
}

poll_once() {
  local offset=0 kind a b out
  [ -s "$OFFSET_FILE" ] && offset=$(cat "$OFFSET_FILE")
  curl -fsS "$API/getUpdates?offset=$offset&timeout=25" > "$CFG/.updates.json" || return 1
  python3 - "$CFG/.updates.json" "$SEEN" <<'PY' > "$CFG/.docs.tsv"
import json, sys
data = json.load(open(sys.argv[1])); seen = set(open(sys.argv[2]).read().split())
for u in data.get("result", []):
    print(f'OFFSET\t{u["update_id"]+1}')
    msg = u.get("message") or {}
    doc = msg.get("document") or {}
    if doc.get("file_id") and doc["file_id"] not in seen:
        print(f'DOC\t{doc["file_id"]}\t{doc.get("file_name") or "file.bin"}')
PY
  while IFS=$'\t' read -r kind a b; do
    case "$kind" in
      OFFSET) printf '%s' "$a" > "$OFFSET_FILE" ;;
      DOC)
        case "$b" in
          *.part[0-9][0-9][0-9]|*.manifest.json) out="$PARTS/$b" ;;
          *) out="$DEST/$b" ;;
        esac
        echo "📥 $b"
        if download_file "$a" "$out"; then
          echo "$a" >> "$SEEN"; echo "✅ $out"
        else echo "❌ دانلود نشد: $b" >&2; fi
        ;;
    esac
  done < "$CFG/.docs.tsv"
  try_reassemble
}

cmd_receive() {
  mkdir -p "$DEST" "$PARTS"; touch "$SEEN"
  command -v python3 >/dev/null || { echo "python3 لازم است" >&2; exit 1; }
  TOKEN="$(get_token bale-token bale_token 'توکن بات بله: ')"
  API="https://tapi.bale.ai/bot${TOKEN}"
  echo "🐱 گیرندهٔ بله روشنه → $DEST (Ctrl+C برای توقف)"
  while true; do
    poll_once || sleep 5
    [ "${1:-}" = "--once" ] && break
  done
}

# ---------- منو / راهنما ----------
usage() {
  cat <<EOF
🐱 pishi-bale — فرستنده و گیرندهٔ فایل از راه بله

  $0 send <file> [file...]   ارسال فایل به بله + تلگرام
  $0 <file>                  همان send
  $0 receive                 گیرنده → ~/Downloads/pishi
  $0 receive --once          فقط یک بار چک کن
EOF
}

menu() {
  if command -v osascript >/dev/null; then
    local choice
    choice="$(osascript -e 'choose from list {"📤 ارسال فایل (send)", "📥 دریافت فایل (receive)"} with prompt "پیشی بله 🐱 چی کار کنم؟" default items {"📤 ارسال فایل (send)"}' 2>/dev/null)"
    case "$choice" in
      *send*) cmd_send ;;
      *receive*)
        osascript -e 'display dialog "گیرنده روشن می‌شه و فایل‌ها میان توی ~/Downloads/pishi\nبرای توقف Ctrl+C توی ترمینال." buttons {"باشه"} default button 1 with title "پیشی بله 🐱"' >/dev/null 2>&1
        cmd_receive ;;
      *) echo "لغو شد" >&2; exit 1 ;;
    esac
  else
    echo "🐱 پیشی بله"; echo "  1) ارسال فایل (send)"; echo "  2) دریافت فایل (receive)"
    printf 'انتخاب [1/2]: '; read -r choice
    case "$choice" in 1) cmd_send ;; 2) cmd_receive ;; *) exit 1 ;; esac
  fi
}

case "${1:-}" in
  send)    shift; cmd_send "$@" ;;
  receive) shift; cmd_receive "$@" ;;
  -h|--help|help) usage ;;
  "")      menu ;;
  *)       cmd_send "$@" ;;   # فایل روی اسکریپت کشیده شده
esac
