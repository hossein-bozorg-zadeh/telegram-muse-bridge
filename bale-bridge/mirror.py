"""Bale <-> Telegram mirror (private, group pairs, channel pairs).

Own code. Loop prevention: bot-authored and already-prefixed [Bale]/[Telegram]
messages are never mirrored; mirrored copies are sent by the bots themselves,
so the other listener never receives them as human messages.
Config lives in bale-bridge/local.json:
  mirror_private_enabled (bool), telegram_owner_chat_id, telegram_owner_ids,
  group_pairs:   [{"bale": id, "telegram": id, "label": "..."}]
  channel_pairs: [{"bale": id, "telegram": id, "label": "..."}]
Unpaired groups/channels are recorded once as candidates and reported to
the owner's private chat on that platform; nothing mirrors until paired.
Media best-effort: photo/document/voice/audio/video download+resend (<=20MB),
otherwise a text note. Pishi replies stay in the originating platform.
"""
from __future__ import annotations
import json, os, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
CONFIG = ROOT / "local.json"
SEEN = STATE / "mirror_seen.jsonl"
CANDIDATES = STATE / "mirror_candidates.jsonl"
ERRORS = STATE / "mirror_errors.jsonl"
MEDIA_KINDS = ("photo","document","voice","audio","video","animation","sticker","video_note")
MAP = STATE / "mirror_map.jsonl"
GREETED = STATE / "greeted_chats.jsonl"
try:
    import features as _F
    _LIMITER = _F.RateLimiter()
except Exception:
    _F = None; _LIMITER = None
MAX_MEDIA = 20 * 1024 * 1024

def load_config():
    try: return json.loads(CONFIG.read_text())
    except Exception: return {}

def _append(path, obj):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n"); f.flush(); os.fsync(f.fileno())

def _keys(path, key):
    out = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try: out.add(json.loads(line)[key])
            except Exception: pass
    return out

def extract_media(msg):
    out = []
    for kind in MEDIA_KINDS:
        v = msg.get(kind)
        if kind == "photo" and isinstance(v, list) and v:
            best = max(v, key=lambda x: x.get("file_size") or 0)
            out.append({"kind": kind, "file_id": best.get("file_id"),
                        "file_size": best.get("file_size"), "file_name": None})
        elif isinstance(v, dict) and v.get("file_id"):
            out.append({"kind": kind, "file_id": v["file_id"],
                        "file_size": v.get("file_size"),
                        "file_name": v.get("file_name")})
    return out

def normalize(platform, msg, update_id=None):
    frm = msg.get("from") or {}
    chat = msg.get("chat") or {}
    name = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x) or None
    reply = msg.get("reply_to_message") or {}
    rfrm = reply.get("from") or {}
    return {"platform": platform, "update_id": update_id,
            "reply_to_message_id": reply.get("message_id"),
            "reply_to_text": reply.get("text") or reply.get("caption") or "",
            "reply_to_from_id": rfrm.get("id"),
            "reply_to_from_name": " ".join(
                x for x in (rfrm.get("first_name"), rfrm.get("last_name")) if x) or None,
            "message_id": msg.get("message_id"), "chat_id": chat.get("id"),
            "chat_type": chat.get("type"), "chat_title": chat.get("title"),
            "from_id": frm.get("id"), "from_name": name,
            "from_username": frm.get("username"),
            "from_is_bot": bool(frm.get("is_bot")),
            "text": msg.get("text") or "", "caption": msg.get("caption") or "",
            "media": extract_media(msg), "raw_message": msg,
            "poll": msg.get("poll"), "location": msg.get("location"),
            "venue": msg.get("venue"), "contact": msg.get("contact"),
            "dice": msg.get("dice")}

def record_to_norm(platform, record):
    return {"platform": platform, "update_id": record.get("update_id"),
            "reply_to_message_id": record.get("reply_to_message_id"),
            "reply_to_text": record.get("reply_to_text") or "",
            "reply_to_from_id": record.get("reply_to_from_id"),
            "reply_to_from_name": record.get("reply_to_from_name"),
            "message_id": record.get("message_id"),
            "chat_id": record.get("chat_id"), "chat_type": record.get("chat_type"),
            "chat_title": record.get("chat_title"),
            "from_id": record.get("from_id"), "from_name": record.get("from_name"),
            "from_username": record.get("from_username"),
            "from_is_bot": bool(record.get("from_is_bot")),
            "text": record.get("text") or "", "caption": record.get("caption") or "",
            "media": [m for m in (record.get("media") or [])
                      if m.get("kind") in MEDIA_KINDS and m.get("file_id")],
            "raw_message": None, "poll": record.get("poll"),
            "location": record.get("location"), "venue": record.get("venue"),
            "contact": record.get("contact"), "dice": record.get("dice")}

def pair_for(cfg, kind, platform, chat_id):
    for p in cfg.get(kind + "_pairs") or []:
        if p.get(platform) == chat_id:
            other = "telegram" if platform == "bale" else "bale"
            return p.get(other)
    return None

def decide(n, cfg):
    """-> (action, dest_chat_id) action: private|group|channel|candidate|skip"""
    if not cfg.get("mirror_enabled", True):
        return ("skip", None)  # owner stopped mirror via Bale /mirror menu
    if n["from_is_bot"]:
        return ("skip", None)
    text = (n["text"] or n["caption"] or "").lstrip()
    if text.startswith(("[Bale]", "[Telegram]", "🔐")) or "ENC1:" in text[:40]:
        return ("skip", None)  # already a mirrored (maybe encrypted) copy
    plat = n["platform"]
    if n["chat_type"] == "private":
        if not cfg.get("mirror_private_enabled", True):
            return ("skip", None)
        if text.startswith("/"):
            return ("skip", None)  # commands stay local
        if plat == "bale" and n["from_id"] in cfg.get("owner_ids", []):
            return ("private", cfg.get("telegram_owner_chat_id"))
        if plat == "telegram" and n["from_id"] in cfg.get("telegram_owner_ids", []):
            owners = cfg.get("owner_ids") or []
            return ("private", owners[0] if owners else None)
        return ("skip", None)
    if n["chat_type"] in ("group", "supergroup", "channel"):
        kind = "channel" if n["chat_type"] == "channel" else "group"
        dest = pair_for(cfg, kind, plat, n["chat_id"])
        if not dest: return ("candidate", None)
        bale_id = n["chat_id"] if plat == "bale" else dest
        if _F is not None and not _F.pair_enabled(cfg, kind, bale_id):
            return ("skip", None)  # per-pair toggle off
        return (kind, dest)
    return ("skip", None)

def format_text(n, action):
    label = "[Bale]" if n["platform"] == "bale" else "[Telegram]"
    body = n["text"] or n["caption"] or ""
    if action == "private":
        return f"{label} {body}".strip()
    who = n["from_name"] or (f"@{n['from_username']}" if n["from_username"] else None)
    if action == "channel":
        who = who or n["chat_title"] or "channel"
    else:
        who = who or "someone"
    return f"{label} {who}: {body}".strip()

def _bale_client():
    sys.path.insert(0, str(Path.home() / "workspace/custom-connectors/custom.bale-bot/bin"))
    from bale import BaleClient
    return BaleClient()

class _TGAdapter:
    def __init__(self):
        sys.path.insert(0, str(Path.home() / "workspace/custom-connectors/custom.telegram-bot/bin"))
        import tg
        self.c = tg.TelegramClient()
    def send_message(self, chat_id, text, reply_to=None):
        return self.c.send_message(chat_id, text, rich=False,
                                   reply_to_message_id=reply_to)
    def download_media(self, file_id, file_name=None):
        import uuid as _u
        dest_dir = STATE / "mirror_media"; dest_dir.mkdir(parents=True, exist_ok=True)
        name = Path(file_name or "file").name or "file"
        dest = dest_dir / f"{_u.uuid4().hex[:8]}-{name}"
        self.c.download_file(dest, file_id=file_id, max_bytes=MAX_MEDIA)
        return str(dest)
    def send_media(self, chat_id, kind, path, caption=None, reply_to=None):
        fn = {"photo": self.c.send_photo, "voice": self.c.send_voice}.get(kind)
        if fn: return fn(chat_id, path, caption=caption,
                         reply_to_message_id=reply_to)
        if kind in ("audio", "video", "animation"):
            method = {"audio": "sendAudio", "video": "sendVideo",
                      "animation": "sendAnimation"}[kind]
            return self.c._send_file(method, kind, chat_id, path, caption,
                                     reply_to, None)
        return self.c.send_document(chat_id, path, caption=caption,
                                    reply_to_message_id=reply_to)
    def edit_message(self, chat_id, message_id, text):
        return self.c.edit_message_text(text, chat_id=chat_id, message_id=message_id)
    def delete_message(self, chat_id, message_id):
        return self.c.delete_message(chat_id, message_id)
    def send_poll(self, chat_id, question, options, **kw):
        return self.c.send_poll(chat_id, question, options)
    def send_location(self, chat_id, lat, lon): return self.c.send_location(chat_id, lat, lon)
    def send_venue(self, chat_id, lat, lon, title, address):
        return self.c.send_venue(chat_id, lat, lon, title, address)
    def send_contact(self, chat_id, phone, first, last=None):
        return self.c.send_contact(chat_id, phone, first, last_name=last)
    def send_dice(self, chat_id, emoji="🎲"): return self.c.send_dice(chat_id, emoji)
    def set_reaction(self, chat_id, message_id, emoji):
        return self.c.set_reaction(chat_id, message_id, emoji)

def _tg_client():
    return _TGAdapter()

def _msg_id(res):
    if isinstance(res, list) and res: res = res[0]
    if isinstance(res, dict): return res.get("message_id")
    return None

def _map_rows():
    if not MAP.exists(): return []
    rows = []
    for line in MAP.read_text(encoding="utf-8").splitlines():
        try: rows.append(json.loads(line))
        except Exception: pass
    return rows

def resolve_reply(n, dest_chat):
    """Reply target message_id on destination platform, or None.
    Case A: replying to a mirrored copy here -> original on dest.
    Case B: replying to an original here -> its mirrored copy on dest."""
    rid = n.get("reply_to_message_id")
    if not rid: return None
    found = None
    for r in _map_rows():
        if (r.get("dest_platform"), r.get("dest_chat"), r.get("dest_msg")) == \
                (n["platform"], n["chat_id"], rid) and r.get("src_chat") == dest_chat:
            found = r.get("src_msg")  # case A
        elif (r.get("src_platform"), r.get("src_chat"), r.get("src_msg")) == \
                (n["platform"], n["chat_id"], rid) and r.get("dest_chat") == dest_chat:
            found = r.get("dest_msg")  # case B
    return found

def _call_reply(fn, *args, reply_to=None, **kw):
    """Call send fn with reply_to if it accepts it (fakes may not)."""
    if reply_to:
        try: return fn(*args, reply_to=reply_to, **kw)
        except TypeError: pass
    return fn(*args, **kw)

def _maybe_encrypt(text, cfg):
    if cfg and cfg.get("mirror_encrypt_enabled") and text:
        label, sep, body = text.partition(" ")
        if label in ("[Bale]", "[Telegram]") and body:
            import mirror_crypto as _C
            return f"{label} {_C.encrypt_text(body)}"
        import mirror_crypto as _C
        return _C.encrypt_text(text)
    return text

def _send(dest_platform, dest_chat, n, action, clients, cfg=None, reply_to=None):
    text = format_text(n, action)
    encrypt = bool(cfg and cfg.get("mirror_encrypt_enabled"))
    if n.get("reply_to_message_id") and not reply_to:
        # Unmapped reply (e.g. pre-map message): keep context as a quote
        # so the other side still sees what was replied to.
        q = (n.get("reply_to_text") or "").strip().replace("\n", " ")[:120]
        who = n.get("reply_to_from_name")
        head = f"↩️ در پاسخ به {who}: «{q}»" if who and q else \
               (f"↩️ در پاسخ به: «{q}»" if q else "↩️ (پاسخ به پیام قبلی)")
        label, _, body = text.partition(" ")
        text = f"{label} {head}\n{body}".strip() if body else f"{label} {head}"
    client = clients[dest_platform]
    src = clients[n["platform"]]
    if _LIMITER is not None:
        w = _LIMITER.wait_time(dest_chat)
        if w > 0: time.sleep(min(w, 5))
    # Encrypt after quote-building so context is inside the ciphertext.
    # (Quote of an already-encrypted reply stays ciphertext, fine.)
    text = _maybe_encrypt(text, cfg)
    dest_msg = None
    if not encrypt and _send_structured(dest_platform, dest_chat, n, action, clients):
        return dest_msg
    sent_media = False; notes = []
    for m in n["media"]:
        size = m.get("file_size") or 0
        if size > MAX_MEDIA:
            plan, detail = (_F.large_file_plan(size, cfg or {}) if _F else ("note", None))
            notes.append(f"[large {m['kind']} {size//(1024*1024)}MB not mirrored: {plan} — {detail}]")
            continue
        try:
            path = src.download_media(m["file_id"], m.get("file_name"))
            # Never truncate ciphertext (would break decrypt): long
            # encrypted caption goes as its own message below.
            caption = text[:1024] if not sent_media and len(text) <= 1024 else None
            kind = m["kind"] if m["kind"] not in ("sticker", "video_note") else "document"
            res = _call_reply(client.send_media, dest_chat, kind, path, caption,
                              reply_to=reply_to if not sent_media else None)
            dest_msg = dest_msg or _msg_id(res)
            sent_media = True
            if action == "private":
                # Owner file crossing TG<->Bale: keep + index for /files.
                try:
                    import files_index as _FI
                    _FI.store_file(path, name=m.get("file_name"),
                                   source=n["platform"], kind=m["kind"])
                except Exception: pass
            try: os.unlink(path)
            except OSError: pass
        except Exception as e:
            _append(ERRORS, {"ts": time.time(), "media": m["kind"], "error": str(e)[:200]})
    if notes:
        text = (text + "\n" + "\n".join(notes)).strip()
        dest_msg = _msg_id(_call_reply(client.send_message, dest_chat, text, reply_to=reply_to)) or dest_msg
    elif n["media"] and not sent_media:
        kinds = ", ".join(m["kind"] for m in n["media"])
        dest_msg = _msg_id(_call_reply(client.send_message, dest_chat, (text + f"\n[media not mirrored: {kinds}]").strip(), reply_to=reply_to)) or dest_msg
    elif not n["media"] and text:
        dest_msg = _msg_id(_call_reply(client.send_message, dest_chat, text, reply_to=reply_to)) or dest_msg
    elif sent_media and len(text) > 1024:
        client.send_message(dest_chat, text)
    return dest_msg

def _candidate(n, cfg, clients, notify=True):
    key = f"{n['platform']}:{n['chat_type']}:{n['chat_id']}"
    if key in _keys(CANDIDATES, "key"):
        return "candidate-known"
    _append(CANDIDATES, {"key": key, "platform": n["platform"],
                         "chat_type": n["chat_type"], "chat_id": n["chat_id"],
                         "title": n["chat_title"], "ts": time.time()})
    if notify:
        kind = "channel" if n["chat_type"] == "channel" else "group"
        msg = (f"🔗 New {kind} candidate on {n['platform'].title()}: "
               f"{n['chat_title'] or '(no title)'} (id {n['chat_id']}). "
               f"Not mirroring yet. Pair it in Bale private with: "
               f"/mirror add {kind} <bale_id> <telegram_id>")
        try:
            if n["platform"] == "bale":
                owners = cfg.get("owner_ids") or []
                if owners: clients["bale"].send_message(owners[0], msg)
            else:
                dest = cfg.get("telegram_owner_chat_id")
                if dest: clients["telegram"].send_message(dest, msg)
        except Exception as e:
            _append(ERRORS, {"ts": time.time(), "candidate_notify": str(e)[:200]})
    return "candidate"

def mirror(n, cfg=None, clients=None, notify_candidate=True):
    cfg = cfg if cfg is not None else load_config()
    action, dest = decide(n, cfg)
    if action == "skip" or (action != "candidate" and not dest):
        return "skip"
    if clients is None:
        clients = {"bale": _bale_client(), "telegram": _tg_client()}
    if action == "candidate":
        return _candidate(n, cfg, clients, notify_candidate)
    key = f"{n['platform']}:{n['chat_id']}:{n['message_id']}"
    if key in _keys(SEEN, "key"):
        return "duplicate"
    dest_platform = "telegram" if n["platform"] == "bale" else "bale"
    reply_to = resolve_reply(n, dest)
    try:
        dest_msg = _send(dest_platform, dest, n, action, clients, cfg,
                         reply_to=reply_to)
    except Exception as e:
        if not reply_to: raise
        # Reply target gone/invalid on dest: resend plain with quote.
        _append(ERRORS, {"ts": time.time(), "reply_send": str(e)[:200]})
        reply_to = None
        dest_msg = _send(dest_platform, dest, n, action, clients, cfg)
    _append(SEEN, {"key": key, "action": action, "dest": dest, "ts": time.time()})
    _append(MAP, {"src_platform": n["platform"], "src_chat": n["chat_id"],
                  "src_msg": n["message_id"], "dest_platform": dest_platform,
                  "dest_chat": dest, "dest_msg": dest_msg, "action": action,
                  "reply_to_src": n.get("reply_to_message_id"),
                  "reply_to_dest": reply_to, "ts": time.time()})
    return action

# ---- edits / deletes / reactions sync (best-effort, via mirror map) ----
def _map_lookup(platform, chat_id, message_id):
    if not MAP.exists(): return None
    found = None
    for line in MAP.read_text(encoding="utf-8").splitlines():
        try: r = json.loads(line)
        except Exception: continue
        if (r.get("src_platform"), r.get("src_chat"), r.get("src_msg")) == (platform, chat_id, message_id):
            found = r
    return found

def _dest_clients(clients, src_platform):
    if clients is None:
        clients = {"bale": _bale_client(), "telegram": _tg_client()}
    dest_platform = "telegram" if src_platform == "bale" else "bale"
    return dest_platform, clients[dest_platform]

def sync_edit(n, cfg=None, clients=None):
    """Edited source message -> edit mirrored copy. Returns status str."""
    m = _map_lookup(n["platform"], n["chat_id"], n["message_id"])
    if not m or not m.get("dest_msg"): return "unmapped"
    dest_platform, client = _dest_clients(clients, n["platform"])
    action = m.get("action") or "private"
    try:
        client.edit_message(m["dest_chat"], m["dest_msg"],
                            _maybe_encrypt(format_text(n, action),
                                           cfg if cfg is not None else load_config()))
        return "edited"
    except Exception as e:
        _append(ERRORS, {"ts": time.time(), "edit_sync": str(e)[:200]})
        return "edit-failed"

def sync_delete(platform, chat_id, message_id, clients=None):
    m = _map_lookup(platform, chat_id, message_id)
    if not m or not m.get("dest_msg"): return "unmapped"
    _, client = _dest_clients(clients, platform)
    try:
        client.delete_message(m["dest_chat"], m["dest_msg"]); return "deleted"
    except Exception as e:
        _append(ERRORS, {"ts": time.time(), "delete_sync": str(e)[:200]})
        return "delete-failed"

def sync_reaction(platform, chat_id, message_id, emoji, clients=None):
    if not emoji: return "no-emoji"
    m = _map_lookup(platform, chat_id, message_id)
    if not m or not m.get("dest_msg"): return "unmapped"
    _, client = _dest_clients(clients, platform)
    try:
        client.set_reaction(m["dest_chat"], m["dest_msg"], emoji); return "reacted"
    except Exception as e:
        _append(ERRORS, {"ts": time.time(), "reaction_sync": str(e)[:200]})
        return "reaction-failed"

def _send_structured(dest_platform, dest_chat, n, action, clients):
    """Poll/location/venue/contact/dice. Returns True if handled."""
    client = clients[dest_platform]
    label = format_text(n, action)
    try:
        if n.get("poll"):
            p = n["poll"]; opts = [o.get("text") if isinstance(o, dict) else str(o)
                                    for o in p.get("options") or []]
            if len(opts) >= 2:
                client.send_poll(dest_chat, f"{label} {p.get('question','')}".strip(), opts)
                return True
        if n.get("venue"):
            v = n["venue"]; loc = v.get("location") or {}
            client.send_venue(dest_chat, loc.get("latitude"), loc.get("longitude"),
                              v.get("title") or label, v.get("address") or "")
            return True
        if n.get("location"):
            loc = n["location"]
            client.send_location(dest_chat, loc.get("latitude"), loc.get("longitude"))
            return True
        if n.get("contact"):
            c = n["contact"]
            client.send_contact(dest_chat, c.get("phone_number"),
                                c.get("first_name") or "contact", c.get("last_name"))
            return True
        if n.get("dice"):
            client.send_dice(dest_chat, (n["dice"] or {}).get("emoji") or "🎲")
            return True
    except Exception as e:
        _append(ERRORS, {"ts": time.time(), "structured": str(e)[:200]})
        try: client.send_message(dest_chat, label + " [structured item not mirrored]")
        except Exception: pass
        return True
    return False


# ---- Bale group/channel greeting (once per chat) -----------------------
def greeting_text(chat, cfg=None):
    kind = "channel" if chat.get("type") == "channel" else "group"
    title = chat.get("title") or "(بدون نام)"
    cid = chat.get("id")
    paired = pair_for(cfg or {}, kind, "bale", cid)
    status = (f"به تلگرام {paired} وصل است." if paired else
              "هنوز به میرور وصل نیست.")
    picker = ""
    if not paired and _F is not None:
        try:
            items = _F.unpaired_items(cfg or {})
            names = [f"@{w['username']}" for w in items["watch"]] + \
                    [c.get("title") or str(c.get("chat_id")) for c in items["telegram"]]
            if names:
                picker = ("\nکانال/گروه‌های میرورنشدهٔ تلگرام: " + "، ".join(names[:10]) +
                          "\nروی دکمهٔ 🔗 هر کدام بزن تا به همین گروه میرور شود (فقط حسین).")
        except Exception:
            pass
    return (f"سلام 🐱 پیشی وارد «{title}» شد.\n"
            f"آیدی این {('کانال' if kind=='channel' else 'گروه')} در بله: {cid}\n"
            f"{status}{picker}\n"
            f"برای وصل کردن دستی، در چت خصوصی بله بفرست:\n"
            f"/mirror add {kind} {cid} <telegram_id>\n"
            f"با دکمهٔ زیر فقط میرور همین {'کانال' if kind=='channel' else 'گروه'} "
            f"روشن/خاموش می‌شود (فقط حسین).")

def greet_bale_chat(chat, cfg=None, clients=None):
    """Send one-time greeting in Bale group/channel + owner notice.
    Returns greeted|known|failed|skip."""
    if not chat or chat.get("type") not in ("group", "supergroup", "channel"):
        return "skip"
    cfg = cfg if cfg is not None else load_config()
    kind = "channel" if chat.get("type") == "channel" else "group"
    cid = chat.get("id"); key = f"bale:{cid}"
    if key in _keys(GREETED, "key"): return "known"
    if clients is None: clients = {"bale": _bale_client()}
    client = clients["bale"]
    markup = _F.greeting_markup(kind, cid, cfg) if _F else None
    try:
        try: client.send_message(cid, greeting_text(chat, cfg), reply_markup=markup)
        except TypeError: client.send_message(cid, greeting_text(chat, cfg))
    except Exception as e:
        _append(ERRORS, {"ts": time.time(), "greet": str(e)[:200], "chat_id": cid})
        return "failed"  # not marked greeted; retry on next entry/message
    _append(GREETED, {"key": key, "chat_id": cid, "chat_type": chat.get("type"),
                      "title": chat.get("title"), "ts": time.time()})
    # Record candidate if unpaired (no duplicate owner notice from _candidate)
    if not pair_for(cfg, kind, "bale", cid):
        n = normalize("bale", {"chat": chat, "message_id": None})
        _candidate(n, cfg, clients, notify=False)
    owners = cfg.get("owner_ids") or []
    if owners:
        try: client.send_message(owners[0],
            f"🐱 وارد {kind} بله شدم: {chat.get('title') or '(no title)'} (id {cid}). "
            f"پیام خوش‌آمد با دکمهٔ روشن/خاموش میرور فرستاده شد. "
            f"Pair: /mirror add {kind} {cid} <telegram_id>")
        except Exception: pass
    return "greeted"
