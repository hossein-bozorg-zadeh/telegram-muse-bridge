#!/usr/bin/env python3
"""Bale listener: private+contacts-only (like Telegram), mirror priority.
Owner private queued for agent; approved contacts forwarded to owner,
never queued/answered; strangers approval-pending notice + queued
contact_request; groups: owner only + allowlisted + addressed
(other members mirror only, never agent-answered, Hossein
2027-01-01); channels discovery/mirror only. Mirror unaffected."""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path.home()/"workspace/custom-connectors/custom.bale-bot/bin"))
from bale import BaleClient, RateLimitError
import bridge_lib as B
import mirror as M
import features as F
import contacts as C
import pending_links as P

def _tg_client():
    import importlib.util
    p = Path.home()/"workspace/custom-connectors/custom.telegram-bot/bin/tg.py"
    spec = importlib.util.spec_from_file_location("tg_lw", p)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod.TelegramClient()

def handle_link_callback(cb, cfg):
    """mirror_link:ok/no:<id> from Bale. -> (text, toast) or None.
    First decision wins; Telegram copy edited to the result."""
    parsed = P.parse_callback(cb.get("data") or "")
    if not parsed: return None
    approve, pid = parsed
    record, text = P.decide(pid, approve)
    if record and record.get("tg_msg_id"):
        try:
            _tg_client().edit_message_text(
                text, chat_id=cfg.get("telegram_owner_chat_id", 111111111),
                message_id=record["tg_msg_id"], buttons=[], rich=False)
        except Exception: pass
    return text, ("✅ میرور شد" if approve and record else "انجام شد")

def addressed(msg, cfg):
    text = (msg.get("text") or msg.get("caption") or "")
    # Strip URLs so a muse.ai-style link can't summon the bot.
    import re
    clean = re.sub(r"(https?://|www\.)\S+|\S+\.(ai|com|ir|net|org)/\S*|\S+@\S+\.\S+", " ", text, flags=re.I)
    uname = cfg.get("bot_username") or ""
    if uname and f"@{uname}".lower() in clean.lower(): return True
    low = clean.lower()
    if any(k in low for k in ("pishi", "پیشی")): return True
    reply = msg.get("reply_to_message") or {}
    return (reply.get("from") or {}).get("id") == cfg.get("bot_id")

def should_queue_group(msg, cfg):
    """Agent queue in a Bale group: Hossein only, allowlisted/mirrored
    group, and addressed. Other members mirror only."""
    chat = msg.get("chat") or {}
    return ((msg.get("from") or {}).get("id") in cfg.get("owner_ids", [])
            and C.group_allowlisted(chat.get("id"), cfg)
            and addressed(msg, cfg))

def forward_owner_files_to_mac(client, msg, cfg):
    """Owner Bale private media -> store/index + encrypted copy to the
    Bale archive group only (private gets a text notice), so the Mac
    receiver (pishi-bale.sh) can pick it up via the mailbox.
    Needed because this listener consumes getUpdates (the Mac receiver
    polling the same bot races it and usually loses), and with mirror
    off nothing else stored/returned the file. Returns count sent."""
    media = M.extract_media(msg)
    if not media: return 0
    chat_id = (msg.get("chat") or {}).get("id")
    sent = 0
    import files_index as _FI
    import file_crypto as _FC
    caption = msg.get("caption") or ""
    for m in media:
        try:
            dup = _FI.check_incoming(m.get("file_name"),
                                     m.get("file_size"), source="bale")
            if dup:  # already have it: log + reply, no re-download
                try: client.send_message(chat_id, _FI.duplicate_text(dup))
                except Exception: pass
                continue
            path = client.download_media(m["file_id"], m.get("file_name"))
            origin_mac = False
            if _FC.is_encrypted(path):
                # Encrypted in transit -> decrypt on arrival (server).
                dest, meta = _FC.decrypt_received(
                    path, caption, Path(path).parent)
                path, name = str(dest), meta.get("name") or dest.name
                origin_mac = meta.get("origin") == "mac"
            else:
                name = m.get("file_name")
            row = _FI.store_file(path, name=name,
                                 source="bale", kind=m["kind"])
            try: Path(path).unlink(missing_ok=True)
            except Exception: pass
            # Ref to the original Bale message: re-download later.
            try:
                _FI.add_refs(row["id"], [{
                    "platform": "bale", "chat_id": chat_id,
                    "message_id": msg.get("message_id"),
                    "file_id": m.get("file_id"), "encrypted": False,
                    "archive": False, "caption": caption,
                    "ts": __import__("time").time()}])
            except Exception:
                pass
            if row.get("duplicate"):
                try: client.send_message(chat_id, _FI.duplicate_text(row))
                except Exception: pass
                continue
            if origin_mac:
                # Sent from the Mac itself (old script, private): archive
                # copy to the archive group, notice private, no bounce.
                try:
                    out = _FI.archive_copy(row["id"], clients={"bale": client})
                    if out.get("bale") in ("archived", "already"):
                        _FI.delete_stored(row["id"], reason="mac upload archived")
                except Exception: pass
                try: client.send_message(chat_id,
                    f"📥🔐 {row['name']} توی گروه آرشیو بله سیو شد 📦؛ توی /files هست.")
                except Exception: pass
                continue
            toast = _FI.resend("bale", chat_id, row["id"],
                               clients={"bale": client})
            if toast.startswith("✅"): sent += 1
            try: client.send_message(chat_id,
                f"📥 {row['name']} رمزنگاری‌شده توی گروه آرشیو بله سیو شد 📦؛ "
                "روی مک receive بزن و گزینهٔ ۱ رو بزن تا مستقیم از بله بگیرتش."
                if toast.startswith("✅") else toast)
            except Exception: pass
        except Exception as e:
            try: client.send_message(chat_id, f"⚠️ فایل ذخیره نشد: {e}")
            except Exception: pass
    return sent

def handle_private(client, u, msg, cfg):
    """Returns True if fully handled (not queued/mirrored)."""
    frm = msg.get("from") or {}; uid = frm.get("id")
    chat_id = (msg.get("chat") or {}).get("id")
    text = msg.get("text") or ""
    if uid in cfg.get("owner_ids", []):
        # Mac encryption key registration (owner private only). Never
        # queued/mirrored/logged; best-effort delete of the key message.
        if text.strip().startswith("/mackey"):
            import file_crypto as _FC
            parts = text.strip().split()
            try:
                _FC.register_key(parts[1] if len(parts) > 1 else "")
                client.send_message(chat_id,
                    "🔐 کلید رمز مک ثبت شد حسین؛ از این به بعد فایل‌ها "
                    "رمزنگاری‌شده جابه‌جا می‌شن و روی مک باز می‌شن.")
            except Exception:
                client.send_message(chat_id, "⚠️ کلید رمز معتبر نبود.")
            try: client.delete_message(chat_id, msg.get("message_id"))
            except Exception: pass
            return True
        # Owner reply to forwarded contact -> relay, no queue/mirror.
        try:
            if C.relay_owner_reply(client, msg):
                name = (C.get_contact(C.get_relay((msg.get("reply_to_message") or {}).get("message_id"))["contact_id"]) or {}).get("name")
                client.send_message(chat_id, f"📨 Sent{(' to ' + name) if name else ''}")
                return True
        except Exception:
            pass
        # Owner instant commands.
        try:
            reply = C.handle_owner_command(client, text, cfg)
            if reply is None:
                _rep = msg.get("reply_to_message") or {}
                reply = F.handle_command(
                    "bale", uid, text, cfg,
                    reply_text=_rep.get("text") or _rep.get("caption") or "")
        except Exception:
            reply = None
        if reply:
            first = text.strip().lower().split()[0:1]
            if first and first[0].split("@")[0] == "/files":
                import files_index as _FI
                _t, _mk = _FI.list_view()
                client.send_message(chat_id, _t, reply_markup=_mk)
            elif first and first[0].split("@")[0] == "/mirror":
                _, markup = F.mirror_menu(cfg)
                client.send_message(chat_id, reply, reply_markup=markup)
            else:
                client.send_message(chat_id, reply)
            return True
        # Owner sent a bare download link -> server downloads it,
        # file lands in Bale+Telegram and in /files.
        _t = text.strip()
        if _t.startswith(("http://", "https://")) and " " not in _t:
            import re as _re
            if _re.search(r"\.(pdf|zip|rar|7z|tar|gz|mp3|mp4|mkv|apk|exe|dmg|iso|docx?|xlsx?|pptx?|epub|bin)(\?|$)", _t, _re.I):
                import downloader
                client.send_message(chat_id, downloader.start_download(_t, cfg))
                return True
        # Owner file: store + send back for Mac receiver (see helper),
        # regardless of mirror on/off. Still mirror + queue in caller.
        try: forward_owner_files_to_mac(client, msg, cfg)
        except Exception: pass
        return False  # owner message: mirror + queue in caller
    # Approved contact: forward to owner, never answer/obey/queue.
    if C.status_of(uid, cfg) == "approved":
        try: C.forward_to_owner(client, msg, cfg)
        except Exception: pass
        return True
    # Stranger / pending / declined-cooldown.
    entry, notice = C.register_stranger(msg, u.get("update_id"))
    if notice:
        try: client.send_message(chat_id, C.contact_text(notice, entry.get("language")))
        except Exception: pass
        # First request wakes main chat via queue; later pending accumulate.
        kind = "contact_request" if notice == "request" else "contact_pending"
        B.enqueue(u, cfg, status="pending" if notice == "request" else "contact_pending",
                  kind=kind)
    else:
        # Pending silently / declined cooldown: store, don't wake.
        B.enqueue(u, cfg, status="contact_pending", kind="contact_pending")
    return True

def main():
    client = BaleClient(); offset = None
    try:
        import mac_mailbox as _MB
        _MB.start_poller(BaleClient)
        _MB.publish(client)
    except Exception:
        pass
    recs = B.latest()
    if recs: offset = max(recs) + 1
    while True:
        try:
            cfg = B.load_config()
            B.heartbeat(offset)
            updates = client.get_updates(offset, timeout=50) or []
            for u in updates:
                cb = u.get("callback_query") or {}
                if cb:
                    try:
                        cmsg = cb.get("message") or {}
                        if (cb.get("from") or {}).get("id") in cfg.get("owner_ids", []):
                            if str(cb.get("data") or "").startswith("job:"):
                                import jobs as _J
                                _jr = _J.handle_callback("bale", (cb.get("from") or {}).get("id"), cb.get("data"), cfg)
                                try: client.answer_callback_query(cb.get("id"), _jr[0] if _jr else "")
                                except Exception: pass
                                offset = u["update_id"] + 1; continue
                            lr = handle_link_callback(cb, cfg)
                            if lr:
                                text, toast = lr
                                try: client.answer_callback_query(cb.get("id"), toast)
                                except Exception: pass
                                try: client.edit_message((cmsg.get("chat") or {}).get("id"), cmsg.get("message_id"), text)
                                except Exception:
                                    client.send_message((cmsg.get("chat") or {}).get("id"), text)
                                offset = u["update_id"] + 1; continue
                            import files_index as _FI
                            fr = _FI.handle_callback("bale", (cb.get("from") or {}).get("id"),
                                cb.get("data") or "", cfg,
                                chat_id=(cmsg.get("chat") or {}).get("id"))
                            if fr is not None:
                                ftext, fmarkup, ftoast = fr
                                try: client.answer_callback_query(cb.get("id"), ftoast)
                                except Exception: pass
                                if ftext:
                                    try: client.edit_message((cmsg.get("chat") or {}).get("id"), cmsg.get("message_id"), ftext, reply_markup=fmarkup)
                                    except Exception: client.send_message((cmsg.get("chat") or {}).get("id"), ftext, reply_markup=fmarkup)
                                offset = u["update_id"] + 1; continue
                            r = F.handle_pair_callback("bale", (cb.get("from") or {}).get("id"), cb.get("data") or "", cfg)
                            if r is None and (cmsg.get("chat") or {}).get("type") == "private":
                                r = F.handle_mirror_callback("bale", (cb.get("from") or {}).get("id"), cb.get("data") or "", cfg)
                            if r:
                                text, markup, toast = r
                                try: client.answer_callback_query(cb.get("id"), toast)
                                except Exception: pass
                                try: client.edit_message((cmsg.get("chat") or {}).get("id"), cmsg.get("message_id"), text, reply_markup=markup)
                                except Exception:
                                    client.send_message((cmsg.get("chat") or {}).get("id"), text, reply_markup=markup)
                    except Exception: pass
                    offset = u["update_id"] + 1; continue
                mcm = u.get("my_chat_member") or u.get("chat_member") or {}
                if mcm:
                    try:
                        new = mcm.get("new_chat_member") or {}
                        if (new.get("user") or {}).get("id") == cfg.get("bot_id") \
                                and new.get("status") in ("member", "administrator", "creator"):
                            M.greet_bale_chat(mcm.get("chat") or {}, cfg, {"bale": client})
                    except Exception: pass
                    offset = u["update_id"] + 1; continue
                edited = u.get("edited_message") or u.get("edited_channel_post")
                if edited:
                    try: M.sync_edit(M.normalize("bale", edited, u.get("update_id")), cfg)
                    except Exception: pass
                    offset = u["update_id"] + 1; continue
                react = u.get("message_reaction") or {}
                if react:
                    try:
                        em = ((react.get("new_reaction") or [{}])[0] or {}).get("emoji")
                        M.sync_reaction("bale", (react.get("chat") or {}).get("id"),
                                        react.get("message_id"), em)
                    except Exception: pass
                    offset = u["update_id"] + 1; continue
                msg = u.get("message") or u.get("channel_post") or {}
                _chat = msg.get("chat") or {}
                if _chat.get("type") in ("group", "supergroup", "channel"):
                    # Bot added (new_chat_members) or first message seen here:
                    # one-time greeting with ID + per-mirror toggle button.
                    _gr = None
                    try: _gr = M.greet_bale_chat(_chat, cfg, {"bale": client})
                    except Exception: pass
                    if _gr == "archive":
                        # Archive group: no mirror, no agent queue.
                        offset = u["update_id"] + 1; continue
                    if msg.get("new_chat_members") or msg.get("left_chat_member"):
                        offset = u["update_id"] + 1; continue
                if not msg or (msg.get("from") or {}).get("is_bot") \
                        or (msg.get("from") or {}).get("id") == cfg.get("bot_id"):
                    offset = u["update_id"] + 1; continue
                chat = msg.get("chat") or {}
                chat_type = chat.get("type")
                if chat_type == "private":
                    if handle_private(client, u, msg, cfg):
                        offset = u["update_id"] + 1; continue
                    # Owner ordinary message: mirror + queue.
                    try: M.mirror(M.normalize("bale", msg, u.get("update_id")), cfg)
                    except Exception: pass
                    B.enqueue(u, cfg)
                elif chat_type in ("group", "supergroup"):
                    # Mirror pair / candidate discovery unaffected.
                    try: M.mirror(M.normalize("bale", msg, u.get("update_id")), cfg)
                    except Exception: pass
                    # Agent only: owner + allowlisted group + addressed.
                    # Other members: mirrored above, never answered.
                    if should_queue_group(msg, cfg):
                        B.enqueue(u, cfg)
                elif chat_type == "channel":
                    # Discovery/mirror only, never queued.
                    try: M.mirror(M.normalize("bale", msg, u.get("update_id")), cfg)
                    except Exception: pass
                offset = u["update_id"] + 1
            B.heartbeat(offset)
        except RateLimitError as e:
            time.sleep(min(e.retry_after or 60, 300))
        except Exception:
            time.sleep(5)

if __name__ == "__main__":
    main()
