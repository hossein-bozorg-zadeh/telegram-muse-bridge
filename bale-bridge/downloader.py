#!/usr/bin/env python3
"""Owner /download <url>: server downloads, sends via Bale (+Telegram).

For the owner's Mac on Bale-only internet: file lands in Bale private,
bale-receive.sh on the Mac pulls it to ~/Downloads/pishi.
Cap 45MB (bot send limits); larger files are refused with a note.
SSRF guard: http/https only, no private/loopback/link-local hosts."""
import hashlib, ipaddress, json, socket, threading, urllib.request, urllib.parse
from pathlib import Path

MAX_BYTES = 500 * 1024 * 1024
CHUNK = 15 * 1024 * 1024  # Bale part size; receiver reassembles
DL_DIR = Path(__file__).parent / "state" / "downloads"

def _safe_url(url):
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("فقط لینک http/https")
    for info in socket.getaddrinfo(u.hostname, None):
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise ValueError("آدرس داخلی مجاز نیست")
    return u

def fetch(url, dest_dir=None):
    u = _safe_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "PishiDownloader/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        final = r.geturl()
        _safe_url(final)
        name = Path(urllib.parse.urlparse(final).path).name or "download.bin"
        name = "".join(c for c in name if c.isalnum() or c in "._-") or "download.bin"
        length = int(r.headers.get("Content-Length") or 0)
        if length > MAX_BYTES:
            raise ValueError(f"فایل {length//1048576}MB است؛ سقف دانلود ۵۰۰MB")
        d = Path(dest_dir or DL_DIR); d.mkdir(parents=True, exist_ok=True)
        dest = d / name; total = 0
        with open(dest, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk: break
                total += len(chunk)
                if total > MAX_BYTES:
                    f.close(); dest.unlink(missing_ok=True)
                    raise ValueError("فایل از ۵۰۰MB بزرگ‌تر است")
                f.write(chunk)
    return dest, total

def _clients():
    import sys
    sys.path.insert(0, str(Path.home()/"workspace/custom-connectors/custom.bale-bot/bin"))
    from bale import BaleClient
    import importlib.util
    p = Path.home()/"workspace/custom-connectors/custom.telegram-bot/bin/tg.py"
    spec = importlib.util.spec_from_file_location("tg_dl", p)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return BaleClient(), mod.TelegramClient()

def run_download(url, cfg, bale=None, tg=None):
    """Download + send to Bale private and Telegram private. Returns text."""
    bale_chat = (cfg.get("owner_ids") or [333333333])[0]
    tg_chat = cfg.get("telegram_owner_chat_id", 111111111)
    if bale is None or tg is None:
        bale, tg = _clients()
    fid = None
    try:
        import files_index as _FI
        fid = _FI.record(None, name=url.rsplit('/',1)[-1] or 'download',
                         source='download', url=url, status='downloading')['id']
    except Exception: pass
    try:
        dest, total = fetch(url)
    except Exception as e:
        try:
            import files_index as _FI
            _FI.record(None, name=url, source='download', url=url,
                       status='failed', fid=fid)
        except Exception: pass
        msg = f"❌ دانلود نشد: {e}"
        try: bale.send_message(bale_chat, msg)
        except Exception: pass
        return msg
    try:
        import files_index as _FI
        _FI.record(dest, name=dest.name, size=total, source='download',
                   url=url, fid=fid)
    except Exception: pass
    caption = f"📎 {dest.name} ({total/1048576:.1f}MB)\n{url}\n📋 لیست: /files"
    sent = []
    if total <= CHUNK:
        try:
            bale.send_media(bale_chat, "document", str(dest), caption=caption); sent.append("بله")
        except Exception as e:
            sent.append(f"بله نشد: {e}")
        try:
            tg.send_document(tg_chat, str(dest), caption=caption); sent.append("تلگرام")
        except Exception:
            pass
    else:
        # Large: 15MB parts + manifest (sha256) via Bale; Mac receiver
        # reassembles, verifies, deletes parts. TG gets a note only.
        parts, h = split_file(dest)
        try:
            bale.send_message(bale_chat, f"📦 {dest.name} ({total/1048576:.0f}MB) در {len(parts)} تکه میاد؛ bale-receive.sh روی مک سرهمش می‌کنه.")
            for i, part in enumerate(parts, 1):
                bale.send_media(bale_chat, "document", str(part),
                                caption=f"🧩 {dest.name} تکه {i}/{len(parts)}")
            manifest = {"name": dest.name, "size": total, "sha256": h,
                        "parts": len(parts), "chunk": CHUNK}
            mf = dest.with_name(dest.name + ".manifest.json")
            mf.write_text(json.dumps(manifest))
            bale.send_media(bale_chat, "document", str(mf), caption="📋 مانیفست")
            sent.append(f"بله ({len(parts)} تکه)")
        except Exception as e:
            sent.append(f"بله نشد: {e}")
        try:
            tg.send_message(tg_chat, f"📦 {dest.name} بزرگه؛ تکه‌تکه توی بله فرستادم.")
        except Exception:
            pass
    return f"✅ {dest.name} فرستاده شد: {', '.join(sent)}"

def split_file(dest):
    h = hashlib.sha256(); parts = []
    with open(dest, "rb") as f:
        i = 0
        while True:
            data = f.read(CHUNK)
            if not data: break
            i += 1; h.update(data)
            part = dest.with_name(f"{dest.name}.part{i:03d}")
            part.write_bytes(data); parts.append(part)
    return parts, h.hexdigest()

def start_download(url, cfg):
    threading.Thread(target=run_download, args=(url, cfg), daemon=True).start()
    return "⏳ دارم دانلودش می‌کنم؛ کوچیک باشه مستقیم، بزرگ باشه تکه‌تکه توی بله میاد (سقف ۵۰۰MB)."
