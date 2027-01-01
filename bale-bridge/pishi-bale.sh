#!/bin/bash
# pishi-bale.sh — فرستنده و گیرندهٔ فایل از راه بله، برای مک 🐱
#
# استفاده:
#   ./pishi-bale.sh send file.pdf [file2 ...]   اول مقصد رو می‌پرسه: ۱ بله ۲ تلگرام ۳ هر دو
#   ./pishi-bale.sh send --to telegram file.pdf مقصد بدون پرسش (bale|telegram|both)
#   فایل آپلودشده فقط توی گروه آرشیو بله می‌ره (پیوی فقط پیام اطلاع می‌گیره).
#   تلگرام بدون توکن روی مک: فایل رمزنگاری‌شده از راه گروه آرشیو بله می‌ره، سرور
#   رمزگشایی و به پیوی تلگرام حسین فوروارد می‌کنه (درخواست از صندوق بله).
#   ./pishi-bale.sh file.pdf                    همان send (کشیدن فایل روی اسکریپت)
#   ./pishi-bale.sh receive                     گیرنده: فایل‌های بات بله → ~/Downloads/pishi
#   ./pishi-bale.sh receive --once              فقط یک بار چک کن
#   ./pishi-bale.sh                             منو
#
# گیرنده فقط اینترنت بله لازم دارد (بدون اینترنت بین‌المللی هم کار می‌کند).
# 🔐 همهٔ فایل‌ها در مسیر رمزنگاری‌شده جابه‌جا می‌شوند (نام و محتوا) و
#    وقتی به مک/سرور می‌رسند خودکار باز می‌شوند. کلید روی مک ساخته می‌شود
#    (~/.config/pishi-bale/mac-key) و یک بار از صندوق توضیحات کوتاه بات در بله ثبت می‌شود.
# فایل بزرگ رمزنگاری و تکه‌تکه می‌آید + مانیفست رمزنگاری‌شده؛ خودکار
# سرهم، sha256 چک و رمزگشایی می‌شود.
# دریافت مستقیم از خود بله است: مک با صندوق توضیحات بات + getFile به tapi.bale.ai
# درخواست می‌دهد، نه به سرور. سرور فایل را خودکار رمزنگاری‌شده به
# گروه آرشیو بله می‌فرستد (پیوی فقط اطلاع)؛ مک همان را مستقیم از بله لیست و دانلود می‌کند.
#
# توکن‌ها داخل این فایل نیستند؛ بار اول پرسیده و در ~/.config/pishi-bale/ با مجوز 600 ذخیره می‌شوند.
set -uo pipefail
# Ctrl+C = کنسل؛ Ctrl+Z = توقف موقت، با fg ادامه بده
trap 'echo; echo "❌ کنسل شد"; exit 130' INT
CURL=(curl --http1.1 --retry 5 --retry-all-errors --retry-delay 2 --connect-timeout 15 -fsS)
# نوار پیشرفت برای ارسال/دریافت فایل (درصد + حجم + سرعت)
CURL_PROG=(curl --http1.1 --retry 5 --retry-all-errors --retry-delay 2 --connect-timeout 15 -f --progress-bar)

BALE_CHAT="333333333"      # چت خصوصی حسین در بله (فقط پیام اطلاع)
BALE_ARCHIVE_CHAT="888888888"  # گروه آرشیو بله — فایل آپلودشده فقط اینجا می‌ره
CFG="$HOME/.config/pishi-bale"; mkdir -p "$CFG"; chmod 700 "$CFG"
DEST="$HOME/Downloads/pishi"
PARTS="$DEST/.parts"
KEY_FILE="$CFG/mac-key"
PENDING="$CFG/pending-files.jsonl"
FILE_LOG="$CFG/file-log.jsonl"   # لاگ فایل‌های گرفته‌شده؛ تکراری دوباره دانلود نمی‌شود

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


# ---------- رمزنگاری + فایل‌های پیدا شده (python3) ----------
pytool() { python3 - "$KEY_FILE" "$PENDING" "$FILE_LOG" "$@" <<'PY'
import base64, hashlib, hmac, json, os, re, secrets, sys, time
from pathlib import Path
KEY_FILE, PENDING, FILE_LOG, cmd = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
args = sys.argv[5:]
MAGIC = b"PENC1"
def load_key():
    return base64.b64decode(KEY_FILE.read_text().strip())
def subkeys(k):
    return (hmac.new(k, b"pishi-file-enc-v1", hashlib.sha256).digest(),
            hmac.new(k, b"pishi-file-mac-v1", hashlib.sha256).digest())
def keystream(ek, nonce, length, start=0):
    out, c = bytearray(), start
    while len(out) < length:
        out += hmac.new(ek, nonce + c.to_bytes(8, "big"), hashlib.sha256).digest(); c += 1
    return bytes(out[:length])
def xor(data, stream):
    return (int.from_bytes(data, "big") ^ int.from_bytes(stream, "big")).to_bytes(len(data), "big") if data else b""
def enc_bytes(data, key):
    ek, mk = subkeys(key); nonce = secrets.token_bytes(16)
    ct = xor(data, keystream(ek, nonce, len(data)))
    tag = hmac.new(mk, MAGIC + nonce + ct, hashlib.sha256).digest()
    return MAGIC + nonce + tag + ct
def dec_bytes(blob, key):
    if not blob.startswith(MAGIC) or len(blob) < 53: raise ValueError("not PENC1")
    nonce, tag, ct = blob[5:21], blob[21:53], blob[53:]
    ek, mk = subkeys(key)
    if not hmac.compare_digest(tag, hmac.new(mk, MAGIC + nonce + ct, hashlib.sha256).digest()):
        raise ValueError("authentication failed")
    return xor(ct, keystream(ek, nonce, len(ct)))
def enc_file(src, dest, key):
    ek, mk = subkeys(key); nonce = secrets.token_bytes(16)
    mac = hmac.new(mk, MAGIC + nonce, hashlib.sha256); block = 0
    with open(src, "rb") as fin, open(dest, "wb") as fout:
        fout.write(MAGIC + nonce + b"\x00" * 32)
        while True:
            data = fin.read(1 << 20)
            if not data: break
            ct = xor(data, keystream(ek, nonce, len(data), block))
            block += (len(data) + 31) // 32; mac.update(ct); fout.write(ct)
        fout.seek(21); fout.write(mac.digest())
def dec_file(src, dest, key):
    ek, mk = subkeys(key)
    with open(src, "rb") as f:
        head = f.read(53)
        if len(head) < 53 or not head.startswith(MAGIC): raise ValueError("not PENC1")
        nonce, tag = head[5:21], head[21:53]
        mac = hmac.new(mk, MAGIC + nonce, hashlib.sha256)
        for chunk in iter(lambda: f.read(1 << 20), b""): mac.update(chunk)
    if not hmac.compare_digest(tag, mac.digest()): raise ValueError("authentication failed")
    block = 0
    with open(src, "rb") as fin, open(dest, "wb") as fout:
        fin.seek(53)
        while True:
            data = fin.read(1 << 20)
            if not data: break
            fout.write(xor(data, keystream(ek, nonce, len(data), block)))
            block += (len(data) + 31) // 32
def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""): h.update(chunk)
    return h.hexdigest()
def meta_caption(meta, key):
    blob = enc_bytes(json.dumps(meta, ensure_ascii=False).encode(), key)
    return "🔐 PENC1:" + base64.urlsafe_b64encode(blob[5:]).decode()
def parse_caption(caption, key):
    m = re.search(r"PENC1:([A-Za-z0-9_\-=]+)", caption or "")
    if not m: return None
    try: return json.loads(dec_bytes(MAGIC + base64.urlsafe_b64decode(m.group(1).encode()), key).decode())
    except Exception: return None
def fmt(n):
    n = n or 0
    return f"{n/1048576:.1f}MB" if n >= 1048576 else f"{n/1024:.0f}KB" if n >= 1024 else f"{n}B"
def pending_rows():
    if not PENDING.exists(): return []
    out = []
    for line in PENDING.read_text().splitlines():
        try: out.append(json.loads(line))
        except Exception: pass
    return out
def save_pending(rows):
    PENDING.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    os.chmod(PENDING, 0o600)
def file_log_rows():
    if not FILE_LOG.exists(): return []
    out = []
    for line in FILE_LOG.read_text().splitlines():
        try: out.append(json.loads(line))
        except Exception: pass
    return out
def log_file(event, name, size, sha256=None):
    FILE_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(FILE_LOG, "a") as f:
        f.write(json.dumps({"ts": time.time(), "event": event, "name": name,
                            "size": size, "sha256": sha256},
                           ensure_ascii=False) + "\n")
    os.chmod(FILE_LOG, 0o600)
def is_duplicate(name, size, sha256=None):
    """Seen-log dedupe: same sha256, else same name+size already got."""
    if not name: return False
    for r in file_log_rows():
        if r.get("event") != "downloaded": continue
        if sha256 and r.get("sha256") == sha256: return True
        if size and r.get("name") == Path(name).name and int(r.get("size") or 0) == int(size):
            return True
    return False
def groups(rows):
    g = {}
    for r in rows:
        key = (r.get("meta") or {}).get("group") or r["file_id"]
        g.setdefault(key, []).append(r)
    return sorted(g.values(), key=lambda rs: min(r.get("date") or 0 for r in rs))
def group_info(rs):
    meta = next((r["meta"] for r in rs if r.get("meta")), {}) or {}
    name = meta.get("name") or rs[0].get("outer_name") or "file"
    size = meta.get("size") or sum(r.get("outer_size") or 0 for r in rs)
    parts = meta.get("parts")
    got = sum(1 for r in rs if (r.get("meta") or {}).get("kind") == "part")
    return name, size, meta, parts, got

if cmd == "ensure-key":
    if not KEY_FILE.exists() or len(KEY_FILE.read_text().strip()) < 20:
        KEY_FILE.write_text(base64.b64encode(secrets.token_bytes(32)).decode() + "\n")
        os.chmod(KEY_FILE, 0o600); print("new")
    else: print("exists")
elif cmd == "key-fingerprint":
    print(hashlib.sha256(load_key()).hexdigest())
elif cmd == "encrypt":  # src dest meta_json -> caption
    src, dest, meta = args[0], args[1], json.loads(args[2])
    meta.update(name=Path(meta.get("name") or src).name,
                size=os.path.getsize(src), encrypted=True)
    enc_file(src, dest, load_key()); print(meta_caption(meta, load_key()))
elif cmd == "split":  # enc destdir meta_json -> TSV path caption (parts+manifest)
    enc, destdir, meta = Path(args[0]), Path(args[1]), json.loads(args[2])
    key = load_key(); group = meta["group"]; chunk = 15 * 1024 * 1024
    data_parts = []
    with open(enc, "rb") as f:
        i = 0
        while True:
            data = f.read(chunk)
            if not data: break
            i += 1; part = destdir / f"{group}.penc.part{i:03d}"
            part.write_bytes(data); data_parts.append(part)
    for i, part in enumerate(data_parts, 1):
        print(f"{part}\t{meta_caption(dict(meta, part=i, parts=len(data_parts), kind='part'), key)}")
    manifest = {"name": meta["name"], "size": meta["size"], "sha256": meta["sha256"],
                "parts": len(data_parts), "chunk": chunk, "encrypted": True,
                "group": group, "enc_size": enc.stat().st_size, "enc_sha256": sha(enc)}
    mf = destdir / "manifest.json"; mf.write_text(json.dumps(manifest))
    mf_enc = destdir / f"{group}.manifest.penc"; enc_file(mf, mf_enc, key)
    print(f"{mf_enc}\t{meta_caption(dict(meta, kind='manifest', parts=len(data_parts)), key)}")
elif cmd == "decrypt-single":  # enc destdir caption -> dest path
    enc, destdir, caption = args[0], Path(args[1]), args[2]
    key = load_key(); meta = parse_caption(caption, key) or {}
    name = Path(meta.get("name") or Path(enc).stem).name or "file"
    destdir.mkdir(parents=True, exist_ok=True); dest = destdir / name
    dec_file(enc, dest, key)
    if meta.get("sha256") and sha(dest) != meta["sha256"]:
        dest.unlink(missing_ok=True); raise SystemExit("sha256 mismatch")
    log_file("downloaded", name, dest.stat().st_size, sha(dest))
    print(dest)
elif cmd == "reassemble-decrypt":  # partsdir destdir group -> dest path
    partsdir, destdir, group = Path(args[0]), Path(args[1]), args[2]
    key = load_key()
    mf_plain = partsdir / f"{group}.manifest.json"
    dec_file(partsdir / f"{group}.manifest.penc", mf_plain, key)
    m = json.loads(mf_plain.read_text())
    enc = partsdir / f"{group}.penc"
    with open(enc, "wb") as out:
        for i in range(1, m["parts"] + 1):
            out.write((partsdir / f"{group}.penc.part{i:03d}").read_bytes())
    if sha(enc) != m["enc_sha256"]: raise SystemExit("enc sha256 mismatch")
    destdir.mkdir(parents=True, exist_ok=True)
    dest = destdir / Path(m["name"]).name
    dec_file(enc, dest, key)
    if sha(dest) != m["sha256"]:
        dest.unlink(missing_ok=True); raise SystemExit("sha256 mismatch")
    for i in range(1, m["parts"] + 1):
        (partsdir / f"{group}.penc.part{i:03d}").unlink(missing_ok=True)
    for x in (enc, mf_plain, partsdir / f"{group}.manifest.penc"):
        x.unlink(missing_ok=True)
    log_file("downloaded", dest.name, dest.stat().st_size, sha(dest))
    print(dest)
elif cmd == "parse-updates":  # updates_json seen_file -> new group count
    data = json.load(open(args[0])); seen = set(Path(args[1]).read_text().split()) if Path(args[1]).exists() else set()
    rows = pending_rows(); known = {r["file_id"] for r in rows}; key = load_key(); added = 0
    for u in data.get("result", []):
        msg = u.get("message") or {}; doc = msg.get("document") or {}
        fid = doc.get("file_id")
        if not fid or fid in seen or fid in known: continue
        # Direct Bale read: only Hossein's private chat with the bot.
        if str((msg.get("chat") or {}).get("id")) != "333333333": continue
        caption = msg.get("caption") or ""
        # Only encrypted transfers; never the plain file Hossein sent in.
        if "PENC1:" not in caption and not (doc.get("file_name") or "").endswith((".penc", ".part001")):
            # legacy unencrypted bot files still listed only if from bot
            if not (msg.get("from") or {}).get("is_bot"): continue
        meta = parse_caption(caption, key)
        if meta and is_duplicate(meta.get("name"), meta.get("size"),
                                 meta.get("sha256")):
            log_file("duplicate_skipped", meta.get("name"), meta.get("size"),
                     meta.get("sha256"))
            print(f"♻️ تکراریه، دوباره دانلود نشد: {meta.get('name')}", file=sys.stderr)
            continue
        rows.append({"file_id": fid, "outer_name": doc.get("file_name") or "file.bin",
                     "outer_size": doc.get("file_size") or 0,
                     "date": msg.get("date") or 0, "caption": caption,
                     "meta": meta})
        known.add(fid); added += 1
    save_pending(rows); print(added)
elif cmd == "parse-mailbox":  # description_text seen_file -> "seq added"
    import zlib
    text = Path(args[0]).read_text().strip()
    seen = set(Path(args[1]).read_text().split()) if Path(args[1]).exists() else set()
    item = None
    if text.startswith("PISHIMAIL1:"):
        try:
            d = json.loads(zlib.decompress(base64.urlsafe_b64decode(text[11:].encode())).decode())
            item = {"file_id": d.get("f"), "outer_name": d.get("o"),
                    "outer_size": d.get("s"), "date": d.get("d"),
                    "seq": d.get("q"),
                    "caption": ("🔐 PENC1:" + d["c"]) if d.get("c") else ""} if "f" in d else d
        except Exception: item = None
    if not item or not item.get("file_id"):
        print("0 0"); raise SystemExit
    rows = pending_rows(); known = {r["file_id"] for r in rows}; key = load_key()
    added = 0
    if item["file_id"] not in seen and item["file_id"] not in known:
        caption = item.get("caption") or ""
        meta = parse_caption(caption, key)
        if meta and (meta.get("kind") in (None, "single")) and \
                is_duplicate(meta.get("name"), meta.get("size"),
                             meta.get("sha256")):
            log_file("duplicate_skipped", meta.get("name"), meta.get("size"),
                     meta.get("sha256"))
            print(f"♻️ تکراریه، دوباره دانلود نشد: {meta.get('name')}", file=sys.stderr)
        else:
            rows.append({"file_id": item["file_id"],
                         "outer_name": item.get("outer_name") or "file.penc",
                         "outer_size": item.get("outer_size") or 0,
                         "date": item.get("date") or 0, "caption": caption,
                         "meta": meta})
            save_pending(rows); added = 1
    print(f"{item.get('seq') or 0} {added}")
elif cmd == "list-pending":
    gs = groups(pending_rows())
    if not gs: print("  (فایلی پیدا نشده)")
    for i, rs in enumerate(gs, 1):
        name, size, meta, parts, got = group_info(rs)
        when = time.strftime("%m-%d %H:%M", time.localtime(min(r.get("date") or 0 for r in rs))) if rs[0].get("date") else ""
        lock = "🔐 رمزنگاری‌شده" if meta else "🔓 بدون رمز (قدیمی)"
        src = {"download": "🔗 لینک", "telegram": "✈️ تلگرام", "bale": "💬 بله", "mac": "💻 مک"}.get(meta.get("source"), meta.get("source") or "")
        extra = f" — {got}/{parts} تکه" if parts else ""
        print(f"  {i}. 📄 {name} ({fmt(size)}) {lock} {src} {when}{extra}")
elif cmd == "is-duplicate":  # name size -> exit 0 if duplicate
    raise SystemExit(0 if is_duplicate(args[0], int(args[1] or 0)) else 1)
elif cmd == "log-duplicate":  # name size
    log_file("duplicate_skipped", args[0], int(args[1] or 0))
elif cmd == "pending-count":
    print(len(groups(pending_rows())))
elif cmd == "group-records":  # index(1-based) -> TSV records + header line
    gs = groups(pending_rows())
    try: rs = gs[int(args[0]) - 1]
    except (IndexError, ValueError): raise SystemExit(3)
    name, size, meta, parts, got = group_info(rs)
    print(f"HEADER\t{name}\t{size}\t{meta.get('group') or ''}\t{1 if meta else 0}")
    for r in rs:
        print("\t".join([r["file_id"], r["outer_name"], str(r["outer_size"]),
                         base64.b64encode((r.get("caption") or "").encode()).decode() or "-",
                         base64.b64encode(json.dumps(r.get("meta") or {}).encode()).decode() or "-"]))
elif cmd == "remove-group":  # index
    gs = groups(pending_rows())
    try: rs = gs[int(args[0]) - 1]
    except (IndexError, ValueError): raise SystemExit(3)
    ids = {r["file_id"] for r in rs}
    save_pending([r for r in pending_rows() if r["file_id"] not in ids])
    print(" ".join(ids))
PY
}
ensure_key_registered() { # $1=force — کلید مک را بساز و از صندوق بله ثبت کن
  local bale_token state fp marker="$CFG/mac-key.registered"
bale_token=$(get_token bale-token bale_token "توکن بات بله را وارد کن: ")
  state="$(pytool ensure-key)"
  fp="$(pytool key-fingerprint)"
  if [ "${1:-}" = "force" ] || [ "$state" = "new" ] || [ ! -s "$marker" ] || [ "$(cat "$marker")" != "$fp" ]; then
    info "🔐 ثبت کلید رمز مک از راه بله…"
    # Bot-sent messages never reach the server listener via getUpdates;
    # the short-description mailbox is the Bale-only channel it polls.
    if "${CURL[@]}" --data-urlencode "short_description=PISHIKEY:$(cat "$KEY_FILE")" \
        "https://tapi.bale.ai/bot${bale_token}/setMyShortDescription" >/dev/null; then
      local i cur
      for i in $(seq 1 15); do
        sleep 2
        cur="$("${CURL[@]}" "https://tapi.bale.ai/bot${bale_token}/getMyShortDescription" 2>/dev/null | python3 -c 'import sys,json;print((json.load(sys.stdin).get("result") or {}).get("short_description") or "")' 2>/dev/null || echo "?")"
        [ -z "$cur" ] && break
      done
      printf '%s' "$fp" > "$marker"; chmod 600 "$marker"
      ok "کلید رمز ثبت شد؛ فایل‌ها رمزنگاری‌شده جابه‌جا می‌شن"
    else
      bad "ثبت کلید رمز نشد؛ اتصال بله رو چک کن"
    fi
  fi
}

# ---------- ارسال ----------
# ---------- TUI ----------
if [ -t 1 ]; then
  B=$'\033[1m'; DIM=$'\033[2m'; GRN=$'\033[32m'; CYN=$'\033[36m'; YEL=$'\033[33m'; RED=$'\033[31m'; RST=$'\033[0m'
else B=""; DIM=""; GRN=""; CYN=""; YEL=""; RED=""; RST=""; fi
banner() {
  printf '\n%s╭──────────────────────────────────────╮%s\n' "$CYN" "$RST"
  printf '%s│%s  🐱  %sPishi Bale%s  فرستنده و گیرندهٔ فایل  %s│%s\n' "$CYN" "$RST" "$B" "$RST" "$CYN" "$RST"
  printf '%s╰──────────────────────────────────────╯%s\n' "$CYN" "$RST"
}
ok()   { printf '%s  ✓%s %s\n' "$GRN" "$RST" "$*"; }
fsize() { # حجم خوانا
  python3 -c 'import os,sys; n=os.path.getsize(sys.argv[1]); print(f"{n/1048576:.1f}MB" if n>=1048576 else f"{n/1024:.0f}KB")' "$1" 2>/dev/null || echo "?"
}
done_line() { # $1=دانلود/آپلود $2=فایل $3=مقصد — خط نهایی بعد از پروگرس‌بار
  printf '%s✅ %s شد:%s %s (%s) → %s\n' "$GRN" "$1" "$RST" "$(basename "$2")" "$(fsize "$2")" "$3"
}
bad()  { printf '%s  ✗%s %s\n' "$RED" "$RST" "$*" >&2; }
info() { printf '%s  →%s %s\n' "$CYN" "$RST" "$*"; }
drag_files() { # فایل رو بکش توی ترمینال، Enter بزن
  printf '\n%s📂 فایل‌ها رو بکش و بنداز همین‌جا توی ترمینال، بعد Enter بزن:%s\n%s   (چند فایل با هم هم می‌شه؛ برای برگشت b یا فقط Enter)%s\n' "$B" "$RST" "$DIM" "$RST" >&2
  local line; IFS= read -r -p '  ❯ ' line || return 1
  case "$line" in ""|b|B|q|Q|0) return 1;; esac
  python3 -c 'import shlex,sys; [print(x) for x in shlex.split(sys.argv[1])]' "$line"
}

ask_destination() { # اول مقصد: ۱ بله ۲ تلگرام ۳ هر دو؛ b=برگشت
  local choice
  printf '\n%s📤 این رو کجا بفرستم؟%s\n' "$B" "$RST" >&2
  printf '  %s1%s  💬  بله\n  %s2%s  ✈️  تلگرام\n  %s3%s  💬✈️  هر دو\n  %sb%s  برگشت\n' "$B" "$RST" "$B" "$RST" "$B" "$RST" "$B" "$RST" >&2
  while true; do
    read -r -p '  انتخاب ❯ ' choice || return 1
    case "$choice" in
      1|"") echo bale; return 0 ;;
      2) echo telegram; return 0 ;;
      3) echo both; return 0 ;;
      b|B|q|Q|0) return 1 ;;
      *) bad "فقط 1 یا 2 یا 3 (b برگشت)" ;;
    esac
  done
}
dest_label() {
  case "$1" in
    bale) echo "گروه آرشیو بله" ;;
    telegram) echo "تلگرام (از راه گروه آرشیو بله، سرور فوروارد می‌کنه)" ;;
    both) echo "گروه آرشیو بله + تلگرام" ;;
  esac
}
mailbox_get_short() { # $1=token
  "${CURL[@]}" "https://tapi.bale.ai/bot$1/getMyShortDescription" 2>/dev/null \
    | python3 -c 'import sys,json;print((json.load(sys.stdin).get("result") or {}).get("short_description") or "")' 2>/dev/null || echo "?"
}
mailbox_set_short() { # $1=token $2=value
  "${CURL[@]}" --data-urlencode "short_description=$2" \
    "https://tapi.bale.ai/bot$1/setMyShortDescription" >/dev/null
}
mailbox_notify() { # $1=token $2=file_id $3=caption $4=dest $5=chat_id $6=message_id $7=size_bytes — ثبت آپلود آرشیو/فوروارد از صندوق بله
  # فایل رمزنگاری‌شده توی گروه آرشیو بله‌ست (پیوی فقط اطلاع می‌گیره)؛ سرور با
  # file_id+chat_id+message_id رفرنس آرشیو رو ثبت می‌کنه، برای تلگرام
  # دانلود/رمزگشایی/فوروارد می‌کنه.
  # Reliable sequential ack: هر درخواست rid تصادفی دارد و هر تکه
  # PISHISEND2:<rid>:<i>/<n>:... فقط با تأیید دقیق PISHISENDACK:<rid>:<i>
  # جلو می‌رود (تکهٔ آخر بعد از ثبت/فوروارد). خالی/مقدار دیگر/خواندن کهنه
  # یعنی تکه بازنویسی شده (مثلاً PISHIACK حالت خودکار) و همان تکه دوباره
  # فرستاده می‌شود؛ سرور با rid تکراری را حذف می‌کند. قبلاً تأیید با
  # خالی‌شدن بود و تکه‌ها گم می‌شدند.
  local bale_token="$1" file_id="$2" caption="$3" dest="$4" chat_id="$5" message_id="$6"
  local attempt rid chunk cur i idx total ack nak last_set limit okflag rest head
  [ -n "$file_id" ] || { bad "file_id از بله نیومد؛ ثبت آرشیو نشد"; return 1; }
  if [ "$dest" = "bale" ]; then info "📦 ثبت فایل گروه آرشیو بله روی سرور…"; else info "✈️ درخواست فوروارد به تلگرام از راه گروه آرشیو بله… (نوتیف و پروگرس‌بار آپلود توی تلگرامت میاد)"; fi
  # ETA تخمینی: سرور دانلود+رمزگشایی+آپلود تلگرام؛ حدود ۱٫۵ ثانیه بر مگ + ۱۵ ثانیه پایه
  local eta_total=15 size_bytes="${7:-0}" t0 elapsed remain
  [ "$dest" != "bale" ] && eta_total=$((15 + size_bytes / 700000))
  t0=$(date +%s)
  for attempt in 1 2 3; do
    rid="$(python3 -c 'import secrets;print(secrets.token_hex(4))')"
    okflag=1; ack=""; cur=""
    while IFS= read -r chunk; do
      rest="${chunk#PISHISEND2:$rid:}"; head="${rest%%:*}"
      idx="${head%%/*}"; total="${head##*/}"
      ack="PISHISENDACK:$rid:$idx"; nak="PISHISENDNAK:$rid:$total"
      if [ "$idx" = "$total" ]; then limit=150; else limit=60; fi
      mailbox_set_short "$bale_token" "$chunk" \
        || { bad "درخواست ثبت نرفت؛ اتصال بله رو چک کن"; return 1; }
      last_set=0; cur=""
      for i in $(seq 1 "$limit"); do
        sleep 2
        elapsed=$(( $(date +%s) - t0 )); remain=$((eta_total - elapsed)); [ "$remain" -lt 0 ] && remain=0
        printf '\r   ⏳ سرور: %s ثانیه گذشته · حدود %s ثانیه مونده (تخمینی)   ' "$elapsed" "$remain"
        cur="$(mailbox_get_short "$bale_token")"
        [ "$cur" = "$ack" ] && break
        [ "$cur" = "$nak" ] && break
        if [ "$cur" != "$chunk" ] && [ $((i - last_set)) -ge 3 ]; then
          # بازنویسی/کهنه/خالی: همان تکه را دوباره بفرست
          mailbox_set_short "$bale_token" "$chunk" || true
          last_set=$i
        elif [ "$cur" = "$chunk" ] && [ $((i - last_set)) -ge 30 ]; then
          mailbox_set_short "$bale_token" "$chunk" || true
          last_set=$i
        fi
      done
      [ "$cur" = "$ack" ] || { okflag=0; break; }
    done < <(python3 -c 'import base64,json,sys,zlib; fid,cap,dest,rid=sys.argv[1],sys.argv[2],sys.argv[3],sys.argv[6]; chat=int(sys.argv[4]) if sys.argv[4].isdigit() else sys.argv[4]; mid=int(sys.argv[5]) if sys.argv[5].isdigit() else None; tok=cap.split("PENC1:",1)[1] if "PENC1:" in cap else ""; raw=json.dumps(dict(f=fid,c=tok,d=dest,h=chat,m=mid),separators=(",",":")).encode(); blob=base64.urlsafe_b64encode(zlib.compress(raw,9)).decode(); parts=[blob[i:i+80] for i in range(0,len(blob),80)] or [""]; [print(f"PISHISEND2:{rid}:{i}/{len(parts)}:{x}") for i,x in enumerate(parts,1)]' "$file_id" "$caption" "$dest" "$chat_id" "$message_id" "$rid")
    printf '\r%60s\r' ""
    if [ "$okflag" = "1" ]; then
      cur="$(mailbox_get_short "$bale_token")"
      [ "$cur" = "$ack" ] && mailbox_set_short "$bale_token" "" || true
      if [ "$dest" = "bale" ]; then ok "سرور گرفت؛ فایل توی گروه آرشیو بله ثبت شد 📦"; else ok "سرور گرفت؛ فایل رمزگشایی و به تلگرام فوروارد می‌شه"; fi
      return 0
    fi
    [ "$attempt" -lt 3 ] && info "↻ تأیید سرور نیومد؛ دوباره تلاش می‌کنم ($attempt/3)…"
  done
  bad "سرور درخواست رو تأیید نکرد؛ فایل توی گروه آرشیو بله هست، /files رو چک کن"
  return 1
}
send_one_bale() { # $1=enc $2=caption $3=dest $4=tmpdir $5=token — آپلود فقط به گروه آرشیو بله + notify سرور
  local enc="$1" caption="$2" dest="$3" tmp="$4" bale_token="$5" file_id message_id
  if "${CURL_PROG[@]}" -F "chat_id=$BALE_ARCHIVE_CHAT" -F "document=@$enc" \
      -F "caption=$caption" \
      "https://tapi.bale.ai/bot${bale_token}/sendDocument" > "$tmp/resp.json"; then
    # همیشه notify: سرور رفرنس آرشیو رو ثبت می‌کنه (مقصد بله = فقط آرشیو،
    # پیوی فقط پیام اطلاع می‌گیره؛ تلگرام/هر دو = فوروارد هم انجام می‌شه).
    file_id="$(python3 -c 'import json,sys;print(((json.load(open(sys.argv[1])).get("result") or {}).get("document") or {}).get("file_id") or "")' "$tmp/resp.json" 2>/dev/null)"
    message_id="$(python3 -c 'import json,sys;print((json.load(open(sys.argv[1])).get("result") or {}).get("message_id") or "")' "$tmp/resp.json" 2>/dev/null)"
    mailbox_notify "$bale_token" "$file_id" "$caption" "$dest" "$BALE_ARCHIVE_CHAT" "$message_id" "$(python3 -c 'import os,sys;print(os.path.getsize(sys.argv[1]))' "$enc" 2>/dev/null || echo 0)" || return 2
    return 0
  fi
  return 1
}

cmd_send() {
  local dest="" args=()
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --to|--dest) dest="$2"; shift 2 ;;
      --to=*|--dest=*) dest="${1#*=}"; shift ;;
      *) args+=("$1"); shift ;;
    esac
  done
  case "$dest" in
    1) dest=bale ;; 2) dest=telegram ;; 3) dest=both ;;
    bale|telegram|both|"") ;;
    *) bad "مقصد نامعتبر: $dest (bale|telegram|both)"; return 0 ;;
  esac
  if [ -z "$dest" ]; then
    if [ -t 0 ]; then
      dest="$(ask_destination)" || { bad "لغو شد — برگشت به منو"; return 0; }
    else
      dest=bale
    fi
  fi
  if [ "${#args[@]}" -lt 1 ]; then
    local picked; picked="$(drag_files)" || { bad "لغو شد — برگشت به منو"; return 0; }
    local files=(); while IFS= read -r l; do [ -n "$l" ] && files+=("$l"); done <<< "$picked"
    args=("${files[@]}")
    [ "${#args[@]}" -ge 1 ] || { bad "فایلی انتخاب نشد — برگشت به منو"; return 0; }
  fi
  local bale_token f
  bale_token="$(get_token bale-token bale_token 'توکن بات بله: ')"
  ensure_key_registered
  for f in "${args[@]}"; do
    [ -f "$f" ] || { bad "پیدا نشد: $f"; continue; }
    local tmp group meta caption enc enc_size part pcap
    tmp="$(mktemp -d)"; group="$(python3 -c 'import uuid;print(uuid.uuid4().hex[:12])')"
    meta="{\"name\": $(python3 -c 'import json,sys;print(json.dumps(sys.argv[1]))' "$(basename "$f")"), \"source\": \"mac\", \"origin\": \"mac\", \"dest\": \"$dest\", \"group\": \"$group\"}"
    enc="$tmp/$group.penc"
    caption="$(pytool encrypt "$f" "$enc" "$meta")" || { bad "رمزنگاری نشد: $f"; rm -rf "$tmp"; continue; }
    enc_size=$(python3 -c 'import os,sys;print(os.path.getsize(sys.argv[1]))' "$enc")
    info "🔐 $(dest_label "$dest"): $(basename "$f")"
    if [ "$enc_size" -le 15728640 ]; then
      if send_one_bale "$enc" "$caption" "$dest" "$tmp" "$bale_token"; then
        done_line "آپلود 🔐" "$f" "$(dest_label "$dest")"
      else bad "⏸️ آپلود متوقف شد؛ دوباره send بزن: $(basename "$f")"; fi
    else
      local okparts=1
      while IFS=$'\t' read -r part pcap; do
        send_one_bale "$part" "$pcap" "$dest" "$tmp" "$bale_token" || okparts=0
      done < <(pytool split "$enc" "$tmp" "$(python3 -c 'import json,sys,os,hashlib; m=json.loads(sys.argv[2]); m.update(size=os.path.getsize(sys.argv[1]), sha256=hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest()); print(json.dumps(m))' "$f" "$meta")")
      [ "$okparts" = 1 ] && done_line "آپلود 🔐" "$f" "$(dest_label "$dest") (تکه‌تکه)" || bad "⏸️ آپلود تکه‌ها کامل نشد: $(basename "$f")"
    fi
    rm -rf "$tmp"
  done
}

# ---------- دریافت ----------
TOKEN=""; API=""
OFFSET_FILE="$CFG/receive-offset"; SEEN="$CFG/receive-seen"

STATE="$CFG/transfer-state.tsv"  # file_id<TAB>dest<TAB>name — دانلودهای ناتمام
state_add() { touch "$STATE"; grep -v "^$1"$'\t' "$STATE" > "$STATE.tmp" 2>/dev/null || true; mv "$STATE.tmp" "$STATE"; printf '%s\t%s\t%s\n' "$1" "$2" "$3" >> "$STATE"; }
state_done() { [ -f "$STATE" ] && { grep -v "^$1"$'\t' "$STATE" > "$STATE.tmp" || true; mv "$STATE.tmp" "$STATE"; }; }
ask_download() { # $1=نام $2=حجم بایت — ۱ دانلود ۲ دانلود نکن ۳ کنسل
  [ -t 0 ] || return 0
  local size="" choice
  [ -n "${2:-}" ] && [ "$2" != "0" ] && size=" ($(python3 -c 'import sys;n=int(sys.argv[1]);print(f"{n/1048576:.1f}MB" if n>=1048576 else f"{n/1024:.0f}KB")' "$2"))"
  printf '\n📥 فایل پیدا شد: %s%s\n' "$1" "$size"
  printf '  %s1%s  ⬇️  دانلود کن\n  %s2%s  🚫  دانلود نکن\n  %s3%s  ❌  کنسل (گیرنده بسته شود)\n' "$B" "$RST" "$B" "$RST" "$B" "$RST"
  while true; do
    read -r -p '  انتخاب ❯ ' choice || return 3
    case "$choice" in 1) return 0;; 2) return 2;; 3) return 3;; *) bad "فقط 1 یا 2 یا 3";; esac
  done
}
# دانلود با کنترل کیبورد: 1 ادامه  2 توقف  3 کنسل
run_download() { # $1=url $2=partial
  if [ ! -t 0 ]; then "${CURL_PROG[@]}" -C - -o "$2" "$1"; return $?; fi
  printf '%s   حین دانلود:  %s1%s ادامه   %s2%s توقف   %s3%s کنسل%s\n' "$DIM" "$B" "$DIM" "$B" "$DIM" "$B" "$DIM" "$RST"
  "${CURL_PROG[@]}" -C - -o "$2" "$1" & local pid=$! paused=0 key rc
  while kill -0 "$pid" 2>/dev/null; do
    if IFS= read -rsn1 -t 1 key </dev/tty 2>/dev/null; then
      case "$key" in
        1) [ "$paused" = 1 ] && { kill -CONT "$pid" 2>/dev/null; paused=0; printf '\n▶️ ادامه\n'; } ;;
        2) [ "$paused" = 0 ] && { kill -STOP "$pid" 2>/dev/null; paused=1; printf '\n⏸️ توقف — برای ادامه 1 بزن\n'; } ;;
        3) kill -CONT "$pid" 2>/dev/null; kill -TERM "$pid" 2>/dev/null; wait "$pid" 2>/dev/null; printf '\n❌ کنسل شد\n'; return 3 ;;
      esac
    fi
  done
  wait "$pid"; rc=$?; return $rc
}
download_file() { # $1=file_id $2=dest — ادامهٔ دانلود ناتمام با curl -C -
  local path part="$2.partial" rc
  state_add "$1" "$2" "$(basename "$2")"
  path=$("${CURL[@]}" "$API/getFile?file_id=$1" | python3 -c 'import sys,json;print(json.load(sys.stdin)["result"]["file_path"])') || return 1
  if [ -s "$part" ]; then info "ادامهٔ دانلود از $(fsize "$part"): $(basename "$2")"; fi
  run_download "https://tapi.bale.ai/file/bot${TOKEN}/${path}" "$part"; rc=$?
  if [ "$rc" = 0 ]; then
    mv "$part" "$2"; state_done "$1"
  elif [ "$rc" = 3 ]; then
    rm -f "$part"; state_done "$1"; return 3
  else
    echo "⏸️ متوقف شد؛ دفعهٔ بعد از همین‌جا ادامه می‌ده: $(basename "$2")" >&2; return 1
  fi
}
resume_pending() { # تشخیص دانلودهای استپ‌خورده در شروع
  [ -s "$STATE" ] || return 0
  local fid dest name ans
  while IFS=$'\t' read -r fid dest name; do
    [ -n "$fid" ] || continue
    if [ -s "$dest.partial" ]; then
      printf '⏸️ دانلود ناتمام پیدا شد: %s (%s رسیده)\n' "$name" "$(fsize "$dest.partial")"
      ask_download "$name (ادامه)" 0; ans=$?
      case "$ans" in
        2) echo "🚫 دانلود نشد: $name" ;;
        3) state_done "$fid"; rm -f "$dest.partial"; echo "❌ کنسل شد: $name" ;;
        *) download_file "$fid" "$dest" && done_line "دانلود" "$dest" "$dest" ;; esac
    else state_done "$fid"; fi
  done < "$STATE"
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
        print(f'✅ دانلود شد: {m["name"]} ({m["size"]/1048576:.1f}MB) → {out} (سرهم شد، چک‌سام درسته)')
        for n in names: os.remove(os.path.join(parts_dir, n))
        os.remove(os.path.join(parts_dir, mf))
    else:
        print(f'❌ چک‌سام {m["name"]} نمی‌خونه؛ تکه‌ها نگه داشته شدن')
        os.remove(out)
PY
}

poll_add() { # مستقیم از بله: صندوق توضیحات بات (بدون getUpdates، بدون سرور)
  # Bot-sent .penc files never appear in getUpdates; the server puts
  # each file_id in the bot description mailbox, we persist + ack via
  # the short description so the next part is published.
  local total=0 i seq added desc
  info "🔍 بررسی مستقیم از بله…"
  for i in $(seq 1 30); do
    "${CURL[@]}" "$API/getMyDescription" > "$CFG/.desc.json" || return 1
    python3 -c 'import sys,json;print((json.load(open(sys.argv[1])).get("result") or {}).get("description") or "")' "$CFG/.desc.json" > "$CFG/.desc.txt" || return 1
    if grep -q '^PISHIKEYFP:' "$CFG/.desc.txt"; then
      local fp; fp="$(pytool key-fingerprint | cut -c1-16)"
      if [ "$(cat "$CFG/.desc.txt")" != "PISHIKEYFP:$fp" ]; then
        info "🔐 کلید سرور با مک یکی نیست؛ دوباره ثبتش می‌کنم…"
        ensure_key_registered force
      fi
      break
    fi
    read -r seq added <<< "$(pytool parse-mailbox "$CFG/.desc.txt" "$SEEN")"
    [ "${seq:-0}" = "0" ] && break
    total=$((total + ${added:-0}))
    "${CURL[@]}" --data-urlencode "short_description=PISHIACK:$seq" \
      "$API/setMyShortDescription" >/dev/null || return 1
    # wait for server to publish next item / clear mailbox
    local j cur
    for j in $(seq 1 15); do
      sleep 2
      cur="$("${CURL[@]}" "$API/getMyDescription" 2>/dev/null | python3 -c 'import sys,json;print((json.load(sys.stdin).get("result") or {}).get("description") or "")' 2>/dev/null || echo "?")"
      [ "$cur" != "$(cat "$CFG/.desc.txt")" ] && break
    done
  done
  if [ "$total" != "0" ]; then
    ok "$total فایل جدید پیدا شد:"
    pytool list-pending
  else
    info "فایل جدیدی نیست؛ لیست فایل‌های پیدا شده:"
    pytool list-pending
  fi
}

download_by_code() { # کد را بات می‌دهد (/files یا /code)؛ اینجا وارد کن
  local code i before
  read -r -p '  🔑 کد دانلود (۶ رقمی، b/Enter = برگشت) ❯ ' code
  case "$code" in ""|b|B|0) return 0;; esac
  case "$code" in *[!0-9]*) bad "کد فقط عدده حسین"; return 1;; esac
  info "🔑 کد رو از راه بله فرستادم؛ منتظر فایل…"
  "${CURL[@]}" --data-urlencode "short_description=PISHICODE:$code" \
    "$API/setMyShortDescription" >/dev/null || { bad "اتصال بله قطع است"; return 1; }
  before="$(pytool pending-count)"
  for i in $(seq 1 15); do
    sleep 3
    poll_add >/dev/null 2>&1 || true
    if [ "$(pytool pending-count)" != "$before" ]; then
      ok "فایل کد $code پیدا شد:"
      pytool list-pending
      download_group 1
      return $?
    fi
  done
  bad "فایلی با این کد نیومد؛ کد رو چک کن (/files توی بات) و دوباره بزن"
  return 1
}

download_group() { # $1=شماره در لیست پیدا شده
  local idx="$1" header name size group encrypted fid outer osize capb64 metab64
  local records=() line ans rc dest caption kind
  while IFS= read -r line; do records+=("$line"); done < <(pytool group-records "$idx" 2>/dev/null)
  if [ "${#records[@]}" -lt 2 ]; then
    # لیست کهنه بود (مثلاً حالت خودکار بک‌گراند فایل را گرفته)؛ تازه چک کن
    info "لیست تازه نبود؛ دوباره از بله چک می‌کنم…"
    poll_add >/dev/null 2>&1 || true
    records=()
    while IFS= read -r line; do records+=("$line"); done < <(pytool group-records "$idx" 2>/dev/null)
  fi
  if [ "${#records[@]}" -lt 2 ]; then
    bad "این فایل دیگه توی لیست نیست؛ شاید حالت خودکار قبلاً دانلودش کرده — پوشهٔ $DEST رو چک کن، یا گزینهٔ ۱ رو بزن"
    return 1
  fi
  IFS=$'	' read -r _ name size group encrypted <<< "${records[0]:-}"
  printf '
📥 فایل پیدا شد: %s (%s) %s
' "$name" \
    "$(python3 -c 'import sys;n=int(sys.argv[1]);print(f"{n/1048576:.1f}MB" if n>=1048576 else f"{n/1024:.0f}KB")' "${size:-0}")" \
    "$([ "$encrypted" = 1 ] && echo '🔐 رمزنگاری‌شده' || echo '🔓 بدون رمز (قدیمی)')"
  printf '  %s1%s  ⬇️  دانلود کن
  %s2%s  🚫  دانلود نکن
  %s3%s  ❌  کنسل (از لیست حذف شود)
' "$B" "$RST" "$B" "$RST" "$B" "$RST"
  if [ "${AUTO:-0}" = 1 ]; then ans=1; else
  while true; do
    read -r -p '  انتخاب ❯ ' ans || return 3
    case "$ans" in 1|2|3) break;; *) bad "فقط 1 یا 2 یا 3";; esac
  done; fi
  if [ "$ans" = 2 ]; then echo "🚫 دانلود نشد: $name"; return 2; fi
  if [ "$ans" = 3 ]; then
    pytool remove-group "$idx" >> "$SEEN"; echo "❌ کنسل شد: $name"; return 3
  fi
  local i
  for ((i=1; i<${#records[@]}; i++)); do
    IFS=$'	' read -r fid outer osize capb64 metab64 <<< "${records[$i]}"
    caption="$(python3 -c 'import base64,sys;print(base64.b64decode(sys.argv[1] if sys.argv[1]!='-' else '').decode())' "$capb64")"
    kind="$(python3 -c 'import base64,json,sys;print((json.loads(base64.b64decode(sys.argv[1] if sys.argv[1]!='-' else 'e30=')) or {}).get("kind") or "")' "$metab64")"
    if [ "$kind" = "part" ] || [ "$kind" = "manifest" ]; then dest="$PARTS/$outer"
    elif [ "$encrypted" = 1 ]; then mkdir -p "$DEST/.enc"; dest="$DEST/.enc/$outer"
    else dest="$DEST/$outer"; fi
    download_file "$fid" "$dest"; rc=$?
    if [ "$rc" != 0 ]; then
      [ "$rc" = 3 ] && { pytool remove-group "$idx" >> "$SEEN"; return 3; }
      bad "دانلود کامل نشد؛ توی لیست می‌مونه و دفعهٔ بعد ادامه می‌ده: $name"; return 1
    fi
    echo "$fid" >> "$SEEN"
  done
  # باز کردن رمز / سرهم کردن
  local out=""
  if [ "$encrypted" = 1 ] && [ -n "$group" ] && [ -f "$PARTS/$group.manifest.penc" ]; then
    out="$(pytool reassemble-decrypt "$PARTS" "$DEST" "$group")" || { bad "🔐 رمزگشایی نشد؛ کلید رو از منو دوباره ثبت کن (گزینه 4)"; return 1; }
  elif [ "$encrypted" = 1 ]; then
    IFS=$'	' read -r fid outer osize capb64 metab64 <<< "${records[1]}"
    caption="$(python3 -c 'import base64,sys;print(base64.b64decode(sys.argv[1] if sys.argv[1]!='-' else '').decode())' "$capb64")"
    out="$(pytool decrypt-single "$DEST/.enc/$outer" "$DEST" "$caption")" || { bad "🔐 رمزگشایی نشد؛ کلید رو از منو دوباره ثبت کن (گزینه 4)"; return 1; }
    rm -f "$DEST/.enc/$outer"
  else
    try_reassemble
    out="$DEST/$name"
  fi
  pytool remove-group "$idx" >/dev/null
  [ -f "$out" ] && done_line "دانلود 🔓" "$out" "$out" || ok "دانلود شد: $name"
  return 0
}

# ---------- بله وب در کرومیوم/کروم ----------
# ورود به حساب شخصی فقط داخل خود مرورگر انجام می‌شود؛ اسکریپت نه شماره
# می‌گیرد نه کد و نه کوکی/نشست مرورگر را می‌خواند. حسین در web.bale.ai
# فایل رمزنگاری‌شده (.penc) را از چت بات دانلود می‌کند و این ناظر، فایل
# تازهٔ Downloads را پیدا، رمزگشایی و در ~/Downloads/pishi می‌گذارد.
open_bale_web() {
  local url="https://web.bale.ai" app
  for app in "Google Chrome" "Chromium" "Brave Browser" "Arc" "Microsoft Edge"; do
    if open -Ra "$app" >/dev/null 2>&1; then
      info "🌐 بله وب در $app باز می‌شود…"
      open -a "$app" "$url" && return 0
    fi
  done
  info "🌐 بله وب در مرورگر پیش‌فرض باز می‌شود…"
  open "$url"
}
web_process_one() { # $1=فایل .penc تازه در Downloads
  local f="$1" base group out name
  base="$(basename "$f")"
  mkdir -p "$DEST" "$PARTS"
  case "$base" in
    *.manifest.penc|*.penc.part[0-9][0-9][0-9])
      group="${base%%.*}"
      mv "$f" "$PARTS/$base" || return 1
      info "📥 تکه رسید: $base"
      if [ -f "$PARTS/$group.manifest.penc" ]; then
        if out="$(pytool reassemble-decrypt "$PARTS" "$DEST" "$group" 2>/dev/null)"; then
          done_line "دانلود 🔓" "$out" "$out"
        else
          info "⏳ منتظر بقیهٔ تکه‌های $group…"
        fi
      fi
      ;;
    *.penc)
      if out="$(pytool decrypt-single "$f" "$DEST" "" 2>/dev/null)"; then
        rm -f "$f"
        # نام اصلی داخل کپشن پیام بود و در دانلود مرورگر نیست؛ اگر خواستی همین‌جا اسم بده
        if [ -t 0 ]; then
          printf '🔓 باز شد: %s\n' "$out"
          read -r -p '  اسم اصلی فایل (Enter = همین اسم) ❯ ' name || name=""
          if [ -n "$name" ]; then
            name="$(basename "$name")"
            mv "$out" "$DEST/$name" && out="$DEST/$name"
          fi
        fi
        done_line "دانلود 🔓" "$out" "$out"
      else
        bad "🔐 رمزگشایی نشد: $base (کلید مک؟ گزینهٔ ثبت کلید در منوی دریافت)"
        return 1
      fi
      ;;
  esac
}
web_scan() { # فایل‌های .penc پایدار (دانلود تمام‌شده) در Downloads
  local f size1 size2
  for f in "$HOME/Downloads"/*.penc "$HOME/Downloads"/*.penc.part[0-9][0-9][0-9]; do
    [ -f "$f" ] || continue
    case "$f" in *.crdownload|*.download|*.part) continue;; esac
    size1=$(stat -f%z "$f" 2>/dev/null || stat -c%s "$f" 2>/dev/null || echo 0)
    sleep 1
    size2=$(stat -f%z "$f" 2>/dev/null || stat -c%s "$f" 2>/dev/null || echo 0)
    [ "$size1" = "$size2" ] && [ "$size1" != "0" ] && web_process_one "$f"
  done
}
cmd_web() {
  mkdir -p "$DEST" "$PARTS"
  command -v python3 >/dev/null || { echo "python3 لازم است" >&2; exit 1; }
  pytool ensure-key >/dev/null
  banner
  info "حساب شخصی بله فقط داخل مرورگر وارد می‌شود؛ اسکریپت شماره/کد نمی‌گیرد."
  open_bale_web
  printf '%s   در بله وب چت بات (Muse connect) را باز کن و فایل .penc را دانلود کن؛\n   اینجا خودکار پیدا و بازش می‌کنم → %s%s\n' "$DIM" "$DEST" "$RST"
  if [ "${1:-}" = "--once" ]; then web_scan; return 0; fi
  info "👀 ناظر Downloads روشنه — b برگشت به منوی قبل، q خروج از اسکریپت"
  while true; do web_scan
    if IFS= read -rsn1 -t 2 key </dev/tty 2>/dev/null; then case "$key" in b|B|0) return 0;; q|Q) printf '\nبای بای 🐾\n'; exit 0;; esac; fi
  done
}

receive_menu() {
  local choice idx count
  while true; do
    count="$(pytool pending-count)"
    banner
    printf '  📥  منوی دریافت فایل  →  %s

' "$DEST"
    printf '  %s1%s  🔍  بررسی مستقیم از بله (بدون سرور)
' "$B" "$RST"
    printf '  %s2%s  📄  فایل‌های پیدا شده (%s) — اسم و اطلاعات + دانلود
' "$B" "$RST" "$count"
    printf '  %s3%s  ⏸️  دانلودهای ناتمام
' "$B" "$RST"
    printf '  %s4%s  🔐  ثبت دوبارهٔ کلید رمز
' "$B" "$RST"
    printf '  %s5%s  🌐  بله وب در کروم — دانلود از حساب شخصی + باز کردن خودکار\n' "$B" "$RST"
    printf '  %s6%s  🔑  دانلود با کد — کد رو از بات بگیر و اینجا وارد کن\n' "$B" "$RST"
    printf '  %s0%s  ↩️  برگشت به منوی اصلی
' "$B" "$RST"
    printf '  %sq%s  خروج از اسکریپت

' "$B" "$RST"
    read -r -p '  انتخاب ❯ ' choice || return 0
    case "$choice" in
      1) poll_add || { echo "⏳ اتصال بله قطع است؛ دوباره تلاش کن" >&2; } ;;
      2)
        pytool list-pending
        if [ "$count" != "0" ]; then
          read -r -p '  شمارهٔ فایل برای دانلود (a = همه، b/Enter = برگشت) ❯ ' idx
          if [ "$idx" = "a" ]; then
            while [ "$(pytool pending-count)" != "0" ]; do
              download_group 1; [ "$?" = 2 ] && break
            done
          elif [ -n "$idx" ] && [ "$idx" != "b" ] && [ "$idx" != "B" ] && [ "$idx" != "0" ]; then
            download_group "$idx"
          fi
        fi ;;
      3) resume_pending ;;
      4) ensure_key_registered force ;;
      5) cmd_web ;;
      6) download_by_code ;;
      0|b|B|"") return 0 ;;
      q|Q) printf '%sبای بای 🐾%s
' "$DIM" "$RST"; exit 0 ;;
      *) bad "انتخاب نامعتبر" ;;
    esac
  done
}

cmd_receive() {
  mkdir -p "$DEST" "$PARTS"; touch "$SEEN" "$PENDING"
  command -v python3 >/dev/null || { echo "python3 لازم است" >&2; exit 1; }
  TOKEN="$(get_token bale-token bale_token 'توکن بات بله: ')"
  API="https://tapi.bale.ai/bot${TOKEN}"
  ensure_key_registered
  banner
  info "گیرندهٔ مستقیم بله روشنه → $DEST"
  printf '%s   🔐 فایل‌ها رمزنگاری‌شده میان و اینجا باز می‌شن%s
' "$DIM" "$RST"
  poll_add || echo "⏳ اتصال بله قطع است" >&2
  [ "${1:-}" = "--once" ] && return 0
  if [ -t 0 ]; then receive_menu; else
    while true; do poll_add || sleep 10; sleep 5; done
  fi
}


# ---------- حالت خودکار بک‌گراند ----------
# کرومیوم با پروفایل ثابت روی خود مک: ورود به بله وب فقط بار اول دستی است،
# بعد اسکریپت در بک‌گراند نشست را نگه می‌دارد و مستقیم از بله (tapi.bale.ai)
# فایل‌های بات را خودکار پیدا، دانلود و رمزگشایی می‌کند؛ بدون سرور و بدون
# اینترنت بین‌المللی، فقط بله کافی است. هیچ دستی لازم نیست.
CHROME_PROFILE="$CFG/chrome-profile"
find_chrome() {
  local c
  for c in "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
           "/Applications/Chromium.app/Contents/MacOS/Chromium" \
           "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser" \
           "/Applications/Arc.app/Contents/MacOS/Arc" \
           "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"; do
    [ -x "$c" ] && { echo "$c"; return 0; }
  done
  return 1
}
chrome_login_once() { # اگر پروفایل تازه است، یک بار مرورگر را باز کن برای ورود
  local chrome; chrome="$(find_chrome)" || { bad "کروم/کرومیوم پیدا نشد"; return 1; }
  mkdir -p "$CHROME_PROFILE"
  if [ ! -f "$CFG/chrome-logged-in" ]; then
    info "🌐 بار اول: در پنجرهٔ کروم وارد بله وب شو، بعد Enter بزن…"
    "$chrome" --user-data-dir="$CHROME_PROFILE" --no-first-run "https://web.bale.ai" >/dev/null 2>&1 &
    read -r -p '  وارد شدم، Enter ❯ ' _ || true
    touch "$CFG/chrome-logged-in"
  fi
}
chrome_headless() { # نشست بله وب در بک‌گراند (بدون پنجره)
  local chrome; chrome="$(find_chrome)" || return 1
  mkdir -p "$CHROME_PROFILE"
  if [ -f "$CFG/chrome.pid" ] && kill -0 "$(cat "$CFG/chrome.pid")" 2>/dev/null; then return 0; fi
  nohup "$chrome" --headless=new --disable-gpu --no-first-run \
    --user-data-dir="$CHROME_PROFILE" --remote-debugging-port=19222 \
    "https://web.bale.ai" >/dev/null 2>&1 &
  echo $! > "$CFG/chrome.pid"
  info "🌐 بله وب در بک‌گراند وصل شد (کرومیوم، پروفایل ثابت مک)"
}
cmd_auto() {
  mkdir -p "$DEST" "$PARTS"; touch "$SEEN" "$PENDING"
  TOKEN="$(get_token bale-token bale_token 'توکن بات بله: ')"
  API="https://tapi.bale.ai/bot${TOKEN}"
  ensure_key_registered
  chrome_login_once || true
  chrome_headless || true
  banner
  info "🤖 حالت خودکار روشنه → $DEST (Ctrl+C توقف)"
  printf '%s   خودش از بله چک می‌کنه، دانلود و رمزگشایی می‌کنه؛ دستی لازم نیست%s\n' "$DIM" "$RST"
  export AUTO=1
  while true; do
    if poll_add; then
      while [ "$(pytool pending-count)" != "0" ]; do
        download_group 1 || break
      done
    else
      echo "⏳ بله در دسترس نیست؛ ۳۰ ثانیه بعد دوباره…" >&2; sleep 30
    fi
    web_scan
    sleep 20
  done
}
cmd_auto_daemon() { # بک‌گراند واقعی: ترمینال را ببند، خودش کار می‌کند
  if [ -f "$CFG/auto.pid" ] && kill -0 "$(cat "$CFG/auto.pid")" 2>/dev/null; then
    ok "حالت خودکار از قبل در بک‌گراند روشنه"; return 0
  fi
  nohup "$0" auto >> "$CFG/auto.log" 2>&1 &
  echo $! > "$CFG/auto.pid"
  ok "🤖 حالت خودکار در بک‌گراند روشن شد؛ فایل‌ها خودکار میان توی $DEST"
  info "توقف: $0 stop   •   لاگ: $CFG/auto.log"
}
cmd_stop() {
  [ -f "$CFG/auto.pid" ] && kill "$(cat "$CFG/auto.pid")" 2>/dev/null
  [ -f "$CFG/chrome.pid" ] && kill "$(cat "$CFG/chrome.pid")" 2>/dev/null
  rm -f "$CFG/auto.pid" "$CFG/chrome.pid"
  ok "حالت خودکار خاموش شد"
}

# ---------- منو / راهنما ----------
usage() {
  cat <<EOF
🐱 pishi-bale — فرستنده و گیرندهٔ فایل از راه بله

  $0 send <file> [file...]   اول مقصد رو می‌پرسه: ۱ بله ۲ تلگرام ۳ هر دو
  $0 send --to telegram <file>  مقصد بدون پرسش (bale|telegram|both)
  $0 <file>                  همان send
  $0 receive                 گیرنده → ~/Downloads/pishi
  $0 receive --once          فقط یک بار چک کن
  $0 web                     بله وب در کروم/کرومیوم + ناظر دانلود و رمزگشایی خودکار
  $0 auto                    خودکار بک‌گراند: کرومیوم + چک/دانلود/رمزگشایی از بله
  $0 daemon                  همان auto ولی در بک‌گراند (ترمینال بسته شود هم کار می‌کند)
  $0 stop                    خاموش کردن حالت خودکار
EOF
}

menu() {
  local choice
  while true; do
    banner
    printf '  %s1%s  📤  ارسال فایل   %s(send — بکش و بنداز)%s
' "$B" "$RST" "$DIM" "$RST"
    printf '  %s2%s  📥  دریافت فایل  %s(receive)%s
' "$B" "$RST" "$DIM" "$RST"
    printf '  %s3%s  🌐  بله وب در کروم  %s(web — حساب شخصی، دانلود آسان)%s
' "$B" "$RST" "$DIM" "$RST"
    printf '  %s4%s  🤖  خودکار بک‌گراند  %s(auto — خودش از بله دانلود می‌کند)%s
' "$B" "$RST" "$DIM" "$RST"
    printf '  %sq%s  خروج

' "$B" "$RST"
    read -r -p '  انتخاب ❯ ' choice || return 0
    case "$choice" in
      1|send) cmd_send ;;
      2|receive) cmd_receive ;;
      3|web) cmd_web ;;
      4|auto) cmd_auto_daemon ;;
      q|Q) printf '%sبای بای 🐾%s
' "$DIM" "$RST"; return 0 ;;
      *) bad "انتخاب نامعتبر — فقط 1 تا 4 یا q" ;;
    esac
  done
}

case "${1:-}" in
  send)    shift; cmd_send "$@" ;;
  receive) shift; cmd_receive "$@" ;;
  web)     shift; cmd_web "$@" ;;
  auto)    shift; cmd_auto "$@" ;;
  daemon)  shift; cmd_auto_daemon "$@" ;;
  stop)    shift; cmd_stop "$@" ;;
  -h|--help|help) usage ;;
  "")      menu ;;
  *)       cmd_send "$@" ;;   # فایل روی اسکریپت کشیده شده
esac
