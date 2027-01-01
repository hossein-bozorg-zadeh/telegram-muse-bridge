#!/usr/bin/env python3
"""Mac mailbox over Bale Bot API profile fields.

Root cause this fixes: Bot API getUpdates only returns *incoming*
updates. Messages the bot itself sends (the encrypted .penc files sent
back to Hossein's Bale private) NEVER appear there, and the server
listener consumes the single getUpdates stream anyway. So the Mac
receiver polling getUpdates could never detect returned files, and
/mackey sent via the bot token never reached the listener.

Mailbox transport (Bale only, no server request from the Mac):
- server -> Mac: bot description (512 chars) holds
  "PISHIMAIL1:<base64url(zlib(json item))>", one encrypted-file item
  (file_id + outer name/size + encrypted caption) at a time.
- Mac -> server: bot short description (120 chars) holds
  "PISHIACK:<seq>" after the Mac persisted the item, or
  "PISHIKEY:<base64 mac key>" once for key registration, or a
  chunked "PISHISEND:<i>/<n>:<chunk>" request: the Mac sender first
  asks destination (1 Bale / 2 Telegram / 3 both); it uploads the
  encrypted file to the Bale ARCHIVE GROUP only (never owner
  private; no Telegram token on the Mac), then sends {file_id,
  caption token, dest, chat_id, message_id} through this mailbox.
  The server indexes it with that archive ref (no second archive
  copy), notices Hossein in Bale private, and for Telegram/both
  downloads, decrypts and forwards the plain file to his Telegram
  private. Dest=bale: archive group is the destination.
  Reliable sequential ack (PISHISEND2): each request carries a
  random rid; chunk "PISHISEND2:<rid>:<i>/<n>:<chunk>" is acked by
  setting the short description to "PISHISENDACK:<rid>:<i>" (final
  chunk only after processing; failure -> "PISHISENDNAK:<rid>:<n>").
  Ack-by-clearing lost chunks: a stale empty getMyShortDescription
  read, or another short-description writer (daemon PISHIACK,
  PISHIKEY, PISHICODE) overwriting the chunk, made the Mac see ""
  and race ahead overwriting chunks before the 5s server poll read
  them (part001 notify vanished, manifest warned missing part).
  Now the Mac advances ONLY on its exact rid:i ack and re-sends the
  chunk on empty/other/stale values; the server dedupes by rid
  (done registry re-acks without reprocessing), so resends are
  idempotent. Legacy PISHISEND clear-ack kept for old scripts.
Server listener polls the short description, registers keys, drops
acked items and publishes the next queued item.
"""
from __future__ import annotations
import base64, json, os, threading, time, zlib
from pathlib import Path

from bale_util import load_json, save_json

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
OUTBOX = STATE / "mac_outbox.json"
SEND_STATE = STATE / "mac_send_chunks.json"
SEND_LOG = STATE / "mac_send_log.jsonl"
INCOMING = STATE / "mac_incoming"
_LOCK = threading.Lock()
DESC_LIMIT = 500


def _load():
    d = load_json(OUTBOX, None)
    return d if isinstance(d, dict) else {"seq": 0, "items": []}


def _save(d):
    save_json(OUTBOX, d)


def encode_item(item):
    # Short keys + caption token only: description limit is 512 chars
    # and the encrypted caption/file_id do not compress.
    cap = item.get("caption") or ""
    token = cap.split("PENC1:", 1)[1] if "PENC1:" in cap else ""
    slim = {"f": item.get("file_id"), "o": item.get("outer_name"),
            "s": item.get("outer_size"), "c": token,
            "d": item.get("date"), "q": item.get("seq")}
    raw = json.dumps(slim, ensure_ascii=False, separators=(",", ":")).encode()
    return "PISHIMAIL1:" + base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode()


def decode_item(text):
    if not (text or "").startswith("PISHIMAIL1:"):
        return None
    try:
        raw = zlib.decompress(base64.urlsafe_b64decode(text[11:].encode()))
        d = json.loads(raw.decode())
        if "f" in d:
            return {"file_id": d.get("f"), "outer_name": d.get("o"),
                    "outer_size": d.get("s"),
                    "caption": ("🔐 PENC1:" + d["c"]) if d.get("c") else "",
                    "date": d.get("d"), "seq": d.get("q")}
        return d
    except Exception:
        return None


def publish(client):
    """Put the oldest queued item into the bot description."""
    with _LOCK:
        d = _load()
        if not d["items"]:
            # Idle mailbox carries the registered-key fingerprint so the
            # Mac can self-heal if the server key ever differs.
            try:
                import hashlib
                import file_crypto as _FC
                key = _FC.load_key()
                fp = hashlib.sha256(key).hexdigest()[:16] if key else "none"
                client.call("setMyDescription",
                            {"description": f"PISHIKEYFP:{fp}"})
            except Exception:
                pass
            return 0
        item = d["items"][0]
        payload = encode_item(item)
        if len(payload) > DESC_LIMIT:
            # Caption too long for one description: drop it, Mac falls
            # back to outer name (content still encrypted/decryptable).
            item = dict(item, caption="")
            payload = encode_item(item)
        client.call("setMyDescription", {"description": payload})
        return 1


def enqueue(client, records):
    """records: [{file_id, outer_name, outer_size, caption, date}]"""
    added = 0
    with _LOCK:
        d = _load()
        known = {r.get("file_id") for r in d["items"]}
        for r in records:
            if not r.get("file_id") or r["file_id"] in known:
                continue
            d["seq"] += 1
            d["items"].append(dict(r, seq=d["seq"]))
            added += 1
        _save(d)
    if added:
        try:
            publish(client)
        except Exception:
            pass
    return added


def encode_send_chunks(payload, rid=None):
    """Mac sender request -> short-description chunks (<=120 chars),
    each tagged with the request id for explicit sequential ack.
    Mirrored in pishi-bale.sh mailbox_notify()."""
    import secrets
    rid = rid or secrets.token_hex(4)
    raw = json.dumps(payload, ensure_ascii=False,
                     separators=(",", ":")).encode()
    blob = base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode()
    parts = [blob[i:i + 80] for i in range(0, len(blob), 80)] or [""]
    return [f"PISHISEND2:{rid}:{i}/{len(parts)}:{p}"
            for i, p in enumerate(parts, 1)]


def _ack_value(rid, idx, nak=False):
    return f"PISHISEND{'NAK' if nak else 'ACK'}:{rid}:{idx}"


def _set_short(client, value):
    try:
        client.call("setMyShortDescription",
                    {"short_description": value})
        return True
    except Exception:
        return False


def _clear_short_if(client, expected):
    """Clear only if the value is still what we read, so a delayed
    clear cannot wipe a send chunk the Mac just (re)set."""
    try:
        cur = (client.call("getMyShortDescription", {}) or {}).get(
            "short_description") or ""
        if cur.strip() == expected:
            client.call("setMyShortDescription",
                        {"short_description": ""})
    except Exception:
        pass


def _log_send(payload, action):
    """Persist every Mac send request BEFORE processing, so a lost /
    failed part can be re-downloaded from its Bale file_id later
    instead of vanishing when the short description is cleared."""
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with open(SEND_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(
                {"ts": time.time(), "action": action,
                 "f": payload.get("f"), "c": payload.get("c"),
                 "d": payload.get("d"), "h": payload.get("h"),
                 "m": payload.get("m")}, ensure_ascii=False) + "\n")
        os.chmod(SEND_LOG, 0o600)
    except Exception:
        pass


def _download_retry(client, file_id, name):
    last = None
    for _ in range(3):
        try:
            return client.download_media(file_id, name)
        except Exception as e:  # transient Bale/network failure
            last = e
            time.sleep(2)
    raise last


def _tg_client():
    # Root-cause guard for the repeating "big.pdf ❌" spam: a test
    # that redirected STATE to a temp dir but forgot to fake the
    # Telegram client sent a real progress/final message to Hossein
    # on EVERY suite run (fresh temp dedupe state each time, so the
    # final-message dedupe could never match). Redirected STATE
    # means test/staging: never construct the real client there.
    if Path(STATE).resolve() != (ROOT / "state").resolve():
        raise RuntimeError("real Telegram client refused: STATE "
                           "redirected (test/staging); inject tg_client")
    import importlib.util
    p = (Path.home() / "workspace/custom-connectors"
         / "custom.telegram-bot/bin/tg.py")
    spec = importlib.util.spec_from_file_location("tg_macsend", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.TelegramClient()


def _owner_ids():
    try:
        cfg = json.loads((ROOT / "local.json").read_text())
    except Exception:
        cfg = {}
    return (cfg.get("owner_ids", [333333333])[0],
            cfg.get("telegram_owner_chat_id", 111111111))





class _TgProgress:
    """Telegram-private notification + upload progress for a Mac send.

    One message per file (persisted across part requests): sent when
    the sender file first reaches the server, edited through
    receive/decrypt/upload stages with a % bar + ETA, and finally
    edited to ✅ ارسال شد / ❌. Upload % is real: tg.py streams the
    multipart body and reports bytes handed to http.client.
    """
    def __init__(self, tg, chat, key, name, size):
        self.tg, self.chat, self.key = tg, chat, key
        self.name, self.size = name or "file", int(size or 0)
        self.mid, self.pct, self.started, self._last_edit = None, -1, time.time(), 0
        self.final = None  # (ok, note) once a final edit was sent
        try:
            d = json.loads((STATE / 'mac_tg_progress.json').read_text())
            rec = d.get(key) or {}
            if time.time() - rec.get("ts", 0) < 6 * 3600:
                self.mid, self.started = rec.get("mid"), rec.get("ts", self.started)
                if rec.get("final") is not None:
                    self.final = (bool(rec["final"]), rec.get("note") or "")
                    self.pct = rec.get("pct", self.pct)
        except Exception:
            pass

    def _save(self, clear=False):
        try:
            try:
                d = json.loads((STATE / 'mac_tg_progress.json').read_text())
            except Exception:
                d = {}
            # Prune stale records so the dedupe file stays small.
            now = time.time()
            d = {k: v for k, v in d.items()
                 if now - (v or {}).get("ts", 0) < 24 * 3600}
            if clear:
                d.pop(self.key, None)
            else:
                rec = {"mid": self.mid, "ts": self.started,
                       "pct": max(self.pct, 0)}
                if self.final is not None:
                    rec["final"], rec["note"] = self.final
                d[self.key] = rec
            STATE.mkdir(parents=True, exist_ok=True)
            (STATE / 'mac_tg_progress.json').write_text(json.dumps(d))
            (STATE / 'mac_tg_progress.json').chmod(0o600)
        except Exception:
            pass

    def _text(self, pct, stage):
        from large_files import bar, fmt_size
        elapsed = max(0, int(time.time() - self.started))
        eta = ""
        if 0 < pct < 100 and elapsed >= 3:
            remain = int(elapsed * (100 - pct) / pct)
            eta = f" · حدود {remain} ثانیه مونده" if remain < 120 else                 f" · حدود {remain // 60} دقیقه مونده"
        return (f"📥 فایل از مک رسید حسین 💻\n{self.name} ({fmt_size(self.size)})\n"
                f"{stage}\n[{bar(pct)}] {pct}% · {elapsed} ثانیه گذشته{eta}")

    def update(self, pct, stage, force=False):
        pct = max(0, min(100, int(pct)))
        if self.final is not None and pct <= self.pct:
            return  # replay of an already-final upload: no re-edit
        if pct < self.pct:
            pct = self.pct
        now = time.time()
        if not force and self.mid and pct == self.pct:
            return
        if not force and self.mid and now - self._last_edit < 3 and pct < 100:
            return
        self.pct, self._last_edit = pct, now
        text = self._text(pct, stage)
        try:
            from large_files import edit_msg, _msg_id
            if self.mid:
                # Edit the one progress message; a failed edit must
                # never spawn a duplicate (repeated big.pdf ❌ msgs
                # came from finish()->clear + resend each retry).
                if edit_msg(self.tg, self.chat, self.mid, text):
                    self.final = None
                    self._save()
                return
            res = self.tg.send_message(self.chat, text)
            self.mid = _msg_id(res) or self.mid
            self._save()
        except Exception:
            pass

    def upload_callback(self, lo=55, hi=100):
        def cb(current, total):
            if total:
                self.update(lo + (hi - lo) * current / total,
                            "⬆️ در حال آپلود به تلگرام…")
        return cb

    def finish(self, ok, note=""):
        # Idempotent final: same outcome+note for this upload is
        # sent once; retries/recovery replays edit the same
        # message instead of posting another ❌/✅ copy.
        if self.final == (bool(ok), note) and self.mid:
            return
        from large_files import bar, fmt_size, edit_msg
        head = "✅ ارسال شد حسین 📦" if ok else "❌ ارسال نشد حسین"
        text = (f"{head}\n{self.name} ({fmt_size(self.size)})\n"
                f"[{bar(100 if ok else max(self.pct, 0))}] "
                f"{100 if ok else max(self.pct, 0)}%"
                + (f"\n{note}" if note else ""))
        try:
            if self.mid:
                edit_msg(self.tg, self.chat, self.mid, text)
            else:
                from large_files import _msg_id
                self.mid = _msg_id(self.tg.send_message(self.chat, text))
        except Exception:
            pass
        self.final = (bool(ok), note)
        self._save()


def _forward_to_telegram(client, row, tg_client=None, prog=None):
    """Send stored plain file to Telegram private under its original
    name (store path has a uuid prefix)."""
    import shutil, tempfile
    if not row.get("path") or not Path(row["path"]).exists():
        # Already forwarded once and deleted from the server; the
        # duplicate is logged, never downloaded/forwarded again.
        return "♻️ قبلاً به تلگرام فرستاده و از سرور پاک شده"
    _bale_owner, tg_chat = _owner_ids()
    tg = tg_client or _tg_client()
    size = row.get("size") or 0
    if size > 49 * 1024 * 1024:
        tg.send_message(tg_chat, f"📦 {row['name']} بزرگه؛ از بله با "
                                 "/files بگیرش (تکه‌تکه میاد).")
        return "📦 از بله بگیرش"
    _tmp_root = ROOT.parent / "tmp-macsend"
    _tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="macsend-", dir=_tmp_root) as td:
        named = Path(td) / Path(row["name"]).name
        shutil.copy2(row["path"], named)
        kw = {}
        if prog is not None:
            kw["progress_callback"] = prog.upload_callback()
        try:
            msg = tg.send_document(tg_chat, named,
                                   caption=f"📎 {row['name']} (از مک 💻)", **kw)
        except TypeError:  # older/fake client without progress support
            msg = tg.send_document(tg_chat, named,
                                   caption=f"📎 {row['name']} (از مک 💻)")
        try:
            import files_index as _FI
            _FI.add_refs(row["id"], [_FI.ref_from_message(
                "telegram", tg_chat, msg)])
        except Exception:
            pass
    # Forwarded to Telegram: delete the server copy, keep metadata.
    try:
        import files_index as _FI
        try:
            _FI.archive_copy(row["id"],
                             clients={"bale": client, "telegram": tg})
        except Exception:
            pass
        _FI.delete_stored(row["id"], reason="forwarded to telegram")
    except Exception:
        pass
    return f"✅ {row['name']} فرستاده شد و از سرور پاک شد 🗑"


def _payload_ref(payload, caption):
    """Ref for the encrypted copy the Mac uploaded. Archive=True only
    when it landed in the configured archive group (new script);
    old-script private uploads stay plain refs."""
    import files_index as _FI
    chat = payload.get("h")
    return {"platform": "bale", "chat_id": chat,
            "message_id": payload.get("m"), "file_id": payload.get("f"),
            "encrypted": True,
            "archive": bool(chat) and chat == _FI.archive_chats().get("bale"),
            "caption": caption, "ts": time.time()}


def _finalize_mac_row(client, row, dest, tg_client=None, prog=None):
    """Dest=bale: file already sits in the archive group; index ref
    was added by caller, archive_copy fills the Telegram archive,
    server copy deleted, notice in Bale private only.
    Dest=telegram/both: forward plain file to Telegram private."""
    import files_index as _FI
    bale_owner, _tg_chat = _owner_ids()
    if dest == "bale":
        try:
            _FI.archive_copy(row["id"], clients={"bale": client})
        except Exception:
            pass
        try:
            _FI.delete_stored(row["id"], reason="mac upload in bale archive")
        except Exception:
            pass
        try:
            client.send_message(
                bale_owner,
                f"📦 {row['name']} توی گروه آرشیو بله سیو شد 🔐 "
                f"(کد 🔑{_FI.code_for(row['id'])})؛ کپی سرور پاک شد 🗑")
        except Exception:
            pass
        return "send"
    if prog is not None:
        prog.update(55, "🔓 رمزگشایی شد؛ ⬆️ در حال آپلود به تلگرام…", force=True)
    toast = _forward_to_telegram(client, row, tg_client, prog=prog)
    if prog is not None:
        prog.finish(True, toast)
    try:
        client.send_message(
            bale_owner,
            f"✈️ {row['name']} از مک رمزگشایی و به تلگرام "
            f"فوروارد شد؛ نسخهٔ رمزنگاری‌شده توی گروه آرشیو بله‌ست 📦 ({toast})")
    except Exception:
        pass
    return "send"


def _recover_missing_parts(client, gdir, meta):
    """File already sits in the Bale archive group: a missing part
    on the server is pulled back from its archive ref in the send
    log / refs.json by file_id — Hossein never re-uploads."""
    import file_crypto as _FC
    total = int(meta.get("parts") or 0)
    missing = [i for i in range(1, total + 1)
               if not (gdir / f"part{i:03d}").exists()]
    if not missing:
        return []
    candidates = {}
    try:
        for r in json.loads((gdir / "refs.json").read_text()):
            candidates[r.get("file_id")] = r.get("caption") or ""
    except Exception:
        pass
    try:
        for line in SEND_LOG.read_text().splitlines():
            d = json.loads(line)
            if d.get("f") and d.get("c"):
                candidates[d["f"]] = "🔐 PENC1:" + d["c"]
    except Exception:
        pass
    for fid, caption in candidates.items():
        m = _FC.parse_caption(caption, _FC.load_key()) or {}
        if m.get("group") != meta.get("group") or m.get("kind") != "part":
            continue
        idx = int(m.get("part") or 0)
        if idx not in missing:
            continue
        try:
            path = _download_retry(client, fid, "part.penc")
            Path(path).replace(gdir / f"part{idx:03d}")
            missing.remove(idx)
            _log_send({"f": fid, "c": caption.split("PENC1:", 1)[-1],
                       "d": meta.get("dest")}, "recovered-from-archive")
        except Exception:
            pass
    return missing


def recover_stuck_group(client, group, tg_client=None):
    """Replay a stuck chunked upload from its logged manifest ref:
    parts are pulled from the Bale archive, assembled, decrypted
    and forwarded — no re-upload from the Mac."""
    import file_crypto as _FC
    manifest_payload = None
    for line in SEND_LOG.read_text().splitlines():
        d = json.loads(line)
        if not d.get("c"):
            continue
        m = _FC.parse_caption("🔐 PENC1:" + d["c"], _FC.load_key()) or {}
        if m.get("group") == group and m.get("kind") == "manifest":
            manifest_payload = {"f": d["f"], "c": d["c"],
                                "d": d.get("d"), "h": d.get("h"),
                                "m": d.get("m")}
    if not manifest_payload:
        return "no-manifest-ref"
    return handle_mac_send(client, manifest_payload, tg_client=tg_client)


def handle_mac_send(client, payload, tg_client=None):
    """Encrypted file the Mac uploaded to the Bale archive group,
    destination bale/telegram/both. Download from Bale, decrypt,
    store/index with the archive ref, then finalize (archive-only
    notice, or forward plain file to Telegram private). Parts are
    stashed until the manifest + all parts arrived. -> action str."""
    import file_crypto as _FC
    import files_index as _FI
    caption = ("🔐 PENC1:" + payload["c"]) if payload.get("c") else ""
    meta = _FC.parse_caption(caption, _FC.load_key()) or {}
    dest = payload.get("d") or meta.get("dest") or "bale"
    bale_owner, _tg_chat = _owner_ids()
    if not meta or dest not in ("bale", "telegram", "both"):
        return "send-bad"
    kind = meta.get("kind")
    # Telegram notification the moment the sender file reaches the
    # server, then edited upload progress until ✅ ارسال شد.
    prog = None
    if dest in ("telegram", "both"):
        try:
            tg = tg_client or _tg_client()
            tg_client = tg
            # Upload-identity key: parts+manifest of one upload
            # share the group, so retries adopt/edit the same
            # progress message; a genuinely new upload of the
            # same name:size gets its own.
            key = (f"{meta.get('group') or payload.get('f')}:"
                   f"{meta.get('name')}:{meta.get('size')}")
            prog = _TgProgress(tg, _tg_chat, key,
                               meta.get("name"), meta.get("size"))
            if kind == "part":
                total_p = int(meta.get("parts") or 0)
                idx_p = int(meta.get("part") or 0)
                pct = 5 + int(40 * idx_p / total_p) if total_p else 10
                prog.update(pct, f"📥 تکهٔ {idx_p} از {total_p} از مک رسید؛ "
                                 "در حال دریافت از بله…", force=True)
            elif kind == "manifest":
                prog.update(48, "📥 همهٔ تکه‌ها رسید؛ در حال سرهم‌کردن…",
                            force=True)
            else:
                prog.update(10, "📥 از مک رسید؛ در حال دریافت از بله…",
                            force=True)
        except Exception:
            prog = None
    if kind in ("part", "manifest"):
        group = "".join(ch for ch in str(meta.get("group") or "")
                        if ch.isalnum())[:32]
        if not group:
            return "send-bad"
        gdir = INCOMING / group
        gdir.mkdir(parents=True, exist_ok=True)
        try:
            refs_file = gdir / "refs.json"
            refs = json.loads(refs_file.read_text()) if refs_file.exists() else []
            ref = _payload_ref(payload, caption)
            if ref["file_id"] not in {r.get("file_id") for r in refs}:
                refs.append(ref); refs_file.write_text(json.dumps(refs))
        except Exception:
            pass
        path = _download_retry(client, payload["f"], "part.penc")
        if kind == "part":
            target = gdir / f"part{int(meta.get('part') or 0):03d}"
        else:
            target = gdir / "manifest.penc"
            (gdir / "manifest.caption").write_text(caption)
        Path(path).replace(target)
        total = int(meta.get("parts") or 0)
        have = [gdir / f"part{i:03d}" for i in range(1, total + 1)]
        if total and (gdir / "manifest.penc").exists() \
                and not all(p.exists() for p in have):
            # Already in Bale archive: pull missing parts from
            # their logged refs instead of asking for re-upload.
            _recover_missing_parts(client, gdir, meta)
        if not total or not (gdir / "manifest.penc").exists() \
                or not all(p.exists() for p in have):
            if kind == "manifest":
                # Never ack silently: a part request was lost, so
                # this file will NOT reach Telegram until resent.
                missing = [i for i, p in enumerate(have, 1)
                           if not p.exists()]
                # Warn once per group+missing-set; manifest replays
                # (recovery/retries) must not spam the same warning.
                warn_key = f"{group}:{missing}"
                warned = gdir / "warned.txt"
                if not (warned.exists()
                        and warned.read_text().strip() == warn_key):
                    try:
                        client.send_message(
                            bale_owner,
                            f"⚠️ {meta.get('name')} کامل ثبت نشد: "
                            f"تکهٔ {missing} از {total} حتی توی آرشیو بله "
                            "هم پیدا نشد.")
                        warned.write_text(warn_key)
                    except Exception:
                        pass
                if prog is not None:
                    prog.finish(False, f"تکهٔ {missing} از {total} نرسید؛ "
                                       "دوباره از مک بفرستش.")
            return "send-part"
        enc = gdir / "full.penc"
        with open(enc, "wb") as out:
            for p in have:
                out.write(p.read_bytes())
        # Verify manifest sha256 of the plain file after decrypt.
        mf_plain = gdir / "manifest.json"
        _FC.decrypt_file(gdir / "manifest.penc", mf_plain, _FC.load_key())
        manifest = json.loads(mf_plain.read_text())
        plain, meta = _FC.decrypt_received(
            enc, (gdir / "manifest.caption").read_text(), gdir)
        if manifest.get("sha256") and \
                _FI.sha256_file(plain) != manifest["sha256"]:
            raise ValueError("sha256 mismatch after decrypt")
        row = _FI.store_file(plain, name=meta.get("name"),
                             source="mac", kind="document")
        try:
            refs = json.loads((gdir / "refs.json").read_text())
        except Exception:
            refs = [_payload_ref(payload, caption)]
        _FI.add_refs(row["id"], refs)
        _finalize_mac_row(client, _FI.get(row["id"]) or row, dest, tg_client, prog=prog)
        import shutil
        shutil.rmtree(gdir, ignore_errors=True)
        return "send"
    # Single file. Duplicate name+size: forward the stored copy,
    # never download again (dedupe log rule).
    dup = _FI.check_incoming(meta.get("name"), meta.get("size"),
                             source="mac")
    if dup:
        _FI.add_refs(dup["id"], [_payload_ref(payload, caption)])
        if dest == "bale":
            try:
                client.send_message(
                    bale_owner,
                    f"♻️ {dup['name']} تکراری بود؛ دوباره دانلود نشد و "
                    "نسخه‌ش توی گروه آرشیو بله هست 📦")
            except Exception:
                pass
            return "send-dup"
        if prog is not None:
            prog.update(55, "♻️ تکراری بود؛ ⬆️ در حال آپلود به تلگرام…",
                        force=True)
        toast = _forward_to_telegram(client, dup, tg_client, prog=prog)
        if prog is not None:
            prog.finish(True, toast)
        try:
            client.send_message(
                bale_owner,
                f"♻️ {dup['name']} تکراری بود؛ دوباره دانلود نشد، "
                f"نسخهٔ ذخیره‌شده به تلگرام رفت. ({toast})")
        except Exception:
            pass
        return "send-dup"
    path = _download_retry(client, payload["f"], "file.penc")
    INCOMING.mkdir(parents=True, exist_ok=True)
    plain, meta = _FC.decrypt_received(path, caption, INCOMING)
    row = _FI.store_file(plain, name=meta.get("name"),
                         source="mac", kind="document")
    _FI.add_refs(row["id"], [_payload_ref(payload, caption)])
    _finalize_mac_row(client, _FI.get(row["id"]) or row, dest, tg_client, prog=prog)
    try:
        Path(plain).unlink(missing_ok=True)
    except Exception:
        pass
    return "send"


def _send_state_load():
    try:
        d = json.loads(SEND_STATE.read_text())
        if isinstance(d, dict) and isinstance(d.get("reqs"), dict):
            return d
    except Exception:
        pass
    return {"reqs": {}}


def _send_state_save(d):
    # Prune: keep unfinished + newest 20 done (for re-ack dedupe).
    reqs = d.get("reqs", {})
    done = sorted((r for r in reqs.items() if r[1].get("done")),
                  key=lambda r: r[1].get("ts", 0))
    for rid, _r in done[:-20]:
        reqs.pop(rid, None)
    now = time.time()
    for rid in [r for r, v in reqs.items()
                if not v.get("done") and now - v.get("ts", now) > 3600]:
        reqs.pop(rid, None)
    save_json(SEND_STATE, d)


class _SendFileLock:
    """Cross-process lock (listener poller vs any other poller) so a
    duplicated final chunk cannot be processed/forwarded twice."""
    def __enter__(self):
        import fcntl
        STATE.mkdir(parents=True, exist_ok=True)
        self._fh = open(STATE / "mac_send.lock", "a+")
        fcntl.flock(self._fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        import fcntl
        try:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
            self._fh.close()
        except Exception:
            pass
        return False


def _handle_send_chunk2(client, short):
    """One PISHISEND2 chunk; explicit ack PISHISENDACK:<rid>:<i>
    after storing (final: after processing). Duplicate/resent
    chunks re-ack idempotently; a done rid never reprocesses."""
    try:
        rid, head, chunk = short[len("PISHISEND2:"):].split(":", 2)
        idx, total = (int(x) for x in head.split("/", 1))
        if not rid.isalnum() or not (1 <= idx <= total <= 100):
            raise ValueError("bad chunk")
    except Exception:
        return "send-bad"  # never clear: may be a newer chunk
    with _LOCK, _SendFileLock():
        d = _send_state_load()
        req = d["reqs"].get(rid)
        if req and req.get("done"):
            _set_short(client, _ack_value(rid, idx))
            return req.get("action") or "send"
        if not req or req.get("total") != total:
            req = {"total": total, "chunks": {}, "ts": time.time()}
            d["reqs"][rid] = req
        req["chunks"][str(idx)] = chunk
        req["ts"] = time.time()
        complete = len(req["chunks"]) == total
        blob = "".join(req["chunks"][str(i)]
                       for i in range(1, total + 1)) if complete else ""
        _send_state_save(d)
        if not complete:
            _set_short(client, _ack_value(rid, idx))
            return "send-chunk"
        try:
            payload = json.loads(
                zlib.decompress(base64.urlsafe_b64decode(blob.encode())))
            _log_send(payload, "received")
            action = handle_mac_send(client, payload)
            _log_send(payload, action)
        except Exception as e:
            # NAK + drop the request so the Mac retry (new rid)
            # reprocesses instead of deduping to a failure.
            d["reqs"].pop(rid, None)
            _send_state_save(d)
            try:
                bale_owner, _ = _owner_ids()
                client.send_message(
                    bale_owner, f"⚠️ فایل مک ثبت نشد: {e}")
            except Exception:
                pass
            _set_short(client, _ack_value(rid, total, nak=True))
            return "send-bad"
        req["done"] = True
        req["action"] = action
        req["chunks"] = {}
        req["ts"] = time.time()
        _send_state_save(d)
        _set_short(client, _ack_value(rid, total))
        return action


def _handle_send_chunk(client, short):
    """One PISHISEND chunk; ack by clearing after storing (final
    chunk: after processing). -> action str"""
    try:
        head, chunk = short[len("PISHISEND:"):].split(":", 1)
        idx, total = (int(x) for x in head.split("/", 1))
        if not (1 <= idx <= total <= 40):
            raise ValueError("bad chunk")
    except Exception:
        _clear_short(client)
        return "send-bad"
    legacy_state = STATE / "mac_send_chunks_legacy.json"
    with _LOCK:
        try:
            state = json.loads(legacy_state.read_text())
        except Exception:
            state = {}
        if state.get("total") != total or idx == 1:
            state = {"total": total, "chunks": {}, "ts": time.time()}
        state["chunks"][str(idx)] = chunk
        STATE.mkdir(parents=True, exist_ok=True)
        legacy_state.write_text(json.dumps(state))
        legacy_state.chmod(0o600)
        complete = len(state["chunks"]) == total
        blob = "".join(state["chunks"][str(i)]
                       for i in range(1, total + 1)) if complete else ""
        if complete:
            legacy_state.unlink(missing_ok=True)
    if not complete:
        _clear_short(client)
        return "send-chunk"
    try:
        payload = json.loads(
            zlib.decompress(base64.urlsafe_b64decode(blob.encode())))
        _log_send(payload, "received")
        action = handle_mac_send(client, payload)
        _log_send(payload, action)
    except Exception as e:
        action = "send-bad"
        try:
            bale_owner, _ = _owner_ids()
            client.send_message(
                bale_owner, f"⚠️ فایل مک ثبت نشد: {e}")
        except Exception:
            pass
    _clear_short(client)
    return action


def _clear_short(client):
    try:
        client.call("setMyShortDescription", {"short_description": ""})
    except Exception:
        pass


def poll_inbox(client):
    """Handle Mac -> server short-description messages. -> action str"""
    try:
        short = (client.call("getMyShortDescription", {}) or {}).get(
            "short_description") or ""
    except Exception:
        return ""
    short = short.strip()
    if short.startswith(("PISHISENDACK:", "PISHISENDNAK:")):
        return ""  # our ack, waiting for the Mac; never clear it
    if short.startswith("PISHISEND2:"):
        return _handle_send_chunk2(client, short)
    if short.startswith("PISHISEND:"):
        return _handle_send_chunk(client, short)
    if short.startswith("PISHIKEY:"):
        import file_crypto as _FC
        try:
            _FC.register_key(short[len("PISHIKEY:"):].strip())
            action = "key"
        except Exception:
            action = "key-bad"
        _clear_short_if(client, short)
        return action
    if short.startswith("PISHIPUB:"):
        # Mandatory mirror encryption identity: salt + X25519 public key
        # only. Private key is derived client-side from token+salt and
        # is never sent to the server.
        import mirror_crypto as _MC
        try:
            salt_b64, pub_b64 = short[len("PISHIPUB:"):].strip().split(":", 1)
            _MC.register_peer(salt_b64, pub_b64)
            action = "pubkey"
        except Exception:
            action = "pubkey-bad"
        _clear_short_if(client, short)
        return action
    if short.startswith("PISHICODE:"):
        code = short[len("PISHICODE:"):].strip()
        _clear_short_if(client, short)
        try:
            import files_index as _FI
            row = _FI.resolve_code(code)
            if not row:
                _FI.log_event("code_bad", note=code)
                return "code-bad"
            owner = json.loads((ROOT / "local.json").read_text())["owner_ids"][0]
            toast = _FI.resend("bale", owner, row["id"],
                               clients={"bale": client})
            _FI.log_event("code_redeemed", name=row.get("name"),
                          size=row.get("size"), sha256=row.get("sha256"),
                          source="mac-code", note=toast)
            return "code"
        except Exception:
            return "code-bad"
    if short.startswith("PISHIACK:"):
        try:
            seq = int(short[len("PISHIACK:"):].strip())
        except Exception:
            seq = 0
        with _LOCK:
            d = _load()
            d["items"] = [r for r in d["items"] if (r.get("seq") or 0) > seq]
            _save(d)
        _clear_short_if(client, short)
        try:
            publish(client)
        except Exception:
            pass
        return "ack"
    return ""


def start_poller(client_factory, interval=5):
    """Background thread: key registration + acks, Bale only."""
    def run():
        client = client_factory()
        while True:
            try:
                poll_inbox(client)
            except Exception:
                pass
            time.sleep(interval)
    t = threading.Thread(target=run, daemon=True, name="mac-mailbox")
    t.start()
    return t
