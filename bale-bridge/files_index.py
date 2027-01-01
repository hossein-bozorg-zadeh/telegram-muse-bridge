#!/usr/bin/env python3
"""Download/file index for the owner: everything the bot downloaded from a
link or received as owner-private media (Telegram<->Bale) is stored under
state/downloads/ and indexed in state/downloads.jsonl, so /files can list
it and re-send any item to the requesting platform with a button tap."""
from __future__ import annotations
import hashlib, json, os, shutil, time, uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
INDEX = STATE / "downloads.jsonl"
STORE = STATE / "downloads"
BALE_CHUNK = 15 * 1024 * 1024

def _append(obj):
    STATE.mkdir(parents=True, exist_ok=True)
    with open(INDEX, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        f.flush(); os.fsync(f.fileno())

def entries():
    """Latest row per id, newest first; only files still on disk (or links)."""
    by_id = {}
    if INDEX.exists():
        for line in INDEX.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line); by_id[r["id"]] = r
            except Exception:
                pass
    out = [r for r in by_id.values()
           if r.get("status") != "done" or (r.get("path") and Path(r["path"]).exists())]
    return sorted(out, key=lambda r: r.get("ts", 0), reverse=True)

def get(fid):
    for r in entries():
        if r["id"] == fid:
            return r
    return None

def record(path, name=None, size=None, source="download", url=None,
           kind="document", status="done", fid=None):
    p = Path(path) if path else None
    row = {"id": fid or uuid.uuid4().hex[:10],
           "name": name or (p.name if p else "file"),
           "path": str(p) if p else None,
           "size": size if size is not None else (p.stat().st_size if p and p.exists() else 0),
           "source": source, "url": url, "kind": kind,
           "status": status, "ts": time.time()}
    _append(row)
    return row

def store_file(src_path, name=None, source="private", kind="document"):
    """Move/copy a received file into the store and index it."""
    STORE.mkdir(parents=True, exist_ok=True)
    src = Path(src_path)
    clean = Path(name or src.name).name or "file"
    dest = STORE / f"{uuid.uuid4().hex[:8]}-{clean}"
    shutil.copy2(src, dest)
    return record(dest, name=clean, source=source, kind=kind)

def _fmt_size(n):
    n = n or 0
    if n >= 1048576: return f"{n/1048576:.1f}MB"
    if n >= 1024: return f"{n/1024:.0f}KB"
    return f"{n}B"

SRC_LABEL = {"download": "🔗 لینک", "telegram": "✈️ تلگرام",
             "bale": "💬 بله", "private": "📎 خصوصی"}

def list_view(limit=15):
    rows = entries()[:limit]
    if not rows:
        return ("📋 هنوز فایلی نیست حسین.\n"
                "فایل بفرست (تلگرام↔بله خودکار میاد) یا /download <لینک>", None)
    lines = ["📋 فایل‌های دانلود/دریافت‌شده — برای گرفتن، دکمه‌ش رو بزن:"]
    kb = []
    for i, r in enumerate(rows, 1):
        when = time.strftime("%m-%d %H:%M", time.localtime(r.get("ts", 0)))
        st = "" if r.get("status") == "done" else f" [{r.get('status')}]"
        lines.append(f"{i}. {r['name']} ({_fmt_size(r.get('size'))}) "
                     f"{SRC_LABEL.get(r.get('source'), r.get('source'))} {when}{st}")
        if r.get("status") == "done":
            kb.append([{"text": f"⬇️ {i}. {r['name'][:40]}",
                        "callback_data": f"files:get:{r['id']}"}])
    kb.append([{"text": "🔄 تازه‌سازی", "callback_data": "files:list"}])
    return "\n".join(lines), {"inline_keyboard": kb}

def _clients():
    import sys, importlib.util
    sys.path.insert(0, str(Path.home() / "workspace/custom-connectors/custom.bale-bot/bin"))
    from bale import BaleClient
    p = Path.home() / "workspace/custom-connectors/custom.telegram-bot/bin/tg.py"
    spec = importlib.util.spec_from_file_location("tg_files", p)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return {"bale": BaleClient(), "telegram": mod.TelegramClient()}

def resend(platform, chat_id, fid, clients=None):
    """Send indexed file to chat_id on platform. -> toast text."""
    r = get(fid)
    if not r or r.get("status") != "done" or not r.get("path") \
            or not Path(r["path"]).exists():
        return "⚠️ این فایل دیگه روی سرور نیست."
    clients = clients or _clients()
    path, name, size = r["path"], r["name"], r.get("size") or 0
    caption = f"📎 {name} ({_fmt_size(size)})"
    try:
        if platform == "bale":
            c = clients["bale"]
            if size <= BALE_CHUNK:
                c.send_media(chat_id, "document", path, caption=caption)
            else:
                import downloader
                parts, h = downloader.split_file(Path(path))
                c.send_message(chat_id, f"📦 {name} در {len(parts)} تکه میاد؛ "
                               "pishi-bale.sh روی مک سرهمش می‌کنه.")
                for i, part in enumerate(parts, 1):
                    c.send_media(chat_id, "document", str(part),
                                 caption=f"🧩 {name} تکه {i}/{len(parts)}")
                mf = Path(path).with_name(name + ".manifest.json")
                mf.write_text(json.dumps({"name": name, "size": size,
                                          "sha256": h, "parts": len(parts),
                                          "chunk": BALE_CHUNK}))
                c.send_media(chat_id, "document", str(mf), caption="📋 مانیفست")
        else:
            c = clients["telegram"]
            if size > 49 * 1024 * 1024:
                c.send_message(chat_id, f"📦 {name} بزرگه؛ از بله با /files بگیرش "
                               "(تکه‌تکه میاد).")
                return "📦 از بله بگیرش"
            c.send_document(chat_id, path, caption=caption)
    except Exception as e:
        return f"⚠️ ارسال نشد: {e}"
    return f"✅ {name} فرستاده شد"

def handle_callback(platform, user_id, data, cfg=None, chat_id=None, clients=None):
    """files:get:<id> | files:list -> (text_or_None, markup, toast) or None.
    Owner only; caller ensures private chat."""
    if not (data or "").startswith("files:"):
        return None
    import features as _F
    if not _F.is_owner(platform, user_id, cfg):
        return None, None, "⛔ فقط حسین"
    if data == "files:list":
        text, markup = list_view()
        return text, markup, None
    if data.startswith("files:get:"):
        toast = resend(platform, chat_id, data.split(":", 2)[2], clients=clients)
        return None, None, toast
    return None
