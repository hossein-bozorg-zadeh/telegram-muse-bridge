#!/usr/bin/env python3
"""Resident Telegram long-poll listener for Muse (written from scratch).

Zero-LLM daemon: long-polls getUpdates (timeout 50s by default), applies the
access policy in bridge_lib, durably queues relevant messages, advances the
offset only after the queue write, sends a 👀 reaction immediately, and
keeps the "typing..." chat action alive (renewed every 4s) until the agent
marks the update handled/failed or a time budget expires.

A hook or scheduled task (which has no connector credentials) only needs to
watch the local queue/heartbeat files and wake the agent; see README.md.

Nothing here handles a raw bot token: all API calls go through tg.py's
surrogate-credential client.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(
    0, str(Path.home() / "workspace/custom-connectors/custom.telegram-bot/bin"))

from bridge_lib import (  # noqa: E402
    CONTACT_TEXT_CAP, OWNER_WELCOME_TEXT, Config, QueueStore,
    approve_contact, chosen_inline_decision, contact_text, decline_contact,
    detect_language, guest_decision,
    normalize_chosen_inline_result, normalize_guest_message,
    TrackedClient, coalesce_album_updates, event_decision,
    normalize_poll_update, normalize_reaction_update, normalize_update,
    relevance, revoke_contact, transcribe_file)
import tg  # noqa: E402
from owner_commands import BRIDGE_VERSION, OWNER_COMMANDS, OwnerCommands  # noqa: E402
from gap78 import (  # noqa: E402
    KEEP_AWAKE_NOTE, MOD_COMMANDS, AmbientBuffer, Moderation,
    PairingLock, RouteStore, ShortMemory, execute_moderation,
    in_quiet_hours, keepawake_status, make_console_handler,
    make_webhook_handler, maybe_rotate, parse_agent_task,
    serve_localhost, set_keepawake, summarize_text)
from gap9 import (  # noqa: E402
    TopicLabels, fast_lane_external, fast_lane_reply, take_screenshot)
from link_analysis import (  # noqa: E402
    link_action_text, link_analysis_payload, parse_link_callback)
from miniapp import parse_web_app_data  # noqa: E402
from second_bot import (  # noqa: E402
    build_second_config, env_token_transport, second_bot_enabled)

log = logging.getLogger("tg-listener")

INSTANT_COMMANDS = ("/start", "/help", "/status", "/cancel", "/contacts",
                    "/approve", "/decline", "/revoke", "/channels", "/post",
                    "/delete", "/screen") + OWNER_COMMANDS + MOD_COMMANDS
HELP_TEXT = ("I'm Pishi, the owner's private assistant. Just send a message and I'll answer here.\n"
             "/start — welcome\n/help — this help\n"
             "/status — bridge and queue status\n"
             "/cancel — cancel queued requests in this chat\n"
             "/contacts — pending/approved contacts\n"
             "/approve <id> — approve a contact\n"
             "/decline <id> — decline a contact\n"
             "/revoke <id> — remove a contact's approval\n"
             "/channels — channels I can post to\n"
             "/post <text> — post to your channel "
             "(several channels: /post <chat_id> <text>)\n"
             "/delete — reply to one of my messages to delete it "
             "(or /delete <message_id>; also: delete / حذف / پاک کن; "
             "\"delete your messages\" deletes all of mine here)\n"
             "/today /goals /search <words> /note <text> /quiz /ping /version\n"
             "/lock /unlock — pause/resume bot writes\n"
             "/language en|fa · /approvals — read-only mirror\n"
             "/chats /new <name> /main — side-chat routing labels\n"
             "/link <url> — link analysis + action buttons (owner-private)\n"
             "/summarize — reply to a message to summarize it\n"
             "/keepawake /sleep — desired mode + honest VM limits\n"
             "Group (owner, confirm-first): /warn /mute /unmute /kick "
             "by replying to a user, then /confirm-mod\n"
             "↩️ Reply to a forwarded contact message to answer them")


def parse_owner_command(text: str, bot_username: str = ""):
    """Return (command, argument) for an instant owner command, or None.

    Accepts an optional @botusername suffix (must match ours if present).
    """
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split(None, 1)
    token = parts[0].lower()
    if "@" in token:
        token, _, suffix = token.partition("@")
        if bot_username and suffix != bot_username.lower():
            return None
    if token not in INSTANT_COMMANDS:
        return None
    return token, (parts[1].strip() if len(parts) > 1 else "")


def parse_instant_command(text: str, bot_username: str = "") -> str | None:
    parsed = parse_owner_command(text, bot_username)
    return parsed[0] if parsed else None


# Delete-own-message forms (owner only, handled in process_updates):
# reply to a bot message with one of these exact words, or "/delete <id>".
DELETE_WORDS = {"delete", "حذف", "پاک کن", "پاکش کن"}


def parse_delete_command(text: str, bot_username: str = ""):
    """Parse a delete form -> (message_id, persian, bulk_count, sweep).

    Forms: reply to a bot message with "/delete", "delete", "حذف" or
    "پاک کن"; "/delete <message_id>"; or bulk without choosing a message:
    "delete your messages" (recent 10), "delete your last message" (1),
    "delete your last 5 messages", «پیام‌هات رو پاک کن»,
    «آخرین پیامت رو حذف کن», «۵ پیام آخرت رو پاک کن». "delete your
    messages", "delete all your messages" and «همه پیام‌هات رو پاک کن»
    set sweep=True: delete ALL tracked bot messages in the chat (every
    send path is tracked; no 50 cap). Exactly one of
    message_id / bulk_count / sweep is set, or all unset (reply form).
    Anything longer/different is ordinary chat.
    """
    stripped = " ".join((text or "").strip().split())
    if not stripped:
        return None
    lowered = stripped.lower().rstrip("!.。")
    if lowered in DELETE_WORDS:
        return None, lowered != "delete", None, False
    parts = stripped.split()
    token = parts[0].lower()
    if "@" in token:
        token, _, suffix = token.partition("@")
        if bot_username and suffix != bot_username.lower():
            return None
    if token == "/delete":
        if len(parts) == 1:
            return None, False, None, False
        if len(parts) == 2 and parts[1].isdigit():
            return int(parts[1]), False, None, False
        return None
    # Bulk English: delete [all] your [last|recent] [N] message(s)
    m = re.fullmatch(
        r"(?:please )?(?:delete|remove) (all )?your "
        r"(?:(last|recent) )?(\d+ )?(messages?)(?: please)?", lowered)
    if m:
        if m.group(1):
            return None, False, None, True
        if m.group(3):
            return None, False, max(1, min(5000, int(m.group(3)))), False
        if m.group(2) == "last" and m.group(4) == "message":
            return None, False, 1, False
        return None, False, None, True
    # Bulk Persian (normalise ZWNJ/Arabic letters/Persian digits)
    fa = (lowered.replace("\u200c", " ").replace("ي", "ی")
          .replace("ك", "ک"))
    for fa_digit, digit in zip("۰۱۲۳۴۵۶۷۸۹", "0123456789"):
        fa = fa.replace(fa_digit, digit)
    fa = " ".join(fa.split())
    if ("پیام" in fa and ("پاک کن" in fa or "حذف کن" in fa)
            and any(w in fa for w in ("هات", "هایت", "پیامت", "آخرت", "اخیرت"))
            and len(fa.split()) <= 9):
        digits = re.search(r"\d+", fa)
        if "همه" in fa:
            return None, True, None, True
        if digits:
            return None, True, max(1, min(5000, int(digits.group()))), False
        if "آخرین پیامت" in fa or "آخرین پیام هات" in fa:
            return None, True, 1, False
        return None, True, None, True
    return None

class TypingKeeper:
    """Keeps 'typing...' alive per chat until updates are handled.

    One thread per chat (coalesced). Stops when every tracked update is
    handled/failed, when the max budget expires, on a 429 (hard stop), or
    when ``stop_all`` is called. Telegram expires the indicator after ~5s,
    hence the 4s renewal.
    """

    def __init__(self, client, store: QueueStore, *, interval: float = 4.0,
                 max_seconds: float = 600.0):
        self.client = client
        self.store = store
        self.interval = interval
        self.max_seconds = max_seconds
        self._lock = threading.Lock()
        self._chats: dict[int, dict] = {}

    def start(self, chat_id: int, update_id: int,
              message_thread_id: int | None = None) -> None:
        with self._lock:
            entry = self._chats.get(chat_id)
            if entry is not None and entry["thread"].is_alive():
                entry["update_ids"].add(update_id)
                entry["deadline"] = time.time() + self.max_seconds
                return
            entry = {
                "update_ids": {update_id},
                "deadline": time.time() + self.max_seconds,
                "stop": threading.Event(),
                "thread_id": message_thread_id,
            }
            thread = threading.Thread(
                target=self._run, args=(chat_id, entry),
                name=f"typing-{chat_id}", daemon=True)
            entry["thread"] = thread
            self._chats[chat_id] = entry
            thread.start()

    def _pending(self, entry: dict) -> bool:
        return any(self.store.status_of(uid) in ("pending", "claimed")
                   for uid in list(entry["update_ids"]))

    def _run(self, chat_id: int, entry: dict) -> None:
        try:
            while not entry["stop"].is_set():
                if time.time() > entry["deadline"] or not self._pending(entry):
                    break
                try:
                    self.client.send_chat_action(
                        chat_id, "typing",
                        message_thread_id=entry.get("thread_id"))
                except tg.RateLimitError as exc:
                    log.warning("typing stopped by 429 (retry_after=%ss)",
                                exc.retry_after)
                    break
                except Exception as exc:  # typing is best-effort
                    log.warning("sendChatAction failed for chat %s: %s",
                                chat_id, exc)
                    break
                entry["stop"].wait(self.interval)
        finally:
            with self._lock:
                if self._chats.get(chat_id) is entry:
                    del self._chats[chat_id]

    def stop_all(self, join_timeout: float = 5.0) -> None:
        with self._lock:
            entries = list(self._chats.values())
        for entry in entries:
            entry["stop"].set()
        for entry in entries:
            entry["thread"].join(timeout=join_timeout)


class StatusKeeper:
    """Live high-level activity draft in the owner's private chat.

    Shows pipeline stages (received, waking, reviewing, working) as an
    ephemeral sendMessageDraft until the agent takes the draft over
    (marker file written by tg.py send-draft) or the record is handled.
    Never private reasoning or sensitive details.
    """

    def __init__(self, client, store: QueueStore, *, max_seconds: float = 600.0):
        self.client = client
        self.store = store
        self.max_seconds = max_seconds
        self._lock = threading.Lock()
        self._active: dict[int, threading.Thread] = {}

    def start(self, chat_id: int, update_id: int, *, decision: bool = False) -> None:
        with self._lock:
            if update_id in self._active and self._active[update_id].is_alive():
                return
            thread = threading.Thread(
                target=self._run, args=(chat_id, update_id, decision),
                name=f"status-{update_id}", daemon=True)
            self._active[update_id] = thread
            thread.start()

    def _run(self, chat_id: int, update_id: int, decision: bool) -> None:
        started = time.time()
        last_text = None
        last_sent = 0.0
        marker = self.store.dir / "drafts" / f"{update_id}.json"
        try:
            while time.time() - started < self.max_seconds:
                if marker.exists():
                    return
                if self.store.status_of(update_id) not in ("pending", "claimed"):
                    return
                elapsed = time.time() - started
                first = "🐱 تصمیمت رسید" if decision else "🐱 پیامت رسید"
                lines = [first, "• دارم بیدار می‌شم…"]
                if elapsed >= 8:
                    lines.append("• دارم بر اساس تصمیمت ادامه می‌دم…"
                                 if decision else
                                 "• دارم پیامت رو بررسی می‌کنم…")
                if elapsed >= 20:
                    lines.append("• دارم روی جواب کار می‌کنم…")
                if elapsed >= 45:
                    lines.append("• هنوز دارم جواب رو آماده می‌کنم…")
                if elapsed >= 90:
                    lines.append("• یکم طول کشید؛ هنوز دارم ادامه می‌دم…")
                text = "\n".join(lines)
                if text != last_text or time.time() - last_sent >= 20:
                    try:
                        self.client.send_message_draft(chat_id, update_id, text)
                    except Exception as exc:
                        log.warning("status draft failed: %s", exc)
                        return
                    last_text = text
                    last_sent = time.time()
                time.sleep(1)
        finally:
            with self._lock:
                self._active.pop(update_id, None)



class Listener:
    def __init__(self, client, store: QueueStore, config_loader,
                 *, typing: TypingKeeper | None = None,
                 status: StatusKeeper | None = None):
        self.store = store
        self.client = TrackedClient(client, store)
        self.config_loader = config_loader  # callable -> Config (reloaded)
        self.typing = typing
        self.status = status
        self.stop_event = threading.Event()
        self.last_poll_ok: float | None = None
        self.last_error: str | None = None
        self.started_at = time.time()
        self._awaiting_post_until = 0.0
        self._awaiting_reminder_until = 0.0
        self._heartbeat_thread: threading.Thread | None = None
        self.mirror_enabled = False  # Bale<->Telegram mirror, live only

    def _mirror(self, norm):
        if not self.mirror_enabled:
            return
        try:
            sys.path.insert(0, str(Path.home() / "workspace/bale-bridge"))
            import mirror as _m
            _m.mirror(norm)
        except Exception as exc:
            log.warning("bale mirror failed: %s", exc)

    # -- one batch -------------------------------------------------------
    def process_updates(self, updates: list[dict]) -> dict:
        """Apply policy + durable ingest for a batch. Returns counters."""
        cfg = self.config_loader()
        updates = coalesce_album_updates(updates)
        counters = {"queued": 0, "dropped": 0, "duplicates": 0, "adopted": 0,
                    "commands": 0, "channel_posts": 0,
                    "channel_songs": 0}
        # Inline queries expire within seconds and the user is staring at
        # an empty result panel, so answer them FIRST, before instant
        # commands / media signals in the same batch make their own API
        # calls. Dedupe here is read-only (is_seen): ingesting an inline
        # update first would advance the offset past earlier, still
        # unprocessed updates and lose them on a crash. The durable
        # ingest happens in the ordered pass below; a crash between
        # answering and ingesting just redelivers the query, and
        # re-answering an ephemeral inline query is harmless.
        answered_inline: set[int] = set()
        for update in updates:
            inline = update.get("inline_query")
            update_id = update.get("update_id")
            if not isinstance(inline, dict) or update_id is None:
                continue
            if update_id in answered_inline or self.store.is_seen(update_id):
                continue
            answered_inline.add(update_id)
            self._handle_inline_query(inline, cfg)
        for update in updates:
            update_id = update.get("update_id")
            if update_id is None:
                continue
            # Inline queries were already answered in the first pass
            # above; here we only durably ingest/count them in order.
            # Owner gets an "Ask Pishi" article result; everyone else
            # gets no results and a private-bot deep-link button.
            inline = update.get("inline_query")
            if isinstance(inline, dict):
                result = self.store.ingest(
                    update_id, None, drop_reason="inline_query")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["inline_queries"] = \
                    counters.get("inline_queries", 0) + 1
                continue
            # Chosen inline result: the owner tapped "Ask Pishi" in some
            # chat — possibly one the bot is not a member of. An owner
            # chosen result with a query and inline_message_id queues as
            # inline_question; the worker answers by EDITING that inline
            # message (editMessageText), so no group membership is
            # needed. Non-owner / empty-query / uneditable results are
            # dropped and counted, never answered. Requires inline
            # feedback (BotFather /setinlinefeedback 100%, or tg.py
            # set-inline-feedback) for Telegram to send these at all.
            chosen = update.get("chosen_inline_result")
            if isinstance(chosen, dict):
                record = normalize_chosen_inline_result(update)
                decision, reason = chosen_inline_decision(record, cfg)
                if decision == "queue":
                    record["is_owner"] = True
                    result = self.store.ingest(update_id, record)
                else:
                    result = self.store.ingest(
                        update_id, None, drop_reason=reason)
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["chosen_inline_results"] = \
                    counters.get("chosen_inline_results", 0) + 1
                if decision == "queue":
                    counters["queued"] += 1
                else:
                    counters["dropped"] += 1
                log.info("chosen inline result sender=%s result_id=%s "
                         "decision=%s reason=%s query_len=%s",
                         record.get("from_id"), record.get("result_id"),
                         decision, reason, len(record.get("query") or ""))
                continue
            # Clicks on the inline result's "thinking" button: that
            # button exists so Telegram attaches an inline_message_id
            # (without an inline keyboard there is none and the message
            # cannot be edited). Just acknowledge; never queue.
            callback = update.get("callback_query")
            if isinstance(callback, dict) \
                    and callback.get("data") == "pishi-inline-wait":
                result = self.store.ingest(
                    update_id, None, drop_reason="inline_wait_button")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["dropped"] += 1
                try:
                    self.client.answer_callback_query(
                        callback.get("id"), "🐱 Pishi is thinking…")
                except Exception as exc:
                    log.warning("answerCallbackQuery failed: %s", exc)
                continue
            callback = update.get("callback_query")
            if isinstance(callback, dict) and str(
                    callback.get("data") or "").startswith("pishi:quick:"):
                record = self._quick_record(callback, cfg, update_id)
                if record is None:
                    result = self.store.ingest(
                        update_id, None, drop_reason="quick_denied")
                    counters["duplicates" if result["duplicate"]
                             else "dropped"] += 1
                    continue
                result = self.store.ingest(update_id, record)
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["queued"] += 1
                try:
                    self.client.answer_callback_query(
                        callback.get("id"), "⚡ انجامش می‌دم")
                except Exception:
                    pass
                self._signal(record)
                continue
            if isinstance(callback, dict) and str(
                    callback.get("data") or "").startswith("pishi:link:"):
                record = self._link_action_record(callback, cfg, update_id)
                if record is None:
                    result = self.store.ingest(
                        update_id, None, drop_reason="link_button")
                    counters["duplicates" if result["duplicate"]
                             else "commands"] += 1
                    continue
                result = self.store.ingest(update_id, record)
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["queued"] += 1
                try:
                    self.client.answer_callback_query(
                        callback.get("id"), "🔗 انجامش می‌دم")
                except Exception:
                    pass
                self._signal(record)
                continue
            if isinstance(callback, dict) and str(
                    callback.get("data") or "").startswith("pishi:export:"):
                result = self.store.ingest(
                    update_id, None, drop_reason="export_button")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["commands"] += 1
                self._handle_export_callback(callback, cfg)
                continue
            if isinstance(callback, dict) and str(
                    callback.get("data") or "").startswith("mirror_link:"):
                result = self.store.ingest(
                    update_id, None, drop_reason="mirror_link_button")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["commands"] += 1
                self._handle_mirror_link_callback(callback, cfg)
                continue
            if isinstance(callback, dict) and str(
                    callback.get("data") or "").startswith("files:"):
                result = self.store.ingest(
                    update_id, None, drop_reason="files_button")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["commands"] += 1
                try:
                    sys.path.insert(0, str(Path.home() / "workspace/bale-bridge"))
                    import files_index as _FI
                    _cmsg = callback.get("message") or {}
                    _fr = _FI.handle_callback(
                        "telegram", (callback.get("from") or {}).get("id"),
                        callback.get("data") or "",
                        chat_id=(_cmsg.get("chat") or {}).get("id"))
                    if _fr:
                        _ft, _fm, _ftoast = _fr
                        try: self.client.answer_callback_query(callback.get("id"), _ftoast)
                        except Exception: pass
                        if _ft:
                            self.client.edit_message_text(
                                _ft, chat_id=(_cmsg.get("chat") or {}).get("id"),
                                message_id=_cmsg.get("message_id"), rich=False,
                                buttons=(_fm or {}).get("inline_keyboard") or [])
                except Exception:
                    pass
                continue
            if isinstance(callback, dict) and str(
                    callback.get("data") or "").startswith(
                        ("pishi:ui:", "pishi:contact:", "pishi:access:",
                         "pishi:rem:", "pishi:limit:", "pishi:music:")):
                result = self.store.ingest(
                    update_id, None, drop_reason="ui_callback")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["commands"] += 1
                self._handle_ui_callback(callback, cfg)
                continue
            # Guest Chat Mode: @mentioned in a chat the bot is not a
            # member of. Queue the one message; the agent answers via
            # answerGuestQuery. No reaction/typing — not a member.
            if isinstance(update.get("guest_message"), dict):
                record = normalize_guest_message(update)
                decision, reason = guest_decision(record, cfg) \
                    if record else ("drop", "guest_no_message")
                if decision == "queue":
                    record["is_owner"] = record.get("from_id") in cfg.owner_ids
                    record["text"] = (record.get("text") or "")[:CONTACT_TEXT_CAP]
                    record["query"] = record["text"]
                    result = self.store.ingest(update_id, record)
                    counters["duplicates" if result["duplicate"]
                             else "queued"] += 1
                else:
                    result = self.store.ingest(update_id, None,
                                               drop_reason=reason)
                    counters["duplicates" if result["duplicate"]
                             else "dropped"] += 1
                continue
            # Channel posts (bot is a channel admin): discovery only,
            # except allowlisted music channels (music_channel_ids in
            # local.json), whose audio metadata is appended to
            # state/channel_songs.jsonl for later Spotify matching.
            # Never queue/wake/reply — a busy channel must not burn
            # agent tokens. Bot API gives no channel history; only new
            # posts arrive here.
            edited = update.get("edited_message") or update.get("edited_channel_post")
            if isinstance(edited, dict):
                result = self.store.ingest(update_id, None, drop_reason="edited_mirror_sync")
                if not result["duplicate"] and self.mirror_enabled:
                    try:
                        sys.path.insert(0, str(Path.home() / "workspace/bale-bridge"))
                        import mirror as _m
                        _m.sync_edit(_m.normalize("telegram", edited, update_id))
                    except Exception:
                        pass
                continue
            channel_post = update.get("channel_post")
            if isinstance(channel_post, dict):
                result = self.store.ingest(
                    update_id, None, drop_reason="channel_post_discovery")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                try:
                    sys.path.insert(0, str(Path.home() / "workspace/bale-bridge"))
                    import mirror as _m
                    self._mirror(_m.normalize("telegram", channel_post, update_id))
                except Exception:
                    pass
                self.store.record_channel_post(channel_post)
                counters["channel_posts"] += 1
                song = self.store.record_channel_song(
                    channel_post, cfg.music_channel_ids)
                if song and not song.get("duplicate"):
                    counters["channel_songs"] += 1
                continue
            if update.get("_album_merged"):
                result = self.store.ingest(
                    update_id, None, drop_reason="album_merged")
                counters["duplicates" if result["duplicate"]
                         else "dropped"] += 1
                continue
            event = normalize_reaction_update(update) \
                or normalize_poll_update(update)
            if event is not None:
                decision, reason = event_decision(event, cfg)
                if decision == "queue":
                    event["is_owner"] = event.get("from_id") in cfg.owner_ids
                    result = self.store.ingest(update_id, event)
                    counters["duplicates" if result["duplicate"]
                             else "queued"] += 1
                    if not result["duplicate"]:
                        self._signal(event)
                else:
                    result = self.store.ingest(
                        update_id, None, drop_reason=reason)
                    counters["duplicates" if result["duplicate"]
                             else "dropped"] += 1
                continue
            record = normalize_update(update)
            if record is not None and not self.store.is_seen(update_id):
                try:
                    sys.path.insert(0, str(Path.home() / "workspace/bale-bridge"))
                    import mirror as _m
                    self._mirror(_m.record_to_norm("telegram", record))
                except Exception:
                    pass
            if record is None:
                result = self.store.ingest(update_id, None,
                                           drop_reason="no_message")
                counters["dropped" if not result["duplicate"]
                         else "duplicates"] += 1
                continue
            # Bale bridge /link /unlink (owner private, instant)
            if (self.mirror_enabled and record.get("chat_type") == "private"
                    and record.get("from_id") in cfg.owner_ids
                    and (record.get("text") or "").strip().lower().split("@")[0]
                    .split()[0:1] and (record.get("text") or "").strip()
                    .lower().split()[0].split("@")[0] in ("/link", "/unlink", "/mirror", "/download", "/files")):
                result = self.store.ingest(update_id, None,
                                           drop_reason="instant_command/bale_link")
                if not result["duplicate"]:
                    try:
                        sys.path.insert(0, str(Path.home() / "workspace/bale-bridge"))
                        import features as _f
                        reply = _f.handle_command("telegram", record.get("from_id"),
                                                  record.get("text") or "")
                        if reply:
                            _cmd = (record.get("text") or "").strip().lower().split()[0].split("@")[0]
                            if _cmd == "/files":
                                import files_index as _FI
                                _t, _mk = _FI.list_view()
                                self.client.send_message(
                                    record.get("chat_id"), _t, rich=False,
                                    buttons=(_mk or {}).get("inline_keyboard"))
                            elif _cmd == "/mirror":
                                _t, _mk = _f.mirror_menu()
                                self.client.send_message(
                                    record.get("chat_id"), reply, rich=False,
                                    buttons=(_mk or {}).get("inline_keyboard"))
                            else:
                                self.client.send_message(record.get("chat_id"), reply)
                    except Exception:
                        pass
                counters["commands"] += 1
                continue
            # Bot-to-bot task board (batch 8, opt-in): [AGENT-TASK]
            # from another bot in an ALLOWLISTED group queues as a
            # task for the agent; quiet hours flag it, never reply
            # automatically. Other bot messages stay dropped.
            if (record.get("from_is_bot")
                    and getattr(cfg, "bot_task_board_enabled", False)
                    and record.get("chat_id") in cfg.group_ids):
                task = parse_agent_task(record.get("text") or "")
                if task is not None:
                    record["reason"] = "agent_task"
                    record["kind"] = "agent_task"
                    record["is_owner"] = False
                    record["agent_task"] = task
                    record["quiet_hours"] = in_quiet_hours(
                        getattr(cfg, "bot_task_quiet_hours", ""))
                    record["target_label"] = "agent-tasks"
                    result = self.store.ingest(update_id, record)
                    counters["duplicates" if result["duplicate"]
                             else "queued"] += 1
                    if not result["duplicate"] and not record["quiet_hours"]:
                        self._signal(record)
                    continue
            # Group moderation (batch 7): owner-only, allowlisted
            # group, reply-to-user (or numeric id), confirm-first.
            _mod = parse_owner_command(record.get("text") or "",
                                       cfg.bot_username)
            if (_mod and _mod[0] in MOD_COMMANDS
                    and record.get("chat_type") in ("group", "supergroup")
                    and record.get("chat_id") in cfg.group_ids
                    and record.get("from_id") in cfg.owner_ids
                    and not record.get("from_is_bot")):
                result = self.store.ingest(
                    update_id, None,
                    drop_reason=f"instant_command{_mod[0]}")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["commands"] += 1
                self._handle_mod_command(_mod[0], _mod[1], record, cfg)
                continue
            # Delete-own-message: owner replying to a bot message with
            # /delete, delete, حذف or پاک کن (or /delete <message_id>) in
            # private chat / an allowlisted group. Intercepted before the
            # contact relay and relevance so it never relays, queues, or
            # wakes the agent. Non-owners are dropped silently — they can
            # never delete anything through the bot.
            # Mini App web_app_data (owner-private only): read-only
            # by default; decide queues only if explicitly enabled
            # and never bypasses Muse app approvals.
            if record.get("web_app_data"):
                decision_rec, notice = (None, "Owner only 🐱")
                if (record.get("chat_type") == "private"
                        and record.get("from_id") in cfg.owner_ids
                        and not record.get("from_is_bot")):
                    decision_rec, notice = parse_web_app_data(record, cfg)
                if decision_rec is None:
                    result = self.store.ingest(
                        update_id, None, drop_reason="miniapp_readonly")
                    if result["duplicate"]:
                        counters["duplicates"] += 1
                        continue
                    counters["commands"] += 1
                    try:
                        self.client.send_message(
                            record.get("chat_id"), notice,
                            reply_to_message_id=record.get("message_id"))
                    except Exception:
                        pass
                    continue
                record.update(decision_rec)
                record["is_owner"] = True
                result = self.store.ingest(update_id, record)
                counters["duplicates" if result["duplicate"]
                         else "queued"] += 1
                if not result["duplicate"]:
                    self._signal(record)
                continue
            delete_form = parse_delete_command(record.get("text") or "",
                                               cfg.bot_username)
            if delete_form is not None and not record.get("from_is_bot"):
                result = self.store.ingest(
                    update_id, None, drop_reason="instant_command/delete")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["commands"] += 1
                self._handle_delete_command(delete_form, record, cfg)
                continue
            # Owner replying to a forwarded approved-contact message:
            # relay it back to that contact instantly, no agent wake.
            # (Commands still win, so /cancel etc. keep working.)
            if (record.get("chat_type") == "private"
                    and record.get("from_id") in cfg.owner_ids
                    and not record.get("from_is_bot")
                    and record.get("reply_to_message_id")
                    and not (record.get("text") or "").strip().startswith("/")):
                relay = self.store.get_relay(
                    record.get("chat_id"), record.get("reply_to_message_id"))
                if relay:
                    result = self.store.ingest(
                        update_id, None, drop_reason="owner_relay_reply")
                    if result["duplicate"]:
                        counters["duplicates"] += 1
                        continue
                    counters["commands"] += 1
                    self._relay_owner_reply(record, relay, cfg)
                    continue
            # Instant commands: owner private chat only, answered directly
            # by the listener without queueing or waking the agent.
            # /link <url>: queue as link analysis (owner-private).
            if (record.get("chat_type") == "private"
                    and record.get("from_id") in cfg.owner_ids
                    and not record.get("from_is_bot")
                    and (record.get("text") or "").strip().lower()
                    .startswith("/link ")):
                record["text"] = (record.get("text") or "").strip()[6:].strip()
            parsed = parse_owner_command(record.get("text") or "",
                                         cfg.bot_username)
            command, command_arg = parsed if parsed else (None, "")
            if (command and record.get("chat_type") == "private"
                    and record.get("from_id") in cfg.owner_ids
                    and not record.get("from_is_bot")):
                result = self.store.ingest(
                    update_id, None, drop_reason=f"instant_command{command}")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["commands"] += 1
                self._handle_instant_command(command, record, cfg,
                                             command_arg)
                continue
            if (command == "/start"
                    and record.get("chat_type") == "private"
                    and record.get("from_id") not in cfg.owner_ids
                    and record.get("from_id") in cfg.approved_contact_ids
                    and not record.get("from_is_bot")):
                result = self.store.ingest(
                    update_id, None, drop_reason="instant_command/start")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["commands"] += 1
                entry = self.store.get_contact(int(record["from_id"])) or {}
                language = entry.get("language") or detect_language(
                    record.get("text") or "",
                    record.get("from_language_code"))
                try:
                    self.client.send_message(
                        record.get("chat_id"),
                        contact_text("approved", language),
                        reply_to_message_id=record.get("message_id"))
                except Exception as exc:
                    log.warning("approved /start notice failed: %s", exc)
                continue
            if (record.get("chat_type") == "private"
                    and record.get("from_id") in cfg.owner_ids
                    and not record.get("from_is_bot")
                    and time.time() < self._awaiting_reminder_until
                    and (record.get("text") or "").strip()
                    and not (record.get("text") or "").strip().startswith("/")):
                self._awaiting_reminder_until = 0.0
                result = self.store.ingest(
                    update_id, None, drop_reason="ui_reminder")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["commands"] += 1
                try:
                    text = self._add_reminder(record["text"].strip(),
                                              record.get("chat_id"))
                    screen, buttons = self._menu_screen("reminders", cfg)
                    self.client.send_message(
                        record.get("chat_id"), f"{text}\n\n{screen}",
                        buttons=buttons)
                except Exception as exc:
                    log.warning("ui reminder failed: %s", exc)
                continue
            if (record.get("chat_type") == "private"
                    and record.get("from_id") in cfg.owner_ids
                    and not record.get("from_is_bot")
                    and time.time() < self._awaiting_post_until
                    and (record.get("text") or "").strip()
                    and not (record.get("text") or "").strip().startswith("/")):
                self._awaiting_post_until = 0.0
                result = self.store.ingest(
                    update_id, None, drop_reason="ui_post")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["commands"] += 1
                try:
                    text = self._post_command(record["text"].strip())
                    screen, buttons = self._menu_screen("channels", cfg)
                    self.client.send_message(
                        record.get("chat_id"), f"📢 {text}\n\n{screen}",
                        buttons=buttons)
                except Exception as exc:
                    log.warning("ui post failed: %s", exc)
                continue
            # Fast-lane small talk (batch 9, opt-in default OFF):
            # owner-private canned greetings answered instantly, no
            # agent wake; external API only if separately enabled +
            # env key/URL, failure falls through to normal queue.
            if (getattr(cfg, "fast_lane_enabled", False)
                    and record.get("chat_type") == "private"
                    and record.get("from_id") in cfg.owner_ids
                    and not record.get("from_is_bot")
                    and not record.get("reply_to_message_id")):
                _fl = fast_lane_reply(record.get("text") or "")
                if _fl is None and getattr(
                        cfg, "fast_lane_external_enabled", False):
                    _fl = fast_lane_external(
                        record.get("text") or "", enabled=True)
                if _fl:
                    result = self.store.ingest(
                        update_id, None, drop_reason="fast_lane")
                    if result["duplicate"]:
                        counters["duplicates"] += 1
                        continue
                    counters["commands"] += 1
                    try:
                        self.client.send_message(
                            record.get("chat_id"), _fl,
                            reply_to_message_id=record.get("message_id"))
                    except Exception as exc:
                        log.warning("fast-lane reply failed: %s", exc)
                    continue
            # Pairing-code lock (batch 8, opt-in default OFF): when
            # enabled, unpaired owner-private chat is not queued;
            # /pair <code> (instant command above) pairs it.
            if (getattr(cfg, "pairing_lock_enabled", False)
                    and record.get("chat_type") == "private"
                    and record.get("from_id") in cfg.owner_ids
                    and not record.get("from_is_bot")
                    and not PairingLock(self.store.dir).is_paired(
                        record.get("chat_id"))):
                result = self.store.ingest(
                    update_id, None, drop_reason="pairing_lock")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["commands"] += 1
                try:
                    self.client.send_message(
                        record.get("chat_id"),
                        "🔐 Pairing lock is on. Generate a code "
                        "locally (worker.py pairing-lock new) and "
                        "send /pair <code> here.",
                        reply_to_message_id=record.get("message_id"))
                except Exception as exc:
                    log.warning("pairing notice failed: %s", exc)
                continue
            contact = None
            if (record.get("chat_type") == "private"
                    and record.get("from_id") not in cfg.owner_ids
                    and record.get("from_id")):
                contact = self.store.get_contact(int(record["from_id"]))
            decision, reason = relevance(
                record, cfg, pairing_active=self.store.pairing_active(),
                contact=contact)
            if decision == "adopt":
                # First-owner adoption: only reachable while the agent-created
                # pairing flag is active and no owner exists yet.
                cfg.adopt_owner(int(record["from_id"]))
                self.store.disable_pairing()
                counters["adopted"] += 1
                log.info("adopted first owner user_id=%s via pairing",
                         record["from_id"])
                decision, reason = "queue", "pairing_first_owner"
                cfg = self.config_loader()
            if decision == "queue" and reason == "contact_chat":
                blocked = self._chat_limit_block(record, cfg)
                if blocked:
                    result = self.store.ingest(
                        update_id, None, drop_reason=blocked)
                    counters["duplicates" if result["duplicate"]
                             else "dropped"] += 1
                    continue
            if decision == "queue":
                record["reason"] = reason
                record["is_owner"] = record.get("from_id") in cfg.owner_ids
                # Link analysis (like Luna): owner-private URL message
                # queues with link_analysis + urls; bridge never
                # fetches the URL itself (agent opens it, blocked
                # private/credential URLs refused agent-side).
                if (reason == "owner_private"
                        and getattr(cfg, "link_analysis", True)):
                    _link = link_analysis_payload(
                        record.get("text") or "",
                        record.get("caption") or "",
                        record.get("entities"))
                    if _link:
                        record["kind"] = "link_analysis"
                        record["link_analysis"] = _link
                        record["urls"] = _link["urls"]
                # Side-chat routing label + rotation/short memory +
                # ambient context (batches 7+8).
                _routes = RouteStore(self.store.dir)
                _label = _routes.current(record.get("chat_id"))
                if reason == "owner_private":
                    _rotated = maybe_rotate(
                        _routes, ShortMemory(self.store.dir),
                        record.get("chat_id"),
                        record.get("text") or record.get("caption") or "",
                        every=getattr(cfg, "chat_rotation_messages", 0))
                    if _rotated:
                        _label = _rotated
                        record["rotated_to"] = _rotated
                    record["short_memory"] = ShortMemory(
                        self.store.dir).recent_texts()
                record["target_label"] = _label
                record["side_chat"] = _label
                _topic = (TopicLabels(self.store.dir).label_for(
                    record.get("chat_id"),
                    record.get("message_thread_id"))
                    or (getattr(cfg, "topic_labels", {}) or {}).get(
                        f"{record.get('chat_id')}:"
                        f"{record.get('message_thread_id')}"))
                if _topic:
                    record["topic_label"] = _topic
                if (getattr(cfg, "ambient_group_buffer", False)
                        and record.get("chat_type") in ("group", "supergroup")):
                    record["ambient_context"] = AmbientBuffer(
                        self.store.dir,
                        max_items=getattr(cfg, "ambient_buffer_max", 50),
                    ).recent(record.get("chat_id"))
                if reason in ("contact_request", "contact_pending",
                              "approved_contact"):
                    # Third-party content: never downloaded/inspected by
                    # the agent; it is only relayed after owner approval.
                    record["needs_download"] = False
                    record["needs_transcription"] = False
                    record["text"] = (record.get("text") or "")[:CONTACT_TEXT_CAP]
                    record["caption"] = (record.get("caption") or "")[:CONTACT_TEXT_CAP]
                result = self.store.ingest(update_id, record)
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["queued"] += 1
                if reason in ("contact_request", "contact_pending",
                              "approved_contact"):
                    registered = self.store.register_contact_message(
                        record, reason)
                    record["contact_overflow"] = bool(
                        registered["entry"].get("overflow"))
                    if registered["notice"] or (
                            command == "/start"
                            and reason in ("contact_request",
                                           "contact_pending")):
                        # /start always gets the explanation in the
                        # person's own language, even while a request
                        # is already pending.
                        self._contact_notice(
                            record, {**registered,
                                     "notice": registered["notice"]
                                     or "request"})
                self._signal(record)
                if (getattr(cfg, "auto_transcribe", False)
                        and record.get("needs_transcription")
                        and record.get("is_owner")):
                    threading.Thread(
                        target=self._auto_transcribe,
                        args=(dict(record), cfg), daemon=True,
                        name=f"transcribe-{update_id}").start()
            else:
                if (reason == "group_not_addressed"
                        and getattr(cfg, "ambient_group_buffer", False)
                        and not record.get("from_is_bot")):
                    AmbientBuffer(
                        self.store.dir,
                        max_items=getattr(cfg, "ambient_buffer_max", 50),
                    ).append(record)
                result = self.store.ingest(update_id, None, drop_reason=reason)
                counters["duplicates" if result["duplicate"] else "dropped"] += 1
        return counters

    def _relay_owner_reply(self, record: dict, relay: dict,
                           cfg: Config) -> None:
        """Send the owner's reply to the approved contact it answers."""
        owner_chat = record.get("chat_id")
        contact_id = relay.get("contact_id")
        entry = self.store.get_contact(int(contact_id)) or {}
        label = entry.get("name") or "the contact"
        if entry.get("username"):
            label += f" (@{entry['username']})"
        try:
            if contact_id not in cfg.approved_contact_ids \
                    and entry.get("status") != "approved":
                self.client.send_message(
                    owner_chat,
                    f"⚠️ {label} isn't an approved contact anymore, "
                    f"so I didn't send that.",
                    reply_to_message_id=record.get("message_id"))
                return
            text = (record.get("text") or record.get("caption")
                    or "").strip()
            if record.get("media"):
                # Forward the owner's media message itself (photo, voice,
                # file...) so it arrives intact.
                self.client.forward_message(
                    contact_id, owner_chat, record.get("message_id"))
            elif text:
                prefix = "حسین" if any("\u0600" <= ch <= "\u06ff"
                                       for ch in text) else "the owner"
                self.client.send_message(
                    contact_id, f"{prefix}: {text}",
                    reply_to_message_id=relay.get("contact_message_id"))
            else:
                self.client.send_message(
                    owner_chat,
                    "⚠️ That reply had no text or media I can relay.",
                    reply_to_message_id=record.get("message_id"))
                return
            self.client.send_message(
                owner_chat, f"📨 Sent to {label}.",
                reply_to_message_id=record.get("message_id"))
        except tg.RateLimitError as exc:
            log.warning("owner relay stopped by 429 (retry_after=%ss)",
                        exc.retry_after)
        except Exception as exc:
            log.warning("owner relay reply failed: %s", exc)
            try:
                self.client.send_message(
                    owner_chat,
                    f"⚠️ Couldn't send that to {label}: {exc}",
                    reply_to_message_id=record.get("message_id"))
            except Exception:
                pass

    def _contact_notice(self, record: dict, registered: dict,
                        text: str | None = None) -> None:
        """Instant explanation to an unapproved sender (no agent wake)."""
        try:
            self.client.send_message(
                record.get("chat_id"),
                text or contact_text(registered["notice"],
                                     registered["entry"].get("language")),
                reply_to_message_id=record.get("message_id"))
        except tg.RateLimitError as exc:
            log.warning("contact notice stopped by 429 (retry_after=%ss)",
                        exc.retry_after)
        except Exception as exc:
            log.warning("contact notice failed: %s", exc)

    # -- inline-button menu UI (owner private chat) --------------------
    @staticmethod
    def _btn(text, data):
        return {"text": text, "callback_data": data}

    def _menu_screen(self, name, cfg=None):
        b = self._btn
        back = [b("🏠 منوی اصلی", "pishi:ui:main")]
        if name == "status":
            summary = self.store.summary()
            counts = summary.get("counts") or {}
            contacts = self.store.contacts_summary()
            text = ("📊 وضعیت پل\n"
                    "━━━━━━━━━━\n"
                    f"🟢 listener فعاله\n"
                    f"Queue: pending={counts.get('pending', 0)} "
                    f"claimed={counts.get('claimed', 0)} "
                    f"handled={counts.get('handled', 0)}\n"
                    f"📥 در صف: {counts.get('pending', 0)} · "
                    f"⚙️ در حال انجام: {counts.get('claimed', 0)} · "
                    f"✅ انجام‌شده: {counts.get('handled', 0)}\n"
                    f"🔑 دسترسی گفتگو: {len(getattr(cfg, 'chat_contact_ids', []) or []) if cfg else 0} نفر\n"
                    f"👥 مخاطب‌ها: تأییدشده {contacts.get('approved', 0)} · "
                    f"در انتظار {contacts.get('pending', 0)}\n"
                    f"📢 کانال‌ها: {len(self.store.list_channels())}\n"
                    f"⏱ آپتایم: {int(time.time() - self.started_at)} ثانیه")
            return text, [[b("🔄 تازه‌سازی", "pishi:ui:status")], back]
        if name == "help":
            text = ("❓ راهنمای پیشی 🐱\n"
                    "━━━━━━━━━━\n"
                    "💬 فقط پیام بفرست؛ همین‌جا جواب می‌دم.\n"
                    "👀 یعنی پیامت رو دیدم و دارم روش کار می‌کنم.\n"
                    "👥 مخاطب تأییدشده: پیامش برای تو فوروارد می‌شه.\n"
                    "🏠 از دکمه‌های منو وضعیت، مخاطب‌ها و کانال‌ها رو مدیریت کن.\n"
                    "⌨️ کامندها هم هنوز کار می‌کنن: /start /status /cancel")
            return text, [back]
        if name == "contacts":
            contacts = self.store.list_contacts()
            if not contacts:
                return ("👥 مخاطب‌ها\n━━━━━━━━━━\n"
                        "هنوز کسی از طریق ربات درخواست نداده."), [back]
            lines = ["👥 مخاطب‌ها", "━━━━━━━━━━"]
            rows = []
            icons = {"approved": "✅", "pending": "⏳", "declined": "🚫"}
            for entry in contacts[:10]:
                label = entry.get("name") or "ناشناس"
                if entry.get("username"):
                    label += f" @{entry['username']}"
                lines.append(f"{icons.get(entry.get('status'), '•')} {label}")
                uid = entry.get("user_id")
                if entry.get("status") == "pending":
                    rows.append([b(f"✅ تأیید {label}"[:60],
                                   f"pishi:contact:approve:{uid}"),
                                 b("🚫 رد", f"pishi:contact:decline:{uid}")])
                elif entry.get("status") == "approved":
                    rows.append([b(f"🗑 لغو تأیید {label}"[:60],
                                   f"pishi:contact:revoke:{uid}")])
            rows.append(back)
            return "\n".join(lines), rows
        if name == "access":
            contacts = self.store.list_contacts()
            chat_ids = set(getattr(cfg, "chat_contact_ids", []) or []) \
                if cfg else set()
            lines = ["🔑 دسترسی گفتگو با پیشی", "━━━━━━━━━━",
                     "به هر کی دسترسی بدی، مستقیم با من صحبت می‌کنه؛",
                     "جواب‌های معمولی می‌گیره، بدون اطلاعات شخصی تو",
                     "و بدون اجازهٔ کار حساس. 👇"]
            rows = []
            if not contacts:
                lines.append("")
                lines.append("هنوز کسی به ربات پیام نداده. ازش بخواه")
                lines.append("به @YourBot پیام بده تا اینجا بیاد.")
            for entry in contacts[:10]:
                label = entry.get("name") or "ناشناس"
                if entry.get("username"):
                    label += f" @{entry['username']}"
                uid = entry.get("user_id")
                if uid in chat_ids:
                    lines.append(f"💬 {label} — دسترسی داره")
                    rows.append([b(f"🔇 قطع دسترسی {label}"[:60],
                                   f"pishi:access:toggle:{uid}")])
                    limit = (getattr(cfg, "chat_limits", {}) or {}).get(
                        str(uid), {}) if cfg else {}
                    cap = limit.get("daily_cap", 50)
                    cap_label = "نامحدود" if not cap else f"{cap}/روز"
                    exp = limit.get("expires_at")
                    exp_label = (time.strftime("%m/%d", time.localtime(exp))
                                 if exp else "بدون انقضا")
                    lines.append(f"   🛡️ سقف: {cap_label} · انقضا: {exp_label}")
                    rows.append([
                        b("🛡️ تغییر سقف روزانه", f"pishi:limit:cap:{uid}"),
                        b("⏳ انقضای ۷روزه", f"pishi:limit:exp:{uid}")])
                else:
                    lines.append(f"• {label}")
                    rows.append([b(f"💬 دسترسی بده به {label}"[:60],
                                   f"pishi:access:toggle:{uid}")])
            rows.append(back)
            return "\n".join(lines), rows
        if name == "quick":
            return ("⚡ اکشن‌های سریع\n━━━━━━━━━━\n"
                    "یکی رو بزن، بقیه‌ش با من:"), [
                [b("📰 خلاصهٔ امروز", "pishi:quick:news"),
                 b("🌤️ هوا چطوره؟", "pishi:quick:weather")],
                [b("💡 یه ایده بده", "pishi:quick:idea"),
                 b("🗓️ برنامهٔ امروزم", "pishi:quick:plan")],
                [b("🔗 بررسی لینک", "pishi:quick:link")],
                [b("🎙️ جواب صوتی: " + ("روشن ✅" if getattr(cfg, "voice_reply", False) else "خاموش"),
                   "pishi:ui:voice_toggle")],
                [b("🗣️ صدای فارسی: " + {"gemini": "Gemini Kore", "piper": "Piper آفلاین سریع"}.get(getattr(cfg, "voice_engine_fa", "pocket"), "pocket آفلاین"),
                   "pishi:ui:voice_engine_toggle")],
                back]
        if name == "reminders":
            items = self._load_reminders()
            lines = ["⏰ یادآوری‌ها", "━━━━━━━━━━"]
            rows = [[b("➕ یادآوری جدید", "pishi:ui:reminder_new")]]
            if not items:
                lines.append("هنوز یادآوری‌ای نداری.")
            for item in items[:10]:
                when = time.strftime("%m/%d %H:%M",
                                     time.localtime(item["due_at"]))
                lines.append(f"• {when} — {item['text'][:60]}")
                rows.append([b(f"🗑 حذف: {item['text'][:40]}",
                               f"pishi:rem:del:{item['id']}")])
            rows.append(back)
            return "\n".join(lines), rows
        if name == "channels":
            channels = self.store.list_channels()
            if not channels:
                return ("📢 کانال‌ها\n━━━━━━━━━━\n"
                        "هنوز کانالی شناخته نشده. ربات رو ادمین کانال کن "
                        "و یه پست بذار تا اینجا بیاد."), [back]
            lines = ["📢 کانال‌ها", "━━━━━━━━━━"]
            rows = [[b("✍️ پست جدید", "pishi:ui:post_new")]]
            music_ids = set(getattr(cfg, "music_channel_ids", []) or [])
            for ch in channels:
                label = ch.get("title") or "بدون عنوان"
                if ch.get("username"):
                    label += f" @{ch['username']}"
                is_music = ch.get("chat_id") in music_ids
                lines.append(f"• {label}" + (" 🎵" if is_music else ""))
                rows.append([b(
                    ("🔇 قطع گرفتن موسیقی " if is_music
                     else "🎵 گرفتن موسیقی ") + label[:40],
                    f"pishi:music:toggle:{ch.get('chat_id')}")])
            songs = self.store.list_channel_songs(5)
            if songs["count"]:
                lines.append(f"🎵 آهنگ‌های گرفته‌شده: {songs['count']}")
                for song in songs["songs"][:5]:
                    lines.append("   ♪ " + " - ".join(
                        str(x) for x in (song.get("performer"),
                                         song.get("title")) if x))
            rows.append(back)
            return "\n".join(lines), rows
        if name == "cancel":
            return ("⛔ لغو درخواست‌های در صف\n━━━━━━━━━━\n"
                    "همهٔ درخواست‌های در صف و در حال انجام این چت "
                    "لغو بشن؟"), [
                [b("✅ بله، لغو کن", "pishi:ui:cancel_yes"),
                 b("↩️ نه، برگرد", "pishi:ui:main")]]
        text = ("🐱 سلام حسین! من پیشی‌ام ✨\n"
                "━━━━━━━━━━\n"
                "💬 هر کاری داشتی همین‌جا بگو، یا از منوی زیر انتخاب کن:")
        return text, [
            [b("📊 وضعیت", "pishi:ui:status"),
             b("👥 مخاطب‌ها", "pishi:ui:contacts")],
            [b("📢 کانال‌ها", "pishi:ui:channels"),
             b("❓ راهنما", "pishi:ui:help")],
            [b("⚡ اکشن‌های سریع", "pishi:ui:quick"),
             b("⏰ یادآوری‌ها", "pishi:ui:reminders")],
            [b("🔑 دسترسی گفتگو", "pishi:ui:access"),
             b("⛔ لغو صف", "pishi:ui:cancel")]]

    def _handle_mirror_link_callback(self, callback, cfg):
        """mirror_link:ok/no:<id> — confirm/decline a channel/group link
        the owner sent to his 2nd account. Owner-private only; first
        decision (Bale or Telegram) wins, other side edited to result."""
        sender = callback.get("from") or {}
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        if (sender.get("id") not in cfg.owner_ids or sender.get("is_bot")
                or chat.get("type") != "private"):
            return
        try:
            sys.path.insert(0, str(Path.home() / "workspace/bale-bridge"))
            import pending_links as P
            parsed = P.parse_callback(str(callback.get("data") or ""))
            if not parsed:
                return
            approve, pid = parsed
            record, text = P.decide(pid, approve)
            try:
                self.client.answer_callback_query(
                    callback.get("id"),
                    "✅ میرور شد" if approve and record else "انجام شد")
            except Exception:
                pass
            try:
                self.client.edit_message_text(
                    text, chat_id=chat.get("id"),
                    message_id=message.get("message_id"),
                    buttons=[], rich=False)
            except Exception:
                self.client.send_message(chat.get("id"), text, rich=False)
            if record and record.get("bale_msg_id"):
                try:
                    import importlib.util
                    p = (Path.home() / "workspace/custom-connectors/"
                         "custom.bale-bot/bin/bale.py")
                    spec = importlib.util.spec_from_file_location("bale_lw", p)
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    mod.BaleClient().edit_message(
                        333333333, record["bale_msg_id"], text)
                except Exception:
                    pass
        except Exception as exc:
            log.warning("mirror link callback failed: %s", exc)

    def _handle_ui_callback(self, callback, cfg):
        sender = callback.get("from") or {}
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        data = str(callback.get("data") or "")
        if (sender.get("id") not in cfg.owner_ids or sender.get("is_bot")
                or chat.get("type") != "private"):
            return
        chat_id, message_id = chat.get("id"), message.get("message_id")
        notice = "✓"
        try:
            if data.startswith("pishi:music:toggle:"):
                channel_id = int(data.rsplit(":", 1)[-1])
                if channel_id not in {c.get("chat_id")
                                      for c in self.store.list_channels()}:
                    raise ValueError("unknown channel")
                enabled = channel_id not in cfg.music_channel_ids
                cfg.set_music_channel(channel_id, enabled)
                notice = "🎵 روشن شد" if enabled else "🔇 خاموش شد"
                screen, buttons = self._menu_screen("channels", cfg)
            elif data.startswith("pishi:rem:del:"):
                rid = data.rsplit(":", 1)[-1]
                items = [i for i in self._load_reminders()
                         if str(i.get("id")) != rid]
                self._save_reminders(items)
                notice = "🗑 حذف شد"
                screen, buttons = self._menu_screen("reminders", cfg)
            elif data.startswith("pishi:limit:"):
                _, _, kind, uid = data.split(":", 3)
                user_id = int(uid)
                if kind == "cap":
                    current = (cfg.chat_limits.get(str(user_id)) or {}).get(
                        "daily_cap", 50)
                    nxt = {50: 10, 10: 200, 200: 0, 0: 50}.get(current, 50)
                    cfg.set_chat_limit(user_id, daily_cap=nxt)
                    notice = "🛡️ سقف عوض شد"
                else:
                    current_exp = (cfg.chat_limits.get(str(user_id))
                                   or {}).get("expires_at")
                    cfg.set_chat_limit(
                        user_id,
                        expires_at=None if current_exp
                        else time.time() + 7 * 86400)
                    notice = "⏳ انقضا عوض شد"
                screen, buttons = self._menu_screen("access", cfg)
            elif data == "pishi:ui:voice_engine_toggle":
                # Cycle: Gemini Kore -> Piper آفلاین سریع ->
                # pocket آفلاین -> Gemini Kore ...
                cfg.set_voice_engine_fa(
                    {"gemini": "piper", "piper": "pocket"}.get(
                        cfg.voice_engine_fa, "gemini"))
                notice = "🗣️ " + {"gemini": "Gemini Kore",
                                   "piper": "Piper آفلاین سریع"}.get(
                                       cfg.voice_engine_fa, "pocket آفلاین")
                screen, buttons = self._menu_screen("quick", cfg)
            elif data == "pishi:ui:voice_toggle":
                cfg.set_voice_reply(not cfg.voice_reply)
                notice = "🎙️ روشن شد" if cfg.voice_reply else "🔇 خاموش شد"
                screen, buttons = self._menu_screen("quick", cfg)
            elif data == "pishi:ui:reminder_new":
                self._awaiting_reminder_until = time.time() + 300
                notice = "⏰"
                screen = ("⏰ یادآوری رو این‌طوری بفرست:\n"
                          "• «۱۰ دقیقه دیگه به یاشار زنگ بزن»\n"
                          "• «۲ ساعت دیگه جلسه»\n"
                          "• «ساعت ۱۸:۳۰ دارو»")
                buttons = [[self._btn("↩️ انصراف", "pishi:ui:reminders")]]
            elif data.startswith("pishi:access:toggle:"):
                user_id = int(data.rsplit(":", 1)[-1])
                enabled = user_id not in cfg.chat_contact_ids
                cfg.set_chat_contact(user_id, enabled)
                if enabled:
                    approve_contact(self.store, cfg, self.client, user_id)
                    notice = "💬 دسترسی داده شد"
                    try:
                        self.client.send_message(
                            user_id,
                            "🐱 سلام! من پیشی‌ام. حسین بهت دسترسی گفتگو "
                            "داد؛ از حالا می‌تونی مستقیم باهام صحبت کنی ✨")
                    except Exception:
                        pass
                else:
                    notice = "🔇 دسترسی قطع شد"
                screen, buttons = self._menu_screen("access", cfg)
            elif data.startswith("pishi:contact:"):
                _, _, action, uid = data.split(":", 3)
                user_id = int(uid)
                if action == "approve":
                    approve_contact(self.store, cfg, self.client, user_id)
                    notice = "✅ تأیید شد"
                elif action == "decline":
                    decline_contact(self.store, cfg, self.client, user_id)
                    notice = "🚫 رد شد"
                elif action == "revoke":
                    revoke_contact(self.store, cfg, user_id)
                    notice = "🗑 لغو شد"
                screen, buttons = self._menu_screen("contacts", cfg)
            else:
                action = data.rsplit(":", 1)[-1]
                if action == "cancel_yes":
                    result = self.store.cancel_chat(chat_id)
                    notice = "⛔ لغو شد"
                    screen = (f"⛔ {result['cancelled']} درخواست لغو شد.\n"
                              "دیگه جواب داده نمی‌شن.")
                    buttons = [[self._btn("🏠 منوی اصلی", "pishi:ui:main")]]
                elif action == "post_new":
                    if not self.store.list_channels():
                        screen, buttons = self._menu_screen("channels", cfg)
                    else:
                        self._awaiting_post_until = time.time() + 300
                        notice = "✍️"
                        screen = ("✍️ متن پست رو بفرست تا توی کانال "
                                  "منتشرش کنم.\n(تا ۵ دقیقه منتظرم)")
                        buttons = [[self._btn("↩️ انصراف", "pishi:ui:channels")]]
                else:
                    screen, buttons = self._menu_screen(action, cfg)
            try:
                self.client.answer_callback_query(callback.get("id"), notice)
            except Exception:
                pass
            if message_id is not None:
                self.client.edit_message_text(
                    screen, chat_id=chat_id, message_id=message_id,
                    buttons=buttons)
            else:
                self.client.send_message(chat_id, screen, buttons=buttons)
        except Exception as exc:
            log.warning("ui callback failed: %s", exc)

    def _handle_delete_command(self, delete_form, record: dict,
                               cfg: Config) -> None:
        """Delete one of the bot's own messages at the owner's request.

        Reply form only deletes when the replied-to message is verifiably
        the bot's (reply_to_from_id == cfg.bot_id). The <message_id> form
        relies on Telegram: deleteMessage only succeeds for the bot's own
        messages (or with admin rights), and an API error is reported
        honestly, never as deleted. The owner's command message is then
        deleted too when possible. Non-owners, non-allowlisted groups,
        and group mistakes are silent; private mistakes get a short note.
        """
        message_id, persian, bulk_count, sweep = delete_form
        chat_id = record.get("chat_id")
        chat_type = record.get("chat_type")
        private = chat_type == "private"
        if record.get("from_id") not in cfg.owner_ids:
            return
        if not private and not (chat_type in ("group", "supergroup")
                                and chat_id in cfg.group_ids):
            return

        def note(en: str, fa: str) -> None:
            if private:
                self.client.send_message(
                    chat_id, fa if persian else en,
                    reply_to_message_id=record.get("message_id"))

        try:
            if sweep:
                self._delete_all_tracked(persian, record)
                return
            if bulk_count is not None:
                self._bulk_delete(bulk_count, persian, record)
                return
            if message_id is None:
                if not record.get("reply_to_message_id"):
                    note("Reply to one of my messages with /delete, "
                         "or use /delete <message_id>.",
                         "روی یکی از پیام‌های من با «حذف» ریپلای کن، "
                         "یا از /delete <message_id> استفاده کن.")
                    return
                if not cfg.bot_id or \
                        record.get("reply_to_from_id") != cfg.bot_id:
                    note("I can only delete my own messages.",
                         "فقط پیام‌های خودم رو می‌تونم حذف کنم.")
                    return
                message_id = record["reply_to_message_id"]
            try:
                self.client.delete_message(chat_id, message_id)
            except tg.RateLimitError:
                raise
            except Exception as exc:
                log.warning("deleteMessage failed chat=%s msg=%s: %s",
                            chat_id, message_id, exc)
                note(f"Couldn't delete that message: {exc}",
                     f"نتونستم اون پیام رو حذف کنم: {exc}")
                return
            # Best-effort: remove the owner's command message too.
            try:
                if record.get("message_id") != message_id:
                    self.client.delete_message(
                        chat_id, record.get("message_id"))
            except tg.RateLimitError:
                raise
            except Exception:
                pass
            self.client.send_message(
                chat_id, "حذف شد 🗑️" if persian else "Deleted 🗑️",
                message_thread_id=record.get("message_thread_id"))
        except tg.RateLimitError as exc:
            log.warning("delete stopped by 429 (retry_after=%ss)",
                        exc.retry_after)
        except Exception as exc:
            log.warning("delete command failed: %s", exc)

    def _delete_all_tracked(self, persian: bool, record: dict) -> None:
        """'Delete (all) your messages': every tracked bot message here.

        Every send path records its ids (listener/worker TrackedClient,
        tg.py CLI, voice_reply), kept >=5000 per chat, so this removes
        everything the bot sent in this chat since tracking began — no
        count cap. Honest deleted/failed count; 429 stops and reports
        partial progress. (Pre-tracking history is not reachable this
        way; worker.py delete-sweep is the explicit, safety-checked
        route for that.)
        """
        chat_id = record.get("chat_id")
        ids = [m for m in self.store.recent_sent_messages(chat_id, 5000)
               if m != record.get("message_id")]
        deleted = failed = 0
        rate_limited = False
        for mid in ids:
            try:
                self.client.delete_message(chat_id, mid)
                deleted += 1
            except tg.RateLimitError:
                rate_limited = True
                break
            except Exception as exc:
                failed += 1
                log.warning("delete-all deleteMessage failed chat=%s "
                            "msg=%s: %s", chat_id, mid, exc)
        try:
            self.client.delete_message(chat_id, record.get("message_id"))
        except Exception:
            pass
        if persian:
            text = f"همه پیام‌هام رو اینجا حذف کردم: {deleted} تا 🗑️"
            if failed:
                text += f" ({failed} تا نشد)"
            if rate_limited:
                text += " — تلگرام محدودم کرد، بقیه موند"
        else:
            text = f"Deleted all my messages here: {deleted} 🗑️"
            if failed:
                text += f" ({failed} couldn't be deleted)"
            if rate_limited:
                text += " — Telegram rate-limited me, the rest remain"
        self.client.send_message(
            chat_id, text,
            message_thread_id=record.get("message_thread_id"))

    def _bulk_delete(self, count: int, persian: bool,
                     record: dict) -> None:
        """Delete the bot's recent tracked messages in this chat.

        Honest count: successes and failures are both reported (messages
        older than ~48h may refuse deletion). A 429 stops immediately
        with no further API calls. The owner's command message is
        deleted too when possible; the confirmation itself is tracked,
        so a later bulk delete removes it as well.
        """
        chat_id = record.get("chat_id")
        ids = [m for m in self.store.recent_sent_messages(chat_id, count)
               if m != record.get("message_id")]
        if not ids:
            self.client.send_message(
                chat_id,
                "پیام ثبت‌شده‌ای از من اینجا نیست 🗑️" if persian else
                "No tracked messages of mine here yet 🗑️",
                message_thread_id=record.get("message_thread_id"))
            return
        deleted = failed = 0
        for mid in ids:
            try:
                self.client.delete_message(chat_id, mid)
                deleted += 1
            except tg.RateLimitError:
                raise
            except Exception as exc:
                failed += 1
                log.warning("bulk deleteMessage failed chat=%s msg=%s: %s",
                            chat_id, mid, exc)
        try:
            self.client.delete_message(chat_id, record.get("message_id"))
        except tg.RateLimitError:
            raise
        except Exception:
            pass
        if persian:
            text = f"{deleted} پیامم رو حذف کردم 🗑️"
            if failed:
                text += f" ({failed} تا نشد)"
        else:
            text = f"Deleted {deleted} of my messages 🗑️"
            if failed:
                text += f" ({failed} couldn't be deleted)"
        self.client.send_message(
            chat_id, text,
            message_thread_id=record.get("message_thread_id"))

    def _handle_instant_command(self, command: str, record: dict,
                                cfg: Config | None = None,
                                arg: str = "") -> None:
        chat_id = record.get("chat_id")
        try:
            _, main_buttons = self._menu_screen("main", cfg)
            if command == "/start":
                # Bilingual greeting only (no command list); menu buttons
                # ride along so the owner can tap instead of typing.
                self.client.send_message(chat_id, OWNER_WELCOME_TEXT,
                                         buttons=main_buttons)
                return
            if command == "/help":
                self.client.send_message(chat_id, HELP_TEXT,
                                         buttons=main_buttons)
                return
            if command == "/status":
                text, buttons = self._menu_screen("status", cfg)
                self.client.send_message(chat_id, text, buttons=buttons)
                return
            if command == "/cancel":
                result = self.store.cancel_chat(chat_id)
                self.client.send_message(
                    chat_id,
                    f"Cancelled {result['cancelled']} queued/claimed "
                    "request(s) in this chat. They will not be answered.",
                    buttons=main_buttons)
                return
            if command == "/contacts":
                _, buttons = self._menu_screen("contacts", cfg)
                self.client.send_message(chat_id, self._contacts_text(),
                                         buttons=buttons)
                return
            if command == "/channels":
                _, buttons = self._menu_screen("channels", cfg)
                self.client.send_message(chat_id, self._channels_text(),
                                         buttons=buttons)
                return
            if command == "/screen":
                if not getattr(cfg, "screen_enabled", False):
                    self.client.send_message(
                        chat_id, "🖥️ /screen is off (screen_enabled). "
                        "It also needs a local headless browser on "
                        "the VM; no cloud-browser plumbing here.")
                    return
                url = (arg or "").strip()
                shot = take_screenshot(
                    url, self.store.dir / "screen" / "latest.png")
                if shot.get("ok"):
                    self.client.send_photo(chat_id, shot["path"],
                                           caption=url[:200])
                else:
                    self.client.send_message(
                        chat_id, f"🖥️ Screenshot failed: {shot.get('error')}")
                return
            if command == "/delete":
                self.client.send_message(
                    chat_id,
                    "Reply to one of my messages with /delete, "
                    "or use /delete <message_id>.",
                    reply_to_message_id=record.get("message_id"))
                return
            if command in OWNER_COMMANDS:
                self._handle_owner_command(command, arg, record, cfg)
                return
            if command in ("/approve", "/decline", "/revoke"):
                text = self._contact_command(command, arg, cfg)
            elif command == "/post":
                oc = OwnerCommands(self.store.dir, cfg)
                if oc.write_locked():
                    text = oc.t("write_blocked")
                elif getattr(cfg, "preview_confirm_writes", False) or arg.startswith("--preview "):
                    body = arg.removeprefix("--preview ").strip()
                    oc.set_preview({"kind": "post", "arg": body})
                    text = oc.t("preview", body=f"/post {body}")
                else:
                    text = self._post_command(arg)
            else:  # pragma: no cover
                return
            self.client.send_message(
                chat_id, text,
                reply_to_message_id=record.get("message_id"),
                buttons=main_buttons)
        except tg.RateLimitError as exc:
            log.warning("instant command reply stopped by 429 (retry_after=%ss)",
                        exc.retry_after)
        except Exception as exc:
            log.warning("instant command %s failed: %s", command, exc)


    def _handle_owner_command(self, command, arg, record, cfg):
        """Gap batch 5 owner-private commands; local files only."""
        chat_id = record.get("chat_id")
        oc = OwnerCommands(self.store.dir, cfg)
        arg = (arg or "").strip()
        if command == "/ping":
            beat = self.store.read_heartbeat() or {}
            age = max(0, int(time.time() - float(beat.get("ts", beat.get("at", time.time()))))) if beat else -1
            text = oc.t("pong", version=BRIDGE_VERSION, age=age,
                        pending=self.store.summary().get("pending", 0))
        elif command == "/version":
            text = oc.t("version", version=BRIDGE_VERSION)
        elif command == "/lock":
            oc.set_write_lock(True); text = oc.t("locked")
        elif command == "/unlock":
            oc.set_write_lock(False); text = oc.t("unlocked")
        elif command == "/language":
            if arg.lower() in ("en", "fa"):
                oc.set_language(arg.lower()); text = oc.t("lang", lang=arg.lower())
            elif not arg:
                text = oc.t("lang", lang=oc.language())
            else:
                text = oc.t("lang_bad")
        elif command == "/today":
            text = oc.today_text(self._load_reminders(),
                                 self.store.summary().get("pending", 0))
        elif command == "/goals":
            text = oc.goals_text()
        elif command == "/search":
            text = oc.search_text(arg)
        elif command == "/approvals":
            text = oc.approvals_text()  # read-only, never approves
        elif command == "/note":
            if not arg:
                text = oc.t("note_usage")
            elif arg.lower() == "list":
                notes = oc.notes()
                text = ("\n".join(f"📝 {n.get('text','')[:200]}" for n in notes[-20:])
                        if notes else oc.t("note_empty"))
            elif arg.lower() == "clear":
                oc.set_preview({"kind": "note_clear"})
                text = oc.t("preview", body=f"Clear {len(oc.notes())} note(s)")
            elif oc.write_locked():
                text = oc.t("write_blocked")
            elif getattr(cfg, "preview_confirm_writes", False):
                oc.set_preview({"kind": "note_add", "text": arg})
                text = oc.t("preview", body=f"📝 {arg}")
            else:
                text = oc.t("note_saved", count=oc.add_note(arg))
        elif command == "/quiz":
            poll = oc.quiz_poll(arg)
            self.client.send_poll(chat_id, poll["question"], poll["options"],
                                  is_quiz=True,
                                  correct_option_id=poll["correct_option_id"],
                                  explanation=poll["explanation"])
            return
        elif command == "/cancel-preview":
            text = oc.t("preview_dropped") if oc.take_preview() else oc.t("preview_none")
        elif command == "/confirm":
            preview = oc.take_preview()
            if not preview:
                text = oc.t("preview_none")
            elif oc.write_locked():
                text = oc.t("write_blocked")
            elif preview.get("kind") == "post":
                text = self._post_command(preview.get("arg", ""))
            elif preview.get("kind") == "note_add":
                text = oc.t("note_saved", count=oc.add_note(preview.get("text", "")))
            elif preview.get("kind") == "note_clear":
                text = f"🗑️ Cleared {oc.clear_notes()} note(s)."
            else:
                text = oc.t("preview_none")
        elif command in ("/chats", "/sessions"):
            text = RouteStore(self.store.dir).chats_text(chat_id)
        elif command == "/new":
            label = RouteStore(self.store.dir).new_session(chat_id, arg)
            text = (f"🧵 New side chat: {label}. Messages here now "
                    f"route with target_label={label}. /main to return.")
        elif command == "/main":
            RouteStore(self.store.dir).switch(chat_id, "main")
            text = "🏠 Back to main chat routing."
        elif command in ("/summarize", "/summary"):
            source = arg or record.get("reply_to_text") or ""
            if not source:
                ambient = AmbientBuffer(self.store.dir).recent(chat_id)
                source = "\n".join(
                    f"{r.get('from_name')}: {r.get('text')}"
                    for r in ambient)
            text = (summarize_text(source) if source else
                    "Reply to a message with /summarize, or "
                    "/summarize <text>.")
        elif command == "/pair":
            lock = PairingLock(self.store.dir)
            if lock.is_paired(chat_id):
                text = "🔐 This chat is already paired."
            elif arg and lock.try_pair(chat_id, arg):
                text = "🔐 Paired. Pairing lock satisfied for this chat."
            else:
                text = ("🔐 Pairing failed/expired. Generate a fresh "
                        "code locally: worker.py pairing-lock new")
        elif command in ("/keepawake", "/sleep", "/awake"):
            if command == "/awake":
                beat = self.store.read_heartbeat() or {}
                age = (int(time.time() - float(beat["ts"]))
                       if beat.get("ts") else -1)
                text = (f"🟢 Listener heartbeat {age}s old; desired "
                        f"mode: {keepawake_status(self.store.dir).get('mode', 'unset')}.\n"
                        + KEEP_AWAKE_NOTE)
            else:
                mode = "keepawake" if command == "/keepawake" else "sleep"
                set_keepawake(self.store.dir, mode)
                text = f"🌙 Desired mode recorded: {mode}.\n" + KEEP_AWAKE_NOTE
        elif command == "/console":
            text = ("🖥️ Web console: " + (
                f"enabled, read-only at http://127.0.0.1:"
                f"{getattr(cfg, 'web_console_port', 8788)}/ "
                "(localhost only — tunnel/VPN to view remotely)"
                if getattr(cfg, "web_console_enabled", False) else
                "disabled (config web_console_enabled). Localhost-only "
                "read-only dashboard when enabled."))
        elif command == "/webhook":
            text = ("🪝 Webhook-in: " + (
                f"enabled at http://127.0.0.1:"
                f"{getattr(cfg, 'webhook_in_port', 8787)}/webhook "
                "(localhost only, X-Webhook-Token from env)"
                if getattr(cfg, "webhook_in_enabled", False) else
                "disabled (config webhook_in_enabled + env "
                "TG_WEBHOOK_TOKEN). Localhost-only when enabled."))
        else:  # pragma: no cover
            return
        self.client.send_message(chat_id, text,
                                 reply_to_message_id=record.get("message_id"))

    def _handle_mod_command(self, command, arg, record, cfg):
        """Owner group moderation, confirm-first (batch 7)."""
        chat_id = record.get("chat_id")
        mod = Moderation(self.store.dir)
        try:
            if command == "/cancel-mod":
                mod.take_pending()
                text = "🗑️ Pending moderation dropped."
            elif command == "/confirm-mod":
                pending = mod.take_pending()
                if not pending or pending.get("chat_id") != chat_id:
                    text = "Nothing waiting for /confirm-mod."
                else:
                    text = execute_moderation(self.client, cfg, pending)
            else:
                kind = command.lstrip("/")
                user_id = record.get("reply_to_from_id")
                seconds = 3600
                parts = (arg or "").split()
                for part in parts:
                    if part.isdigit() and len(part) >= 5 and not user_id:
                        user_id = int(part)
                    elif part.isdigit():
                        seconds = max(60, min(86400 * 30, int(part) * 60))
                if not user_id:
                    text = (f"Reply to the user's message with "
                            f"{command} (or {command} <user_id>).")
                elif user_id in cfg.owner_ids or user_id == cfg.bot_id:
                    text = "⚠️ Refusing to moderate an owner/the bot."
                elif kind == "warn":
                    count = mod.warn(chat_id, user_id)
                    text = (f"⚠️ Warning {count} for "
                            f"{record.get('reply_to_from_name') or user_id}."
                            + (" Next step could be /mute."
                               if count >= 3 else ""))
                else:
                    mod.set_pending({"kind": kind, "chat_id": chat_id,
                                     "user_id": user_id,
                                     "seconds": seconds})
                    text = (f"👀 Confirm: {kind} user {user_id}"
                            + (f" for {seconds // 60} min"
                               if kind == "mute" else "")
                            + "? Send /confirm-mod within 2 minutes, "
                              "or /cancel-mod.")
            self.client.send_message(
                chat_id, text,
                reply_to_message_id=record.get("message_id"))
        except tg.RateLimitError as exc:
            log.warning("moderation stopped by 429 (retry_after=%ss)",
                        exc.retry_after)
        except Exception as exc:
            log.warning("moderation %s failed: %s", command, exc)
            try:
                self.client.send_message(
                    chat_id, f"⚠️ Moderation failed honestly: {exc}",
                    reply_to_message_id=record.get("message_id"))
            except Exception:
                pass

    # -- quick actions / reminders / limits ---------------------------
    QUICK_PROMPTS = {
        "news": "📰 خلاصهٔ مهم‌ترین خبرهای امروز رو کوتاه و فارسی بگو.",
        "weather": "🌤️ هوای امروز و فردا رو بگو؛ اگه شهرم رو نمی‌دونی بپرس.",
        "idea": "💡 یه ایدهٔ جالب و کاربردی برای امروزم بده.",
        "plan": "🗓️ کمکم کن امروزم رو برنامه‌ریزی کنم؛ اول بپرس چه کارهایی دارم.",
        "link": "🔗 لینکت رو بفرست تا بررسیش کنم و خلاصه‌ش رو بگم؛ "
                "بعدش دکمه‌های دانلود مدیا، متن کامل، ترجمه و ذخیره رو می‌بینی.",
    }

    def _quick_record(self, callback, cfg, update_id):
        sender = callback.get("from") or {}
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        key = str(callback.get("data") or "").rsplit(":", 1)[-1]
        if (sender.get("id") not in cfg.owner_ids or sender.get("is_bot")
                or chat.get("type") != "private"
                or key not in self.QUICK_PROMPTS):
            return None
        return {
            "update_id": update_id, "message_id": message.get("message_id"),
            "chat_id": chat.get("id"), "chat_type": "private",
            "from_id": sender.get("id"), "from_is_bot": False,
            "text": self.QUICK_PROMPTS[key], "reason": "owner_private",
            "is_owner": True, "quick_action": key,
        }

    def _link_action_record(self, callback, cfg, update_id):
        """Link button tap -> queued link_action (owner-private only).

        Close removes the keyboard instantly, queues nothing. Other
        actions queue with the original record's urls; download still
        needs explicit agent-side approval handling, never automatic.
        Returns None when handled/denied here.
        """
        sender = callback.get("from") or {}
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        parsed = parse_link_callback(callback.get("data") or "")
        if (parsed is None or sender.get("id") not in cfg.owner_ids
                or sender.get("is_bot") or chat.get("type") != "private"
                or chat.get("id") != sender.get("id")):
            try:
                self.client.answer_callback_query(
                    callback.get("id"), "Owner only 🐱")
            except Exception:
                pass
            return None
        action, origin_id = parsed
        if action == "close":
            try:
                self.client.answer_callback_query(callback.get("id"), "✖️")
                if message.get("message_id") is not None:
                    self.client.edit_message_reply_markup(
                        chat.get("id"), message.get("message_id"), [])
            except Exception as exc:
                log.warning("link close failed: %s", exc)
            return None
        origin = self.store.get_record(origin_id) or {}
        urls = origin.get("urls") or (
            (origin.get("link_analysis") or {}).get("urls") or [])
        return {
            "update_id": update_id, "message_id": message.get("message_id"),
            "chat_id": chat.get("id"), "chat_type": "private",
            "from_id": sender.get("id"), "from_is_bot": False,
            "text": link_action_text(action, urls),
            "reason": "owner_private", "is_owner": True,
            "kind": "link_action", "link_action": action,
            "link_origin_update_id": origin_id, "urls": urls,
            "link_analysis": origin.get("link_analysis"),
            "is_callback": True, "callback_query_id": callback.get("id"),
            "callback_data": callback.get("data"),
        }

    def _reminders_path(self):
        return self.store.dir / "reminders.json"

    def _load_reminders(self):
        try:
            import json as _json
            items = _json.loads(self._reminders_path().read_text(
                encoding="utf-8"))
            return sorted(items, key=lambda i: i.get("due_at", 0))
        except Exception:
            return []

    def _save_reminders(self, items):
        import json as _json
        path = self._reminders_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(_json.dumps(items, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(path)

    def _add_reminder(self, text, chat_id=None):
        import re as _re
        fa = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
        norm = text.translate(fa)
        due, label = None, text
        m = _re.search(r"(\d+)\s*(دقیقه|ساعت)\s*(دیگه|دیگر)?", norm)
        clock = _re.search(r"ساعت\s*(\d{1,2})[:：](\d{2})", norm)
        if m:
            amount = int(m.group(1))
            due = time.time() + amount * (60 if m.group(2) == "دقیقه" else 3600)
            label = norm[m.end():].strip(" :،") or text
        elif clock:
            now = time.localtime()
            target = time.mktime((now.tm_year, now.tm_mon, now.tm_mday,
                                  int(clock.group(1)), int(clock.group(2)),
                                  0, 0, 0, -1))
            if target <= time.time():
                target += 86400
            due = target
            label = norm[clock.end():].strip(" :،") or text
        if due is None:
            return ("⏰ زمان رو نفهمیدم. مثل «۱۰ دقیقه دیگه …» یا "
                    "«ساعت ۱۸:۳۰ …» بفرست.")
        items = self._load_reminders()
        items.append({"id": int(time.time() * 1000), "due_at": due,
                      "text": label, "chat_id": chat_id})
        self._save_reminders(items)
        when = time.strftime("%m/%d %H:%M", time.localtime(due))
        return f"⏰ ثبت شد: {when} — {label}"

    def _reminder_loop(self):
        while not self.stop_event.is_set():
            try:
                items = self._load_reminders()
                due = [i for i in items if i.get("due_at", 0) <= time.time()]
                if due:
                    cfg = self.config_loader()
                    for item in due:
                        target = item.get("chat_id") or (
                            cfg.owner_ids[0] if cfg.owner_ids else None)
                        if target:
                            self.client.send_message(
                                target, f"⏰ یادآوری: {item['text']}")
                    self._save_reminders(
                        [i for i in items if i not in due])
            except Exception as exc:
                log.warning("reminder loop failed: %s", exc)
            self.stop_event.wait(20)

    def _chat_limit_block(self, record, cfg):
        uid = record.get("from_id")
        limit = (cfg.chat_limits or {}).get(str(uid), {})
        expires = limit.get("expires_at")
        if expires and time.time() > float(expires):
            cfg.set_chat_contact(uid, False)
            try:
                self.client.send_message(
                    record.get("chat_id"),
                    "🐱 دسترسی گفتگوت تموم شده. اگه لازمش داری به "
                    "حسین بگو دوباره فعالش کنه.")
            except Exception:
                pass
            return "chat_access_expired"
        cap = limit.get("daily_cap", 50)
        if cap:
            import json as _json
            path = self.store.dir / "chat_usage.json"
            today = time.strftime("%Y-%m-%d")
            try:
                usage = _json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                usage = {}
            if usage.get("date") != today:
                usage = {"date": today, "counts": {}}
            count = usage["counts"].get(str(uid), 0)
            if count >= int(cap):
                if not usage.get(f"notified-{uid}"):
                    usage[f"notified-{uid}"] = True
                    try:
                        self.client.send_message(
                            record.get("chat_id"),
                            "🐱 سقف پیام امروزت تموم شده؛ فردا دوباره "
                            "می‌تونیم صحبت کنیم.")
                    except Exception:
                        pass
                path.write_text(_json.dumps(usage), encoding="utf-8")
                return "chat_daily_cap"
            usage["counts"][str(uid)] = count + 1
            path.write_text(_json.dumps(usage), encoding="utf-8")
        return None

    def _handle_inline_query(self, inline: dict, cfg: Config) -> None:
        sender = inline.get("from") or {}
        query = (inline.get("query") or "").strip()
        started = time.monotonic()
        # Log sender + length only, never the query text itself.
        log.info("inline query received sender=%s query_len=%s",
                 sender.get("id"), len(query))
        try:
            if sender.get("id") in cfg.owner_ids and not sender.get("is_bot"):
                # Sending the result posts "Pishi, <query>" as the owner in
                # that chat. With inline feedback enabled, the resulting
                # chosen_inline_result queues an inline_question and the
                # answer is edited into that message — works in ANY
                # chat, bot membership not required. The inline keyboard
                # is REQUIRED for that: Telegram only attaches an
                # inline_message_id to chosen results whose message has
                # one. The worker removes the button when it edits in
                # the answer. In private/allowlisted chats the visible
                # "Pishi, ..." message also queues normally; the worker
                # suppresses the duplicate edit in that case.
                text = f"Pishi, {query}" if query else "Pishi, hello"
                title = f"Ask Pishi: {query}" if query else "Ask Pishi"
                if len(title) > 80:
                    title = title[:79] + "…"
                # Rich content everywhere (Bot API 10.5): the posted
                # placeholder and the edited-in answer are both Rich
                # Messages. If Telegram rejects the rich content, retry
                # once with plain message_text so inline never breaks.
                def _result(content):
                    return [{
                        "type": "article",
                        "id": "ask-pishi",
                        "title": title,
                        "description": ("Pishi answers by editing this "
                                        "message — works in any chat"),
                        "input_message_content": content,
                        "reply_markup": {"inline_keyboard": [[{
                            "text": "🐱 Pishi is thinking…",
                            "callback_data": "pishi-inline-wait"}]]},
                    }]
                try:
                    self.client.answer_inline_query(
                        inline["id"],
                        _result({"rich_message":
                                 tg.rich_input(text[:32768])}),
                        cache_time=0, is_personal=True)
                except tg.RateLimitError:
                    raise
                except tg.TelegramError as exc:
                    if exc.error_code is None:
                        raise
                    self.client.answer_inline_query(
                        inline["id"],
                        _result({"message_text": text[:4096]}),
                        cache_time=0, is_personal=True)
            else:
                # Current Bot API: switch_pm_* was replaced by an
                # InlineQueryResultsButton with a start_parameter that
                # deep-links to /start in the private chat. Empty
                # results + button is valid; no BotFather setup needed
                # beyond /setinline itself.
                self.client.answer_inline_query(
                    inline["id"], [], cache_time=0, is_personal=True,
                    button={"text": "Private bot — message Pishi",
                            "start_parameter": "start"})
            log.info("inline query answered sender=%s ok latency_ms=%d",
                     sender.get("id"),
                     int((time.monotonic() - started) * 1000))
        except tg.RateLimitError as exc:
            log.warning("inline answer stopped by 429 (retry_after=%ss) "
                        "latency_ms=%d", exc.retry_after,
                        int((time.monotonic() - started) * 1000))
        except Exception as exc:
            log.warning("answerInlineQuery failed: %s latency_ms=%d", exc,
                        int((time.monotonic() - started) * 1000))

    def _channels_text(self) -> str:
        channels = self.store.list_channels()
        if not channels:
            return ("No channels known yet. Make me an admin in a channel "
                    "and post something there; I'll register it.")
        lines = ["Channels I can post to (as admin):"]
        for ch in channels:
            label = ch.get("title") or "Untitled channel"
            if ch.get("username"):
                label += f" @{ch['username']}"
            lines.append(f"- {label} · id {ch.get('chat_id')} · "
                         f"{ch.get('posts_seen', 0)} post(s) seen")
        lines.append("Post with /post <text>"
                     + (" — with several channels, /post <chat_id> <text>."
                        if len(channels) > 1 else "."))
        return "\n".join(lines)

    def _post_command(self, arg: str) -> str:
        """Owner-only /post: publish text to a registered channel.

        With one known channel, /post <text> posts there. With several,
        the first token must be a known channel chat_id, so a post can
        never land in the wrong channel by accident.
        """
        channels = self.store.list_channels()
        if not channels:
            return ("No channels known yet. Make me an admin in a channel "
                    "and post something there first, then try /post again.")
        arg = (arg or "").strip()
        if not arg:
            return ("Usage: /post <text>" + (
                " or /post <chat_id> <text>" if len(channels) > 1 else ""))
        channel, text = None, arg
        first, _, rest = arg.partition(" ")
        by_id = {str(ch.get("chat_id")): ch for ch in channels}
        if first in by_id and rest.strip():
            channel, text = by_id[first], rest.strip()
        elif len(channels) == 1:
            channel = channels[0]
        else:
            listing = "\n".join(
                f"- {ch.get('title') or 'Untitled'} · id {ch.get('chat_id')}"
                for ch in channels)
            return ("Several channels are known; say which one:\n"
                    f"{listing}\n"
                    "Usage: /post <chat_id> <text>")
        sent = self.client.send_message(channel["chat_id"], text)
        message_id = sent[0].get("message_id") if sent else None
        title = channel.get("title") or channel["chat_id"]
        return f"Posted to «{title}» (message {message_id})."

    def _contacts_text(self) -> str:
        contacts = self.store.list_contacts()
        if not contacts:
            return ("No contacts yet. Nobody has asked to reach you via "
                    "the bot.")
        lines = ["Contacts (approve/decline/revoke by numeric id):"]
        for entry in contacts[:30]:
            label = entry.get("name") or "Unknown"
            if entry.get("username"):
                label += f" @{entry['username']}"
            pending = len(entry.get("pending_update_ids") or [])
            lines.append(
                f"- {entry.get('status')}: {label} · id {entry.get('user_id')}"
                + (f" · {pending} pending message(s)"
                   if pending else ""))
        if len(contacts) > 30:
            lines.append(f"…and {len(contacts) - 30} more")
        return "\n".join(lines)

    def _contact_command(self, command: str, arg: str,
                         cfg: Config | None) -> str:
        cfg = cfg or self.config_loader()
        if not arg.isdigit() or int(arg) <= 0:
            return f"Usage: {command} <numeric telegram user id>"
        user_id = int(arg)
        if command == "/approve":
            result = approve_contact(self.store, cfg, self.client, user_id)
            if result.get("ok"):
                return (f"Approved contact {user_id}. Forwarded "
                        f"{len(result['forwarded_update_ids'])} pending "
                        f"message(s); their future messages will be "
                        f"forwarded to you.")
            return f"Approve {user_id} incomplete: {result.get('errors') or result.get('error')}"
        if command == "/decline":
            result = decline_contact(self.store, cfg, self.client, user_id)
            if result.get("ok"):
                return (f"Declined contact {user_id}. "
                        f"{len(result['cancelled_update_ids'])} pending "
                        f"message(s) discarded; 30-day cooldown.")
            return f"Decline {user_id} incomplete: {result.get('errors') or result.get('error')}"
        result = revoke_contact(self.store, cfg, user_id)
        return (f"Revoked contact {user_id}."
                if result.get("was_approved")
                else f"Contact {user_id} was not approved.")

    def _handle_export_callback(self, callback, cfg):
        """One-tap .md export: owner-private only, sends stored file."""
        sender = (callback.get("from") or {}).get("id")
        msg = callback.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        try:
            uid = int(str(callback.get("data")).rsplit(":", 1)[1])
        except Exception:
            uid = None
        if sender not in cfg.owner_ids or chat_id != sender or uid is None:
            try:
                self.client.answer_callback_query(
                    callback.get("id"), "Owner only 🐱")
            except Exception:
                pass
            return
        path = self.store.export_path(uid)
        try:
            if path is None:
                self.client.answer_callback_query(
                    callback.get("id"), "Export expired")
                return
            self.client.send_document(chat_id, str(path),
                                      caption="📄 Reply export")
            self.client.answer_callback_query(callback.get("id"), "Sent 📄")
        except Exception as exc:
            log.warning("export send failed: %s", exc)

    def _auto_transcribe(self, record, cfg):
        """Optional daemon transcription (config auto_transcribe,
        default OFF; Persian Whisper weak — transcript is labelled
        with its engine and agent transcription stays primary)."""
        try:
            media = [m for m in record.get("media") or []
                     if m.get("kind") in ("voice", "audio", "video_note")
                     and m.get("file_id")]
            if not media:
                return
            dest_dir = Path.home() / "workspace/telegram-bridge/downloads"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / f"auto-{record['update_id']}.ogg"
            self.client.download_file(str(dest),
                                      file_id=media[0]["file_id"])
            result = transcribe_file(
                dest, command=getattr(cfg, "transcribe_command", ""))
            if result.get("ok"):
                self.store.set_transcript(
                    record["update_id"], result["text"],
                    result.get("engine", ""))
            else:
                log.warning("auto-transcribe unavailable: %s",
                            result.get("error"))
        except Exception as exc:
            log.warning("auto-transcribe failed: %s", exc)

    def _signal(self, record: dict) -> None:
        """👀 reaction + typing keeper. Best-effort, never blocks ingest."""
        # Group discovery: never signal in a non-allowlisted group.
        # Unapproved contacts already got the instant explanation; no
        # reaction/typing implying an agent answer is coming.
        if record.get("reason") in ("group_discovery", "contact_request",
                                    "contact_pending"):
            return
        chat_id, message_id = record.get("chat_id"), record.get("message_id")
        if chat_id is None:
            return
        if record.get("is_callback") and record.get("callback_query_id"):
            try:
                self.client.answer_callback_query(
                    record["callback_query_id"], "ثبت شد ✓")
            except Exception as exc:
                log.warning("answerCallbackQuery failed: %s", exc)
            if message_id is not None:
                try:
                    self.client.edit_message_reply_markup(
                        chat_id, message_id, [])
                except Exception as exc:
                    log.warning("editMessageReplyMarkup failed: %s", exc)
            if self.typing is not None:
                self.typing.start(chat_id, record["update_id"],
                                  record.get("message_thread_id"))
            if self.status is not None and record.get("reason") == "owner_callback":
                self.status.start(chat_id, record["update_id"], decision=True)
            return
        if message_id is None:
            return
        _t0 = time.time()
        try:
            self.client.set_reaction(chat_id, message_id, "👀")
            self.store.record_latency(
                "ack_reaction_ms", (time.time() - _t0) * 1000)
        except tg.RateLimitError as exc:
            log.warning("reaction stopped by 429 (retry_after=%ss)",
                        exc.retry_after)
            return
        except Exception as exc:
            log.warning("setMessageReaction failed: %s", exc)
        # Approved contacts are forwarded, not answered: 👀 only, no typing.
        if self.typing is not None \
                and record.get("reason") != "approved_contact":
            self.typing.start(chat_id, record["update_id"],
                              record.get("message_thread_id"))
        if self.status is not None and record.get("reason") in (
                "owner_private", "contact_chat"):
            self.status.start(chat_id, record["update_id"])

    # -- main loop ---------------------------------------------------------
    def heartbeat(self) -> None:
        summary = self.store.summary()
        self.store.write_heartbeat({
            "pid": os.getpid(),
            "ts": time.time(),
            "offset": summary["offset"],
            "counts": summary["counts"],
            "dropped_count": summary["dropped_count"],
            "last_poll_ok": self.last_poll_ok,
            "last_error": self.last_error,
            "started_at": self.started_at,
            "uptime_seconds": time.time() - self.started_at,
        })

    def start_heartbeat_thread(self, interval: float = 15.0) -> threading.Thread:
        """Heartbeat every ``interval``s, independent of the poll cycle."""
        if self._heartbeat_thread and self._heartbeat_thread.is_alive():
            return self._heartbeat_thread

        def _beat():
            while not self.stop_event.is_set():
                try:
                    self.heartbeat()
                except Exception as exc:
                    log.warning("heartbeat write failed: %s", exc)
                self.stop_event.wait(interval)

        thread = threading.Thread(target=_beat, name="heartbeat", daemon=True)
        self._heartbeat_thread = thread
        thread.start()
        return thread

    def poll_once(self) -> dict:
        cfg = self.config_loader()
        offset = self.store.offset()
        updates = self.client.get_updates(
            offset=offset, timeout=cfg.poll_timeout,
            allowed_updates=["message", "edited_message", "edited_channel_post", "callback_query", "channel_post",
                             "inline_query", "chosen_inline_result",
                             "guest_message", "poll", "poll_answer",
                             "message_reaction",
                             "message_reaction_count"])
        self.last_poll_ok = time.time()
        self.last_error = None
        counters = self.process_updates(updates)
        self.heartbeat()
        return counters

    def drop_backlog(self) -> int:
        """Drop everything queued before this start (owner's choice):
        drain Telegram's pending updates without answering, and cancel
        any locally pending/claimed records."""
        dropped = 0
        try:
            while True:
                updates = self.client.get_updates(
                    offset=self.store.offset(), timeout=0, limit=100,
                    allowed_updates=["message", "callback_query",
                                     "channel_post", "inline_query",
                                     "chosen_inline_result",
                                     "guest_message", "poll",
                                     "poll_answer", "message_reaction",
                                     "message_reaction_count"])
                if not updates:
                    break
                for update in updates:
                    uid = update.get("update_id")
                    if uid is not None:
                        self.store.ingest(uid, None,
                                          drop_reason="backlog_dropped")
                        dropped += 1
                if len(updates) < 100:
                    break
        except Exception as exc:
            log.warning("backlog drain failed: %s", exc)
        dropped += self.store.drop_pending()
        if dropped:
            log.info("dropped %s backlog item(s) on start", dropped)
        return dropped

    def run(self) -> int:
        backoff = 2.0
        self.drop_backlog()
        self.heartbeat()
        self.start_heartbeat_thread(interval=15.0)
        threading.Thread(target=self._reminder_loop, name="reminders",
                         daemon=True).start()
        # Optional localhost servers (batches 7+8, default OFF).
        try:
            _cfg = self.config_loader()
            if getattr(_cfg, "webhook_in_enabled", False):
                _srv = serve_localhost(
                    make_webhook_handler(self.store),
                    getattr(_cfg, "webhook_in_port", 8787))
                threading.Thread(target=_srv.serve_forever,
                                 name="webhook-in", daemon=True).start()
                log.info("webhook-in on 127.0.0.1:%s",
                         getattr(_cfg, "webhook_in_port", 8787))
            if getattr(_cfg, "web_console_enabled", False):
                _srv = serve_localhost(
                    make_console_handler(self.store, _cfg),
                    getattr(_cfg, "web_console_port", 8788))
                threading.Thread(target=_srv.serve_forever,
                                 name="web-console", daemon=True).start()
                log.info("web console on 127.0.0.1:%s",
                         getattr(_cfg, "web_console_port", 8788))
        except Exception as exc:
            log.warning("optional localhost server failed: %s", exc)
        log.info("listener started (pid=%s, offset=%s)",
                 os.getpid(), self.store.offset())
        while not self.stop_event.is_set():
            try:
                self.poll_once()
                backoff = 2.0
            except tg.RateLimitError as exc:
                # 429 is a hard stop for that window: wait it out, no hammering.
                self.last_error = f"rate_limited retry_after={exc.retry_after}"
                log.warning("getUpdates 429; sleeping %ss", exc.retry_after)
                self.heartbeat()
                self.stop_event.wait(min(float(exc.retry_after), 3600.0))
            except tg.TelegramError as exc:
                self.last_error = str(exc)[:300]
                log.error("getUpdates failed: %s", exc)
                self.heartbeat()
                if exc.error_code in (401, 403):
                    log.error("auth error; exiting so supervision surfaces it")
                    return 3
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, 60.0)
            except Exception as exc:  # keep the daemon alive on surprises
                self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                log.exception("unexpected listener error")
                self.heartbeat()
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, 60.0)
        log.info("listener stopping")
        return 0

    def stop(self) -> None:
        self.stop_event.set()
        if self.typing is not None:
            self.typing.stop_all()


def _acquire_single_instance(state_dir: Path):
    """Return a locked fd, or None if another listener is running."""
    state_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(state_dir / "listener.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path)
    parser.add_argument("--second-bot", action="store_true",
                        help="run second bot (separate state/queue; "
                             "needs second_bot_enabled + "
                             "TG_SECOND_BOT_TOKEN env)")
    parser.add_argument("--once", action="store_true",
                        help="poll a single batch and exit (manual testing)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s")

    def load_config() -> Config:
        base = Config.load(args.config)
        return build_second_config(base) if args.second_bot else base

    cfg = load_config()
    if args.second_bot:
        if not second_bot_enabled(Config.load(args.config)):
            log.error("second bot disabled: set second_bot_enabled "
                      "after BotFather + Secure Vault token setup")
            return 3
        if not os.environ.get("TG_SECOND_BOT_TOKEN"):
            log.error("TG_SECOND_BOT_TOKEN not set (Secure Vault env); "
                      "second bot cannot start")
            return 3
    lock_fd = _acquire_single_instance(cfg.state_dir)
    if lock_fd is None:
        log.error("another listener instance is already running; exiting")
        return 2
    store = QueueStore(cfg.state_dir)
    client = tg.TelegramClient(
        transport=env_token_transport()) if args.second_bot \
        else tg.TelegramClient()
    typing = TypingKeeper(client, store, interval=cfg.typing_interval,
                          max_seconds=cfg.typing_max_seconds)
    status = StatusKeeper(client, store,
                          max_seconds=cfg.typing_max_seconds)
    listener = Listener(client, store, load_config, typing=typing,
                        status=status)
    listener.mirror_enabled = not args.second_bot

    def _handle_signal(signum, _frame):
        log.info("signal %s received", signum)
        listener.stop()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    try:
        if args.once:
            counters = listener.poll_once()
            print(json.dumps(counters))
            typing.stop_all()
            return 0
        return listener.run()
    finally:
        typing.stop_all()
        os.close(lock_fd)


if __name__ == "__main__":
    raise SystemExit(main())
