"""Private + contacts-only policy for Bale, mirroring Telegram bridge.
Owner full private; approved contacts forwarded to owner (never answered/
obeyed), owner reply-to-forwarded relays back; strangers get approval-
pending notice in their language, queued kind=contact_request for main
chat. Groups: owner only + allowlisted (mirror group_pairs bale side or
 group_ids) + addressed; other members mirror only, never answered. Channels: discovery/mirror only, never queued.
Mirror pairs unaffected (mirror.py runs separately)."""
from __future__ import annotations
import importlib.util, json, os, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
CONTACTS = STATE / "contacts.json"
RELAY = STATE / "relay.json"
DECLINE_COOLDOWN = 30 * 24 * 3600

def _tg_texts():
    try:
        p = Path.home() / "workspace/telegram-bridge/bridge_lib.py"
        spec = importlib.util.spec_from_file_location("tg_bridge_lib", p)
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
        return mod.CONTACT_TEXTS, mod.detect_language
    except Exception:
        return None, None
_TEXTS, _detect = _tg_texts()
_FALLBACK = {
    "request": {"en": "Hi, I'm Pishi, the owner's private assistant. I've noted your message and will show it to the owner. It will only be forwarded if he approves you as a contact.",
                "fa": "سلام، من پیشی‌ام، دستیار شخصی حسین. پیامت رو ثبت کردم و به حسین نشونش می‌دم. فقط وقتی فرستاده می‌شه که تو رو به‌عنوان مخاطب تأیید کنه."},
    "approved": {"en": "Good news: the owner approved you as a contact. Your messages here will now be forwarded to him.",
                 "fa": "خبر خوب: حسین تو رو به‌عنوان مخاطب تأیید کرده. پیام‌هات از اینجا به بعد برای او فرستاده می‌شن."},
    "declined": {"en": "Thanks for reaching out. the owner isn't accepting messages through this bot right now.",
                 "fa": "ممنون که پیام دادی. حسین در حال حاضر از طریق این بات پیام قبول نمی‌کنه."},
    "reminder": {"en": "Your contact request is still waiting for the owner's approval.",
                 "fa": "درخواست مخاطب شدنت هنوز منتظر تأیید حسینه."},
}
def contact_text(kind, lang=None):
    texts = (_TEXTS or _FALLBACK).get(kind) or _FALLBACK[kind]
    code = (lang or "en").lower().split("-")[0]
    return texts.get(code) or texts.get("en")
def detect_language(text, code=None):
    if _detect: return _detect(text or "", code)
    return "fa" if any("\u0600" <= c <= "\u06ff" for c in (text or "")) else (code or "en")

def _load(path, default):
    try: return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception: return default
def _save(path, obj):
    STATE.mkdir(parents=True, exist_ok=True)
    p = Path(path); tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(tmp, 0o600); tmp.replace(p)

def load_contacts(): return _load(CONTACTS, {})
def get_contact(uid):
    e = load_contacts().get(str(uid))
    return dict(e) if isinstance(e, dict) else None
def _put(entry):
    c = load_contacts(); c[str(entry["user_id"])] = entry; _save(CONTACTS, c); return entry

def status_of(uid, cfg=None):
    if uid in (cfg or {}).get("approved_contact_ids", []): return "approved"
    e = get_contact(uid)
    return (e or {}).get("status")

def register_stranger(msg, update_id=None, now=None):
    """-> (entry, notice_kind|None). First msg: request; pending: reminder
    at most daily; declined within cooldown: silent."""
    now = time.time() if now is None else now
    frm = msg.get("from") or {}; uid = frm.get("id")
    e = get_contact(uid) or {"user_id": uid, "first_seen_at": now, "pending_update_ids": []}
    was = e.get("status")
    e.update({"name": " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x) or e.get("name"),
              "username": frm.get("username") or e.get("username"),
              "language": detect_language(msg.get("text") or msg.get("caption") or "",
                                           frm.get("language_code")),
              "last_seen_at": now})
    if was == "declined" and now - float(e.get("declined_at") or 0) < DECLINE_COOLDOWN:
        _put(e); return e, None
    e["status"] = "pending"; e.pop("declined_at", None)
    pend = e.setdefault("pending_update_ids", [])
    if update_id is not None and update_id not in pend: pend.append(update_id)
    notice = None
    if was != "pending":
        notice = "request"
    elif now - float(e.get("last_notice_at") or 0) >= 24 * 3600:
        notice = "reminder"
    if notice: e["last_notice_at"] = now
    _put(e); return e, notice

def set_status(uid, status, now=None):
    now = time.time() if now is None else now
    e = get_contact(uid) or {"user_id": uid, "first_seen_at": now, "pending_update_ids": []}
    e["status"] = status
    if status == "declined": e["declined_at"] = now
    if status in ("approved", "revoked"): e.pop("declined_at", None)
    if status == "revoked": e["status"] = "pending"; e["pending_update_ids"] = []
    _put(e); return e

def list_text():
    c = load_contacts()
    if not c: return "Contacts: none yet."
    lines = ["👥 Contacts:"]
    for e in sorted(c.values(), key=lambda x: (x.get("status") or "", x.get("first_seen_at") or 0)):
        who = e.get("name") or "Unknown"
        if e.get("username"): who += f" @{e['username']}"
        lines.append(f"• {e.get('status')} — {who} · id {e.get('user_id')}")
    lines.append("/approve <id> · /decline <id> · /revoke <id>")
    return "\n".join(lines)

# ---- relay map: owner-chat message id -> contact ----------------------
def record_relay(owner_msg_id, contact_id, contact_msg_id=None):
    if not owner_msg_id or not contact_id: return
    r = _load(RELAY, {})
    r[str(owner_msg_id)] = {"contact_id": contact_id,
                            "contact_message_id": contact_msg_id, "ts": time.time()}
    if len(r) > 500:
        r = dict(sorted(r.items(), key=lambda kv: kv[1].get("ts") or 0)[-500:])
    _save(RELAY, r)
def get_relay(owner_msg_id):
    e = _load(RELAY, {}).get(str(owner_msg_id))
    return dict(e) if isinstance(e, dict) else None

def _msg_id(res):
    if isinstance(res, list) and res: res = res[0]
    return res.get("message_id") if isinstance(res, dict) else None

def forward_to_owner(client, msg, cfg):
    """Approved contact -> owner in Bale. Header + forwardMessage, copy
    fallback. Records relay for both. Never answers the contact."""
    frm = msg.get("from") or {}
    owners = cfg.get("owner_ids") or []
    if not owners: return False
    owner = owners[0]
    who = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x) or "Unknown"
    if frm.get("username"): who += f" @{frm['username']}"
    header = f"📨 {who} · id {frm.get('id')} (Bale contact — reply to this to answer)"
    hid = _msg_id(client.send_message(owner, header))
    record_relay(hid, frm.get("id"), msg.get("message_id"))
    fid = None
    try:
        fid = _msg_id(client.call("forwardMessage", {
            "chat_id": owner, "from_chat_id": (msg.get("chat") or {}).get("id"),
            "message_id": msg.get("message_id")}))
    except Exception:
        body = msg.get("text") or msg.get("caption") or "[media/unsupported message]"
        fid = _msg_id(client.send_message(owner, f"{who}: {body}"))
    record_relay(fid, frm.get("id"), msg.get("message_id"))
    return True

def relay_owner_reply(client, msg):
    """Owner replied to a forwarded contact message -> send to contact.
    Returns contact_id or None."""
    reply = msg.get("reply_to_message") or {}
    rel = get_relay(reply.get("message_id"))
    if not rel: return None
    text = msg.get("text") or msg.get("caption") or ""
    if not text: return None
    lang = (get_contact(rel["contact_id"]) or {}).get("language")
    prefix = "حسین: " if lang == "fa" else "the owner: "
    client.send_message(rel["contact_id"], prefix + text)
    return rel["contact_id"]

def handle_owner_command(client, text, cfg):
    """ /approve /decline /revoke /contacts (owner-private, caller checks).
    Returns reply text or None. Notifies contact in their language."""
    parts = (text or "").strip().split()
    if not parts: return None
    cmd = parts[0].lower().split("@")[0]
    if cmd == "/contacts": return list_text()
    if cmd not in ("/approve", "/decline", "/revoke"): return None
    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        return f"Usage: {cmd} <id>  (see /contacts)"
    uid = int(parts[1])
    if uid in cfg.get("owner_ids", []): return "That's you, the owner 🐱"
    e = get_contact(uid)
    lang = (e or {}).get("language")
    if cmd == "/approve":
        set_status(uid, "approved")
        # Forward messages accumulated while pending, oldest first.
        try:
            recs = {}
            for line in (STATE / "queue.jsonl").read_text(encoding="utf-8").splitlines():
                if line.strip():
                    r = json.loads(line); recs[r["update_id"]] = r
            for r in sorted(recs.values(), key=lambda x: x["update_id"]):
                if r.get("from_id") == uid and r.get("kind") in ("contact_request", "contact_pending"):
                    m = (r.get("raw") or {}).get("message") or {}
                    if m: forward_to_owner(client, m, cfg)
        except Exception:
            pass
        try: client.send_message(uid, contact_text("approved", lang))
        except Exception: pass
        return f"✅ Approved {uid}. Their messages will be forwarded to you here; reply to a forwarded message to answer."
    if cmd == "/decline":
        set_status(uid, "declined")
        try: client.send_message(uid, contact_text("declined", lang))
        except Exception: pass
        return f"🚫 Declined {uid} (30-day silent cooldown)."
    set_status(uid, "revoked")
    return f"↩️ Revoked {uid}. They must be approved again."

def group_allowlisted(chat_id, cfg):
    if chat_id in cfg.get("group_ids", []): return True
    return any(p.get("bale") == chat_id for p in cfg.get("group_pairs") or [])
