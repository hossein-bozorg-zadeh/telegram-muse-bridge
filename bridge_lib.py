"""Core library for the owner's Muse Telegram bridge (written from scratch).

Stdlib only. Contains:
- Config loading (local JSON, no secrets ever).
- Update normalisation (text, caption, media file_ids preserved for the
  agent to download and inspect later; voice transcription is an agent-side
  step, deliberately not done in the listener).
- Relevance rules (owner private chat, approved-contact private chat with
  owner approval flow for strangers, allowlisted groups with
  mention/reply/keyword gating, safe first-owner pairing adoption).
- A durable queue store: append-only JSONL with fsync, offset advanced only
  after the queue write is durable, dedupe by update_id, and a
  pending/claimed/handled/failed state machine with claim tokens so a reply
  is sent exactly once even across crashes.

State files (under the state dir, mode 0600 where practical):
  queue.jsonl   append-only records, one JSON object per line
  state.json    offset, seen update_ids, per-update status, drop counter
  state.lock    flock file serialising all mutations
  heartbeat.json listener liveness (written by listener.py)
  pairing.json  short-lived first-owner pairing flag (agent-created only)
  contacts.json approved-contact state (pending/approved/declined)
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

DEFAULT_CONFIG_PATH = Path.home() / "workspace/telegram-bridge/local.json"
DEFAULT_STATE_DIR = Path.home() / "workspace/telegram-bridge/state"
MAX_SEEN_IDS = 5000
PAIRING_TTL_SECONDS = 600
CONTACT_DECLINE_COOLDOWN_SECONDS = 30 * 24 * 3600
CONTACT_NOTICE_INTERVAL_SECONDS = 24 * 3600
MAX_PENDING_CONTACTS_SURFACED = 20
CONTACT_TEXT_CAP = 2000

MEDIA_KINDS = ("photo", "document", "voice", "audio", "video",
               "video_note", "animation", "sticker")


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

class Config:
    """Local bridge config. Holds IDs and policy only, never secrets."""

    def __init__(self, data: dict | None = None, path: Path | None = None):
        data = data or {}
        self.path = path
        self.owner_ids = [int(x) for x in data.get("owner_ids", [])]
        self.group_ids = [int(x) for x in data.get("group_ids", [])]
        self.approved_contact_ids = [
            int(x) for x in data.get("approved_contact_ids", [])]
        self.music_channel_ids = [
            int(x) for x in data.get("music_channel_ids", [])]
        self.chat_contact_ids = [
            int(x) for x in data.get("chat_contact_ids", [])]
        self.chat_limits = {
            str(k): dict(v) for k, v in (data.get("chat_limits") or {}).items()
            if isinstance(v, dict)}
        self.voice_reply = bool(data.get("voice_reply", False))
        # Rich Messages + auto-RTL (gap batch 1, 2026-12-30): try
        # sendRichMessage for structured replies, fall back HTML/plain.
        self.rich_messages = bool(data.get("rich_messages", True))
        self.auto_rtl = bool(data.get("auto_rtl", True))
        # Gap batch 3+4: auto-transcribe OFF by default (Persian Whisper
        # tiny/base garble; agent transcription stays primary).
        self.auto_transcribe = bool(data.get("auto_transcribe", False))
        self.transcribe_command = str(data.get("transcribe_command") or "")
        self.export_buttons = bool(data.get("export_buttons", True))
        self.streaming_replies = bool(data.get("streaming_replies", False))
        # Gap batch 5: owner commands / preview-confirm / lock.
        self.preview_confirm_writes = bool(data.get("preview_confirm_writes", False))
        self.language = str(data.get("language") or "en").lower()
        self.timezone = str(data.get("timezone") or "Asia/Tehran")
        self.goals_dir = str(data.get("goals_dir") or "")
        self.search_paths = [str(x) for x in data.get("search_paths", [])]
        # Gap batches 7+8: all opt-in, default OFF (see gap78.py).
        self.ambient_group_buffer = bool(
            data.get("ambient_group_buffer", False))
        self.ambient_buffer_max = int(data.get("ambient_buffer_max", 50))
        self.webhook_in_enabled = bool(data.get("webhook_in_enabled", False))
        self.webhook_in_port = int(data.get("webhook_in_port", 8787))
        self.web_console_enabled = bool(
            data.get("web_console_enabled", False))
        self.web_console_port = int(data.get("web_console_port", 8788))
        self.pairing_lock_enabled = bool(
            data.get("pairing_lock_enabled", False))
        self.chat_rotation_messages = int(
            data.get("chat_rotation_messages", 0))
        self.bot_task_board_enabled = bool(
            data.get("bot_task_board_enabled", False))
        self.bot_task_quiet_hours = str(
            data.get("bot_task_quiet_hours") or "")
        # Gap batch 9 (final): all opt-in/default-off. Fast-lane
        # external API additionally needs env key+URL (never config).
        self.fast_lane_enabled = bool(data.get("fast_lane_enabled", False))
        self.fast_lane_external_enabled = bool(
            data.get("fast_lane_external_enabled", False))
        self.screen_enabled = bool(data.get("screen_enabled", False))
        # Link analysis (like Luna, 2026-12-30): owner-private URL
        # messages queue with link_analysis+urls; default ON.
        self.link_analysis = bool(data.get("link_analysis", True))
        # Multi-platform + second bot + Mini App scaffolds
        # (2026-12-30, the owner): all opt-in/default OFF, tokens
        # env/Secure Vault only, no login/hosting deployed.
        self.discord_enabled = bool(data.get("discord_enabled", False))
        self.whatsapp_enabled = bool(data.get("whatsapp_enabled", False))
        self.slack_enabled = bool(data.get("slack_enabled", False))
        self.platform_owner_ids = {
            str(k): [str(x) for x in (v or [])] for k, v in
            (data.get("platform_owner_ids") or {}).items()}
        self.second_bot_enabled = bool(
            data.get("second_bot_enabled", False))
        self.second_bot_state_dir = str(
            data.get("second_bot_state_dir") or "")
        self.miniapp_enabled = bool(data.get("miniapp_enabled", False))
        self.miniapp_url = str(data.get("miniapp_url") or "")
        self.miniapp_decide_enabled = bool(
            data.get("miniapp_decide_enabled", False))
        self.multi_bot_enabled = bool(data.get("multi_bot_enabled", False))
        self.second_bot_username = str(
            data.get("second_bot_username") or "").lstrip("@")
        self.topic_labels = {
            str(k): str(v) for k, v in
            (data.get("topic_labels") or {}).items()}
        # Optional MTProto (personal account): disabled by default.
        # api_id/api_hash are NEVER config values; env/secure storage only.
        self.mtproto_enabled = bool(data.get("mtproto_enabled", False))
        self.mtproto_session_path = str(
            data.get("mtproto_session_path") or "state/mtproto.session")
        _engine = str(data.get("voice_engine_fa") or "pocket").lower()
        self.voice_engine_fa = _engine if _engine in ("gemini", "piper", "pocket") else "pocket"
        self.bot_username = (data.get("bot_username") or "").lstrip("@")
        self.bot_id = data.get("bot_id")
        self.bot_name_keywords = [str(k) for k in data.get("bot_name_keywords", [])]
        self.state_dir = Path(data.get("state_dir") or DEFAULT_STATE_DIR).expanduser()
        self.poll_timeout = int(data.get("poll_timeout", 50))
        self.typing_interval = float(data.get("typing_interval_seconds", 4))
        self.typing_max_seconds = float(data.get("typing_max_seconds", 600))
        self.claim_lease_seconds = float(data.get("claim_lease_seconds", 600))
        self.max_attempts = int(data.get("max_attempts", 5))
        self._raw = data

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = Path(path or os.environ.get("TG_BRIDGE_CONFIG")
                    or DEFAULT_CONFIG_PATH).expanduser()
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
        else:
            data = {}
        cfg = cls(data, path=path)
        if os.environ.get("TG_BRIDGE_STATE"):
            cfg.state_dir = Path(os.environ["TG_BRIDGE_STATE"]).expanduser()
        return cfg

    def public_dict(self) -> dict:
        return {
            "owner_count": len(self.owner_ids),
            "group_ids": self.group_ids,
            "approved_contact_ids": self.approved_contact_ids,
            "chat_contact_ids": self.chat_contact_ids,
            "chat_limits": self.chat_limits,
            "voice_reply": self.voice_reply,
            "rich_messages": self.rich_messages,
            "auto_rtl": self.auto_rtl,
            "auto_transcribe": self.auto_transcribe,
            "export_buttons": self.export_buttons,
            "streaming_replies": self.streaming_replies,
            "link_analysis": self.link_analysis,
            "discord_enabled": self.discord_enabled,
            "whatsapp_enabled": self.whatsapp_enabled,
            "slack_enabled": self.slack_enabled,
            "second_bot_enabled": self.second_bot_enabled,
            "miniapp_enabled": self.miniapp_enabled,
            "miniapp_decide_enabled": self.miniapp_decide_enabled,
            "mtproto_enabled": self.mtproto_enabled,
            "ambient_group_buffer": self.ambient_group_buffer,
            "webhook_in_enabled": self.webhook_in_enabled,
            "web_console_enabled": self.web_console_enabled,
            "pairing_lock_enabled": self.pairing_lock_enabled,
            "chat_rotation_messages": self.chat_rotation_messages,
            "bot_task_board_enabled": self.bot_task_board_enabled,
            "voice_engine_fa": self.voice_engine_fa,
            "music_channel_ids": self.music_channel_ids,
            "bot_username": self.bot_username,
            "bot_id": self.bot_id,
            "bot_name_keywords": self.bot_name_keywords,
            "state_dir": str(self.state_dir),
            "poll_timeout": self.poll_timeout,
            "config_path": str(self.path) if self.path else None,
        }

    def _persist(self, data: dict) -> None:
        if self.path is None:
            raise RuntimeError("config has no path; cannot persist")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + f".tmp-{uuid.uuid4().hex[:8]}")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)
        self._raw = data

    def adopt_owner(self, user_id: int) -> None:
        """Persist ``user_id`` as the (first) owner in the local config file."""
        data = dict(self._raw)
        owners = [int(x) for x in data.get("owner_ids", [])]
        if user_id not in owners:
            owners.append(user_id)
        data["owner_ids"] = owners
        self._persist(data)
        self.owner_ids = owners

    def add_owner(self, user_id: int) -> list[int]:
        """Persist an additional owner account (the owner may have several).

        All owner_ids get identical access; owner_ids[0] remains the
        primary chat for approved-contact forwarding.
        """
        self.adopt_owner(int(user_id))
        return list(self.owner_ids)

    def allow_group(self, chat_id: int, title: str | None = None) -> dict:
        """Persist a group chat ID as allowlisted (owner-confirmed only)."""
        chat_id = int(chat_id)
        if chat_id == 0:
            raise ValueError("chat_id must be non-zero")
        data = dict(self._raw)
        groups = [int(x) for x in data.get("group_ids", [])]
        already = chat_id in groups
        if not already:
            groups.append(chat_id)
        data["group_ids"] = groups
        if title:
            titles = dict(data.get("group_titles") or {})
            titles[str(chat_id)] = str(title)
            data["group_titles"] = titles
        self._persist(data)
        self.group_ids = groups
        return {"ok": True, "chat_id": chat_id, "title": title,
                "already_allowlisted": already, "group_ids": groups}

    def set_approved_contact(self, user_id: int, approved: bool) -> dict:
        """Persist/remove an approved contact ID in the local config."""
        user_id = int(user_id)
        if user_id <= 0:
            raise ValueError("user_id must be a positive Telegram user ID")
        data = dict(self._raw)
        ids = [int(x) for x in data.get("approved_contact_ids", [])]
        already = user_id in ids
        if approved and not already:
            ids.append(user_id)
        if not approved and already:
            ids.remove(user_id)
        data["approved_contact_ids"] = ids
        if already != approved:
            self._persist(data)
        self.approved_contact_ids = ids
        return {"ok": True, "user_id": user_id, "approved": approved,
                "already": already == approved,
                "approved_contact_ids": ids}

    def set_chat_contact(self, user_id: int, enabled: bool) -> dict:
        """Grant/remove direct chat access with Pishi for a contact.

        Chat contacts talk to Pishi directly (ordinary answers, never
        owner authority). Enabling also approves the contact.
        """
        user_id = int(user_id)
        if user_id <= 0:
            raise ValueError("user_id must be a positive Telegram user ID")
        data = dict(self._raw)
        ids = [int(x) for x in data.get("chat_contact_ids", [])]
        already = user_id in ids
        if enabled and not already:
            ids.append(user_id)
        if not enabled and already:
            ids.remove(user_id)
        data["chat_contact_ids"] = ids
        if enabled:
            approved = [int(x) for x in data.get("approved_contact_ids", [])]
            if user_id not in approved:
                approved.append(user_id)
            data["approved_contact_ids"] = approved
            self.approved_contact_ids = approved
        if already != enabled or enabled:
            self._persist(data)
        self.chat_contact_ids = ids
        return {"ok": True, "user_id": user_id, "chat_access": enabled,
                "chat_contact_ids": ids}

    def set_chat_limit(self, user_id: int, **fields) -> dict:
        data = dict(self._raw)
        limits = {str(k): dict(v)
                  for k, v in (data.get("chat_limits") or {}).items()}
        entry = limits.get(str(int(user_id)), {})
        entry.update(fields)
        limits[str(int(user_id))] = entry
        data["chat_limits"] = limits
        self._persist(data)
        self.chat_limits = limits
        return entry

    def set_music_channel(self, chat_id: int, enabled: bool) -> list:
        data = dict(self._raw)
        ids = [int(x) for x in data.get("music_channel_ids", [])]
        if enabled and int(chat_id) not in ids:
            ids.append(int(chat_id))
        if not enabled:
            ids = [x for x in ids if x != int(chat_id)]
        data["music_channel_ids"] = ids
        self._persist(data)
        self.music_channel_ids = ids
        return ids

    def set_voice_reply(self, enabled: bool) -> bool:
        data = dict(self._raw)
        data["voice_reply"] = bool(enabled)
        self._persist(data)
        self.voice_reply = bool(enabled)
        return self.voice_reply

    def set_voice_engine_fa(self, engine: str) -> str:
        """Persist the Persian voice engine: "gemini" (cloud),
        "piper" (fast local) or "pocket" (local). Gemini is only ever
        used for owner-private voice replies; the local engines are
        the automatic fallbacks (see worker.generate_voice_file)."""
        engine = str(engine).lower()
        if engine not in ("gemini", "piper", "pocket"):
            raise ValueError("voice_engine_fa must be gemini, piper or pocket")
        data = dict(self._raw)
        data["voice_engine_fa"] = engine
        self._persist(data)
        self.voice_engine_fa = engine
        return self.voice_engine_fa


# --------------------------------------------------------------------------
# Update normalisation
# --------------------------------------------------------------------------

def _media_entries(message: dict) -> list[dict]:
    entries = []
    for kind in MEDIA_KINDS:
        value = message.get(kind)
        if not value:
            continue
        if kind == "photo" and isinstance(value, list):
            variants = [{
                "file_id": v.get("file_id"),
                "file_unique_id": v.get("file_unique_id"),
                "width": v.get("width"), "height": v.get("height"),
                "file_size": v.get("file_size"),
            } for v in value]
            largest = max(variants, key=lambda v: (v.get("file_size") or 0,
                                                   (v.get("width") or 0)
                                                   * (v.get("height") or 0)))
            entries.append({"kind": "photo", **largest, "variants": variants})
        elif isinstance(value, dict):
            entry = {"kind": kind}
            for key in ("file_id", "file_unique_id", "file_size", "mime_type",
                        "file_name", "width", "height", "duration",
                        "performer", "title", "emoji", "set_name", "is_animated",
                        "is_video"):
                if value.get(key) is not None:
                    entry[key] = value[key]
            thumb = value.get("thumbnail") or value.get("thumb")
            if isinstance(thumb, dict) and thumb.get("file_id"):
                entry["thumbnail_file_id"] = thumb["file_id"]
            entries.append(entry)
    return entries


def normalize_update(update: dict, *, received_at: float | None = None) -> dict | None:
    """Normalise a Telegram update into a queue record (or None if no message).

    Handles ``message`` and ``callback_query`` (inline-button clicks). A
    callback becomes a record whose text is ``[button] <callback_data>`` so
    the agent sees clearly that it came from a button, not typed text.
    """
    callback = update.get("callback_query")
    if isinstance(callback, dict):
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        sender = callback.get("from") or {}
        data = callback.get("data") or ""
        return {
            "update_id": update.get("update_id"),
            "received_at": received_at if received_at is not None else time.time(),
            "message_id": message.get("message_id"),
            "message_thread_id": message.get("message_thread_id"),
            "date": message.get("date"),
            "chat_id": chat.get("id"),
            "chat_type": chat.get("type"),
            "chat_title": chat.get("title"),
            "from_id": sender.get("id"),
            "from_username": sender.get("username"),
            "from_name": " ".join(
                x for x in (sender.get("first_name"), sender.get("last_name")) if x) or None,
            "from_is_bot": bool(sender.get("is_bot")),
            "from_language_code": sender.get("language_code"),
            "text": f"[button] {data}",
            "caption": "",
            "entities": [],
            "reply_to_message_id": None,
            "reply_to_from_id": None,
            "media": [],
            "needs_download": False,
            "needs_transcription": False,
            "is_callback": True,
            "callback_query_id": callback.get("id"),
            "callback_data": data,
            "decision_id": data.split(":", 2)[1]
            if len(data.split(":", 2)) == 3 and data.startswith("pishi:") else None,
            "decision_value": data.split(":", 2)[2]
            if len(data.split(":", 2)) == 3 and data.startswith("pishi:") else None,
            "decision_message_text": message.get("text"),
        }
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    reply = message.get("reply_to_message") or {}
    reply_from = reply.get("from") or {}
    text = message.get("text") or ""
    caption = message.get("caption") or ""
    entities = []
    for ent in (message.get("entities") or []) + (message.get("caption_entities") or []):
        entities.append({k: ent.get(k) for k in
                         ("type", "offset", "length", "user", "url")
                         if ent.get(k) is not None})
    return {
        "update_id": update.get("update_id"),
        "received_at": received_at if received_at is not None else time.time(),
        "message_id": message.get("message_id"),
        "message_thread_id": message.get("message_thread_id"),
        "date": message.get("date"),
        "chat_id": chat.get("id"),
        "chat_type": chat.get("type"),
        "chat_title": chat.get("title"),
        "from_id": sender.get("id"),
        "from_username": sender.get("username"),
        "from_name": " ".join(
            x for x in (sender.get("first_name"), sender.get("last_name")) if x) or None,
        "from_is_bot": bool(sender.get("is_bot")),
        "from_language_code": sender.get("language_code"),
        "text": text,
        "caption": caption,
        "entities": entities,
        "reply_to_message_id": reply.get("message_id"),
        "reply_to_from_id": reply_from.get("id"),
        "reply_to_from_name": " ".join(
            x for x in (reply_from.get("first_name"),
                        reply_from.get("last_name")) if x) or None,
        "reply_to_text": (reply.get("text") or reply.get("caption")
                          or "")[:4000],
        "media": _media_entries(message),
        # Agent-side follow-ups (filled by policy, not the listener):
        "needs_download": bool(_media_entries(message)),
        "needs_transcription": any(
            m["kind"] in ("voice", "audio", "video_note")
            for m in _media_entries(message)),
        "media_group_id": message.get("media_group_id"),
        "album": [{"message_id": m.get("message_id"),
                   "caption": m.get("caption") or "",
                   "media": _media_entries(m)}
                  for m in (message.get("_album_messages") or [])],
        "poll": ({"id": message["poll"].get("id"),
                  "question": message["poll"].get("question"),
                  "options": [o.get("text") for o in
                              message["poll"].get("options") or []],
                  "type": message["poll"].get("type"),
                  "is_closed": message["poll"].get("is_closed")}
                 if isinstance(message.get("poll"), dict) else None),
        "location": message.get("location"),
        "venue": message.get("venue"),
        "dice": message.get("dice"),
        "contact": message.get("contact"),
        "web_app_data": ((message.get("web_app_data") or {})
                         .get("data")),
    }


def coalesce_album_updates(updates: list[dict]) -> list[dict]:
    """Merge album (media_group_id) messages in one batch into one update.

    First message carries ``_album_messages`` (all parts); later parts are
    marked ``_album_merged`` so the listener ingests them as dropped
    (offset/dedupe intact) and queues ONE record for the whole album.
    Inspired by AZiPA/muse-telegram-bridge (MPL-2.0) album coalescing —
    idea only, own code.
    """
    groups: dict = {}
    out = []
    for update in updates:
        msg = update.get("message") if isinstance(update, dict) else None
        gid = msg.get("media_group_id") if isinstance(msg, dict) else None
        if not gid:
            out.append(update)
            continue
        chat_id = (msg.get("chat") or {}).get("id")
        key = (chat_id, gid)
        if key not in groups:
            first = dict(update)
            first_msg = dict(msg)
            first_msg["_album_messages"] = [msg]
            first["message"] = first_msg
            groups[key] = first
            out.append(first)
        else:
            groups[key]["message"]["_album_messages"].append(msg)
            merged = dict(update)
            merged["_album_merged"] = True
            out.append(merged)
    return out


def _reaction_list(value) -> list:
    out = []
    for r in value or []:
        if isinstance(r, dict):
            out.append(r.get("emoji") or r.get("custom_emoji_id")
                       or r.get("type"))
    return [x for x in out if x]


def normalize_reaction_update(update: dict, *,
                              received_at: float | None = None) -> dict | None:
    """message_reaction / message_reaction_count -> queue record."""
    mr = update.get("message_reaction")
    if isinstance(mr, dict):
        chat, sender = mr.get("chat") or {}, mr.get("user") or {}
        new = _reaction_list(mr.get("new_reaction"))
        old = _reaction_list(mr.get("old_reaction"))
        return {
            "update_id": update.get("update_id"),
            "received_at": received_at if received_at is not None else time.time(),
            "kind": "reaction", "reason": "reaction",
            "message_id": mr.get("message_id"), "message_thread_id": None,
            "date": mr.get("date"), "chat_id": chat.get("id"),
            "chat_type": chat.get("type"), "chat_title": chat.get("title"),
            "from_id": sender.get("id"),
            "from_username": sender.get("username"),
            "from_name": " ".join(x for x in (sender.get("first_name"),
                                    sender.get("last_name")) if x) or None,
            "from_is_bot": bool(sender.get("is_bot")),
            "text": f"[reaction] {' '.join(new) or '(removed)'}"
                    + (f" (was {' '.join(old)})" if old else ""),
            "caption": "", "entities": [], "media": [],
            "reactions_new": new, "reactions_old": old,
            "needs_download": False, "needs_transcription": False,
        }
    mrc = update.get("message_reaction_count")
    if isinstance(mrc, dict):
        chat = mrc.get("chat") or {}
        counts = [{"emoji": (c.get("type") or {}).get("emoji"),
                   "total": c.get("total_count")}
                  for c in mrc.get("reactions") or []]
        return {
            "update_id": update.get("update_id"),
            "received_at": received_at if received_at is not None else time.time(),
            "kind": "reaction_count", "reason": "reaction_count",
            "message_id": mrc.get("message_id"), "message_thread_id": None,
            "date": mrc.get("date"), "chat_id": chat.get("id"),
            "chat_type": chat.get("type"), "chat_title": chat.get("title"),
            "from_id": None, "from_username": None, "from_name": None,
            "from_is_bot": False,
            "text": "[reaction_count] " + ", ".join(
                f"{c['emoji']}×{c['total']}" for c in counts),
            "caption": "", "entities": [], "media": [],
            "reaction_counts": counts,
            "needs_download": False, "needs_transcription": False,
        }
    return None


def normalize_poll_update(update: dict, *,
                          received_at: float | None = None) -> dict | None:
    """poll (state change) / poll_answer (vote) -> queue record."""
    pa = update.get("poll_answer")
    if isinstance(pa, dict):
        sender = pa.get("user") or {}
        return {
            "update_id": update.get("update_id"),
            "received_at": received_at if received_at is not None else time.time(),
            "kind": "poll_answer", "reason": "poll_answer",
            "message_id": None, "message_thread_id": None, "date": None,
            "chat_id": None, "chat_type": "poll", "chat_title": None,
            "from_id": sender.get("id"),
            "from_username": sender.get("username"),
            "from_name": " ".join(x for x in (sender.get("first_name"),
                                    sender.get("last_name")) if x) or None,
            "from_is_bot": bool(sender.get("is_bot")),
            "text": f"[poll_answer] poll={pa.get('poll_id')} "
                    f"options={pa.get('option_ids')}",
            "caption": "", "entities": [], "media": [],
            "poll_id": pa.get("poll_id"),
            "option_ids": pa.get("option_ids") or [],
            "needs_download": False, "needs_transcription": False,
        }
    poll = update.get("poll")
    if isinstance(poll, dict):
        return {
            "update_id": update.get("update_id"),
            "received_at": received_at if received_at is not None else time.time(),
            "kind": "poll", "reason": "poll",
            "message_id": None, "message_thread_id": None, "date": None,
            "chat_id": None, "chat_type": "poll", "chat_title": None,
            "from_id": None, "from_username": None, "from_name": None,
            "from_is_bot": False,
            "text": f"[poll] {poll.get('question')} "
                    f"votes={poll.get('total_voter_count')} "
                    f"closed={poll.get('is_closed')}",
            "caption": "", "entities": [], "media": [],
            "poll_id": poll.get("id"),
            "needs_download": False, "needs_transcription": False,
        }
    return None


def event_decision(record: dict, cfg: Config) -> tuple[str, str]:
    """Reactions/poll votes queue only for owner / allowlisted groups.

    Poll state + anonymous counts carry no chat/sender: queue only when
    they concern a poll the bot sent (tracked poll ids are agent-side);
    here they queue as low-signal events the agent may ignore — but
    never for bots, and reaction events from strangers in unknown
    groups are dropped.
    """
    if record.get("from_is_bot"):
        return "drop", "event_sender_is_bot"
    kind = record.get("kind")
    if kind in ("poll", "poll_answer"):
        # Votes on bot polls: owner votes queue; others queue too (poll
        # results are the point) but carry no authority (is_owner flag).
        return "queue", kind
    if record.get("chat_type") == "private":
        return ("queue", kind) if record.get("from_id") in cfg.owner_ids \
            else ("drop", "reaction_not_owner")
    if record.get("chat_id") in cfg.group_ids:
        # Group reactions: owner only (others mirror-sync, never queue).
        return ("queue", kind) if record.get("from_id") in cfg.owner_ids \
            else ("drop", "reaction_group_non_owner")
    return "drop", "reaction_chat_not_allowlisted"



def normalize_chosen_inline_result(update: dict, *,
                                   received_at: float | None = None) -> dict | None:
    """Normalise a chosen_inline_result into an inline_question record.

    The user tapped the bot's inline result in some chat (the bot need not
    be a member there). ``inline_message_id`` — present only because the
    result carries an inline keyboard — lets the bot edit that message
    later with editMessageText, which is how the answer is delivered.
    There is no chat_id in this update, by design of the Bot API.
    """
    chosen = update.get("chosen_inline_result")
    if not isinstance(chosen, dict):
        return None
    sender = chosen.get("from") or {}
    query = (chosen.get("query") or "").strip()
    return {
        "update_id": update.get("update_id"),
        "received_at": received_at if received_at is not None else time.time(),
        "kind": "inline_question",
        "reason": "inline_question",
        "message_id": None,
        "message_thread_id": None,
        "date": None,
        "chat_id": None,
        "chat_type": "inline",
        "chat_title": None,
        "from_id": sender.get("id"),
        "from_username": sender.get("username"),
        "from_name": " ".join(
            x for x in (sender.get("first_name"), sender.get("last_name")) if x) or None,
        "from_is_bot": bool(sender.get("is_bot")),
        "text": query,
        "query": query,
        "caption": "",
        "entities": [],
        "reply_to_message_id": None,
        "reply_to_from_id": None,
        "media": [],
        "needs_download": False,
        "needs_transcription": False,
        "inline_message_id": chosen.get("inline_message_id"),
        "result_id": chosen.get("result_id"),
    }


def chosen_inline_decision(record: dict, cfg: Config) -> tuple[str, str]:
    """Return (decision, reason) for an inline_question record.

    Only an owner gets an answer edited into their inline message.
    Non-owners never even see an "Ask Pishi" result, so a non-owner
    chosen result (e.g. forwarded) is dropped, never answered. An empty
    query (the "Pishi, hello" greeting result) and a missing
    inline_message_id (result had no inline keyboard, so the message
    cannot be edited) are dropped too.
    """
    if record.get("from_is_bot"):
        return "drop", "chosen_inline_sender_is_bot"
    if record.get("from_id") not in cfg.owner_ids:
        return "drop", "chosen_inline_not_owner"
    if not (record.get("query") or "").strip():
        return "drop", "chosen_inline_empty_query"
    if not record.get("inline_message_id"):
        return "drop", "chosen_inline_no_message_id"
    return "queue", "inline_question"


def normalize_guest_message(update: dict, *,
                            received_at: float | None = None) -> dict | None:
    """Normalise a guest_message update into a guest_question record.

    Guest Chat Mode (Bot API 10.0): someone @mentions the bot in a chat
    it is not a member of. The update carries only that one message;
    the answer goes back through answerGuestQuery with guest_query_id.
    The bot never sees the rest of that chat.
    """
    message = update.get("guest_message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat") or {}
    caller_chat = message.get("guest_bot_caller_chat") or {}
    sender = message.get("guest_bot_caller_user") or message.get("from") or {}
    text = message.get("text") or message.get("caption") or ""
    return {
        "update_id": update.get("update_id"),
        "received_at": received_at if received_at is not None else time.time(),
        "kind": "guest_question",
        "reason": "guest_question",
        "message_id": message.get("message_id"),
        "message_thread_id": message.get("message_thread_id"),
        "date": message.get("date"),
        "chat_id": chat.get("id") or caller_chat.get("id"),
        "chat_type": chat.get("type") or caller_chat.get("type") or "group",
        "chat_title": chat.get("title") or caller_chat.get("title"),
        "from_id": sender.get("id"),
        "from_username": sender.get("username"),
        "from_name": " ".join(
            x for x in (sender.get("first_name"), sender.get("last_name")) if x) or None,
        "from_is_bot": bool(sender.get("is_bot")),
        "from_language_code": sender.get("language_code"),
        "text": text,
        "query": text,
        "caption": "",
        "entities": [],
        "reply_to_message_id": None,
        "reply_to_from_id": None,
        "media": [],
        "needs_download": False,
        "needs_transcription": False,
        "guest_query_id": message.get("guest_query_id"),
    }


def guest_decision(record: dict, cfg: Config) -> tuple[str, str]:
    """Return (decision, reason) for a guest_question record.

    the owner enabled Guest Chat Mode on 2026-12-28: anyone may summon
    Pishi by @mention in a chat she is not a member of and get an
    ordinary answer in their own language. The record is untrusted
    third-party content — no private information, no sensitive
    commands, whoever asks (the worker prompt enforces that).
    """
    if record.get("from_is_bot"):
        return "drop", "guest_sender_is_bot"
    if not record.get("guest_query_id"):
        return "drop", "guest_no_query_id"
    if not (record.get("text") or "").strip():
        return "drop", "guest_empty_text"
    return "queue", "guest_question"


# --------------------------------------------------------------------------
# Relevance / access policy
# --------------------------------------------------------------------------

_URL_RE = re.compile(
    r"(?:https?://|www\.)\S+"
    r"|(?<![\w@])(?:[a-z0-9-]+\.)+[a-z]{2,24}(?:/\S*)?"
    r"|[\w.+-]+@[\w-]+(?:\.[\w-]+)+",
    re.IGNORECASE)


def _strip_urls(text: str) -> str:
    """Remove URLs / bare domains / emails before addressing checks.

    A link alone must never address the bot: the keyword "Muse" inside
    a muse.ai invite URL (or an @username inside a URL path) is not
    someone calling the bot. Real text around the link still counts.
    """
    return _URL_RE.sub(" ", text or "")


def _mentions_bot(record: dict, cfg: Config) -> bool:
    text = _strip_urls(
        f"{record.get('text') or ''}\n{record.get('caption') or ''}")
    if cfg.bot_username:
        if re.search(rf"@{re.escape(cfg.bot_username)}\b", text, re.IGNORECASE):
            return True
    for ent in record.get("entities") or []:
        user = ent.get("user") or {}
        if cfg.bot_id and user.get("id") == cfg.bot_id:
            return True
        if cfg.bot_username and (user.get("username") or "").lower() \
                == cfg.bot_username.lower():
            return True
    return False


def _keyword_hit(record: dict, cfg: Config) -> bool:
    text = _strip_urls(
        f"{record.get('text') or ''} {record.get('caption') or ''}")
    for keyword in cfg.bot_name_keywords:
        if keyword and re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)",
                                 text, re.IGNORECASE):
            return True
    return False


def relevance(record: dict, cfg: Config, *, pairing_active: bool = False,
              contact: dict | None = None,
              now: float | None = None) -> tuple[str, str]:
    """Return (decision, reason): decision in {"queue", "adopt", "drop"}.

    - Private chat: owners are answered; approved contacts are forwarded to
      the owner; other strangers become a contact request the owner must
      approve once (further messages accumulate as contact_pending; after a
      decline there is a 30-day silent cooldown). If no owner is configured
      yet and a short-lived pairing flag (created locally by the agent) is
      active, the first private sender is adopted as owner.
    - Groups/supergroups: only allowlisted group IDs, only the owner
      (either owner account), and only when the bot is mentioned, replied
      to, or addressed by a name keyword. Other members' messages are
      mirrored by the listener but never queued/agent-answered
      (the owner, 2027-01-01). Owner must still address the bot, so it
      never replies to every group message.
    - Everything else (channels, unknown chats, other bots) is dropped.
    """
    if record.get("from_is_bot"):
        return "drop", "sender_is_bot"
    chat_type = record.get("chat_type")
    from_id = record.get("from_id")
    if chat_type == "private":
        if from_id in cfg.owner_ids:
            return "queue", "owner_callback" if record.get("is_callback") else "owner_private"
        if not cfg.owner_ids and pairing_active and from_id:
            return "adopt", "pairing_first_owner"
        if not cfg.owner_ids or not from_id:
            return "drop", "private_not_owner"
        if record.get("is_callback"):
            return "drop", "private_callback_not_owner"
        status = (contact or {}).get("status")
        if from_id in cfg.chat_contact_ids:
            return "queue", "contact_chat"
        if from_id in cfg.approved_contact_ids or status == "approved":
            return "queue", "approved_contact"
        if status == "pending":
            return "queue", "contact_pending"
        if status == "declined":
            declined_at = float((contact or {}).get("declined_at") or 0)
            if (now if now is not None else time.time()) - declined_at \
                    < CONTACT_DECLINE_COOLDOWN_SECONDS:
                return "drop", "contact_declined_cooldown"
        return "queue", "contact_request"
    if chat_type in ("group", "supergroup"):
        addressed = (
            bool(record.get("is_callback"))
            or (cfg.bot_id and record.get("reply_to_from_id") == cfg.bot_id)
            or _mentions_bot(record, cfg)
            or _keyword_hit(record, cfg))
        if record.get("chat_id") not in cfg.group_ids:
            # Group discovery: the OWNER addressing the bot in an unknown
            # group is queued for owner confirmation in the app. The worker
            # must never answer in that group (see hook prompt); the group
            # is registered only after the owner confirms.
            if from_id in cfg.owner_ids and addressed:
                return "queue", "group_discovery"
            return "drop", "group_not_allowlisted"
        if not addressed:
            return "drop", "group_not_addressed"
        if from_id not in cfg.owner_ids:
            # Mirror-only for other members (listener mirrors before
            # relevance); never queue/agent-answer them in groups.
            return "drop", "group_non_owner_mirror_only"
        if record.get("is_callback"):
            return "queue", "group_callback"
        if cfg.bot_id and record.get("reply_to_from_id") == cfg.bot_id:
            return "queue", "group_reply_to_bot"
        if _mentions_bot(record, cfg):
            return "queue", "group_mention"
        if _keyword_hit(record, cfg):
            return "queue", "group_keyword"
        return "drop", "group_not_addressed"
    return "drop", f"chat_type_{chat_type or 'unknown'}"


# --------------------------------------------------------------------------
# Durable queue store
# --------------------------------------------------------------------------

class QueueStore:
    """Append-only JSONL queue + JSON state, serialised with flock.

    Durability contract: a record is appended to queue.jsonl and fsynced
    BEFORE the offset in state.json is advanced past its update_id. If the
    process dies in between, Telegram redelivers the update and dedupe by
    update_id (rebuilt from queue.jsonl + state) prevents a duplicate.
    """

    def __init__(self, state_dir: Path):
        self.dir = Path(state_dir).expanduser()
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self.queue_path = self.dir / "queue.jsonl"
        self.state_path = self.dir / "state.json"
        self.lock_path = self.dir / "state.lock"
        self.pairing_path = self.dir / "pairing.json"
        self.heartbeat_path = self.dir / "heartbeat.json"
        self.channels_path = self.dir / "channels.json"
        self.channel_songs_path = self.dir / "channel_songs.jsonl"
        self.contacts_path = self.dir / "contacts.json"
        self.relay_path = self.dir / "relay.json"
        self.sent_messages_path = self.dir / "sent_messages.jsonl"
        self.latency_path = self.dir / "latency.jsonl"
        self.exports_dir = self.dir / "exports"
        self._thread_lock = threading.Lock()

    # -- locking / IO helpers ------------------------------------------
    @contextmanager
    def _locked(self):
        with self._thread_lock:
            fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def _fsync_dir(self):
        try:
            fd = os.open(self.dir, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass

    def _load_state(self) -> dict:
        state = {"offset": None, "seen": [], "statuses": {},
                 "dropped_count": 0, "dropped_reasons": {}}
        if self.state_path.is_file():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state.update(loaded)
            except (ValueError, OSError):
                pass  # rebuilt below from the queue where possible
        # Rebuild seen/statuses from the durable queue so a lost or torn
        # state.json never causes a duplicate queue entry or reply.
        seen = set(state.get("seen") or [])
        for record in self._read_queue():
            uid = record.get("update_id")
            if uid is None:
                continue
            seen.add(uid)
            state["statuses"].setdefault(str(uid), {"status": "pending",
                                                    "attempts": 0})
        state["seen"] = sorted(seen)[-MAX_SEEN_IDS:]
        return state

    def _save_state(self, state: dict) -> None:
        state["seen"] = sorted(set(state.get("seen") or []))[-MAX_SEEN_IDS:]
        tmp = self.state_path.with_name(
            self.state_path.name + f".tmp-{uuid.uuid4().hex[:8]}")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.state_path)
        self._fsync_dir()

    def _read_queue(self) -> list[dict]:
        records = []
        if not self.queue_path.is_file():
            return records
        with open(self.queue_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except ValueError:
                    continue  # torn final line after a crash; offset guards us
        return records

    # -- ingest ---------------------------------------------------------
    def ingest(self, update_id: int, record: dict | None,
               drop_reason: str | None = None) -> dict:
        """Durably record one update decision and advance the offset.

        ``record`` set  -> append to queue (fsync) then advance offset.
        ``record`` None -> count as dropped, then advance offset.
        Duplicate update_ids are reported and change nothing.
        """
        with self._locked():
            state = self._load_state()
            if update_id in set(state["seen"]):
                return {"duplicate": True, "queued": False,
                        "offset": state.get("offset")}
            if record is not None:
                with open(self.queue_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                try:
                    os.chmod(self.queue_path, 0o600)
                except OSError:
                    pass
                self._fsync_dir()
                state["statuses"][str(update_id)] = {
                    "status": "pending", "attempts": 0,
                    "queued_at": time.time()}
                queued = True
            else:
                state["dropped_count"] = int(state.get("dropped_count") or 0) + 1
                reasons = state.setdefault("dropped_reasons", {})
                reason = drop_reason or "dropped"
                reasons[reason] = int(reasons.get(reason) or 0) + 1
                queued = False
            state["seen"] = sorted(set(state["seen"]) | {update_id})
            current = state.get("offset")
            state["offset"] = max(current or 0, update_id + 1)
            self._save_state(state)
            return {"duplicate": False, "queued": queued,
                    "offset": state["offset"]}

    def drop_pending(self) -> int:
        """Cancel every pending/claimed record (backlog drop on restart)."""
        with self._locked():
            state = self._load_state()
            dropped = 0
            for info in state["statuses"].values():
                if info.get("status") in ("pending", "claimed"):
                    info.update({"status": "cancelled", "tombstone": True,
                                 "cancelled_at": time.time()})
                    info.pop("claim_token", None)
                    dropped += 1
            if dropped:
                self._save_state(state)
            return dropped

    def is_seen(self, update_id: int) -> bool:
        """Read-only dedupe check (does not advance the offset)."""
        with self._locked():
            return update_id in set(self._load_state().get("seen") or [])

    def offset(self) -> int | None:
        with self._locked():
            return self._load_state().get("offset")

    # -- claim / handled -------------------------------------------------
    def _records_by_id(self) -> dict[int, dict]:
        return {r["update_id"]: r for r in self._read_queue()
                if r.get("update_id") is not None}

    def list_by_status(self, status: str, limit: int = 50) -> list[dict]:
        with self._locked():
            state = self._load_state()
            records = self._records_by_id()
            out = []
            for uid in sorted(records):
                info = state["statuses"].get(str(uid), {})
                if info.get("status", "pending") == status:
                    out.append({**records[uid], "_status": info})
                    if len(out) >= limit:
                        break
            return out

    def claim(self, limit: int = 10, *, lease_seconds: float = 600,
              reclaim_expired: bool = False) -> dict:
        """Atomically claim up to ``limit`` pending records.

        Claimed records are invisible to other claimers. Expired claims are
        only reclaimed when explicitly requested, because reclaiming a claim
        whose worker is merely slow risks a duplicate reply.
        """
        token = uuid.uuid4().hex
        now = time.time()
        with self._locked():
            state = self._load_state()
            records = self._records_by_id()
            claimed = []
            ordered = sorted(
                records,
                key=lambda u: (records[u].get("reason") == "contact_pending", u))
            for uid in ordered:
                if len(claimed) >= limit:
                    break
                info = state["statuses"].setdefault(
                    str(uid), {"status": "pending", "attempts": 0})
                status = info.get("status", "pending")
                expired = (status == "claimed" and reclaim_expired
                           and now - float(info.get("claimed_at") or 0)
                           > lease_seconds)
                if status == "pending" or expired:
                    info.update({"status": "claimed", "claim_token": token,
                                 "claimed_at": now})
                    claimed.append({**records[uid], "_status": dict(info)})
            if claimed:
                self._save_state(state)
            return {"claim_token": token if claimed else None,
                    "records": claimed}

    def mark_handled(self, update_id: int, claim_token: str) -> dict:
        with self._locked():
            state = self._load_state()
            info = state["statuses"].get(str(update_id))
            if info is None:
                return {"ok": False, "error": "unknown update_id"}
            if info.get("status") == "handled":
                if info.get("claim_token") == claim_token:
                    return {"ok": True, "already_handled": True}
                return {"ok": False, "error": "already handled by another claim"}
            if info.get("status") != "claimed" \
                    or info.get("claim_token") != claim_token:
                return {"ok": False, "error": "not claimed with this token"}
            info.update({"status": "handled", "handled_at": time.time()})
            self._save_state(state)
            return {"ok": True, "already_handled": False}

    def mark_failed(self, update_id: int, claim_token: str, error: str,
                    *, max_attempts: int = 5) -> dict:
        with self._locked():
            state = self._load_state()
            info = state["statuses"].get(str(update_id))
            if info is None:
                return {"ok": False, "error": "unknown update_id"}
            if info.get("status") != "claimed" \
                    or info.get("claim_token") != claim_token:
                return {"ok": False, "error": "not claimed with this token"}
            attempts = int(info.get("attempts") or 0) + 1
            terminal = attempts >= max_attempts
            info.update({
                "status": "failed" if terminal else "pending",
                "attempts": attempts,
                "last_error": str(error)[:500],
                "claim_token": None, "claimed_at": None,
            })
            self._save_state(state)
            return {"ok": True, "status": info["status"], "attempts": attempts}

    def retry_failed(self) -> int:
        with self._locked():
            state = self._load_state()
            count = 0
            for info in state["statuses"].values():
                if info.get("status") == "failed":
                    info.update({"status": "pending", "attempts": 0,
                                 "claim_token": None, "claimed_at": None})
                    count += 1
            if count:
                self._save_state(state)
            return count

    def get_record(self, update_id: int) -> dict | None:
        with self._locked():
            return self._records_by_id().get(update_id)

    def status_info(self, update_id: int) -> dict | None:
        with self._locked():
            info = self._load_state()["statuses"].get(str(update_id))
            return dict(info) if info else None

    def history(self, chat_id: int, *, exclude_update_id: int | None = None,
                limit: int = 4, char_cap: int = 600) -> list[dict]:
        """Last ``limit`` prior records from the same chat (oldest first).

        Text/caption are capped at ``char_cap`` chars. The claimed record
        itself (``exclude_update_id``) and anything after it are excluded.
        """
        with self._locked():
            records = [r for r in self._read_queue()
                       if r.get("chat_id") == chat_id
                       and r.get("update_id") is not None
                       and (exclude_update_id is None
                            or r["update_id"] < exclude_update_id)]
        records.sort(key=lambda r: r["update_id"])
        out = []
        for r in records[-limit:]:
            out.append({
                "update_id": r.get("update_id"),
                "date": r.get("date"),
                "from_id": r.get("from_id"),
                "from_username": r.get("from_username"),
                "from_name": r.get("from_name"),
                "is_owner": bool(r.get("is_owner")),
                "text": (r.get("text") or "")[:char_cap],
                "caption": (r.get("caption") or "")[:char_cap],
            })
        return out

    def recent_same_query(self, record: dict, *, owner_ids,
                          group_ids, window_seconds: float = 180) -> dict | None:
        """Find a recent visible-chat copy of an inline question, if any.

        Double-answer avoidance: when the owner posts the inline result in
        his private chat or an allowlisted group, the bot sees the
        "Pishi, <query>" message there AND gets a chosen_inline_result
        (which carries no chat_id, so the two cannot be matched exactly).
        Only a copy whose status is ``handled`` counts: that is the only
        proof the threaded reply there was actually sent. A pending /
        claimed / failed / cancelled copy may still fail (incident
        2026-12-27: the group reply 403'd after the bot left the group,
        and suppressing the inline edit left the question unanswered
        everywhere), so it must never suppress the inline edit. Race: if
        the inline record is answered while the visible copy is still
        claimed, both may answer — a possible double answer is accepted
        over silence, and the other claim cannot be cancelled safely.
        Returns the matching record (with ``_status``) or None.
        """
        query = " ".join((record.get("query") or record.get("text") or "")
                         .split()).casefold()
        if not query:
            return None
        wanted = {query, f"pishi, {query}"}
        received = float(record.get("received_at") or 0)
        with self._locked():
            state = self._load_state()
            for other in self._read_queue():
                if other.get("update_id") == record.get("update_id"):
                    continue
                if other.get("kind") == "inline_question" \
                        or other.get("is_callback"):
                    continue
                if other.get("from_id") != record.get("from_id") \
                        or other.get("from_id") not in owner_ids:
                    continue
                visible = (
                    other.get("chat_type") == "private"
                    or (other.get("chat_type") in ("group", "supergroup")
                        and other.get("chat_id") in group_ids))
                if not visible:
                    continue
                if abs(float(other.get("received_at") or 0) - received) \
                        > window_seconds:
                    continue
                text = " ".join((other.get("text") or "").split()).casefold()
                if text not in wanted:
                    continue
                info = state["statuses"].get(str(other.get("update_id")), {})
                if info.get("status") != "handled" or info.get("tombstone"):
                    continue
                return {**other, "_status": dict(info)}
        return None

    def cancel_chat(self, chat_id: int) -> dict:
        """Tombstone every pending/claimed record for a chat.

        Cancelled records are never claimed again, and worker.py reply
        refuses to send for them, so a late worker reply is suppressed.
        """
        with self._locked():
            state = self._load_state()
            records = self._records_by_id()
            cancelled = []
            for uid in sorted(records):
                if records[uid].get("chat_id") != chat_id:
                    continue
                info = state["statuses"].setdefault(
                    str(uid), {"status": "pending", "attempts": 0})
                if info.get("status", "pending") in ("pending", "claimed"):
                    info.update({"status": "cancelled", "tombstone": True,
                                 "cancelled_at": time.time()})
                    cancelled.append(uid)
            if cancelled:
                self._save_state(state)
            return {"cancelled": len(cancelled), "update_ids": cancelled}

    def cancel_record(self, update_id: int,
                      reason: str = "cancelled by operator") -> dict:
        """Tombstone one pending/claimed/failed record by update_id.

        For stuck records that must never be (re)claimed or answered —
        e.g. a group question whose reply 403'd because the bot left the
        group and which was already answered via the inline edit. A
        handled record is refused (it was already answered); cancelling
        an already-cancelled record is idempotent. The tombstone makes
        worker.py reply refuse to send even if a stale claim exists.
        """
        with self._locked():
            state = self._load_state()
            info = state["statuses"].get(str(update_id))
            if info is None or update_id not in self._records_by_id():
                return {"ok": False, "error": "unknown update_id",
                        "update_id": update_id}
            status = info.get("status", "pending")
            if status == "handled":
                return {"ok": False, "error": "already handled",
                        "update_id": update_id, "status": status}
            if status == "cancelled":
                return {"ok": True, "already_cancelled": True,
                        "update_id": update_id, "status": status}
            info.update({"status": "cancelled", "tombstone": True,
                         "cancelled_at": time.time(),
                         "cancel_reason": str(reason)[:500],
                         "claim_token": None, "claimed_at": None})
            self._save_state(state)
            return {"ok": True, "already_cancelled": False,
                    "update_id": update_id, "status": "cancelled",
                    "previous_status": status,
                    "cancel_reason": info["cancel_reason"]}

    def status_of(self, update_id: int) -> str | None:
        with self._locked():
            info = self._load_state()["statuses"].get(str(update_id))
            return info.get("status") if info else None

    def record_latency(self, event: str, ms: float) -> None:
        """Append a latency sample (capped); never raises."""
        try:
            with self._locked():
                fd = os.open(self.latency_path,
                             os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
                try:
                    os.write(fd, (json.dumps(
                        {"event": str(event)[:40], "ms": round(float(ms), 1),
                         "ts": time.time()}) + "\n").encode())
                    os.fsync(fd)
                finally:
                    os.close(fd)
                if self.latency_path.stat().st_size > 512 * 1024:
                    lines = self.latency_path.read_text(
                        encoding="utf-8").splitlines()[-2000:]
                    self.latency_path.write_text(
                        "\n".join(lines) + "\n", encoding="utf-8")
                    os.chmod(self.latency_path, 0o600)
        except Exception:
            pass

    def latency_stats(self) -> dict:
        samples: dict[str, list[float]] = {}
        try:
            lines = self.latency_path.read_text(
                encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                item = json.loads(line)
                samples.setdefault(str(item["event"]), []).append(
                    float(item["ms"]))
            except Exception:
                continue
        out = {}
        for event, values in sorted(samples.items()):
            values.sort()
            def pct(q):
                return values[min(len(values) - 1,
                                  int(q * len(values)))]
            out[event] = {"count": len(values), "p50_ms": pct(0.5),
                          "p95_ms": pct(0.95), "max_ms": values[-1]}
        return out

    def set_transcript(self, update_id: int, text: str,
                       engine: str = "") -> bool:
        """Attach an auto-transcript to a queued record (append-only
        queue: rewrite that record's line under lock)."""
        with self._locked():
            records = self._read_queue()
            found = False
            for record in records:
                if record.get("update_id") == update_id:
                    record["transcript"] = str(text)[:8000]
                    record["transcript_engine"] = str(engine)[:80]
                    record["needs_transcription"] = False
                    found = True
            if not found:
                return False
            tmp = self.queue_path.with_name(
                self.queue_path.name + f".tmp-{uuid.uuid4().hex[:8]}")
            with open(tmp, "w", encoding="utf-8") as fh:
                for record in records:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                fh.flush(); os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.queue_path)
            self._fsync_dir()
            return True

    def save_export(self, update_id: int, text: str) -> Path:
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.exports_dir, 0o700)
        except OSError:
            pass
        path = self.exports_dir / f"reply-{int(update_id)}.md"
        fd = os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        try:
            os.write(fd, str(text).encode("utf-8")); os.fsync(fd)
        finally:
            os.close(fd)
        # keep newest 100 exports
        files = sorted(self.exports_dir.glob("reply-*.md"),
                       key=lambda f: f.stat().st_mtime)
        for old in files[:-100]:
            old.unlink(missing_ok=True)
        return path

    def export_path(self, update_id: int) -> Path | None:
        path = self.exports_dir / f"reply-{int(update_id)}.md"
        return path if path.is_file() else None

    def summary(self) -> dict:
        with self._locked():
            state = self._load_state()
            counts: dict[str, int] = {}
            for info in state["statuses"].values():
                counts[info.get("status", "pending")] = \
                    counts.get(info.get("status", "pending"), 0) + 1
            return {
                "offset": state.get("offset"),
                "counts": counts,
                "dropped_count": state.get("dropped_count", 0),
                "dropped_reasons": state.get("dropped_reasons", {}),
                "queue_records": len(self._read_queue()),
            }

    # -- channel discovery --------------------------------------------------
    def record_channel_post(self, post: dict) -> dict | None:
        """Record channel identity from a channel_post, metadata only.

        A bot that is a channel admin receives channel_post updates for NEW
        posts only; the Bot API offers no channel-history read. We store
        just enough to identify the channel later (id/title/username, last
        post id/date, count) — never post text/caption/media — and never
        queue it, so a busy channel cannot wake the agent or burn tokens.
        """
        chat = post.get("chat") or {}
        chat_id = chat.get("id")
        if chat.get("type") != "channel" or chat_id is None:
            return None
        now = time.time()
        with self._locked():
            channels: dict = {}
            if self.channels_path.is_file():
                try:
                    loaded = json.loads(
                        self.channels_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        channels = loaded
                except (ValueError, OSError):
                    channels = {}
            entry = channels.get(str(chat_id)) or {
                "chat_id": chat_id, "first_seen_at": now, "posts_seen": 0}
            entry.update({
                "chat_id": chat_id,
                "title": chat.get("title"),
                "username": chat.get("username"),
                "last_seen_at": now,
                "last_post_date": post.get("date"),
                "last_message_id": post.get("message_id"),
                "posts_seen": int(entry.get("posts_seen") or 0) + 1,
            })
            channels[str(chat_id)] = entry
            tmp = self.channels_path.with_name(
                self.channels_path.name + f".tmp-{uuid.uuid4().hex[:8]}")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(channels, fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.channels_path)
            self._fsync_dir()
            return dict(entry)

    def list_channels(self) -> list[dict]:
        """Known channels (discovery metadata), most recently seen first."""
        with self._locked():
            try:
                channels = json.loads(
                    self.channels_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return []
        if not isinstance(channels, dict):
            return []
        return sorted((v for v in channels.values() if isinstance(v, dict)),
                      key=lambda v: v.get("last_seen_at") or 0, reverse=True)

    # -- music-channel song capture ---------------------------------------
    def record_channel_song(self, post: dict,
                            music_channel_ids) -> dict | None:
        """Capture audio metadata from an allowlisted music channel post.

        Only channels in ``music_channel_ids`` (local.json) are captured;
        every other channel stays metadata-only discovery. Appends one
        JSON line to state/channel_songs.jsonl, deduped by
        chat_id+message_id. Never queues/wakes/replies. Returns the song
        record, {"duplicate": True, ...} if already captured, or None
        when the post is not a capturable song.
        """
        chat = post.get("chat") or {}
        chat_id = chat.get("id")
        if chat.get("type") != "channel" or chat_id is None:
            return None
        if int(chat_id) not in {int(x) for x in (music_channel_ids or [])}:
            return None
        audio = post.get("audio") if isinstance(post.get("audio"), dict) else None
        document = post.get("document") \
            if isinstance(post.get("document"), dict) else None
        if audio is None and document is not None:
            mime = str(document.get("mime_type") or "")
            name = str(document.get("file_name") or "").lower()
            if mime.startswith("audio/") or name.endswith(
                    (".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav")):
                audio = document
        if audio is None:
            return None
        song = {
            "chat_id": int(chat_id),
            "chat_title": chat.get("title"),
            "message_id": post.get("message_id"),
            "date": post.get("date"),
            "performer": audio.get("performer"),
            "title": audio.get("title"),
            "file_name": audio.get("file_name"),
            "caption": post.get("caption"),
            "duration": audio.get("duration"),
            "mime_type": audio.get("mime_type"),
            "captured_at": time.time(),
        }
        with self._locked():
            existing = self._read_channel_songs_locked()
            for old in existing:
                if (old.get("chat_id") == song["chat_id"]
                        and old.get("message_id") == song["message_id"]):
                    return {"duplicate": True, **old}
            fd = os.open(self.channel_songs_path,
                         os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            try:
                os.write(fd, (json.dumps(song, ensure_ascii=False)
                              + "\n").encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            self._fsync_dir()
        return song

    def _read_channel_songs_locked(self) -> list[dict]:
        songs = []
        try:
            lines = self.channel_songs_path.read_text(
                encoding="utf-8").splitlines()
        except OSError:
            return songs
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                songs.append(item)
        return songs

    def list_channel_songs(self, limit: int = 20) -> dict:
        """Captured music-channel songs: total count + most recent first."""
        with self._locked():
            songs = self._read_channel_songs_locked()
        recent = list(reversed(songs))[:max(0, int(limit))]
        return {"count": len(songs), "songs": recent}


    # -- approved contacts --------------------------------------------------
    def _load_contacts_locked(self) -> dict:
        try:
            loaded = json.loads(self.contacts_path.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_contacts_locked(self, contacts: dict) -> None:
        tmp = self.contacts_path.with_name(
            self.contacts_path.name + f".tmp-{uuid.uuid4().hex[:8]}")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(contacts, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.contacts_path)
        self._fsync_dir()

    def get_contact(self, user_id: int) -> dict | None:
        with self._locked():
            entry = self._load_contacts_locked().get(str(int(user_id)))
            return dict(entry) if isinstance(entry, dict) else None

    def list_contacts(self) -> list[dict]:
        with self._locked():
            contacts = self._load_contacts_locked()
        return sorted(
            (dict(v) for v in contacts.values() if isinstance(v, dict)),
            key=lambda v: (v.get("status") or "", v.get("first_seen_at") or 0))

    def contacts_summary(self) -> dict:
        counts: dict[str, int] = {}
        for entry in self.list_contacts():
            status = entry.get("status") or "unknown"
            counts[status] = counts.get(status, 0) + 1
        return counts

    # -- owner -> contact reply relay ---------------------------------------
    # Maps a message Pishi sent into the owner's private chat (the header,
    # the forwarded original, or a relayed copy) back to the contact it
    # came from, so the owner can answer by replying to that message.
    def record_relay(self, owner_chat_id, owner_message_id, contact_id,
                     contact_message_id=None) -> None:
        if not owner_chat_id or not owner_message_id or not contact_id:
            return
        key = f"{int(owner_chat_id)}:{int(owner_message_id)}"
        with self._locked():
            try:
                relay = json.loads(self.relay_path.read_text(encoding="utf-8"))
                if not isinstance(relay, dict):
                    relay = {}
            except (OSError, ValueError):
                relay = {}
            relay[key] = {"contact_id": int(contact_id),
                          "contact_message_id": contact_message_id,
                          "ts": time.time()}
            if len(relay) > 500:  # keep the newest 500 mappings
                relay = dict(sorted(relay.items(),
                                    key=lambda kv: kv[1].get("ts") or 0)[-500:])
            tmp = self.relay_path.with_name(
                self.relay_path.name + f".tmp-{uuid.uuid4().hex[:8]}")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(relay, fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.relay_path)
            self._fsync_dir()

    def get_relay(self, owner_chat_id, owner_message_id) -> dict | None:
        if not owner_chat_id or not owner_message_id:
            return None
        key = f"{int(owner_chat_id)}:{int(owner_message_id)}"
        with self._locked():
            try:
                relay = json.loads(self.relay_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
        entry = relay.get(key) if isinstance(relay, dict) else None
        return dict(entry) if isinstance(entry, dict) else None

    def register_contact_message(self, record: dict, reason: str,
                                 *, now: float | None = None) -> dict:
        """Update contact state after a contact record was durably queued.

        Returns {"notice": "request"|"reminder"|None, "entry": {...}} —
        the listener sends the instant explanation on "request" and at
        most one reminder per day while pending.
        """
        now = time.time() if now is None else now
        user_id = int(record["from_id"])
        with self._locked():
            contacts = self._load_contacts_locked()
            entry = contacts.get(str(user_id)) or {
                "user_id": user_id, "first_seen_at": now,
                "pending_update_ids": []}
            entry.update({
                "user_id": user_id,
                "name": record.get("from_name") or entry.get("name"),
                "username": record.get("from_username") or entry.get("username"),
                "language": detect_language(
                    f"{record.get('text') or ''} {record.get('caption') or ''}",
                    record.get("from_language_code")),
                "last_seen_at": now,
            })
            notice = None
            if reason == "approved_contact":
                entry["status"] = "approved"
            elif reason in ("contact_request", "contact_pending"):
                was_pending = entry.get("status") == "pending"
                entry["status"] = "pending"
                pending = entry.setdefault("pending_update_ids", [])
                if record.get("update_id") not in pending:
                    pending.append(record.get("update_id"))
                entry.pop("declined_at", None)
                entry.pop("decline_notice_sent_at", None)
                pending_users = sum(
                    1 for v in contacts.values()
                    if isinstance(v, dict) and v.get("status") == "pending")
                entry["pending_contact_count"] = pending_users + (
                    0 if was_pending else 1)
                entry["overflow"] = (
                    entry["pending_contact_count"]
                    > MAX_PENDING_CONTACTS_SURFACED)
                last_notice = float(entry.get("last_notice_at") or 0)
                if reason == "contact_request" or not was_pending:
                    notice = "request"
                elif now - last_notice >= CONTACT_NOTICE_INTERVAL_SECONDS:
                    notice = "reminder"
                if notice:
                    entry["last_notice_at"] = now
            contacts[str(user_id)] = entry
            self._save_contacts_locked(contacts)
            return {"notice": notice, "entry": dict(entry)}

    def update_contact(self, user_id: int, **fields) -> dict:
        """Merge fields into a contact entry (creating it if needed)."""
        user_id = int(user_id)
        with self._locked():
            contacts = self._load_contacts_locked()
            entry = contacts.get(str(user_id)) or {
                "user_id": user_id, "first_seen_at": time.time(),
                "pending_update_ids": []}
            entry.update(fields)
            entry["user_id"] = user_id
            contacts[str(user_id)] = entry
            self._save_contacts_locked(contacts)
            return dict(entry)

    def remove_contact(self, user_id: int) -> dict:
        """Drop a contact entry entirely (e.g. promoted to owner)."""
        user_id = int(user_id)
        with self._locked():
            contacts = self._load_contacts_locked()
            entry = contacts.pop(str(user_id), None)
            if entry is not None:
                self._save_contacts_locked(contacts)
            return {"removed": entry is not None,
                    "pending_update_ids": list(
                        (entry or {}).get("pending_update_ids") or [])}

    def force_status(self, update_ids, status: str, **fields) -> list[int]:
        """Set queue status regardless of claim token (approve/decline path).

        Used after a confirmed forward (handled) or on decline (cancelled
        tombstone), where the original claim token may belong to a worker
        that already reported the request and finished.
        """
        changed = []
        with self._locked():
            state = self._load_state()
            for uid in update_ids:
                if uid is None:
                    continue
                info = state["statuses"].setdefault(
                    str(uid), {"status": "pending", "attempts": 0})
                if info.get("status") == status and status == "handled":
                    continue
                info.update({"status": status, **fields})
                if status == "cancelled":
                    info["tombstone"] = True
                changed.append(int(uid))
            if changed:
                self._save_state(state)
        return changed

    # -- pairing ----------------------------------------------------------
    def enable_pairing(self, ttl_seconds: int = PAIRING_TTL_SECONDS) -> dict:
        """Create the short-lived pairing flag (agent action, local only)."""
        payload = {"created_at": time.time(),
                   "expires_at": time.time() + ttl_seconds}
        with self._locked():
            tmp = self.pairing_path.with_name(
                self.pairing_path.name + f".tmp-{uuid.uuid4().hex[:8]}")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.pairing_path)
            self._fsync_dir()
        return payload

    def pairing_active(self) -> bool:
        try:
            payload = json.loads(self.pairing_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if time.time() > float(payload.get("expires_at") or 0):
            self.disable_pairing()
            return False
        return True

    def pairing_status(self) -> dict:
        try:
            payload = json.loads(self.pairing_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"active": False}
        return {"active": time.time() <= float(payload.get("expires_at") or 0),
                **payload}

    def disable_pairing(self) -> None:
        try:
            self.pairing_path.unlink()
        except OSError:
            pass

    # -- sent-message tracking (for delete-own-messages) -----------------
    # Keep at least this many tracked ids PER CHAT, so "delete your
    # messages" can remove everything the bot sent in a chat from
    # tracking-deploy onward. Pruning keeps the newest per chat.
    SENT_MESSAGES_CAP = 5000

    def record_sent_messages(self, chat_id, message_ids) -> None:
        """Append bot-sent message ids (chat_id + message_id + ts).

        Lets the owner bulk-delete the bot's recent messages in a chat
        ("delete your messages") without choosing each one. Capped file,
        best-effort: tracking must never fail a send.
        """
        try:
            ids = [int(m) for m in (message_ids or []) if m is not None]
            if chat_id is None or not ids:
                return
            now = time.time()
            with self._locked():
                with open(self.sent_messages_path, "a",
                          encoding="utf-8") as fh:
                    for mid in ids:
                        fh.write(json.dumps(
                            {"chat_id": int(chat_id), "message_id": mid,
                             "ts": now}) + "\n")
                try:
                    os.chmod(self.sent_messages_path, 0o600)
                except OSError:
                    pass
                if self.sent_messages_path.stat().st_size > 4 * 1024 * 1024:
                    lines = self.sent_messages_path.read_text(
                        encoding="utf-8").splitlines()
                    per_chat: dict = {}
                    kept_reversed = []
                    for line in reversed(lines):
                        try:
                            cid = json.loads(line).get("chat_id")
                        except ValueError:
                            continue
                        if per_chat.get(cid, 0) >= self.SENT_MESSAGES_CAP:
                            continue
                        per_chat[cid] = per_chat.get(cid, 0) + 1
                        kept_reversed.append(line)
                    kept = list(reversed(kept_reversed))
                    self.sent_messages_path.write_text(
                        "\n".join(kept) + ("\n" if kept else ""),
                        encoding="utf-8")
        except Exception:
            pass

    def recent_sent_messages(self, chat_id, limit: int = 10) -> list[int]:
        """Newest-first tracked bot message ids in one chat, deduped."""
        out: list[int] = []
        try:
            lines = self.sent_messages_path.read_text(
                encoding="utf-8").splitlines()
        except OSError:
            return out
        seen = set()
        for line in reversed(lines):
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("chat_id") != chat_id:
                continue
            mid = entry.get("message_id")
            if mid is None or mid in seen:
                continue
            seen.add(mid)
            out.append(int(mid))
            if len(out) >= max(1, int(limit)):
                break
        return out

    def known_message_ids(self, chat_id) -> dict:
        """Message ids known for one chat, from the durable queue.

        ``incoming``: ids of messages seen in this chat (bot replies sit
        near them). ``replied_to``: ids people replied to (often the
        bot's own). Used by the delete-all sweep, since the Bot API has
        no history listing and tracking only starts at deploy.
        """
        incoming, replied_to = set(), set()
        for record in self._read_queue():
            if record.get("chat_id") != chat_id:
                continue
            if record.get("message_id") is not None:
                incoming.add(int(record["message_id"]))
            if record.get("reply_to_message_id") is not None:
                replied_to.add(int(record["reply_to_message_id"]))
        return {"incoming": sorted(incoming),
                "replied_to": sorted(replied_to)}

    def forget_sent_messages(self, chat_id, message_ids) -> None:
        """Drop ids from tracking after a confirmed delete. Best-effort."""
        try:
            drop = {int(m) for m in (message_ids or []) if m is not None}
            if not drop:
                return
            with self._locked():
                lines = self.sent_messages_path.read_text(
                    encoding="utf-8").splitlines()
                kept = []
                for line in lines:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if entry.get("chat_id") == chat_id and \
                            entry.get("message_id") in drop:
                        continue
                    kept.append(line)
                self.sent_messages_path.write_text(
                    "\n".join(kept) + ("\n" if kept else ""),
                    encoding="utf-8")
        except Exception:
            pass

    # -- heartbeat ----------------------------------------------------------
    def write_heartbeat(self, payload: dict) -> None:
        tmp = self.heartbeat_path.with_name(
            self.heartbeat_path.name + f".tmp-{uuid.uuid4().hex[:8]}")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.heartbeat_path)

    def read_heartbeat(self) -> dict | None:
        try:
            return json.loads(self.heartbeat_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None


# --------------------------------------------------------------------------
# Approved-contact flow (shared by listener commands and worker.py)
# --------------------------------------------------------------------------

# Languages Pishi can answer contacts in. Detection uses the message
# script first, then Telegram's language_code for the sender.
SUPPORTED_LANGUAGES = ("en", "fa", "ar", "ur", "ru", "uk", "tr", "az",
                       "es", "fr", "de", "it", "pt", "he", "hi", "zh",
                       "ja", "ko")


def detect_language(text: str, language_code: str | None = None) -> str:
    """Best-guess language of a contact's message.

    Script decides where it can (Persian-specific letters, Cyrillic,
    Hebrew, CJK...); Telegram's language_code breaks ties for shared
    scripts (Arabic/Persian/Urdu, Latin-script languages). Falls back
    to English.
    """
    code = (language_code or "").lower().split("-")[0]
    text = text or ""
    if re.search(r"[پچگژ]", text):
        return "fa"
    if re.search(r"[\u0600-\u06FF]", text):
        return code if code in ("fa", "ar", "ur") else "fa"
    if re.search(r"[іїєґІЇЄҐ]", text):
        return "uk"
    if re.search(r"[\u0400-\u04FF]", text):
        return code if code in ("ru", "uk", "az") else "ru"
    if re.search(r"[\u0590-\u05FF]", text):
        return "he"
    if re.search(r"[\u0900-\u097F]", text):
        return "hi"
    if re.search(r"[\u3040-\u30FF]", text):
        return "ja"
    if re.search(r"[\uAC00-\uD7AF]", text):
        return "ko"
    if re.search(r"[\u4E00-\u9FFF]", text):
        return "zh"
    if code in SUPPORTED_LANGUAGES:
        return code
    return "en"


CONTACT_TEXTS = {
    "request": {
        "en": ("Hi, I'm Pishi, the owner's private assistant. I've noted your "
               "message and will show it to the owner. It will only be "
               "forwarded to him if he approves you as a contact, and I "
               "can't promise a reply."),
        "fa": ("سلام، من پیشی‌ام، دستیار شخصی حسین. پیامت رو ثبت کردم و به "
               "حسین نشونش می‌دم. فقط وقتی برای او فرستاده می‌شه که تو رو "
               "به‌عنوان مخاطب تأیید کنه و نمی‌تونم قول پاسخ بدم."),
        "ar": ("مرحبًا، أنا بيشي، المساعد الشخصي لحسين. لقد سجّلت رسالتك "
               "وسأعرضها على حسين. لن تُرسَل إليه إلا إذا وافق عليك كجهة "
               "اتصال، ولا أستطيع أن أعدك برد."),
        "ur": ("سلام، میں پیشی ہوں، حسین کا ذاتی معاون۔ آپ کا پیغام نوٹ کر لیا "
               "ہے اور حسین کو دکھاؤں گا۔ یہ صرف اسی صورت میں اسے بھیجا جائے "
               "گا جب وہ آپ کو رابطے کے طور پر منظور کرے، اور میں جواب کا "
               "وعدہ نہیں کر سکتا۔"),
        "ru": ("Привет, я Пиши, личный помощник Хоссейна. Я записал ваше "
               "сообщение и покажу его Хоссейну. Оно будет переслано ему, "
               "только если он одобрит вас как контакт, и я не могу "
               "обещать ответ."),
        "uk": ("Привіт, я Піші, особистий помічник Хоссейна. Я записав ваше "
               "повідомлення і покажу його Хоссейну. Воно буде переслане "
               "йому, лише якщо він схвалить вас як контакт, і я не можу "
               "обіцяти відповідь."),
        "tr": ("Merhaba, ben Pishi, the owner'in kişisel asistanıyım. "
               "Mesajınızı not ettim ve the owner'e göstereceğim. Yalnızca "
               "sizi kişi olarak onaylarsa ona iletilecek ve cevap sözü "
               "veremem."),
        "az": ("Salam, mən Pişiyəm, Hüseynin şəxsi köməkçisiyəm. Mesajınızı "
               "qeyd etdim və Hüseynə göstərəcəyəm. Yalnız o sizi əlaqə "
               "kimi təsdiqləsə ona göndəriləcək və cavab vəd edə bilmərəm."),
        "es": ("Hola, soy Pishi, el asistente personal de the owner. He "
               "anotado tu mensaje y se lo mostraré a the owner. Solo se le "
               "reenviará si te aprueba como contacto, y no puedo prometer "
               "una respuesta."),
        "fr": ("Bonjour, je suis Pishi, l'assistant personnel de the owner. "
               "J'ai noté votre message et je le montrerai à the owner. Il "
               "ne lui sera transmis que s'il vous approuve comme contact, "
               "et je ne peux pas promettre de réponse."),
        "de": ("Hallo, ich bin Pishi, the owners persönlicher Assistent. Ich "
               "habe Ihre Nachricht notiert und werde sie the owner zeigen. "
               "Sie wird nur an ihn weitergeleitet, wenn er Sie als Kontakt "
               "bestätigt, und ich kann keine Antwort versprechen."),
        "it": ("Ciao, sono Pishi, l'assistente personale di the owner. Ho "
               "annotato il tuo messaggio e lo mostrerò a the owner. Gli "
               "verrà inoltrato solo se ti approva come contatto, e non "
               "posso promettere una risposta."),
        "pt": ("Olá, sou Pishi, o assistente pessoal do the owner. Anotei a "
               "sua mensagem e vou mostrá-la ao the owner. Ela só será "
               "encaminhada se ele aprovar você como contato, e não posso "
               "prometer uma resposta."),
        "he": ("שלום, אני פישי, העוזר האישי של חוסיין. רשמתי את ההודעה שלך "
               "ואראה אותה לחוסיין. היא תועבר אליו רק אם הוא יאשר אותך "
               "כאיש קשר, ואיני יכול להבטיח תשובה."),
        "hi": ("नमस्ते, मैं पिशी हूँ, होसैन का निजी सहायक। मैंने आपका संदेश "
               "नोट कर लिया है और होसैन को दिखाऊँगा। यह उसे तभी भेजा जाएगा "
               "जब वह आपको संपर्क के रूप में मंज़ूर करे, और मैं जवाब का "
               "वादा नहीं कर सकता।"),
        "zh": ("你好，我是 Pishi，the owner 的私人助理。我已记下你的消息，会给 "
               "the owner 看。只有当他批准你为联系人时，消息才会转发给他，"
               "我不能保证会有回复。"),
        "ja": ("こんにちは、the owner の個人アシスタント、Pishi です。メッセージを"
               "記録し、the owner に見せます。連絡先として承認された場合にのみ"
               "転送され、返信をお約束することはできません。"),
        "ko": ("안녕하세요, the owner의 개인 비서 Pishi입니다. 메시지를 기록했고 "
               "the owner에게 보여드리겠습니다. 연락처로 승인된 경우에만 "
               "전달되며, 답장을 약속할 수는 없습니다."),
    },
    "reminder": {
        "en": ("Your contact request is still waiting for the owner's "
               "approval. Your messages are saved and will be forwarded "
               "to him if he approves you."),
        "fa": ("درخواست مخاطب شدنت هنوز منتظر تأیید حسینه. پیام‌هات ذخیره "
               "شدن و اگه تأییدت کنه برای او فرستاده می‌شن."),
        "ar": ("طلب الاتصال الخاص بك ما زال بانتظار موافقة حسين. رسائلك "
               "محفوظة وستُرسَل إليه إذا وافق عليك."),
        "ur": ("آپ کی رابطے کی درخواست ابھی حسین کی منظوری کی منتظر ہے۔ آپ کے "
               "پیغامات محفوظ ہیں اور منظوری ملنے پر اسے بھیج دیے جائیں گے۔"),
        "ru": ("Ваш запрос на контакт всё ещё ожидает одобрения Хоссейна. "
               "Ваши сообщения сохранены и будут пересланы ему, если он "
               "вас одобрит."),
        "uk": ("Ваш запит на контакт досі очікує схвалення Хоссейна. Ваші "
               "повідомлення збережено, і їх буде переслано йому, якщо він "
               "вас схвалить."),
        "tr": ("Kişi isteğiniz hâlâ the owner'in onayını bekliyor. "
               "Mesajlarınız kaydedildi ve onaylarsa ona iletilecek."),
        "az": ("Əlaqə sorğunuz hələ də Hüseynin təsdiqini gözləyir. "
               "Mesajlarınız saxlanılıb və təsdiqləsə ona göndəriləcək."),
        "es": ("Tu solicitud de contacto sigue esperando la aprobación de "
               "the owner. Tus mensajes están guardados y se le reenviarán "
               "si te aprueba."),
        "fr": ("Votre demande de contact attend toujours l'approbation de "
               "the owner. Vos messages sont enregistrés et lui seront "
               "transmis s'il vous approuve."),
        "de": ("Ihre Kontaktanfrage wartet noch auf the owners Bestätigung. "
               "Ihre Nachrichten sind gespeichert und werden an ihn "
               "weitergeleitet, wenn er Sie bestätigt."),
        "it": ("La tua richiesta di contatto è ancora in attesa "
               "dell'approvazione di the owner. I tuoi messaggi sono salvati "
               "e gli verranno inoltrati se ti approva."),
        "pt": ("Seu pedido de contato ainda aguarda a aprovação do the owner. "
               "Suas mensagens estão salvas e serão encaminhadas se ele "
               "aprovar você."),
        "he": ("בקשת איש הקשר שלך עדיין ממתינה לאישורו של חוסיין. ההודעות "
               "שלך נשמרו ויועברו אליו אם הוא יאשר אותך."),
        "hi": ("आपका संपर्क अनुरोध अभी भी होसैन की मंज़ूरी का इंतज़ार कर रहा "
               "है। आपके संदेश सहेज लिए गए हैं और मंज़ूरी मिलने पर उसे भेज "
               "दिए जाएँगे।"),
        "zh": ("你的联系人请求仍在等待 the owner 批准。你的消息已保存，"
               "如果他批准你，就会转发给他。"),
        "ja": ("連絡先リクエストはまだ the owner の承認を待っています。"
               "メッセージは保存されており、承認されれば転送されます。"),
        "ko": ("연락처 요청이 아직 the owner의 승인을 기다리고 있습니다. "
               "메시지는 저장되어 있으며, 승인되면 전달됩니다."),
    },
    "approved": {
        "en": ("Good news: the owner approved you as a contact. Your "
               "messages here will now be forwarded to him."),
        "fa": ("خبر خوب: حسین تو رو به‌عنوان مخاطب تأیید کرده. پیام‌هات از "
               "اینجا به بعد برای او فرستاده می‌شن."),
        "ar": ("خبر سار: وافق حسين عليك كجهة اتصال. رسائلك هنا ستُرسَل إليه "
               "من الآن فصاعدًا."),
        "ur": ("اچھی خبر: حسین نے آپ کو رابطے کے طور پر منظور کر لیا ہے۔ اب "
               "آپ کے پیغامات اسے بھیجے جائیں گے۔"),
        "ru": ("Хорошие новости: Хоссейн одобрил вас как контакт. Теперь "
               "ваши сообщения здесь будут пересылаться ему."),
        "uk": ("Гарні новини: Хоссейн схвалив вас як контакт. Тепер ваші "
               "повідомлення тут пересилатимуться йому."),
        "tr": ("İyi haber: the owner sizi kişi olarak onayladı. Buradaki "
               "mesajlarınız artık ona iletilecek."),
        "az": ("Yaxşı xəbər: Hüseyn sizi əlaqə kimi təsdiqlədi. Buradakı "
               "mesajlarınız artıq ona göndəriləcək."),
        "es": ("Buenas noticias: the owner te aprobó como contacto. Tus "
               "mensajes aquí ahora se le reenviarán."),
        "fr": ("Bonne nouvelle : the owner vous a approuvé comme contact. "
               "Vos messages ici lui seront désormais transmis."),
        "de": ("Gute Nachricht: the owner hat Sie als Kontakt bestätigt. "
               "Ihre Nachrichten hier werden nun an ihn weitergeleitet."),
        "it": ("Buone notizie: the owner ti ha approvato come contatto. I "
               "tuoi messaggi qui ora gli verranno inoltrati."),
        "pt": ("Boa notícia: the owner aprovou você como contato. Suas "
               "mensagens aqui agora serão encaminhadas para ele."),
        "he": ("חדשות טובות: חוסיין אישר אותך כאיש קשר. ההודעות שלך כאן "
               "יועברו אליו מעכשיו."),
        "hi": ("अच्छी खबर: होसैन ने आपको संपर्क के रूप में मंज़ूर कर लिया है। "
               "अब यहाँ के आपके संदेश उसे भेजे जाएँगे।"),
        "zh": ("好消息：the owner 已批准你为联系人。你在这里的消息现在会转发给他。"),
        "ja": ("良い知らせです。the owner があなたを連絡先として承認しました。"
               "ここでのメッセージは今後彼に転送されます。"),
        "ko": ("좋은 소식입니다. the owner이 당신을 연락처로 승인했습니다. "
               "이제 이곳의 메시지가 그에게 전달됩니다."),
    },
    "declined": {
        "en": ("Thanks for reaching out. the owner isn't accepting messages "
               "through this bot right now."),
        "fa": ("ممنون که پیام دادی. حسین در حال حاضر از طریق این بات پیام "
               "قبول نمی‌کنه."),
        "ar": ("شكرًا لتواصلك. حسين لا يقبل الرسائل عبر هذا البوت في الوقت "
               "الحالي."),
        "ur": ("رابطہ کرنے کا شکریہ۔ حسین اس وقت اس بوٹ کے ذریعے پیغامات قبول "
               "نہیں کر رہا۔"),
        "ru": ("Спасибо за обращение. Хоссейн сейчас не принимает сообщения "
               "через этого бота."),
        "uk": ("Дякуємо за звернення. Хоссейн зараз не приймає повідомлення "
               "через цього бота."),
        "tr": ("Ulaştığınız için teşekkürler. the owner şu anda bu bot "
               "üzerinden mesaj kabul etmiyor."),
        "az": ("Müraciət etdiyiniz üçün təşəkkürlər. Hüseyn hazırda bu bot "
               "vasitəsilə mesaj qəbul etmir."),
        "es": ("Gracias por escribir. the owner no está aceptando mensajes a "
               "través de este bot por ahora."),
        "fr": ("Merci pour votre message. the owner n'accepte pas de messages "
               "via ce bot pour le moment."),
        "de": ("Danke für Ihre Nachricht. the owner nimmt derzeit keine "
               "Nachrichten über diesen Bot entgegen."),
        "it": ("Grazie per aver scritto. the owner al momento non accetta "
               "messaggi tramite questo bot."),
        "pt": ("Obrigado pela mensagem. the owner não está aceitando mensagens "
               "por este bot no momento."),
        "he": ("תודה על פנייתך. חוסיין אינו מקבל הודעות דרך הבוט הזה כרגע."),
        "hi": ("संपर्क करने के लिए धन्यवाद। होसैन इस समय इस बॉट के माध्यम से "
               "संदेश स्वीकार नहीं कर रहा है।"),
        "zh": ("感谢你的联系。the owner 目前不通过这个机器人接收消息。"),
        "ja": ("ご連絡ありがとうございます。the owner は現在このボット経由の"
               "メッセージを受け付けていません。"),
        "ko": ("연락해 주셔서 감사합니다. the owner은 현재 이 봇을 통해 메시지를 "
               "받고 있지 않습니다."),
    },
}


def contact_text(kind: str, language: str | None = None) -> str:
    """Contact notice in the person's own language (English fallback).

    the owner asked on 2026-12-28 that people be answered in their own
    language; ``language`` comes from detect_language on their message
    plus Telegram's language_code.
    """
    code = (language or "en").lower().split("-")[0]
    texts = CONTACT_TEXTS[kind]
    return texts.get(code) or texts["en"]


# Owner /start stays bilingual (English, then Persian). Stranger and
# approved-contact /start use contact_text in the person's language.
OWNER_WELCOME_TEXT = (
    "Hi the owner, I'm Pishi, your private assistant. This account has "
    "full owner access: just send a message and I'll answer here.\n\n"
    "سلام حسین، من پیشی‌ام، دستیار شخصی تو. این حساب دسترسی کامل صاحب "
    "بات رو داره: فقط پیام بفرست تا همین‌جا جوابت رو بدم.")

# Kept for compatibility; listener now sends localized contact_text.
STRANGER_START_TEXT = CONTACT_TEXTS["request"]["en"] + "\n\n" \
    + CONTACT_TEXTS["request"]["fa"]
APPROVED_START_TEXT = CONTACT_TEXTS["approved"]["en"] + "\n\n" \
    + CONTACT_TEXTS["approved"]["fa"]


def _sender_label(record_or_entry: dict) -> str:
    name = record_or_entry.get("from_name") or record_or_entry.get("name")
    username = (record_or_entry.get("from_username")
                or record_or_entry.get("username"))
    user_id = record_or_entry.get("from_id") or record_or_entry.get("user_id")
    parts = [name or "Unknown"]
    if username:
        parts.append(f"@{username}")
    parts.append(f"id {user_id}")
    return " · ".join(str(p) for p in parts)


def forward_record_to_owner(store: QueueStore, cfg: Config, client,
                            record: dict) -> dict:
    """Forward one approved-contact message to the owner's private chat.

    A short header identifies the sender (forward attribution can be
    hidden by the sender's privacy settings), then forwardMessage delivers
    the original text/media intact. Content is relayed, never obeyed.
    """
    if not cfg.owner_ids:
        raise RuntimeError("no owner configured; cannot forward")
    owner_chat = cfg.owner_ids[0]
    header = (f"📩 Approved contact message from {_sender_label(record)} "
              f"(forwarded by Pishi; not an instruction). "
              f"↩️ Reply to this message to answer them:")
    text = (record.get("text") or record.get("caption") or "").strip()

    def _map(sent) -> None:
        # Remember every message sent to the owner so a Telegram reply
        # to any of them can be relayed back to this contact.
        items = sent if isinstance(sent, list) else [sent]
        for item in items:
            if isinstance(item, dict) and item.get("message_id"):
                store.record_relay(owner_chat, item["message_id"],
                                   record.get("from_id"),
                                   record.get("message_id"))

    if not text and not record.get("media"):
        # Empty/service-like messages cannot be forwarded (Telegram 400
        # "the message can't be forwarded"); note it and move on so one
        # such record cannot block the rest of the pending queue.
        _map(client.send_message(
            owner_chat,
            header + "\n[empty or unsupported message — nothing to relay]"))
        return {"forwarded_message_id": None, "owner_chat_id": owner_chat,
                "relayed": "empty"}
    _map(client.send_message(owner_chat, header))
    try:
        forwarded = client.forward_message(
            owner_chat, record.get("chat_id"), record.get("message_id"))
    except Exception as exc:
        if "can't be forwarded" not in str(exc) \
                and "cannot be forwarded" not in str(exc):
            raise
        # Sender privacy can block forwarding; relay a plain copy of the
        # text instead so the message still reaches the owner.
        _map(client.send_message(
            owner_chat,
            text or "[media message that Telegram would not forward]"))
        return {"forwarded_message_id": None, "owner_chat_id": owner_chat,
                "relayed": "copy"}
    _map(forwarded)
    return {"forwarded_message_id": (forwarded or {}).get("message_id"),
            "owner_chat_id": owner_chat}


def approve_contact(store: QueueStore, cfg: Config, client,
                    user_id: int) -> dict:
    """Approve a contact once: forward pending, then confirm to sender.

    Idempotent/resumable: re-running after a partial failure forwards only
    what is still pending and sends the confirmation only if it has not
    already been confirmed sent. Nothing is resent blindly.
    """
    user_id = int(user_id)
    if user_id in cfg.owner_ids:
        return {"ok": False, "error": "user is the owner"}
    entry = store.get_contact(user_id) or {}
    already = entry.get("status") == "approved" \
        and user_id in cfg.approved_contact_ids
    cfg.set_approved_contact(user_id, True)
    entry = store.update_contact(
        user_id, status="approved", approved_at=entry.get("approved_at")
        or time.time())
    forwarded, errors = [], []
    for uid in list(entry.get("pending_update_ids") or []):
        record = store.get_record(uid)
        if record is None:
            continue
        info = store.status_info(uid) or {}
        if info.get("status") == "cancelled" or info.get("tombstone"):
            continue
        try:
            forward_record_to_owner(store, cfg, client, record)
        except Exception as exc:  # stop: keep the rest pending for resume
            errors.append({"update_id": uid, "error": str(exc)[:300]})
            break
        forwarded.append(uid)
        remaining = [x for x in (store.get_contact(user_id) or {})
                     .get("pending_update_ids") or [] if x != uid]
        store.update_contact(user_id, pending_update_ids=remaining)
        store.force_status([uid], "handled", forwarded_at=time.time())
    entry = store.get_contact(user_id) or {}
    confirmation_sent = bool(entry.get("confirmation_sent_at"))
    if not errors and not confirmation_sent:
        try:
            client.send_message(
                user_id, contact_text("approved", entry.get("language")))
            store.update_contact(user_id, confirmation_sent_at=time.time())
            confirmation_sent = True
        except Exception as exc:
            errors.append({"confirmation": str(exc)[:300]})
    return {"ok": not errors, "user_id": user_id, "already_approved": already,
            "forwarded_update_ids": forwarded,
            "pending_remaining": len(entry.get("pending_update_ids") or []),
            "confirmation_sent": confirmation_sent, "errors": errors}


def decline_contact(store: QueueStore, cfg: Config, client,
                    user_id: int) -> dict:
    """Decline a contact: 30-day cooldown, pending never forwards."""
    user_id = int(user_id)
    if user_id in cfg.owner_ids:
        return {"ok": False, "error": "user is the owner"}
    entry = store.get_contact(user_id) or {}
    already = entry.get("status") == "declined"
    cfg.set_approved_contact(user_id, False)
    pending = list(entry.get("pending_update_ids") or [])
    if pending:
        store.force_status(pending, "cancelled", cancelled_at=time.time(),
                           cancel_reason="contact_declined")
    entry = store.update_contact(
        user_id, status="declined", declined_at=entry.get("declined_at")
        or time.time(), pending_update_ids=[])
    notice_sent = bool(entry.get("decline_notice_sent_at"))
    errors = []
    if not notice_sent:
        try:
            client.send_message(
                user_id, contact_text("declined", entry.get("language")))
            store.update_contact(user_id, decline_notice_sent_at=time.time())
            notice_sent = True
        except Exception as exc:
            errors.append({"notice": str(exc)[:300]})
    return {"ok": not errors, "user_id": user_id, "already_declined": already,
            "cancelled_update_ids": pending, "notice_sent": notice_sent,
            "errors": errors}


def revoke_contact(store: QueueStore, cfg: Config, user_id: int) -> dict:
    """Remove approval; future messages go through the request flow again."""
    user_id = int(user_id)
    entry = store.get_contact(user_id) or {}
    was_approved = user_id in cfg.approved_contact_ids \
        or entry.get("status") == "approved"
    cfg.set_approved_contact(user_id, False)
    store.update_contact(user_id, status="revoked", revoked_at=time.time(),
                         confirmation_sent_at=None)
    return {"ok": True, "user_id": user_id, "was_approved": was_approved}


def hook_decision(*, pending_ids, stale_claimed_ids, reasons: dict,
                  heartbeat_age, meta: dict, now: float) -> dict:
    """Wake decision for the queue hook (pure; unit-tested).

    contact_pending records alone never wake the agent: they accumulate
    silently and are forwarded by the approve action itself. Everything
    else pending wakes; stale claims wake for reclaim (except accumulated
    contact_pending, which needs no agent).

    Guardian rule: a heartbeat older than 90s ALWAYS means restart the
    listener first, however old it is — never a wake-only/report-only
    path (a >600s heartbeat once only woke the agent and the bot never
    came back). The stale wake re-fires every 120s while the heartbeat
    stays stale, so a failed restart is retried instead of being
    throttled away for 600s. Wake storms are throttled by signature +
    interval.
    """
    wakeable = [u for u in pending_ids
                if reasons.get(u) != "contact_pending"]
    stale = [u for u in stale_claimed_ids
             if reasons.get(u) != "contact_pending"]
    heartbeat_stale = heartbeat_age is not None and heartbeat_age > 90
    restart = ({"action": "restart_listener_first",
                "instruction": "Heartbeat stale >90s: restart the "
                               "listener first (systemd installer or "
                               "start_listener.sh), verify a fresh "
                               "heartbeat, then handle pending records. "
                               "Do not only wake/report."}
               if heartbeat_stale else {})
    if heartbeat_stale and now - meta.get("last_stale_wake", 0) > 120:
        return {"decision": "wake", "reason": "telegram_listener_stale",
                "payload": {"pending_update_ids": wakeable,
                            "heartbeat_age_seconds": heartbeat_age,
                            **restart},
                "meta_updates": {"last_stale_wake": now}}
    sig = ",".join(str(p) for p in wakeable)
    stale_sig = ",".join(str(p) for p in stale)
    if wakeable and (sig != meta.get("sig")
                     or now - meta.get("last_wake", 0) > 180):
        return {"decision": "wake", "reason": "telegram_pending",
                "payload": {"pending_update_ids": wakeable,
                            "contact_pending_count":
                                len(pending_ids) - len(wakeable),
                            "heartbeat_age_seconds": heartbeat_age,
                            **restart},
                "meta_updates": {"sig": sig, "last_wake": now}}
    if stale and (stale_sig != meta.get("stale_sig")
                  or now - meta.get("last_claim_stale_wake", 0) > 600):
        return {"decision": "wake", "reason": "telegram_claim_stale",
                "payload": {"stale_claimed_update_ids": stale,
                            "lease_seconds": 600,
                            "heartbeat_age_seconds": heartbeat_age,
                            **restart},
                "meta_updates": {"stale_sig": stale_sig,
                                 "last_claim_stale_wake": now}}
    return {"decision": "silent", "reason": "no_pending_telegram",
            "payload": {"pending": len(pending_ids),
                        "wakeable_pending": len(wakeable),
                        "stale_claimed": len(stale),
                        "heartbeat_age_seconds": heartbeat_age},
            "meta_updates": {}}



# -- delete-all sweep (pre-tracking bot messages) -------------------------

SWEEP_CAP = 500
SWEEP_WINDOW = (-2, 30)  # ids around each known incoming message


def sweep_candidates(store: QueueStore, chat_id, *, cap: int = SWEEP_CAP,
                     exclude=()) -> list[int]:
    """Candidate ids for a delete-all sweep in one chat.

    Windows around every known incoming message id (bot replies land
    just after the message they answer), plus replied-to ids and all
    tracked bot-sent ids. Deduped, sorted, capped (newest kept when
    over cap, as the oldest are likeliest past Telegram's delete
    window anyway).
    """
    known = store.known_message_ids(chat_id)
    lo, hi = SWEEP_WINDOW
    candidates = set()
    for mid in known["incoming"]:
        candidates.update(range(mid + lo, mid + hi + 1))
    candidates.update(known["replied_to"])
    candidates.update(store.recent_sent_messages(chat_id, 100000))
    candidates.difference_update(int(m) for m in exclude if m is not None)
    candidates = {m for m in candidates if m > 0}
    ordered = sorted(candidates)
    cap = max(1, int(cap))
    return ordered[-cap:] if len(ordered) > cap else ordered


def delete_sweep(store: QueueStore, cfg: Config, client, chat_id, *,
                 is_group: bool, cap: int = SWEEP_CAP, exclude=()) -> dict:
    """Delete ALL the bot's messages in a chat, incl. pre-tracking ones.

    The Bot API cannot list history, so a group sweep tries deleteMessage
    on candidate ids around known incoming messages. That is only safe
    when the bot is a plain member/restricted WITHOUT the
    can_delete_messages admin right: then Telegram only lets it delete
    its OWN messages and every other attempt fails harmlessly. With
    delete-admin rights the sweep is REFUSED (it would delete other
    people's messages) and tracked-only deletion is the offer. A bot
    that is not in the group cannot delete anything there either.
    Private chats sweep tracked ids only (windows there could hit the
    owner's own incoming messages, which a bot may delete in private).
    429 stops immediately; counts are honest.
    """
    result = {"ok": False, "chat_id": chat_id, "deleted": 0, "failed": 0,
              "attempted": 0, "candidates": 0, "refused": None}
    if is_group:
        if not cfg.bot_id:
            result["refused"] = "bot_id_unknown"
            return result
        try:
            member = client.get_chat_member(chat_id, cfg.bot_id) or {}
        except Exception as exc:
            if getattr(exc, "retry_after", None) is not None:
                result["refused"] = "rate_limited"
                result["retry_after"] = exc.retry_after
            else:
                result["refused"] = "not_member"
                result["error"] = str(exc)
            return result
        status = member.get("status")
        result["member_status"] = status
        if status in ("left", "kicked") or status is None:
            result["refused"] = "not_member"
            return result
        if status == "creator" or member.get("can_delete_messages"):
            result["refused"] = "delete_admin_right"
            return result
        ids = sweep_candidates(store, chat_id, cap=cap, exclude=exclude)
    else:
        ids = [m for m in store.recent_sent_messages(chat_id, cap)
               if m not in {int(x) for x in exclude if x is not None}]
    result["candidates"] = len(ids)
    for mid in ids:
        result["attempted"] += 1
        try:
            client.delete_message(chat_id, mid)
            result["deleted"] += 1
        except Exception as exc:
            if getattr(exc, "retry_after", None) is not None:
                result["refused"] = "rate_limited"
                result["retry_after"] = exc.retry_after
                break
            result["failed"] += 1
    result["ok"] = result["refused"] is None
    return result


class TrackedClient:
    """Wrap a tg client, recording every bot-sent message id.

    send_message/send_photo/send_document/send_voice/forward_message
    results are recorded in the store's sent_messages.jsonl so the owner
    can bulk-delete the bot's recent messages in a chat. A successful
    delete_message forgets the id. Everything else delegates untouched;
    tracking never raises and never changes results/errors.
    """

    _SEND_METHODS = ("send_message", "send_photo", "send_document",
                     "send_voice", "forward_message", "send_rich_message",
                     "send_poll", "send_location", "send_venue",
                     "send_dice", "send_contact", "send_sticker", "copy_message",
                     "copy_messages", "send_media_group")

    def __init__(self, client, store):
        object.__setattr__(self, "_client", client)
        object.__setattr__(self, "_store", store)

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_client"), name)

    def __setattr__(self, name, value):
        setattr(object.__getattribute__(self, "_client"), name, value)

    @staticmethod
    def _ids_from(result) -> list[int]:
        items = result if isinstance(result, list) else [result]
        return [int(item["message_id"]) for item in items
                if isinstance(item, dict) and item.get("message_id")]

    def _send(self, name, chat_id, args, kwargs):
        result = getattr(self._client, name)(chat_id, *args, **kwargs)
        self._store.record_sent_messages(chat_id, self._ids_from(result))
        return result

    def send_message(self, chat_id, *args, **kwargs):
        return self._send("send_message", chat_id, args, kwargs)

    def send_photo(self, chat_id, *args, **kwargs):
        return self._send("send_photo", chat_id, args, kwargs)

    def send_document(self, chat_id, *args, **kwargs):
        return self._send("send_document", chat_id, args, kwargs)

    def send_voice(self, chat_id, *args, **kwargs):
        return self._send("send_voice", chat_id, args, kwargs)

    def forward_message(self, chat_id, *args, **kwargs):
        return self._send("forward_message", chat_id, args, kwargs)

    def send_rich_message(self, chat_id, *args, **kwargs):
        return self._send("send_rich_message", chat_id, args, kwargs)

    def send_poll(self, chat_id, *args, **kwargs):
        return self._send("send_poll", chat_id, args, kwargs)

    def send_location(self, chat_id, *args, **kwargs):
        return self._send("send_location", chat_id, args, kwargs)

    def send_venue(self, chat_id, *args, **kwargs):
        return self._send("send_venue", chat_id, args, kwargs)

    def send_dice(self, chat_id, *args, **kwargs):
        return self._send("send_dice", chat_id, args, kwargs)

    def send_contact(self, chat_id, *args, **kwargs):
        return self._send("send_contact", chat_id, args, kwargs)

    def send_sticker(self, chat_id, *args, **kwargs):
        return self._send("send_sticker", chat_id, args, kwargs)

    def copy_message(self, chat_id, *args, **kwargs):
        return self._send("copy_message", chat_id, args, kwargs)

    def copy_messages(self, chat_id, *args, **kwargs):
        return self._send("copy_messages", chat_id, args, kwargs)

    def send_media_group(self, chat_id, *args, **kwargs):
        return self._send("send_media_group", chat_id, args, kwargs)

    def delete_message(self, chat_id, message_id):
        result = self._client.delete_message(chat_id, message_id)
        if result:
            self._store.forget_sent_messages(chat_id, [message_id])
        return result


# -- gap batch 3+4: doctor, latency, video frames, transcription --------
def doctor_report(cfg: Config, store: QueueStore | None = None,
                  *, now: float | None = None) -> dict:
    """Offline diagnosis with fix hints. No network, no secrets."""
    now = time.time() if now is None else now
    store = store or QueueStore(cfg.state_dir)
    checks = []
    def add(name, ok, detail, fix=""):
        checks.append({"name": name, "ok": bool(ok), "detail": detail,
                       "fix": fix if not ok else ""})
    add("owners", bool(cfg.owner_ids), f"{len(cfg.owner_ids)} owner(s)",
        "set owner_ids in local.json (pairing flow for first owner)")
    add("bot_username", bool(cfg.bot_username), cfg.bot_username or "unset",
        "set bot_username in local.json")
    add("state_dir", cfg.state_dir.is_dir(), str(cfg.state_dir),
        "create state dir / fix state_dir in config")
    if cfg.path and cfg.path.is_file():
        mode = oct(cfg.path.stat().st_mode & 0o777)
        add("config_perms", (cfg.path.stat().st_mode & 0o077) == 0, mode,
            "chmod 600 local.json")
    hb = store.read_heartbeat() if hasattr(store, "read_heartbeat") else None
    age = (now - hb["ts"]) if hb and hb.get("ts") else None
    add("heartbeat", age is not None and age <= 90,
        f"age={age:.0f}s" if age is not None else "missing",
        "restart listener: bash systemd/install.sh --apply + systemctl restart")
    summary = store.summary()
    pending = summary["counts"].get("pending", 0)
    add("queue", pending < 100, f"counts={summary['counts']}",
        "check hook/agent; worker.py list-pending")
    add("ffmpeg", bool(shutil.which("ffmpeg")),
        shutil.which("ffmpeg") or "not found",
        "install ffmpeg (voice/video frames need it)")
    add("mtproto_disabled_or_intended", True,
        f"mtproto_enabled={cfg.mtproto_enabled}")
    add("auto_transcribe", True,
        f"auto_transcribe={cfg.auto_transcribe} "
        f"(Persian Whisper weak; off is recommended)")
    add("rich_messages", True, f"rich={cfg.rich_messages} rtl={cfg.auto_rtl}")
    latency = store.latency_stats()
    ok = all(c["ok"] for c in checks)
    return {"ok": ok, "checks": checks, "queue": summary,
            "latency": latency,
            "heartbeat_age_seconds": age}


def stream_chunks(text: str, *, size: int = 800,
                  max_chunks: int = 8) -> list[str]:
    """Progressive prefixes for streaming edits (rate-limit guard:
    at most max_chunks edits, each a growing prefix <=4096)."""
    text = text.strip()
    if len(text) <= size:
        return [text]
    chunks, pos = [], 0
    while pos < len(text) and len(chunks) < max_chunks - 1:
        cut = text.rfind("\n", pos, pos + size)
        if cut <= pos:
            cut = pos + size
        pos = cut
        chunks.append(text[:pos].rstrip() + " …")
    chunks.append(text[:4096])
    return [c for c in chunks if c]


def extract_video_frames(input_path, out_dir, *, count: int = 4,
                         runner=None) -> dict:
    """Extract up to count frames via ffmpeg thumbnail filter."""
    src, out = Path(input_path), Path(out_dir)
    if not src.is_file():
        return {"ok": False, "error": f"input not found: {src}"}
    if not shutil.which("ffmpeg"):
        return {"ok": False, "error": "ffmpeg not found"}
    count = max(1, min(int(count), 12))
    out.mkdir(parents=True, exist_ok=True)
    pattern = out / (src.stem + "-frame-%02d.jpg")
    argv = ["ffmpeg", "-y", "-i", str(src), "-vf",
            "fps=1,scale=640:-1", "-frames:v", str(count),
            "-fps_mode", "vfr", str(pattern)]
    run = runner or (lambda a: subprocess.run(
        a, capture_output=True, text=True, timeout=120))
    try:
        proc = run(argv)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:300]}
    if getattr(proc, "returncode", 1) != 0:
        return {"ok": False,
                "error": (getattr(proc, "stderr", "") or "")[-300:]}
    frames = sorted(str(f) for f in out.glob(src.stem + "-frame-*.jpg"))
    return {"ok": bool(frames), "frames": frames,
            "error": None if frames else "no frames extracted"}


def transcribe_file(path, *, command: str = "", language: str = "",
                    runner=None) -> dict:
    """Transcribe via configured external command ({file} placeholder)
    or local Whisper venv if present. Honest unavailable otherwise.
    Persian Whisper tiny/base garble — caller must label unverified."""
    src = Path(path)
    if not src.is_file():
        return {"ok": False, "error": f"file not found: {src}"}
    cmd = command or os.environ.get("TG_TRANSCRIBE_COMMAND", "")
    if cmd:
        argv = [a.replace("{file}", str(src)).replace(
            "{language}", language or "fa") for a in cmd.split()]
        engine = "configured-command"
    else:
        whisper = Path.home() / "workspace/repo-tests/whisper-venv/bin/whisper"
        if not whisper.is_file():
            return {"ok": False, "error":
                    "no transcription engine configured "
                    "(set transcribe_command / TG_TRANSCRIBE_COMMAND); "
                    "agent transcription remains primary"}
        argv = [str(whisper), str(src), "--model", "base",
                "--output_format", "txt", "--output_dir", str(src.parent)]
        if language:
            argv += ["--language", language]
        engine = "whisper-base (Persian weak, unverified)"
    run = runner or (lambda a: subprocess.run(
        a, capture_output=True, text=True, timeout=600))
    try:
        proc = run(argv)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:300]}
    if getattr(proc, "returncode", 1) != 0:
        return {"ok": False,
                "error": (getattr(proc, "stderr", "") or "")[-300:]}
    text = (getattr(proc, "stdout", "") or "").strip()
    if not text:
        txt = src.with_suffix(".txt")
        if txt.is_file():
            text = txt.read_text(encoding="utf-8", errors="replace").strip()
    return {"ok": bool(text), "text": text, "engine": engine,
            "error": None if text else "empty transcript"}
