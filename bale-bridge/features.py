"""Extra Bale<->Telegram features, own code adapted from GitHub reference
ideas (tel2bale / mirror-bot / file-transfer-bot / natilosir / balejs /
BaleVibe — read as reference, nothing installed):
- /link one-time code account linking (10 min, one TG <-> one Bale)
- /status /unlink /help commands (private)
- rate limiting (per-chat token bucket, Bale caps ~2/s, 120/min)
- >20MB files: chunked-document fallback note + optional Arvan S3 config OFF
- Bale Business API scaffold OFF, webhook scaffold OFF
- MTProto connect preparation (disabled; the owner enters api_id/api_hash via
  secure entry + phone code himself — never files/chat)
"""
from __future__ import annotations
import hashlib, json, os, secrets, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
LINKS = STATE / "account_links.json"
CODES = STATE / "link_codes.json"
LINK_TTL = 600
COMMANDS = [
    {"command": "start", "description": "Start Pishi"},
    {"command": "help", "description": "Help"},
    {"command": "link", "description": "Link Telegram <-> Bale accounts"},
    {"command": "status", "description": "Bridge / link status"},
    {"command": "unlink", "description": "Unlink accounts"},
    {"command": "mirror", "description": "Mirror menu: start/stop, pairs"},
    {"command": "decrypt", "description": "Decrypt a 🔐 mirror message (owner private)"},
    {"command": "files", "description": "List downloaded/received files, tap to get (owner)"},
    {"command": "download", "description": "Download URL server-side, send via Bale (owner)"},
    {"command": "contacts", "description": "Contacts: pending/approved"},
    {"command": "approve", "description": "Approve contact by id"},
    {"command": "decline", "description": "Decline contact by id"},
    {"command": "revoke", "description": "Revoke contact by id"},
]

def _load(path, default):
    try: return json.loads(Path(path).read_text())
    except Exception: return default

def _save(path, obj):
    STATE.mkdir(parents=True, exist_ok=True)
    p = Path(path); tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1))
    os.chmod(tmp, 0o600); tmp.replace(p)

# ---- account linking -------------------------------------------------
def create_link_code(platform, user_id):
    code = secrets.token_hex(3).upper()  # 6 hex chars
    codes = _load(CODES, {})
    codes = {k: v for k, v in codes.items() if v["expires"] > time.time()}
    codes[hashlib.sha256(code.encode()).hexdigest()] = {
        "platform": platform, "user_id": user_id, "expires": time.time() + LINK_TTL}
    _save(CODES, codes)
    return code

def redeem_link_code(platform, user_id, code):
    codes = _load(CODES, {})
    key = hashlib.sha256((code or "").strip().upper().encode()).hexdigest()
    rec = codes.pop(key, None)
    _save(CODES, codes)
    if not rec or rec["expires"] <= time.time():
        return None, "Code expired or wrong. Send /link on the other side for a new one."
    if rec["platform"] == platform:
        return None, "That code is from this same platform — redeem it on the other one."
    links = _load(LINKS, {})  # {"telegram:<id>": "bale:<id>", ...} both ways
    a, b = f"{rec['platform']}:{rec['user_id']}", f"{platform}:{user_id}"
    if links.get(a) not in (None, b) or links.get(b) not in (None, a):
        return None, "One of these accounts is already linked to another. /unlink first."
    links[a] = b; links[b] = a
    _save(LINKS, links)
    return (a, b), "✅ Accounts linked. Files/messages can now cross between Telegram and Bale."

def unlink(platform, user_id):
    links = _load(LINKS, {})
    me = f"{platform}:{user_id}"; other = links.pop(me, None)
    if other: links.pop(other, None)
    _save(LINKS, links)
    return bool(other)

def link_status(platform, user_id):
    return _load(LINKS, {}).get(f"{platform}:{user_id}")

# ---- rate limiting ---------------------------------------------------
class RateLimiter:
    """Per-chat token bucket: burst 2, refill 2/s, hard 120/min window."""
    def __init__(self, burst=2, rate=2.0, per_minute=120):
        self.burst, self.rate, self.per_minute = burst, rate, per_minute
        self.buckets = {}; self.windows = {}
    def wait_time(self, chat_id, now=None):
        now = time.time() if now is None else now
        tokens, last = self.buckets.get(chat_id, (self.burst, now))
        tokens = min(self.burst, tokens + (now - last) * self.rate)
        win = [t for t in self.windows.get(chat_id, []) if now - t < 60]
        wait = 0.0
        if tokens < 1: wait = max(wait, (1 - tokens) / self.rate)
        if len(win) >= self.per_minute: wait = max(wait, 60 - (now - win[0]))
        if wait == 0:
            tokens -= 1; win.append(now)
        self.buckets[chat_id] = (tokens, now); self.windows[chat_id] = win
        return wait

# ---- large files -----------------------------------------------------
def large_file_plan(file_size, cfg, limit=20 * 1024 * 1024):
    """-> ('send'|'chunk'|'s3'|'note', detail). Arvan S3 optional, OFF."""
    if not file_size or file_size <= limit:
        return ("send", None)
    s3 = (cfg or {}).get("arvan_s3") or {}
    if s3.get("enabled"):
        return ("s3", "upload to Arvan S3, send expiring presigned link")
    chunks = -(-file_size // limit)
    if (cfg or {}).get("large_file_chunking", True) and chunks <= 10:
        return ("chunk", f"split into {chunks} parts <=20MB, reassemble note")
    return ("note", "too large to mirror; enable Arvan S3 in local.json or send smaller")

def chunk_bytes(data: bytes, limit=20 * 1024 * 1024):
    return [data[i:i + limit] for i in range(0, len(data), limit)]

# ---- scaffolds (OFF) -------------------------------------------------
def business_api_status(cfg):
    return {"enabled": bool((cfg or {}).get("bale_business_enabled")),
            "base": "https://tapi.bale.ai/business/bot<token>/",
            "note": "scaffold only; needs Bale business account, off by default"}

def webhook_status(cfg):
    return {"enabled": bool((cfg or {}).get("webhook_enabled")),
            "note": "scaffold only; long polling active, webhook needs public HTTPS 443/88"}

def mtproto_status():
    """Prepared, disabled. Connect = the owner secure-enters api_id/api_hash
    (my.telegram.org) + enters phone code/2FA himself. See
    telegram-bridge/mtproto_client.py + MTProto section in README."""
    p = Path.home() / "workspace/telegram-bridge/mtproto_client.py"
    return {"prepared": p.exists(), "enabled": False, "logged_in": False,
            "needs_him": "api_id/api_hash via secure entry, then phone+code himself"}

def handle_command(platform, user_id, text, cfg=None, reply_text=None):
    """Private-chat bridge commands. Returns reply text or None."""
    parts = (text or "").strip().split()
    if not parts: return None
    cmd = parts[0].lower().split("@")[0]
    if cmd == "/mirror":
        return handle_mirror_command(platform, user_id, text, cfg)
    if cmd == "/decrypt":
        return handle_decrypt(platform, user_id, text, cfg, reply_text)
    if cmd == "/files":
        if not is_owner(platform, user_id, cfg):
            return "⛔ فقط حسین."
        import files_index as _FI
        return _FI.list_view()[0]
    if cmd == "/download":
        if not is_owner(platform, user_id, cfg):
            return "⛔ فقط حسین."
        if len(parts) < 2:
            return "استفاده: /download <لینک> (سقف ۵۰۰MB، بزرگ‌ها تکه‌تکه، فایل توی بله و تلگرام میاد)"
        import downloader
        return downloader.start_download(parts[1], _cfg(cfg))
    if cmd == "/link" and len(parts) == 1:
        code = create_link_code(platform, user_id)
        other = "Telegram" if platform == "bale" else "Bale"
        return (f"🔗 Your link code: {code}\nSend `/link {code}` to Pishi on "
                f"{other} within 10 minutes.")
    if cmd == "/link" and len(parts) == 2:
        _, msg = redeem_link_code(platform, user_id, parts[1])
        return msg
    if cmd == "/unlink":
        return "Unlinked." if unlink(platform, user_id) else "No link found."
    if cmd == "/status":
        linked = link_status(platform, user_id)
        return (f"🐱 Bale↔Telegram bridge: private mirror on, "
                f"groups/channels by approved pairs.\n"
                f"Your link: {linked or 'none (send /link)'}")
    if cmd in ("/help", "/start"):
        return ("🐱 Pishi on Bale + Telegram.\n/link link accounts · "
                "/status status · /unlink unlink · /mirror mirror menu\n"
                "Your private messages mirror to the other side; "
                "groups/channels mirror once paired.")
    return None

# ---- mirror menu / pairs (owner, Bale buttons + commands) -------------
CONFIG = ROOT / "local.json"
CANDIDATES = STATE / "mirror_candidates.jsonl"

def _cfg(cfg=None):
    return cfg if cfg is not None else _load(CONFIG, {})

def _save_cfg(cfg):
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
    os.chmod(tmp, 0o600); tmp.replace(CONFIG)

def is_owner(platform, user_id, cfg=None):
    cfg = _cfg(cfg)
    ids = cfg.get("owner_ids", []) if platform == "bale" else cfg.get("telegram_owner_ids", [])
    return user_id in ids

def mirror_enabled(cfg=None):
    return bool(_cfg(cfg).get("mirror_enabled", True))

def encrypt_enabled(cfg=None):
    return bool(_cfg(cfg).get("mirror_encrypt_enabled", False))

def set_encrypt_enabled(on, cfg=None):
    cfg = dict(_cfg(cfg)); cfg["mirror_encrypt_enabled"] = bool(on)
    if on:
        import mirror_crypto as _C; _C.ensure_key()
    _save_cfg(cfg); return cfg

def handle_decrypt(platform, user_id, text, cfg=None, reply_text=None):
    """Owner Bale-private only. /decrypt as reply, or /decrypt <cipher>."""
    if platform != "bale" or not is_owner(platform, user_id, cfg):
        return "🔐 /decrypt فقط در چت خصوصی بله و فقط برای حسین است."
    import mirror_crypto as _C
    src = (text or "").split(None, 1)[1] if len((text or "").split(None, 1)) > 1 else ""
    if not _C.extract_cipher(src):
        src = reply_text or ""
    if not _C.extract_cipher(src):
        return ("🔐 روی پیام رمزنگاری‌شده ریپلای بزن و /decrypt بفرست، "
                "یا /decrypt و بعد متن ENC1:... را بفرست.")
    try:
        return "🔓 " + _C.decrypt_text(src)
    except FileNotFoundError:
        return "⚠️ کلید رمزنگاری روی سرور پیدا نشد؛ پیام‌های رمزنگاری‌شده بدون کلید خوانده نمی‌شوند."
    except Exception as e:
        return f"⚠️ رمزگشایی نشد: {e}"

def set_mirror_enabled(on, cfg=None):
    cfg = dict(_cfg(cfg)); cfg["mirror_enabled"] = bool(on); _save_cfg(cfg)
    return cfg

def list_candidates():
    out = []
    try:
        for line in CANDIDATES.read_text(encoding="utf-8").splitlines():
            if line.strip(): out.append(json.loads(line))
    except Exception: pass
    return out

def mirror_list_text(cfg=None):
    cfg = _cfg(cfg)
    lines = [f"🔗 Mirror: {'▶️ ON' if mirror_enabled(cfg) else '⏸️ OFF'}",
             f"Private: {'on' if cfg.get('mirror_private_enabled', True) else 'off'}",
             f"🔐 Encrypt: {'ON' if encrypt_enabled(cfg) else 'off'} "
             f"(/mirror encrypt on|off · /decrypt in Bale private)"]
    for kind in ("group", "channel"):
        pairs = cfg.get(kind + "_pairs") or []
        lines.append(f"\n{kind.title()} pairs ({len(pairs)}):")
        if not pairs: lines.append("  (none)")
        for i, p in enumerate(pairs, 1):
            label = f" — {p['label']}" if p.get("label") else ""
            lines.append(f"  {i}. Bale {p.get('bale')} ↔ Telegram {p.get('telegram')}{label} [{'on' if pair_enabled(cfg, kind, p.get('bale')) else 'OFF'}]")
    watch = cfg.get("telegram_channel_watch") or []
    if watch:
        lines.append(f"\nTelegram channel watch ({len(watch)}):")
        for w in watch:
            dest = f" → Bale {w['bale_chat_id']}" if w.get("bale_chat_id") else " → Bale private (unpaired)"
            lines.append(f"  @{w.get('username')} {w.get('title') or ''}{dest} [{'on' if watch_enabled(cfg, w.get('username')) else 'OFF'}]")
    cands = list_candidates()
    if cands:
        lines.append(f"\nCandidates seen ({len(cands)}):")
        for c in cands[-10:]:
            lines.append(f"  {c.get('platform')} {c.get('chat_type')} {c.get('chat_id')} {c.get('title') or ''}")
    return "\n".join(lines)

MIRROR_HELP = ("➕ Add a group/channel:\n"
    "1) Add @YourBaleBot to the Bale group/channel (channel: admin).\n"
    "2) Add @YourBot to the Telegram group/channel (channel: admin).\n"
    "3) Send a message/post in each — I reply with its ID (candidate).\n"
    "4) Here in Bale private send:\n"
    "   /mirror add group <bale_id> <telegram_id> [name]\n"
    "   /mirror add channel <bale_id> <telegram_id> [name]\n"
    "Remove: /mirror remove group <bale_or_telegram_id>\n"
    "Unpaired channels/groups: /mirror unpaired (or tap a 🔗 button in a new Bale group)\n"
    "List: /mirror list · Start/stop: buttons below or /mirror on|off\n"
    "🔐 Encryption: /mirror encrypt on|off (default off). Mirrored text "
    "becomes 🔐 ENC1:...; read it by replying /decrypt in Bale private. "
    "⚠️ If the server key (state/mirror_key) is lost, encrypted messages "
    "are unreadable forever — back it up somewhere safe yourself.")

def mirror_menu(cfg=None):
    cfg = _cfg(cfg); on = mirror_enabled(cfg)
    text = mirror_list_text(cfg) + "\n\n" + MIRROR_HELP
    markup = {"inline_keyboard": [
        [{"text": "⏸️ Stop mirror" if on else "▶️ Start mirror",
          "callback_data": "mirror:off" if on else "mirror:on"},
         {"text": "📋 List pairs", "callback_data": "mirror:list"}],
        [{"text": "➕ How to add", "callback_data": "mirror:help"},
         {"text": "🔗 Unpaired", "callback_data": "mirror:unpaired"},
         {"text": "🔄 Refresh", "callback_data": "mirror:menu"}],
        [{"text": "🔓 Encrypt off" if encrypt_enabled(cfg) else "🔐 Encrypt on",
          "callback_data": "mirror:encrypt_off" if encrypt_enabled(cfg) else "mirror:encrypt_on"}]]}
    return text, markup

def handle_mirror_callback(platform, user_id, data, cfg=None):
    """-> (text, markup, toast) or None. Owner-private only (caller checks chat)."""
    if not is_owner(platform, user_id, cfg):
        return None
    toast = None
    if data == "mirror:on":
        cfg = set_mirror_enabled(True, cfg); toast = "▶️ Mirror started"
    elif data == "mirror:off":
        cfg = set_mirror_enabled(False, cfg); toast = "⏸️ Mirror stopped"
    elif data == "mirror:encrypt_on":
        cfg = set_encrypt_enabled(True, cfg); toast = "🔐 Encryption ON"
    elif data == "mirror:encrypt_off":
        cfg = set_encrypt_enabled(False, cfg); toast = "🔓 Encryption OFF"
    elif data in ("mirror:list", "mirror:menu"):
        pass
    elif data == "mirror:unpaired":
        text, markup = mirror_menu(cfg)
        return unpaired_text(cfg), markup, None
    elif data == "mirror:help":
        text, markup = mirror_menu(cfg)
        return MIRROR_HELP + "\n\n" + mirror_list_text(cfg), markup, None
    else:
        return None
    text, markup = mirror_menu(cfg)
    return text, markup, toast

def handle_mirror_command(platform, user_id, text, cfg=None):
    parts = (text or "").strip().split()
    if not parts or parts[0].lower().split("@")[0] != "/mirror":
        return None
    if not is_owner(platform, user_id, cfg):
        return "Owner only."
    cfg = dict(_cfg(cfg)); args = [a.lower() for a in parts[1:]]
    if not args or args[0] in ("menu", "list"):
        return mirror_list_text(cfg) + "\n\n" + MIRROR_HELP
    if args[0] in ("on", "start"):
        set_mirror_enabled(True, cfg); return "▶️ Mirror started.\n" + mirror_list_text()
    if args[0] in ("off", "stop"):
        set_mirror_enabled(False, cfg); return "⏸️ Mirror stopped. Nothing will cross until you start it.\n" + mirror_list_text()
    if args[0] == "help":
        return MIRROR_HELP
    if args[0] == "encrypt":
        if len(args) >= 2 and args[1] in ("on", "start"):
            set_encrypt_enabled(True, cfg)
            return ("🔐 Mirror encryption ON. Mirrored text now crosses as "
                    "🔐 ENC1:... — read it by replying /decrypt in Bale "
                    "private.\n⚠️ Key lives only on the server "
                    "(state/mirror_key). If it is lost, encrypted messages "
                    "are unreadable forever.\n" + mirror_list_text())
        if len(args) >= 2 and args[1] in ("off", "stop"):
            set_encrypt_enabled(False, cfg)
            return "🔓 Mirror encryption OFF. New mirrored text is plain again.\n" + mirror_list_text()
        return f"🔐 Encrypt: {'ON' if encrypt_enabled(cfg) else 'off'} — /mirror encrypt on|off"
    if args[0] in ("unpaired", "candidates"):
        return unpaired_text(cfg)
    if args[0] in ("add", "remove") and len(args) >= 2 and args[1] in ("group", "channel"):
        kind = args[1]; key = kind + "_pairs"; pairs = list(cfg.get(key) or [])
        if args[0] == "add":
            if len(parts) < 5:
                return f"Usage: /mirror add {kind} <bale_id> <telegram_id> [name]"
            try: bale_id, tg_id = int(parts[3]), int(parts[4])
            except ValueError: return "IDs must be numbers (copy them from the candidate message)."
            if any(p.get("bale") == bale_id or p.get("telegram") == tg_id for p in pairs):
                return "That Bale or Telegram ID is already paired. /mirror list"
            pair = {"bale": bale_id, "telegram": tg_id}
            if len(parts) > 5: pair["label"] = " ".join(parts[5:])
            pairs.append(pair); cfg[key] = pairs; _save_cfg(cfg)
            return f"✅ {kind.title()} paired: Bale {bale_id} ↔ Telegram {tg_id}\n" + mirror_list_text()
        if len(parts) < 4:
            return f"Usage: /mirror remove {kind} <bale_or_telegram_id>"
        try: rid = int(parts[3])
        except ValueError: return "ID must be a number."
        new = [p for p in pairs if rid not in (p.get("bale"), p.get("telegram"))]
        if len(new) == len(pairs): return "No pair with that ID. /mirror list"
        cfg[key] = new; _save_cfg(cfg)
        return f"🗑️ {kind.title()} pair removed.\n" + mirror_list_text()
    return MIRROR_HELP


# ---- per-pair / per-watch toggles -------------------------------------
def pair_entry(cfg, kind, bale_id=None, telegram_id=None):
    for p in (_cfg(cfg).get(kind + "_pairs") or []):
        if bale_id is not None and p.get("bale") == bale_id: return p
        if telegram_id is not None and p.get("telegram") == telegram_id: return p
    return None

def pair_enabled(cfg, kind, bale_id):
    cfg = _cfg(cfg)
    toggles = cfg.get("mirror_toggles") or {}
    if toggles.get(f"{kind}:{bale_id}") is False: return False
    p = pair_entry(cfg, kind, bale_id=bale_id)
    return True if p is None else bool(p.get("enabled", True))

def set_pair_enabled(kind, bale_id, on, cfg=None):
    cfg = dict(_cfg(cfg))
    toggles = dict(cfg.get("mirror_toggles") or {})
    toggles[f"{kind}:{bale_id}"] = bool(on); cfg["mirror_toggles"] = toggles
    pairs = []
    for p in cfg.get(kind + "_pairs") or []:
        p = dict(p)
        if p.get("bale") == bale_id: p["enabled"] = bool(on)
        pairs.append(p)
    cfg[kind + "_pairs"] = pairs; _save_cfg(cfg); return cfg

def watch_enabled(cfg, username):
    cfg = _cfg(cfg)
    if (cfg.get("mirror_toggles") or {}).get(f"watch:{username}") is False: return False
    for w in cfg.get("telegram_channel_watch") or []:
        if w.get("username") == username: return bool(w.get("enabled", True))
    return True

def set_watch_enabled(username, on, cfg=None):
    cfg = dict(_cfg(cfg))
    toggles = dict(cfg.get("mirror_toggles") or {})
    toggles[f"watch:{username}"] = bool(on); cfg["mirror_toggles"] = toggles
    watch = []
    for w in cfg.get("telegram_channel_watch") or []:
        w = dict(w)
        if w.get("username") == username: w["enabled"] = bool(on)
        watch.append(w)
    cfg["telegram_channel_watch"] = watch; _save_cfg(cfg); return cfg

def greeting_markup(kind, bale_id, cfg=None):
    cfg = _cfg(cfg)
    on = pair_enabled(cfg, kind, bale_id)
    rows = [[
        {"text": "⏸️ Disable this mirror" if on else "▶️ Enable this mirror",
         "callback_data": f"mirror_pair:{'off' if on else 'on'}:{kind}:{bale_id}"},
        {"text": "📋 Mirror list", "callback_data": "mirror:list"}]]
    # Unpaired picker: only when this Bale chat is not paired yet.
    if not pair_entry(cfg, kind, bale_id=bale_id):
        bk = "c" if kind == "channel" else "g"
        items = unpaired_items(cfg)
        for w in items["watch"][:10]:
            rows.append([{"text": f"🔗 میرور کن: {w.get('title') or w['username']} (@{w['username']})",
                          "callback_data": f"mirror_pick:w:{w['username']}:{bk}:{bale_id}"}])
        for c in items["telegram"][:max(0, 10 - len(items["watch"]))]:
            tk = "c" if c.get("chat_type") == "channel" else "g"
            rows.append([{"text": f"🔗 میرور کن: {c.get('title') or c['chat_id']} (Telegram)",
                          "callback_data": f"mirror_pick:tg:{tk}:{c['chat_id']}:{bk}:{bale_id}"}])
    return {"inline_keyboard": rows}

# ---- unpaired list + tap-to-pair picker -------------------------------
def _paired_telegram_ids(cfg):
    ids = set()
    for kind in ("group", "channel"):
        for p in cfg.get(kind + "_pairs") or []:
            if p.get("telegram") is not None: ids.add(p["telegram"])
    return ids

def _paired_bale_ids(cfg):
    ids = set()
    for kind in ("group", "channel"):
        for p in cfg.get(kind + "_pairs") or []:
            if p.get("bale") is not None: ids.add(p["bale"])
    return ids

def unpaired_items(cfg=None):
    """{'watch': [...], 'telegram': [candidates], 'bale': [candidates]}"""
    cfg = _cfg(cfg)
    watch = [dict(w) for w in cfg.get("telegram_channel_watch") or []
             if not w.get("bale_chat_id")]
    tg_ids, bale_ids = _paired_telegram_ids(cfg), _paired_bale_ids(cfg)
    telegram, bale = [], []
    seen = set()
    for c in list_candidates():
        key = (c.get("platform"), c.get("chat_id"))
        if key in seen: continue
        seen.add(key)
        if c.get("platform") == "telegram" and c.get("chat_id") not in tg_ids:
            telegram.append(c)
        elif c.get("platform") == "bale" and c.get("chat_id") not in bale_ids:
            bale.append(c)
    return {"watch": watch, "telegram": telegram, "bale": bale}

def unpaired_text(cfg=None):
    items = unpaired_items(cfg)
    lines = ["🔗 میرورنشده‌ها (Unpaired):"]
    lines.append(f"\nکانال‌های تلگرام (watch) ({len(items['watch'])}):")
    lines += [f"  @{w['username']} {w.get('title') or ''}" for w in items["watch"]] or ["  (none)"]
    lines.append(f"\nگروه/کانال تلگرام ({len(items['telegram'])}):")
    lines += [f"  {c.get('chat_type')} {c.get('chat_id')} {c.get('title') or ''}"
              for c in items["telegram"]] or ["  (none)"]
    lines.append(f"\nگروه/کانال بله ({len(items['bale'])}):")
    lines += [f"  {c.get('chat_type')} {c.get('chat_id')} {c.get('title') or ''}"
              for c in items["bale"]] or ["  (none)"]
    lines.append("\nبرای میرور کردن: ربات را به گروه بله اضافه کن و روی دکمهٔ "
                 "همان کانال/گروه در پیام خوش‌آمد بزن، یا دستی:\n"
                 "/mirror add group|channel <bale_id> <telegram_id>")
    return "\n".join(lines)

def pair_watch_to_bale(username, bale_id, cfg=None):
    """Watch channel posts -> this Bale chat. -> (cfg, message)"""
    cfg = dict(_cfg(cfg)); watch, found, prev = [], None, None
    for w in cfg.get("telegram_channel_watch") or []:
        w = dict(w)
        if w.get("username") == username:
            prev = w.get("bale_chat_id"); w["bale_chat_id"] = bale_id
            w["enabled"] = True; found = w
        watch.append(w)
    if not found:
        return cfg, f"کانال @{username} در لیست watch نیست."
    cfg["telegram_channel_watch"] = watch
    toggles = dict(cfg.get("mirror_toggles") or {})
    toggles[f"watch:{username}"] = True; cfg["mirror_toggles"] = toggles
    _save_cfg(cfg)
    moved = f" (از {prev} منتقل شد)" if prev and prev != bale_id else ""
    return cfg, (f"✅ میرور شد: @{username} ({found.get('title') or ''}) ← این گروه بله ({bale_id}){moved}\n"
                 "پست‌های جدید تلگرام از این به بعد اینجا می‌آیند.")

def pair_telegram_to_bale(tkind, tg_id, bkind, bale_id, cfg=None):
    """Pair TG group/channel candidate with this Bale chat. -> (cfg, message)"""
    cfg = dict(_cfg(cfg))
    for kind in ("group", "channel"):
        for p in cfg.get(kind + "_pairs") or []:
            if p.get("telegram") == tg_id and p.get("bale") != bale_id:
                return cfg, f"این تلگرام قبلاً به بلهٔ {p.get('bale')} وصل است."
            if p.get("bale") == bale_id and p.get("telegram") != tg_id:
                return cfg, f"این گروه بله قبلاً به تلگرام {p.get('telegram')} وصل است."
    label = next((c.get("title") for c in list_candidates()
                  if c.get("platform") == "telegram" and c.get("chat_id") == tg_id), None)
    pair = {"bale": bale_id, "telegram": tg_id, "enabled": True}
    if label: pair["label"] = label
    # Mixed kinds need the pair in both lists (decide() keys off chat_type).
    for kind in {bkind, tkind}:
        pairs = [dict(p) for p in cfg.get(kind + "_pairs") or []]
        if not any(p.get("bale") == bale_id and p.get("telegram") == tg_id for p in pairs):
            pairs.append(dict(pair))
        cfg[kind + "_pairs"] = pairs
    _save_cfg(cfg)
    return cfg, (f"✅ میرور شد: Telegram {label or tg_id} ({tg_id}) ↔ این گروه بله ({bale_id})\n"
                 "پیام‌ها دوطرفه میرور می‌شوند.")

def handle_pair_callback(platform, user_id, data, cfg=None):
    """Group greeting buttons, owner only. -> (text, markup, toast) or None"""
    if not is_owner(platform, user_id, cfg): return None
    parts = (data or "").split(":")
    if len(parts) == 4 and parts[0] == "mirror_pair" and parts[2] in ("group", "channel"):
        on = parts[1] == "on"; kind = parts[2]
        try: bale_id = int(parts[3])
        except ValueError: return None
        cfg = set_pair_enabled(kind, bale_id, on, cfg)
        text = (f"🐱 Mirror for this {kind} (Bale {bale_id}): "
                f"{'▶️ ON' if on else '⏸️ OFF'}"
                + ("" if pair_entry(cfg, kind, bale_id=bale_id) else
                   "\nNot paired yet — pair it in Bale private: "
                   f"/mirror add {kind} {bale_id} <telegram_id>"))
        return text, greeting_markup(kind, bale_id, cfg), ("▶️ Enabled" if on else "⏸️ Disabled")
    if len(parts) >= 2 and parts[0] == "mirror_pick":
        # mirror_pick:w:<username>:<g|c>:<bale_id>
        # mirror_pick:tg:<g|c>:<tg_id>:<g|c>:<bale_id>
        try:
            if parts[1] == "w" and len(parts) == 5:
                bale_id = int(parts[4]); bkind = "channel" if parts[3] == "c" else "group"
                cfg, msg = pair_watch_to_bale(parts[2], bale_id, cfg)
            elif parts[1] == "tg" and len(parts) == 6:
                tg_id, bale_id = int(parts[3]), int(parts[5])
                tkind = "channel" if parts[2] == "c" else "group"
                bkind = "channel" if parts[4] == "c" else "group"
                cfg, msg = pair_telegram_to_bale(tkind, tg_id, bkind, bale_id, cfg)
            else:
                return None
        except ValueError:
            return None
        return msg, greeting_markup(bkind, bale_id, cfg), "✅ میرور شد"
    if len(parts) == 3 and parts[0] == "mirror_watch":
        on = parts[1] == "on"; username = parts[2]
        cfg = set_watch_enabled(username, on, cfg)
        return (f"🐱 Channel watch @{username}: {'▶️ ON' if on else '⏸️ OFF'}",
                {"inline_keyboard": [[{"text": "⏸️ Disable watch" if on else "▶️ Enable watch",
                 "callback_data": f"mirror_watch:{'off' if on else 'on'}:{username}"}]]},
                "▶️ Enabled" if on else "⏸️ Disabled")
    return None
