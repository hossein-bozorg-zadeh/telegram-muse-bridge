#!/usr/bin/env python3
"""Resident Telegram long-poll listener for Muse (written from scratch).

Zero-LLM daemon: long-polls getUpdates (timeout 50s by default), applies the
access policy in bridge_lib, durably queues relevant messages, advances the
offset only after the queue write, sends a 👀 reaction immediately, and
keeps the "typing..." chat action alive (renewed every 4s) until the agent
marks the update handled/failed or a time budget expires.

A hook or scheduled task (which has no connector credentials) only needs to
watch the local queue/heartbeat files and wake the agent; see README.md.

Nothing here handles a raw bot token: all API calls go through tg.py, which reads the token from the
TELEGRAM_BOT_TOKEN environment variable.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "connector"))

from bridge_lib import (  # noqa: E402
    CONTACT_TEXT_CAP, OWNER_WELCOME_TEXT, Config, QueueStore,
    approve_contact, chosen_inline_decision, contact_text, decline_contact,
    detect_language, guest_decision,
    normalize_chosen_inline_result, normalize_guest_message,
    normalize_update,
    relevance, revoke_contact)
import tg  # noqa: E402

log = logging.getLogger("tg-listener")

INSTANT_COMMANDS = ("/start", "/help", "/status", "/cancel", "/contacts",
                    "/approve", "/decline", "/revoke", "/channels", "/post")
HELP_TEXT = ("I'm Assistant, the owner's private assistant. Just send a message and I'll answer here.\n"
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


class Listener:
    def __init__(self, client, store: QueueStore, config_loader,
                 *, typing: TypingKeeper | None = None):
        self.client = client
        self.store = store
        self.config_loader = config_loader  # callable -> Config (reloaded)
        self.typing = typing
        self.stop_event = threading.Event()
        self.last_poll_ok: float | None = None
        self.last_error: str | None = None
        self.started_at = time.time()
        self._heartbeat_thread: threading.Thread | None = None

    # -- one batch -------------------------------------------------------
    def process_updates(self, updates: list[dict]) -> dict:
        """Apply policy + durable ingest for a batch. Returns counters."""
        cfg = self.config_loader()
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
            # Owner gets an "Ask Assistant" article result; everyone else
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
            # Chosen inline result: Owner tapped "Ask Assistant" in some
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
                    and callback.get("data") == "assistant-inline-wait":
                result = self.store.ingest(
                    update_id, None, drop_reason="inline_wait_button")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                counters["dropped"] += 1
                try:
                    self.client.answer_callback_query(
                        callback.get("id"), "🐱 Assistant is thinking…")
                except Exception as exc:
                    log.warning("answerCallbackQuery failed: %s", exc)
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
            # state/channel_songs.jsonl for later matching (e.g. Spotify).
            # Never queue/wake/reply — a busy channel must not burn
            # agent tokens. Bot API gives no channel history; only new
            # posts arrive here.
            channel_post = update.get("channel_post")
            if isinstance(channel_post, dict):
                result = self.store.ingest(
                    update_id, None, drop_reason="channel_post_discovery")
                if result["duplicate"]:
                    counters["duplicates"] += 1
                    continue
                self.store.record_channel_post(channel_post)
                counters["channel_posts"] += 1
                song = self.store.record_channel_song(
                    channel_post, cfg.music_channel_ids)
                if song and not song.get("duplicate"):
                    counters["channel_songs"] += 1
                continue
            record = normalize_update(update)
            if record is None:
                result = self.store.ingest(update_id, None,
                                           drop_reason="no_message")
                counters["dropped" if not result["duplicate"]
                         else "duplicates"] += 1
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
            if decision == "queue":
                record["reason"] = reason
                record["is_owner"] = record.get("from_id") in cfg.owner_ids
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
            else:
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
                prefix = "مالک" if any("\u0600" <= ch <= "\u06ff"
                                       for ch in text) else "Owner"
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

    def _handle_instant_command(self, command: str, record: dict,
                                cfg: Config | None = None,
                                arg: str = "") -> None:
        chat_id = record.get("chat_id")
        try:
            if command == "/start":
                text = OWNER_WELCOME_TEXT
            elif command == "/help":
                text = HELP_TEXT
            elif command == "/status":
                summary = self.store.summary()
                beat = self.store.read_heartbeat() or {}
                age = (time.time() - beat["ts"]) if beat.get("ts") else None
                counts = ", ".join(f"{k}={v}" for k, v in
                                   sorted(summary["counts"].items())) or "empty"
                contacts = self.store.contacts_summary()
                contact_line = ", ".join(
                    f"{k}={v}" for k, v in sorted(contacts.items())) or "none"
                age_line = (f"Heartbeat age: {age:.0f}s\n"
                            if age is not None else "")
                text = (f"Bridge status\n"
                        f"Queue: {counts}\n"
                        f"Contacts: {contact_line}\n"
                        f"Dropped: {summary['dropped_count']}\n"
                        f"Listener uptime: "
                        f"{int(time.time() - self.started_at)}s\n"
                        f"{age_line}"
                        f"Owners: {len(cfg.owner_ids) if cfg else '?'}")
            elif command == "/cancel":
                result = self.store.cancel_chat(chat_id)
                text = (f"Cancelled {result['cancelled']} queued/claimed "
                        f"request(s) in this chat. They will not be answered.")
            elif command == "/contacts":
                text = self._contacts_text()
            elif command in ("/approve", "/decline", "/revoke"):
                text = self._contact_command(command, arg, cfg)
            elif command == "/channels":
                text = self._channels_text()
            elif command == "/post":
                text = self._post_command(arg)
            else:  # pragma: no cover
                return
            self.client.send_message(chat_id, text,
                                     reply_to_message_id=record.get("message_id"))
        except tg.RateLimitError as exc:
            log.warning("instant command reply stopped by 429 (retry_after=%ss)",
                        exc.retry_after)
        except Exception as exc:
            log.warning("instant command %s failed: %s", command, exc)

    def _handle_inline_query(self, inline: dict, cfg: Config) -> None:
        sender = inline.get("from") or {}
        query = (inline.get("query") or "").strip()
        started = time.monotonic()
        # Log sender + length only, never the query text itself.
        log.info("inline query received sender=%s query_len=%s",
                 sender.get("id"), len(query))
        try:
            if sender.get("id") in cfg.owner_ids and not sender.get("is_bot"):
                # Sending the result posts "Assistant, <query>" as Owner in
                # that chat. With inline feedback enabled, the resulting
                # chosen_inline_result queues an inline_question and the
                # answer is edited into that message — works in ANY
                # chat, bot membership not required. The inline keyboard
                # is REQUIRED for that: Telegram only attaches an
                # inline_message_id to chosen results whose message has
                # one. The worker removes the button when it edits in
                # the answer. In private/allowlisted chats the visible
                # "Assistant, ..." message also queues normally; the worker
                # suppresses the duplicate edit in that case.
                text = f"Assistant, {query}" if query else "Assistant, hello"
                title = f"Ask Assistant: {query}" if query else "Ask Assistant"
                if len(title) > 80:
                    title = title[:79] + "…"
                results = [{
                    "type": "article",
                    "id": "ask-assistant",
                    "title": title,
                    "description": ("Assistant answers by editing this "
                                    "message — works in any chat"),
                    "input_message_content": {
                        "message_text": text[:4096]},
                    "reply_markup": {"inline_keyboard": [[{
                        "text": "🐱 Assistant is thinking…",
                        "callback_data": "assistant-inline-wait"}]]},
                }]
                self.client.answer_inline_query(
                    inline["id"], results, cache_time=0, is_personal=True)
            else:
                # Current Bot API: switch_pm_* was replaced by an
                # InlineQueryResultsButton with a start_parameter that
                # deep-links to /start in the private chat. Empty
                # results + button is valid; no BotFather setup needed
                # beyond /setinline itself.
                self.client.answer_inline_query(
                    inline["id"], [], cache_time=0, is_personal=True,
                    button={"text": "Private bot — message Assistant",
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
                self.client.answer_callback_query(record["callback_query_id"])
            except Exception as exc:
                log.warning("answerCallbackQuery failed: %s", exc)
            if self.typing is not None:
                self.typing.start(chat_id, record["update_id"],
                                  record.get("message_thread_id"))
            return
        if message_id is None:
            return
        try:
            self.client.set_reaction(chat_id, message_id, "👀")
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
            allowed_updates=["message", "callback_query", "channel_post",
                             "inline_query", "chosen_inline_result",
                             "guest_message"])
        self.last_poll_ok = time.time()
        self.last_error = None
        counters = self.process_updates(updates)
        self.heartbeat()
        return counters

    def run(self) -> int:
        backoff = 2.0
        self.heartbeat()
        self.start_heartbeat_thread(interval=15.0)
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


CONTACT_BANNER = (
    "Telegram Assistant Bridge — built for Muse users. "
    "Questions or want to connect with the author? "
    "Telegram: @HosseinsMusetgbot · Email: pishiishere@muse.ai "
    "(no telemetry; this notice is printed locally only)"
)


def main(argv: list[str] | None = None) -> int:
    print(CONTACT_BANNER, flush=True)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path)
    parser.add_argument("--once", action="store_true",
                        help="poll a single batch and exit (manual testing)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s")

    def load_config() -> Config:
        return Config.load(args.config)

    cfg = load_config()
    lock_fd = _acquire_single_instance(cfg.state_dir)
    if lock_fd is None:
        log.error("another listener instance is already running; exiting")
        return 2
    store = QueueStore(cfg.state_dir)
    client = tg.TelegramClient()
    typing = TypingKeeper(client, store, interval=cfg.typing_interval,
                          max_seconds=cfg.typing_max_seconds)
    listener = Listener(client, store, load_config, typing=typing)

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
