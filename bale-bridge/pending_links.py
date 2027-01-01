"""Pending mirror-link confirmations.

the owner sends a t.me channel/group link to his 2nd account; link_watcher
adds it to the unpaired list and asks confirmation in BOTH Bale private
and Telegram private. Confirm on either side -> added to watch/mirror
list (destination Bale private until paired to a Bale group via picker).
Decline on either -> removed. First decision wins; the other side's
message is edited to the result.
State: state/pending_mirror_links.json (0600). No credentials.
"""
from __future__ import annotations
import hashlib, json, os, re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state" / "pending_mirror_links.json"
CONFIG = ROOT / "local.json"
LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,31})"
    r"(?:/\d+)?\b", re.I)
# t.me paths that are not channel/group usernames
RESERVED = {"joinchat", "addstickers", "share", "proxy", "socks",
            "setlanguage", "addtheme", "iv", "c", "bg", "boost"}

def extract_usernames(text):
    out = []
    for m in LINK_RE.finditer(text or ""):
        u = m.group(1)
        if u.lower() in RESERVED or u.lower().endswith("bot"):
            continue
        if u.lower() not in [x.lower() for x in out]:
            out.append(u)
    return out

def link_id(username):
    return hashlib.sha256(username.lower().encode()).hexdigest()[:12]

def _load(path, default):
    try: return json.loads(Path(path).read_text())
    except Exception: return default

def _save(path, obj):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(path).with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1))
    os.chmod(tmp, 0o600); tmp.replace(path)

def load_state():
    return _load(STATE, {"watermark": None, "pending": {}})

def save_state(s):
    _save(STATE, s)

def load_cfg():
    return _load(CONFIG, {})

def already_known(username, cfg=None, state=None):
    cfg = cfg if cfg is not None else load_cfg()
    state = state if state is not None else load_state()
    low = username.lower()
    if any((w.get("username") or "").lower() == low
           for w in cfg.get("telegram_channel_watch") or []):
        return True
    return any((p.get("username") or "").lower() == low
               for p in (state.get("pending") or {}).values())

def add_pending(username, title, kind, tg_id=None):
    state = load_state()
    pid = link_id(username)
    state.setdefault("pending", {})[pid] = {
        "username": username, "title": title or username,
        "kind": kind or "channel", "tg_id": tg_id,
        "link": f"https://t.me/{username}", "status": "pending"}
    save_state(state)
    return pid

def set_message_ids(pid, bale_msg_id=None, tg_msg_id=None):
    state = load_state(); p = (state.get("pending") or {}).get(pid)
    if not p: return
    if bale_msg_id: p["bale_msg_id"] = bale_msg_id
    if tg_msg_id: p["tg_msg_id"] = tg_msg_id
    save_state(state)

def confirm_text(p):
    kind_fa = "گروه" if p.get("kind") == "group" else "کانال"
    return (f"🔗 {kind_fa} جدید برای میرور؟\n"
            f"{p.get('title')} (@{p.get('username')})\n{p.get('link')}\n\n"
            "تأیید کنی به لیست میرور اضافه می‌شه (مقصد فعلاً چت خصوصی بله؛ "
            "بعداً می‌تونی به یه گروه بله وصلش کنی). "
            "توی بله یا تلگرام، هرجا تأیید کنی کافیه.")

def confirm_markup(pid):
    return {"inline_keyboard": [[
        {"text": "✅ میرور کن", "callback_data": f"mirror_link:ok:{pid}"},
        {"text": "❌ نه", "callback_data": f"mirror_link:no:{pid}"}]]}

def decide(pid, approve):
    """-> (pending_record, result_text) or (None, already_text).
    First decision wins."""
    state = load_state(); pending = state.get("pending") or {}
    p = pending.pop(pid, None)
    if p is None:
        return None, "این درخواست قبلاً تعیین تکلیف شده."
    save_state(state)
    if not approve:
        return p, f"❌ میرور نشد: {p.get('title')} (@{p.get('username')}) از لیست حذف شد."
    cfg = load_cfg()
    watch = [dict(w) for w in cfg.get("telegram_channel_watch") or []]
    if not any((w.get("username") or "").lower() == p["username"].lower()
               for w in watch):
        watch.append({"username": p["username"], "title": p.get("title"),
                      "enabled": True})
        cfg["telegram_channel_watch"] = watch
        toggles = dict(cfg.get("mirror_toggles") or {})
        toggles[f"watch:{p['username']}"] = True
        cfg["mirror_toggles"] = toggles
        _save(CONFIG, cfg)
    note = "" if cfg.get("mirror_enabled", True) else \
        "\n⚠️ میرور کلی الان خاموشه؛ با /mirror روشنش کن تا پست‌ها بیان."
    return p, (f"✅ به لیست میرور اضافه شد: {p.get('title')} "
               f"(@{p.get('username')}) ← چت خصوصی بله.{note}\n"
               "برای وصل کردن به گروه بله: ربات رو به گروه اضافه کن و "
               "روی دکمهٔ همین کانال بزن.")

def parse_callback(data):
    parts = (data or "").split(":")
    if len(parts) == 3 and parts[0] == "mirror_link" and parts[1] in ("ok", "no"):
        return parts[1] == "ok", parts[2]
    return None
