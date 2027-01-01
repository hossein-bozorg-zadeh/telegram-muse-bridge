"""Bale bridge durable queue + policy. Own code, Telegram-bridge patterns.
Ideas adapted from GitHub Bale/TG mirror research (reference only):
loop prevention (ignore own bot messages), sender attribution in records,
/link pairing idea reserved for later owner linking.
"""
from __future__ import annotations
import json, os, time, uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
QUEUE = STATE / "queue.jsonl"
HEARTBEAT = STATE / "heartbeat.json"
CONFIG = ROOT / "local.json"

def load_config():
    if CONFIG.exists():
        cfg = json.loads(CONFIG.read_text())
        cfg.setdefault("approved_contact_ids", [])
        return cfg
    return {"owner_ids": [], "approved_contact_ids": [],
            "bot_id": 555555555, "bot_username": "YourBaleBot"}

def is_owner(user_id, cfg):
    return user_id in (cfg or {}).get("owner_ids", [])

def is_approved_contact(user_id, cfg):
    return user_id in (cfg or {}).get("approved_contact_ids", [])

def set_approved_contact(user_id, approved):
    """Persist/remove an approved Bale contact ID in local.json (0600)."""
    cfg = load_config()
    ids = [int(x) for x in cfg.get("approved_contact_ids", [])]
    if approved and int(user_id) not in ids:
        ids.append(int(user_id))
    if not approved:
        ids = [x for x in ids if x != int(user_id)]
    cfg["approved_contact_ids"] = ids
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
    os.chmod(tmp, 0o600); tmp.replace(CONFIG)
    return ids

CONTACT_FORWARDS = STATE / "contact_forwards.jsonl"

def record_contact_forward(owner_message_id, contact_id, contact_message_id=None):
    """Map a forwarded approved-contact message in the owner's private chat
    back to the contact, so his reply to it relays to them (like Telegram)."""
    _fsync_append(CONTACT_FORWARDS, {"owner_message_id": owner_message_id,
        "contact_id": contact_id, "contact_message_id": contact_message_id,
        "ts": time.time()})

def contact_for_forward(owner_message_id):
    try:
        for line in CONTACT_FORWARDS.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                if r.get("owner_message_id") == owner_message_id:
                    return r
    except Exception:
        pass
    return None

def _fsync_append(path, obj):
    STATE.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n"); f.flush(); os.fsync(f.fileno())

def read_queue():
    if not QUEUE.exists(): return []
    out = []
    for line in QUEUE.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try: out.append(json.loads(line))
            except Exception: pass
    return out

def latest():
    recs = {}
    for r in read_queue(): recs[r["update_id"]] = r
    return recs

def classify(update, cfg):
    msg = update.get("message") or update.get("channel_post") or {}
    frm = msg.get("from") or {}
    chat = msg.get("chat") or {}
    if frm.get("is_bot") or frm.get("id") == cfg.get("bot_id"):
        return None  # loop prevention
    if not msg: return None
    is_owner = frm.get("id") in cfg.get("owner_ids", [])
    text = msg.get("text") or msg.get("caption") or ""
    if chat.get("type") == "channel":
        kind = "channel_post"
    elif chat.get("type") in ("group", "supergroup"):
        kind = "group_message"
    elif is_owner:
        kind = "owner_message"
    else:
        try:
            import contacts as _C
            st = _C.status_of(frm.get("id"), cfg)
        except Exception:
            st = None
        kind = {"approved": "approved_contact", "pending": "contact_pending"}.get(st, "contact_request")
    return {"update_id": update["update_id"], "kind": kind, "status": "pending",
            "chat_id": chat.get("id"), "chat_type": chat.get("type"), "chat_title": chat.get("title"),
            "message_id": msg.get("message_id"), "from_id": frm.get("id"),
            "from_name": frm.get("first_name"), "from_username": frm.get("username"),
            "is_owner": is_owner, "text": text, "raw": update,
            "received_at": time.time()}

def enqueue(update, cfg, status="pending", kind=None):
    rec = classify(update, cfg)
    if rec is None: return None
    if rec["update_id"] in latest(): return None
    rec["status"] = status
    if kind: rec["kind"] = kind
    _fsync_append(QUEUE, rec); return rec

def heartbeat(offset=None):
    STATE.mkdir(parents=True, exist_ok=True)
    HEARTBEAT.write_text(json.dumps({"pid": os.getpid(), "ts": time.time(), "offset": offset}))
