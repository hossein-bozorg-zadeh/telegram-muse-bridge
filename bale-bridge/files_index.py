#!/usr/bin/env python3
"""Download/file index for Hossein: everything the bot downloaded from a
link or received as owner-private media (Telegram<->Bale) is stored under
state/downloads/ and indexed in state/downloads.jsonl, so /files can list
it and re-send any item to the requesting platform with a button tap.
Once a file has been sent on to Telegram/Bale the server copy is deleted
(Hossein 2027-01-01: don't waste server space); only the index/log
metadata (name, size, sha256, source, code) is kept."""
from __future__ import annotations
import hashlib, json, os, shutil, time, uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
INDEX = STATE / "downloads.jsonl"
LOG = STATE / "file_log.jsonl"
CODES = STATE / "file_codes.json"
STORE = STATE / "downloads"
BALE_CHUNK = 15 * 1024 * 1024

def _append(obj):
    STATE.mkdir(parents=True, exist_ok=True)
    with open(INDEX, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        f.flush(); os.fsync(f.fileno())

def _on_disk(r):
    return bool(r.get("path")) and Path(r["path"]).exists()

def entries():
    """Latest row per id, newest first. Done rows stay listed as
    metadata after the server copy is deleted (deleted=True); rows
    whose file vanished without that marker (stale/test) are hidden."""
    by_id = {}
    if INDEX.exists():
        for line in INDEX.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line); by_id[r["id"]] = r
            except Exception:
                pass
    out = [r for r in by_id.values()
           if r.get("status") != "done" or _on_disk(r) or r.get("deleted")]
    return sorted(out, key=lambda r: r.get("ts", 0), reverse=True)

def delete_stored(row, reason="sent"):
    """Delete the server copy (file + any .partNNN chunks) after it was
    sent to Telegram/Bale; keep index/log metadata only. Only files
    inside the store are touched. -> bytes freed."""
    if isinstance(row, str):
        row = get(row)
    if not row or row.get("deleted"):
        return 0
    row = get(row["id"]) or row  # latest row (refs may have been added)
    freed = 0
    path = Path(row["path"]) if row.get("path") else None
    if path:
        try:
            inside = path.resolve().parent == STORE.resolve()
        except Exception:
            inside = False
        if inside:
            for cand in [path, *sorted(path.parent.glob(path.name + ".part*"))]:
                try:
                    freed += cand.stat().st_size
                    cand.unlink()
                except OSError:
                    pass
    gone = dict(row, path=None, deleted=True, deleted_ts=time.time(),
                delete_reason=reason)
    _append(gone)
    log_event("deleted_after_send", name=row.get("name"),
              size=row.get("size"), sha256=row.get("sha256"),
              source=row.get("source"), note=f"{reason}; freed {freed}B")
    return freed

def get(fid):
    for r in entries():
        if r["id"] == fid:
            return r
    return None

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def log_event(event, name=None, size=None, sha256=None, source=None,
              dup_of=None, note=None):
    """Append to state/file_log.jsonl (the bot file log Hossein asked
    for: every duplicate is logged, never re-downloaded)."""
    STATE.mkdir(parents=True, exist_ok=True)
    row = {"ts": time.time(), "event": event, "name": name, "size": size,
           "sha256": sha256, "source": source, "dup_of": dup_of,
           "note": note}
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
        f.flush(); os.fsync(f.fileno())
    return row

def find_duplicate(name=None, size=None, sha256=None, url=None):
    """Existing done row with same sha256, else same name+size, else
    same download url. -> row or None."""
    for r in entries():
        if r.get("status") != "done":
            continue
        if sha256 and r.get("sha256") == sha256:
            return r
        if url and r.get("url") == url:
            return r
        if sha256 and r.get("sha256") and r["sha256"] != sha256:
            continue  # same name+size but different content: not a dup
        if name and size and r.get("name") == Path(name).name \
                and int(r.get("size") or 0) == int(size):
            return r
    return None

def check_incoming(name, size, source="bale"):
    """Pre-download dedupe by name+size. Logs + returns existing row
    when duplicate (caller must NOT download again), else None."""
    if not name or not size:
        return None
    dup = find_duplicate(name=name, size=size)
    if dup:
        log_event("duplicate_skipped", name=name, size=int(size),
                  sha256=dup.get("sha256"), source=source,
                  dup_of=dup["id"], note="name+size match, not downloaded")
    return dup

def duplicate_text(row):
    when = time.strftime("%m-%d %H:%M", time.localtime(row.get("ts", 0)))
    return (f"♻️ تکراریه حسین 📦\n{row['name']} ({_fmt_size(row.get('size'))}) "
            f"قبلاً دانلود شده ({when})؛ دوباره دانلودش نکردم و توی لاگ ثبت شد.\n"
            "توی /files هست؛ بعد از ارسال کپی سرور پاک می‌شه و فقط "
            "مشخصاتش توی لاگ می‌مونه.")

def record(path, name=None, size=None, source="download", url=None,
           kind="document", status="done", fid=None, sha256=None):
    p = Path(path) if path else None
    if sha256 is None and status == "done" and p and p.exists() and p.is_file():
        try: sha256 = sha256_file(p)
        except Exception: sha256 = None
    row = {"id": fid or uuid.uuid4().hex[:10],
           "name": name or (p.name if p else "file"),
           "path": str(p) if p else None,
           "size": size if size is not None else (p.stat().st_size if p and p.exists() else 0),
           "sha256": sha256,
           "source": source, "url": url, "kind": kind,
           "status": status, "ts": time.time()}
    _append(row)
    return row

def store_file(src_path, name=None, source="private", kind="document"):
    """Move/copy a received file into the store and index it."""
    STORE.mkdir(parents=True, exist_ok=True)
    src = Path(src_path)
    clean = Path(name or src.name).name or "file"
    digest = sha256_file(src)
    dup = find_duplicate(name=clean, size=src.stat().st_size, sha256=digest)
    if dup:  # same content already stored: log, keep one copy only
        log_event("duplicate_skipped", name=clean,
                  size=src.stat().st_size, sha256=digest, source=source,
                  dup_of=dup["id"], note="sha256 match, not stored again")
        return dict(dup, duplicate=True)
    dest = STORE / f"{uuid.uuid4().hex[:8]}-{clean}"
    shutil.copy2(src, dest)
    return record(dest, name=clean, source=source, kind=kind, sha256=digest)

def _fmt_size(n):
    n = n or 0
    if n >= 1048576: return f"{n/1048576:.1f}MB"
    if n >= 1024: return f"{n/1024:.0f}KB"
    return f"{n}B"

SRC_LABEL = {"download": "🔗 لینک", "telegram": "✈️ تلگرام",
             "bale": "💬 بله", "private": "📎 خصوصی"}

def _load_codes():
    try: return json.loads(CODES.read_text())
    except Exception: return {}

def code_for(fid):
    """Stable 6-digit download code for a file (bot gives it, Mac
    script redeems it). Persisted in state/file_codes.json."""
    codes = _load_codes()
    for code, existing in codes.items():
        if existing == fid:
            return code
    import secrets as _sec
    while True:
        code = f"{_sec.randbelow(900000) + 100000}"
        if code not in codes:
            break
    codes[code] = fid
    STATE.mkdir(parents=True, exist_ok=True)
    CODES.write_text(json.dumps(codes)); CODES.chmod(0o600)
    return code

def resolve_code(code):
    fid = _load_codes().get(str(code).strip())
    return get(fid) if fid else None

def list_view(limit=15):
    rows = entries()[:limit]
    if not rows:
        return ("📋 هنوز فایلی نیست حسین.\n"
                "فایل بفرست (تلگرام↔بله خودکار میاد) یا /download <لینک>", None)
    lines = ["📋 فایل‌های دانلود/دریافت‌شده — دکمه‌ش رو بزن، یا کد 🔑 رو توی اسکریپت مک وارد کن:"]
    kb = []
    for i, r in enumerate(rows, 1):
        when = time.strftime("%m-%d %H:%M", time.localtime(r.get("ts", 0)))
        gone = r.get("deleted") or (r.get("status") == "done"
                                    and not _on_disk(r))
        st = "" if r.get("status") == "done" else f" [{r.get('status')}]"
        if gone:
            st += " 🗑 از سرور پاک شد"
        code = (f" 🔑{code_for(r['id'])}"
                if r.get("status") == "done" else "")
        lines.append(f"{i}. {r['name']} ({_fmt_size(r.get('size'))}) "
                     f"{SRC_LABEL.get(r.get('source'), r.get('source'))} {when}{st}{code}")
        if r.get("status") == "done" and (not gone or r.get("refs")):
            label = "♻️ دانلود دوباره" if gone else "⬇️"
            kb.append([{"text": f"{label} {i}. {r['name'][:40]}",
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

def send_telegram_document(client, chat_id, path, name=None,
                           caption=None, **kw):
    """Send a stored file via Telegram. Stored paths live under
    state/, which the Telegram client refuses to attach (2027-01-01:
    archive-channel copy silently failed for exactly this), so copy
    to a named temp file outside state/ first, like the Mac forward."""
    import tempfile
    path = Path(path)
    tmp_root = ROOT.parent / "tmp-macsend"
    tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="tgsend-", dir=tmp_root) as td:
        named = Path(td) / Path(name or path.name).name
        shutil.copy2(path, named)
        return client.send_document(chat_id, named, caption=caption, **kw)

def bale_file_chat(chat_id, cfg=None):
    """Where a Bale *file* goes: Hossein's archive group when the
    request came from his private chat (2027-01-01: uploaded files
    landed in private instead of the archive). Private gets only a
    text notice; the Mac receiver still learns the file_id via the
    mailbox. No archive configured -> the chat itself."""
    cfg = cfg if cfg is not None else _config()
    archive = cfg.get("archive_bale_chat_id")
    if archive and chat_id in (cfg.get("owner_ids") or []):
        return archive
    return chat_id

def resend(platform, chat_id, fid, clients=None):
    """Send indexed file to chat_id on platform. Bale files for the
    owner private go to the archive group only (notice stays
    private). -> toast text."""
    r = get(fid)
    if not r or r.get("status") != "done":
        return "⚠️ این فایل دیگه روی سرور نیست."
    if not _on_disk(r):
        if not r.get("refs"):
            return "⚠️ این فایل دیگه روی سرور نیست و رفرنسی هم نداره."
        try:
            r = refetch(fid, clients=clients)
        except Exception as e:
            return f"⚠️ {e}"
    clients = clients or _clients()
    path, name, size = r["path"], r["name"], r.get("size") or 0
    caption = f"📎 {name} ({_fmt_size(size)})"
    try:
        if platform == "bale":
            # Always encrypted in transit; Mac receiver decrypts.
            # File itself -> archive group only, never owner private
            # (private keeps the notice/toast). Mailbox enqueue inside
            # send_encrypted_bale still lets the Mac receiver find it.
            import file_crypto as _FC
            target = bale_file_chat(chat_id)
            recs = []
            n = _FC.send_encrypted_bale(clients["bale"], target, path,
                                        name=name, source=r.get("source") or "bale",
                                        out_records=recs)
            if n:
                add_refs(fid, refs_from_records(
                    "bale", target, recs, encrypted=True,
                    archive=(target == archive_chats().get("bale"))))
            if not n:
                return ("🔐 کلید رمز مک ثبت نشده؛ یک بار pishi-bale.sh "
                        "receive رو روی مک اجرا کن، بعد دوباره /files بزن.")
        else:
            c = clients["telegram"]
            if size > 49 * 1024 * 1024:
                c.send_message(chat_id, f"📦 {name} بزرگه؛ از بله با /files بگیرش "
                               "(تکه‌تکه میاد).")
                return "📦 از بله بگیرش"
            msg = send_telegram_document(c, chat_id, path, name=name,
                                         caption=caption)
            add_refs(fid, [ref_from_message("telegram", chat_id, msg)])
    except Exception as e:
        return f"⚠️ ارسال نشد: {e}"
    # Archive copy to private channels (if configured), then drop the
    # server copy; refs + metadata stay in the log for /get later.
    try: archive_copy(get(fid) or r, clients=clients)
    except Exception: pass
    try: delete_stored(get(fid) or r, reason=f"resent to {platform}")
    except Exception: pass
    where = (" توی گروه آرشیو بله سیو شد 📦"
             if platform == "bale" and bale_file_chat(chat_id) != chat_id
             else " فرستاده شد")
    return f"✅ {name}{where} و از سرور پاک شد 🗑"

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

# ---- message refs + private archive (Bale group / TG channel) ----
# Hossein 2027-01-01: server copy is deleted after sending, but the log
# keeps Telegram/Bale message refs (chat_id + message_id + file_id) so
# the file can be downloaded again later with one command (/get <code>).
# A private archive on each platform (config archive_bale_chat_id /
# archive_telegram_chat_id in local.json) also gets a copy of every
# file before the server copy is deleted. Bale: a private GROUP named
# «آرشیو پیشی» auto-detected on bot entry (bot can't join Bale
# channels); Telegram: private channel. No archive -> private-chat
# message refs only, /get still works from those.
CONFIG = ROOT / "local.json"

def _config():
    try: return json.loads(CONFIG.read_text())
    except Exception: return {}

def archive_chats(cfg=None):
    cfg = cfg if cfg is not None else _config()
    return {"bale": cfg.get("archive_bale_chat_id"),
            "telegram": cfg.get("archive_telegram_chat_id")}

def ref_from_message(platform, chat_id, msg, encrypted=False, archive=False):
    """Bot API message dict -> ref dict (or None)."""
    if not isinstance(msg, dict):
        # Send succeeded but API returned no message body: still log
        # the chat ref (no file_id to re-download from).
        return {"platform": platform, "chat_id": chat_id,
                "message_id": None, "file_id": None,
                "encrypted": bool(encrypted), "archive": bool(archive),
                "caption": "", "ts": time.time()}
    doc = msg.get("document") or {}
    if not doc.get("file_id"):
        for kind in ("photo", "video", "audio", "voice", "animation"):
            v = msg.get(kind)
            if isinstance(v, list) and v:
                doc = v[-1]; break
            if isinstance(v, dict) and v.get("file_id"):
                doc = v; break
    if not doc.get("file_id") and not msg.get("message_id"):
        return None
    return {"platform": platform, "chat_id": chat_id,
            "message_id": msg.get("message_id"),
            "file_id": doc.get("file_id"),
            "file_unique_id": doc.get("file_unique_id"),
            "encrypted": bool(encrypted), "archive": bool(archive),
            "caption": msg.get("caption") or "", "ts": time.time()}

def refs_from_records(platform, chat_id, records, encrypted=True,
                      archive=False):
    out = []
    for r in records or []:
        if r.get("file_id"):
            out.append({"platform": platform, "chat_id": chat_id,
                        "message_id": r.get("message_id"),
                        "file_id": r["file_id"],
                        "encrypted": bool(encrypted),
                        "archive": bool(archive),
                        "caption": r.get("caption") or "",
                        "outer_name": r.get("outer_name"),
                        "ts": time.time()})
    return out

def add_refs(fid, refs):
    """Merge refs into the index row + log them. -> row or None."""
    refs = [r for r in (refs or []) if r]
    row = get(fid) if fid else None
    if not row or not refs:
        return row
    merged = list(row.get("refs") or [])
    seen = {(r.get("platform"), r.get("chat_id"), r.get("message_id"),
             r.get("file_id")) for r in merged}
    added = []
    for r in refs:
        key = (r.get("platform"), r.get("chat_id"), r.get("message_id"),
               r.get("file_id"))
        if key not in seen:
            merged.append(r); seen.add(key); added.append(r)
    if not added:
        return row
    row = dict(row, refs=merged)
    _append(row)
    for r in added:
        log_event("ref_saved", name=row.get("name"), size=row.get("size"),
                  sha256=row.get("sha256"), source=r.get("platform"),
                  note=json.dumps({k: r.get(k) for k in
                                   ("platform", "chat_id", "message_id",
                                    "file_id", "encrypted", "archive")},
                                  ensure_ascii=False))
    return row

def archive_copy(row, clients=None, cfg=None):
    """Copy the stored file to Hossein's private archive (Bale group /
    Telegram channel) on
    each platform that is configured, saving refs. Bale copy stays
    encrypted in transit; Telegram copy is plain (his private channel,
    <=49MB bot limit). -> {platform: status}"""
    if isinstance(row, str):
        row = get(row)
    chats = archive_chats(cfg)
    out = {}
    if not row:
        return out
    restored = False
    if not _on_disk(row):
        # Server copy already deleted but an archive is missing:
        # pull it back from saved refs, archive, delete again.
        have0 = {r.get("platform") for r in row.get("refs") or []
                 if r.get("archive")}
        if all(not c or p in have0 for p, c in chats.items()):
            return {p: ("already" if c else "not-configured")
                    for p, c in chats.items()}
        try:
            row = refetch(row["id"], clients=clients)
            restored = True
        except Exception as e:
            return {p: f"failed: {e}" for p, c in chats.items() if c}
    have = {(r.get("platform")) for r in row.get("refs") or []
            if r.get("archive")}
    clients = clients or {}
    for platform, chat_id in chats.items():
        if not chat_id:
            out[platform] = "not-configured"; continue
        if platform in have:
            out[platform] = "already"; continue
        try:
            client = clients.get(platform) or _clients()[platform]
            if platform == "bale":
                import file_crypto as _FC
                recs = []
                n = _FC.send_encrypted_bale(
                    client, chat_id, row["path"], name=row["name"],
                    source=row.get("source") or "bale", out_records=recs)
                if not n:
                    out[platform] = "no-mac-key"; continue
                add_refs(row["id"], refs_from_records(
                    "bale", chat_id, recs, encrypted=True, archive=True))
            else:
                if (row.get("size") or 0) > 49 * 1024 * 1024:
                    out[platform] = "too-large"; continue
                msg = send_telegram_document(
                    client, chat_id, row["path"], name=row["name"],
                    caption=f"📎 {row['name']} ({_fmt_size(row.get('size'))})")
                add_refs(row["id"], [ref_from_message(
                    "telegram", chat_id, msg, archive=True)])
            out[platform] = "archived"
        except Exception as e:
            out[platform] = f"failed: {e}"
            log_event("archive_failed", name=row.get("name"),
                      source=platform, note=str(e)[:200])
    if restored:
        try: delete_stored(row["id"], reason="archived after refetch")
        except Exception: pass
    return out

def _restore_from_ref(row, ref, clients):
    """Download the file back from a saved Telegram/Bale ref into the
    store. -> Path or raises."""
    STORE.mkdir(parents=True, exist_ok=True)
    platform = ref.get("platform")
    client = clients.get(platform) or _clients()[platform]
    if platform == "bale":
        path = client.download_media(ref["file_id"],
                                     ref.get("outer_name") or row["name"])
        import file_crypto as _FC
        if _FC.is_encrypted(path):
            dest, _meta = _FC.decrypt_received(
                path, ref.get("caption") or "", STORE)
            Path(path).unlink(missing_ok=True)
            path = str(dest)
    else:
        if (row.get("size") or 0) > 20 * 1024 * 1024:
            raise ValueError("فایل بالای ۲۰MB از تلگرام با بات دانلود "
                             "نمی‌شه؛ از بله /get بزن")
        dest = STORE / f"{uuid.uuid4().hex[:8]}-{Path(row['name']).name}"
        client.download_file(dest, file_id=ref["file_id"],
                             max_bytes=20 * 1024 * 1024)
        path = str(dest)
    # Move into store under a stable unique name if needed.
    p = Path(path)
    if p.parent.resolve() != STORE.resolve():
        dest = STORE / f"{uuid.uuid4().hex[:8]}-{Path(row['name']).name}"
        shutil.copy2(p, dest); p.unlink(missing_ok=True); p = dest
    return p

def refetch(fid, clients=None):
    """Re-download a deleted-from-server file from its saved refs
    (archive refs first, then any Bale, then Telegram). Restores the
    server copy and clears the deleted flag. -> row or raises."""
    row = get(fid)
    if not row:
        raise ValueError("فایل پیدا نشد")
    if _on_disk(row):
        return row
    refs = [r for r in row.get("refs") or [] if r.get("file_id")]
    if not refs:
        raise ValueError("رفرنسی برای دانلود دوباره نیست؛ فایل رو "
                         "دوباره بفرست")
    # Chunked encrypted Bale files: refs are parts+manifest; the Mac
    # receiver reassembles those, the server restores single-file refs.
    single = [r for r in refs if not r.get("encrypted")
              or "part" not in (r.get("outer_name") or "")]
    order = sorted(single or refs,
                   key=lambda r: (0 if r.get("archive") else 1,
                                  0 if r.get("platform") == "bale" else 1))
    clients = clients or {}
    errors = []
    # Chunked encrypted Bale archive: parts + manifest refs sharing a
    # caption group -> download all, reassemble, decrypt.
    try:
        import file_crypto as _FC
        key = _FC.load_key()
        groups = {}
        for r in refs:
            if r.get("platform") != "bale" or not r.get("encrypted"):
                continue
            m = _FC.parse_caption(r.get("caption") or "", key) or {}
            if m.get("kind") in ("part", "manifest") and m.get("group"):
                groups.setdefault(m["group"], []).append((m, r))
        for group, items in groups.items():
            manifest = [r for m, r in items if m.get("kind") == "manifest"]
            parts = sorted((m.get("part"), r) for m, r in items
                           if m.get("kind") == "part")
            total = int((items[0][0].get("parts") or 0))
            if not manifest or not total or len(parts) != total:
                continue
            client = clients.get("bale") or _clients()["bale"]
            STORE.mkdir(parents=True, exist_ok=True)
            enc = STORE / f"{uuid.uuid4().hex[:8]}-full.penc"
            try:
                with open(enc, "wb") as out:
                    for _i, r in parts:
                        p = client.download_media(
                            r["file_id"], r.get("outer_name") or "part.penc")
                        out.write(Path(p).read_bytes())
                        Path(p).unlink(missing_ok=True)
                plain, _meta = _FC.decrypt_received(
                    enc, manifest[0].get("caption") or "", STORE)
                if row.get("sha256") and sha256_file(plain) != row["sha256"]:
                    Path(plain).unlink(missing_ok=True)
                    raise ValueError("sha256 mismatch")
                dest = STORE / f"{uuid.uuid4().hex[:8]}-{Path(row['name']).name}"
                shutil.copy2(plain, dest); Path(plain).unlink(missing_ok=True)
                restored = dict(row, path=str(dest), deleted=False,
                                deleted_ts=None, ts=time.time())
                _append(restored)
                log_event("redownloaded", name=row.get("name"),
                          size=row.get("size"), sha256=row.get("sha256"),
                          source="bale", note="chunked archive reassembly")
                return restored
            finally:
                enc.unlink(missing_ok=True)
    except Exception as e:
        errors.append(f"bale-chunked: {e}")
    for ref in order:
        try:
            p = _restore_from_ref(row, ref, clients)
            if row.get("sha256") and sha256_file(p) != row["sha256"]:
                p.unlink(missing_ok=True)
                raise ValueError("sha256 mismatch")
            restored = dict(row, path=str(p), deleted=False,
                            deleted_ts=None, ts=time.time())
            _append(restored)
            log_event("redownloaded", name=row.get("name"),
                      size=row.get("size"), sha256=row.get("sha256"),
                      source=ref.get("platform"),
                      note=f"chat {ref.get('chat_id')} "
                           f"msg {ref.get('message_id')}")
            return restored
        except Exception as e:
            errors.append(f"{ref.get('platform')}: {e}")
    raise ValueError("دانلود دوباره نشد: " + "; ".join(errors))

def get_by_code_or_number(arg):
    """Resolve /get argument: 6-digit code, /files number, or name."""
    arg = (arg or "").strip()
    rows = [r for r in entries() if r.get("status") == "done"]
    if arg.isdigit() and len(arg) == 6:
        row = resolve_code(arg)
        if row: return row
    if arg.isdigit() and 1 <= int(arg) <= len(rows):
        return rows[int(arg) - 1]
    for r in rows:
        if arg and arg.lower() in (r.get("name") or "").lower():
            return r
    return None

def get_and_send(platform, chat_id, arg, clients=None):
    """One command later download: /get <code|number|name> in Telegram
    or Bale -> re-download from saved ref if needed, send here, then
    delete the server copy again. -> reply text."""
    row = get_by_code_or_number(arg)
    if not row:
        return ("⚠️ پیدا نشد حسین. /files رو ببین و /get <کد یا شماره> "
                "بزن.")
    try:
        if not _on_disk(row):
            row = refetch(row["id"], clients=clients)
    except Exception as e:
        return f"⚠️ {e}"
    return resend(platform, chat_id, row["id"], clients=clients)
