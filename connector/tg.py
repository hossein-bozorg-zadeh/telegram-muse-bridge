#!/usr/bin/env python3
"""Telegram Bot API helper.

Written from scratch against the official Telegram Bot API. Stdlib only.

Credential model: set the bot token in the ``TELEGRAM_BOT_TOKEN``
environment variable (e.g. from a secret manager or a systemd
EnvironmentFile outside the repo). Never commit a token to code or
config files, pass it as a command-line argument, or log it; error
messages here deliberately never include request URLs.

Rules enforced here:
- Redirects are refused on authenticated requests.
- HTTP 429 / Telegram error_code 429 is a hard stop: ``RateLimitError`` is
  raised with ``retry_after`` and nothing is retried automatically.
- Outgoing text is chunked to Telegram's 4096-character limit.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

API_HOST = "api.telegram.org"
MAX_TEXT_LEN = 4096
MAX_CAPTION_LEN = 1024
# Bots can download files up to 20 MB via getFile.
DEFAULT_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
# Bots can upload files up to 50 MB.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
# Outgoing attachments must live under the allowed root: a prompt-injected
# agent turn cannot exfiltrate config/state/secret
# files through send-photo/send-document/send-voice.
DEFAULT_ATTACHMENT_ROOT = Path(os.environ.get(
    "TELEGRAM_ATTACHMENT_ROOT", Path(__file__).resolve().parent.parent))
_BLOCKED_ATTACHMENT_NAMES = {
    "local.json", "config.json", "connector.yaml", "connector.yml",
    "queue.jsonl", "state.json", "heartbeat.json", "pairing.json",
    "contacts.json", "channels.json",
    "conversation.md", ".env",
}
_BLOCKED_ATTACHMENT_WORDS = (
    "secret", "credential", "token", "password", "passwd",
    "private_key", "private-key", "apikey", "api_key", "api-key",
)
_BLOCKED_ATTACHMENT_SUFFIXES = {".env", ".pem", ".key", ".p12", ".pfx"}


def validate_attachment_path(path: str | Path,
                             root: str | Path | None = None) -> Path:
    """Resolve an outgoing attachment path, enforcing the attachment guard.

    The file must exist, resolve under ``root`` (default: repo root, or
    $TELEGRAM_ATTACHMENT_ROOT), not
    be a config/state/secret-looking file, and be <= 50 MB.
    """
    root = Path(root or DEFAULT_ATTACHMENT_ROOT).expanduser().resolve()
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_file():
        raise TelegramError(f"attachment not found: {path}")
    if root not in resolved.parents and resolved != root:
        raise TelegramError(
            f"attachment blocked: {resolved} is outside the allowed "
            f"attachment root {root}")
    name = resolved.name.lower()
    if name in _BLOCKED_ATTACHMENT_NAMES:
        raise TelegramError(f"attachment blocked: {resolved.name} is a "
                            "config/state file and must never be sent")
    if "state" in [part.lower() for part in resolved.parts]:
        raise TelegramError("attachment blocked: files under a state/ "
                            "directory must never be sent")
    if resolved.suffix.lower() in _BLOCKED_ATTACHMENT_SUFFIXES or \
            any(word in name for word in _BLOCKED_ATTACHMENT_WORDS):
        raise TelegramError(f"attachment blocked: {resolved.name} looks "
                            "like a credential/secret file")
    size = resolved.stat().st_size
    if size > MAX_UPLOAD_BYTES:
        raise TelegramError(
            f"attachment too large: {size} bytes > limit {MAX_UPLOAD_BYTES}")
    return resolved


def validate_buttons(buttons) -> list:
    """Validate inline-keyboard rows: [[{text, callback_data|url}, ...]]."""
    if not isinstance(buttons, list) or not buttons:
        raise ValueError("buttons must be a non-empty JSON list of rows")
    for row in buttons:
        if not isinstance(row, list) or not row:
            raise ValueError("each buttons row must be a non-empty list")
        for btn in row:
            if not isinstance(btn, dict) or not btn.get("text"):
                raise ValueError("each button needs a text field")
            if not (btn.get("callback_data") or btn.get("url")):
                raise ValueError("each button needs callback_data or url")
            if btn.get("callback_data") and \
                    len(str(btn["callback_data"]).encode("utf-8")) > 64:
                raise ValueError("callback_data exceeds Telegram's 64-byte limit")
    return buttons

def validate_commands(commands) -> list:
    """Validate BotCommand list for setMyCommands."""
    import re
    if not isinstance(commands, list) or not commands:
        raise ValueError("commands must be a non-empty JSON list")
    if len(commands) > 100:
        raise ValueError("at most 100 commands")
    for cmd in commands:
        if not isinstance(cmd, dict):
            raise ValueError("each command must be an object")
        name = str(cmd.get("command") or "")
        if not re.fullmatch(r"[a-z0-9_]{1,32}", name):
            raise ValueError(f"invalid command name: {name!r}")
        desc = str(cmd.get("description") or "")
        if not (1 <= len(desc) <= 256):
            raise ValueError(f"description for /{name} must be 1-256 chars")
    return commands


CHAT_ACTIONS = {
    "typing", "upload_photo", "record_video", "upload_video",
    "record_voice", "upload_voice", "upload_document", "choose_sticker",
    "find_location", "record_video_note", "upload_video_note",
}


class TelegramError(RuntimeError):
    """A Telegram API or transport error. Never carries a request URL."""

    def __init__(self, message, *, error_code=None, description=None):
        super().__init__(message)
        self.error_code = error_code
        self.description = description


class RateLimitError(TelegramError):
    """Telegram 429. Hard stop: caller must wait ``retry_after`` seconds."""

    def __init__(self, retry_after, description=None):
        super().__init__(
            f"Telegram rate limit (429); retry_after={retry_after}s. "
            "Not retrying automatically.",
            error_code=429,
            description=description,
        )
        self.retry_after = retry_after


def chunk_text(text: str, limit: int = MAX_TEXT_LEN) -> list[str]:
    """Split into <=limit chunks, code-fence aware.

    Prefers newline/space boundaries. If a cut would land inside a ```
    fence, the chunk is closed with ``` and the next chunk reopens the
    fence (with its language tag), so every chunk renders standalone.
    Inspired by z1010223zero-pixel/telegram-muse-bridge (MIT) splitter.
    """
    if limit <= 0:
        raise ValueError("limit must be positive")
    if not text:
        return []
    chunks, rest, reopen = [], text, ""
    while len(reopen) + len(rest) > limit:
        room = limit - len(reopen) - 5  # reserve closing fence
        window = rest[:room]
        cut = window.rfind("\n")
        if cut < room // 2:
            cut = window.rfind(" ")
        cut = room if cut < room // 2 else cut + 1
        piece, rest = rest[:cut], rest[cut:]
        fences = re.findall(r"^```([^\n`]*)", reopen + piece, re.M)
        chunk = reopen + piece
        if len(fences) % 2 == 1:  # cut inside a fence: close + reopen
            lang = fences[-1].strip()
            if not chunk.endswith("\n"):
                chunk += "\n"
            chunk += "```"
            reopen = f"```{lang}\n"
        else:
            reopen = ""
        chunks.append(chunk)
    if rest:
        chunks.append(reopen + rest)
    return chunks


_RTL_RE = re.compile(r"[\u0590-\u05FF\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_RICH_RE = re.compile(r"(?m)^(#{1,6}\s|\|.*\|\s*$|```|\$\$|\|\|)")


def is_rtl_text(text: str) -> bool:
    """True when RTL-script chars dominate the letters in text."""
    rtl = len(_RTL_RE.findall(text or ""))
    latin = len(re.findall(r"[A-Za-z]", text or ""))
    return rtl > 0 and rtl >= latin


def apply_auto_rtl(text: str) -> str:
    """Prefix RTL-dominant lines with RLM so Telegram aligns them right."""
    out = []
    for line in (text or "").split("\n"):
        if line.strip() and is_rtl_text(line) and not line.startswith("\u200f"):
            line = "\u200f" + line
        out.append(line)
    return "\n".join(out)


def looks_rich(text: str) -> bool:
    """Headings/tables/fences/math/spoilers benefit from Rich Messages."""
    return bool(_RICH_RE.search(text or "")) or len(text or "") > MAX_TEXT_LEN


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D102
        raise TelegramError("redirect refused on authenticated request")


def _parse_api_payload(status: int, body: bytes, headers=None) -> dict:
    """Turn an HTTP status/body into a result dict or raise.

    Split out from the transport so 429 handling is unit-testable offline.
    """
    payload = None
    if body:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            payload = None
    if status == 429 or (isinstance(payload, dict) and payload.get("error_code") == 429):
        retry_after = None
        if isinstance(payload, dict):
            params = payload.get("parameters") or {}
            retry_after = params.get("retry_after")
        if retry_after is None and headers is not None:
            header_val = headers.get("Retry-After") if hasattr(headers, "get") else None
            if header_val is not None:
                try:
                    retry_after = int(header_val)
                except (TypeError, ValueError):
                    retry_after = None
        description = payload.get("description") if isinstance(payload, dict) else None
        raise RateLimitError(int(retry_after) if retry_after is not None else 60,
                               description=description)
    if isinstance(payload, dict):
        if payload.get("ok"):
            return payload
        raise TelegramError(
            f"Telegram API error {payload.get('error_code')}: "
            f"{payload.get('description', 'unknown error')}",
            error_code=payload.get("error_code"),
            description=payload.get("description"),
        )
    raise TelegramError(f"Telegram API HTTP {status} with non-JSON body",
                        error_code=status)


def build_multipart(fields: dict, file_field: str, filename: str,
                    file_bytes: bytes, mime_type: str) -> tuple[bytes, str]:
    """Build a multipart/form-data body. Returns (body, content_type)."""
    boundary = f"----tg-{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for name, value in fields.items():
        if value is None:
            continue
        parts.append(f"--{boundary}\r\n".encode())
        parts.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        elif isinstance(value, bool):
            value = "true" if value else "false"
        parts.append(str(value).encode("utf-8"))
        parts.append(b"\r\n")
    safe_name = Path(filename).name.replace('"', "_") or "file"
    parts.append(f"--{boundary}\r\n".encode())
    parts.append(
        (f'Content-Disposition: form-data; name="{file_field}"; '
         f'filename="{safe_name}"\r\n').encode())
    parts.append(f"Content-Type: {mime_type}\r\n\r\n".encode())
    parts.append(file_bytes)
    parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def validate_file_path(file_path: str) -> str:
    """Validate a Telegram file_path before putting it in a download URL."""
    if not file_path or file_path.startswith("/") or "\\" in file_path:
        raise TelegramError("invalid Telegram file_path")
    segments = file_path.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise TelegramError("invalid Telegram file_path")
    return "/".join(urllib.parse.quote(seg, safe="") for seg in segments)


class TelegramClient:
    """Minimal Bot API client.

    ``transport`` is an injectable callable
    ``transport(method, payload, files) -> dict`` used by offline tests,
    where ``files`` is None or ``(field, filename, bytes, mime)``.
    ``download_transport`` similarly injects ``(file_path) -> bytes``.
    With no transport, real HTTPS requests use TELEGRAM_BOT_TOKEN from the environment.
    """

    def __init__(self, transport=None, download_transport=None, opener=None,
                 http_timeout: float = 30.0, attachment_root=None):
        self._transport = transport
        self._download_transport = download_transport
        self.attachment_root = attachment_root
        self._opener = opener or urllib.request.build_opener(_NoRedirect())
        self.http_timeout = http_timeout

    # -- low level -----------------------------------------------------
    def _api_url(self, template: str) -> str:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise TelegramError(
                "TELEGRAM_BOT_TOKEN is not set; export your BotFather "
                "token via the environment or a secret manager")
        return template.format(urllib.parse.quote(token, safe=":"))

    def call(self, method: str, payload: dict | None = None,
             files=None, timeout: float | None = None) -> dict:
        """Call a Bot API method; returns the ``result`` value."""
        payload = {k: v for k, v in (payload or {}).items() if v is not None}
        if self._transport is not None:
            result = self._transport(method, payload, files)
            if isinstance(result, dict) and "ok" in result:
                return _parse_api_payload(200, json.dumps(result).encode()).get("result")
            return result
        url = self._api_url(f"https://{API_HOST}/bot{{}}/{method}")
        if files is not None:
            field, filename, data, mime = files
            body, content_type = build_multipart(payload, field, filename, data, mime)
        else:
            body = json.dumps(payload).encode("utf-8")
            content_type = "application/json"
        request = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": content_type,
                     "Connection": "keep-alive"})
        try:
            with self._opener.open(
                    request, timeout=timeout or self.http_timeout) as response:
                parsed = _parse_api_payload(response.status, response.read(),
                                            response.headers)
        except urllib.error.HTTPError as exc:
            # _parse_api_payload raises the right typed error (incl. 429).
            _parse_api_payload(exc.code, exc.read(), exc.headers)
            raise TelegramError(f"Telegram API HTTP {exc.code}",
                                error_code=exc.code) from None
        except urllib.error.URLError as exc:
            raise TelegramError(f"network error calling {method}: {exc.reason}") from None
        return parsed.get("result")

    # -- methods -------------------------------------------------------
    def get_me(self) -> dict:
        return self.call("getMe")

    def get_updates(self, offset: int | None = None, timeout: int = 50,
                    allowed_updates: list[str] | None = None,
                    limit: int = 100) -> list[dict]:
        payload = {"offset": offset, "timeout": timeout, "limit": limit,
                   "allowed_updates": allowed_updates or [
                        "message", "callback_query", "channel_post",
                        "inline_query", "chosen_inline_result",
                        "guest_message"]}
        # Client timeout must exceed the server long-poll timeout.
        return self.call("getUpdates", payload, timeout=timeout + 25) or []

    def send_message(self, chat_id: int, text: str,
                     reply_to_message_id: int | None = None,
                     parse_mode: str | None = None,
                     message_thread_id: int | None = None,
                     buttons: list | None = None,
                     rich: bool = False,
                     auto_rtl: bool = False) -> list[dict]:
        if not text:
            raise ValueError("text must not be empty")
        if parse_mode is not None and parse_mode not in (
                "HTML", "MarkdownV2", "Markdown"):
            raise ValueError(f"unknown parse_mode: {parse_mode}")
        if buttons is not None:
            buttons = validate_buttons(buttons)
        if rich and not buttons:
            try:
                return [self.send_rich_message(
                    chat_id, text, reply_to_message_id=reply_to_message_id,
                    message_thread_id=message_thread_id)]
            except RateLimitError:
                raise  # 429 hard stop, never fall through to another send
            except TelegramError:
                pass  # rich unsupported/degraded: HTML/plain fallback below
        if auto_rtl:
            text = apply_auto_rtl(text)
        chunks = chunk_text(text)
        results = []
        for index, chunk in enumerate(chunks):
            payload = {
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": parse_mode,
                "message_thread_id": message_thread_id,
                # Only the first chunk replies to the original message.
                "reply_to_message_id": reply_to_message_id if index == 0 else None,
                # Inline buttons ride on the last chunk.
                "reply_markup": ({"inline_keyboard": buttons}
                                 if buttons and index == len(chunks) - 1 else None),
            }
            try:
                results.append(self.call("sendMessage", payload))
            except TelegramError as exc:
                # A parse-entities error means this chunk was NOT delivered,
                # so resending it once as plain text cannot duplicate it.
                # Any other error (incl. 429) propagates untouched.
                desc = (exc.description or str(exc)).lower()
                if not parse_mode or "parse" not in desc or \
                        "entit" not in desc:
                    raise
                payload = {**payload, "parse_mode": None}
                results.append(self.call("sendMessage", payload))
        return results

    def edit_message_text(self, text: str, *,
                          inline_message_id: str | None = None,
                          chat_id: int | None = None,
                          message_id: int | None = None,
                          parse_mode: str | None = None,
                          buttons: list | None = None):
        """editMessageText for a chat message or an inline-mode message.

        Exactly one addressing form: ``inline_message_id`` (message sent
        via inline mode; the bot need not be a member of that chat), or
        ``chat_id`` + ``message_id``. Text is capped at Telegram's 4096
        limit (edits cannot chunk). ``buttons=[]`` removes the inline
        keyboard; ``buttons=None`` leaves markup unchanged. A parse-entities
        error (provably not applied) is retried once as plain text, like
        send_message; 429 and all other errors propagate untouched.
        """
        if not text:
            raise ValueError("text must not be empty")
        if len(text) > MAX_TEXT_LEN:
            raise ValueError(
                f"text too long for an edit: {len(text)} > {MAX_TEXT_LEN}")
        if parse_mode is not None and parse_mode not in (
                "HTML", "MarkdownV2", "Markdown"):
            raise ValueError(f"unknown parse_mode: {parse_mode}")
        if inline_message_id:
            if chat_id is not None or message_id is not None:
                raise ValueError(
                    "give inline_message_id OR chat_id+message_id, not both")
        elif chat_id is None or message_id is None:
            raise ValueError(
                "inline_message_id or chat_id+message_id required")
        if buttons is not None and buttons != []:
            buttons = validate_buttons(buttons)
        payload = {
            "inline_message_id": inline_message_id,
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": parse_mode,
            "reply_markup": ({"inline_keyboard": buttons}
                             if buttons is not None else None),
        }
        try:
            return self.call("editMessageText", payload)
        except TelegramError as exc:
            desc = (exc.description or str(exc)).lower()
            if not parse_mode or "parse" not in desc or "entit" not in desc:
                raise
            return self.call("editMessageText",
                             {**payload, "parse_mode": None})

    def set_inline_feedback(self, denominator: int = 1) -> bool:
        """Enable chosen_inline_result updates via setMySettings.

        ``denominator`` is the share denominator: the bot receives 1 out
        of every ``denominator`` chosen results, so 1 means 100% (the
        BotFather /setinlinefeedback equivalent). Must be 0 (off), 1, 10,
        100 or 1000. Unspecified settings remain unchanged.
        """
        if denominator not in (0, 1, 10, 100, 1000):
            raise ValueError(
                "inline feedback denominator must be 0, 1, 10, 100 or 1000")
        return bool(self.call("setMySettings", {
            "inline_feedback_share_denominator": denominator}))

    def set_inline_placeholder(self, placeholder: str) -> bool:
        """Set the inline query placeholder via setMySettings."""
        if not placeholder or len(placeholder) > 64:
            raise ValueError("placeholder must be 1-64 chars")
        return bool(self.call("setMySettings", {
            "inline_query_placeholder": placeholder}))

    def send_rich_message(self, chat_id: int, text: str, *,
                          reply_to_message_id: int | None = None,
                          message_thread_id: int | None = None,
                          is_rtl: bool | None = None) -> dict:
        """sendRichMessage (Bot API Rich Messages, up to 32768 chars).

        Markdown input; tables/headings/spoilers/math render natively.
        May be unsupported/degrade on plain bots — callers fall back to
        sendMessage on TelegramError (never on 429). Inspired by
        AZiPA/muse-telegram-bridge + bni016 (MIT) rich support.
        """
        if not text:
            raise ValueError("text must not be empty")
        if len(text) > 32768:
            raise ValueError("rich text exceeds 32768 chars")
        return self.call("sendRichMessage", {
            "chat_id": chat_id,
            "rich_message": {"markdown": text,
                             "is_rtl": is_rtl_text(text) if is_rtl is None else is_rtl},
            "message_thread_id": message_thread_id,
            "reply_to_message_id": reply_to_message_id})

    def send_poll(self, chat_id: int, question: str, options: list, *,
                  quiz: bool = False, correct_option_id: int | None = None,
                  explanation: str | None = None, anonymous: bool = True,
                  multiple: bool = False, open_period: int | None = None,
                  message_thread_id: int | None = None,
                  reply_to_message_id: int | None = None) -> dict:
        opts = [str(o)[:100] for o in (options or []) if str(o).strip()]
        if not question or not (2 <= len(opts) <= 10):
            raise ValueError("poll needs a question and 2-10 options")
        if quiz and correct_option_id is None:
            raise ValueError("quiz poll needs correct_option_id")
        return self.call("sendPoll", {
            "chat_id": chat_id, "question": question[:300],
            "options": [{"text": o} for o in opts],
            "type": "quiz" if quiz else "regular",
            "correct_option_id": correct_option_id,
            "explanation": explanation[:200] if explanation else None,
            "is_anonymous": anonymous,
            "allows_multiple_answers": multiple or None,
            "open_period": open_period,
            "message_thread_id": message_thread_id,
            "reply_to_message_id": reply_to_message_id})

    def stop_poll(self, chat_id: int, message_id: int) -> dict:
        return self.call("stopPoll", {"chat_id": chat_id,
                                      "message_id": message_id})

    def send_location(self, chat_id: int, latitude: float, longitude: float,
                      *, message_thread_id: int | None = None,
                      reply_to_message_id: int | None = None) -> dict:
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            raise ValueError("latitude/longitude out of range")
        return self.call("sendLocation", {
            "chat_id": chat_id, "latitude": latitude,
            "longitude": longitude, "message_thread_id": message_thread_id,
            "reply_to_message_id": reply_to_message_id})

    def send_venue(self, chat_id: int, latitude: float, longitude: float,
                   title: str, address: str, *,
                   message_thread_id: int | None = None) -> dict:
        if not title or not address:
            raise ValueError("venue needs title and address")
        return self.call("sendVenue", {
            "chat_id": chat_id, "latitude": latitude,
            "longitude": longitude, "title": title[:256],
            "address": address[:256],
            "message_thread_id": message_thread_id})

    def send_dice(self, chat_id: int, emoji: str = "🎲", *,
                  message_thread_id: int | None = None) -> dict:
        if emoji not in ("🎲", "🎯", "🏀", "⚽", "🎳", "🎰"):
            raise ValueError(f"unsupported dice emoji: {emoji}")
        return self.call("sendDice", {
            "chat_id": chat_id, "emoji": emoji,
            "message_thread_id": message_thread_id})

    def send_contact(self, chat_id: int, phone_number: str,
                     first_name: str, last_name: str | None = None, *,
                     message_thread_id: int | None = None) -> dict:
        if not phone_number or not first_name:
            raise ValueError("contact needs phone_number and first_name")
        return self.call("sendContact", {
            "chat_id": chat_id, "phone_number": phone_number,
            "first_name": first_name[:64], "last_name": last_name,
            "message_thread_id": message_thread_id})

    def send_sticker(self, chat_id: int, sticker: str, *,
                     emoji: str | None = None,
                     message_thread_id: int | None = None,
                     reply_to_message_id: int | None = None) -> dict:
        """sendSticker by file_id or URL (gap batch 9)."""
        if not sticker:
            raise ValueError("sticker file_id/URL required")
        return self.call("sendSticker", {
            "chat_id": chat_id, "sticker": sticker, "emoji": emoji,
            "message_thread_id": message_thread_id,
            "reply_to_message_id": reply_to_message_id})

    def get_sticker_set(self, name: str) -> dict:
        if not name:
            raise ValueError("sticker set name required")
        return self.call("getStickerSet", {"name": name})

    def pin_message(self, chat_id: int, message_id: int, *,
                    silent: bool = True) -> bool:
        return bool(self.call("pinChatMessage", {
            "chat_id": chat_id, "message_id": message_id,
            "disable_notification": silent or None}))

    def unpin_message(self, chat_id: int,
                      message_id: int | None = None) -> bool:
        return bool(self.call("unpinChatMessage", {
            "chat_id": chat_id, "message_id": message_id}))

    def unpin_all_messages(self, chat_id: int) -> bool:
        return bool(self.call("unpinAllChatMessages",
                              {"chat_id": chat_id}))

    def copy_message(self, chat_id: int, from_chat_id: int,
                     message_id: int, *, caption: str | None = None,
                     message_thread_id: int | None = None) -> dict:
        return self.call("copyMessage", {
            "chat_id": chat_id, "from_chat_id": from_chat_id,
            "message_id": message_id, "caption": caption,
            "message_thread_id": message_thread_id})

    def copy_messages(self, chat_id: int, from_chat_id: int,
                      message_ids: list, *,
                      message_thread_id: int | None = None) -> list:
        ids = [int(i) for i in (message_ids or [])][:100]
        if not ids:
            raise ValueError("message_ids required")
        return self.call("copyMessages", {
            "chat_id": chat_id, "from_chat_id": from_chat_id,
            "message_ids": ids,
            "message_thread_id": message_thread_id}) or []

    def send_media_group(self, chat_id: int, media: list, *,
                         caption: str | None = None,
                         message_thread_id: int | None = None,
                         reply_to_message_id: int | None = None) -> list:
        """sendMediaGroup album out: 2-10 items {type, media(file_id/URL),
        caption?}. Local-file albums need multipart attach:// (not here)."""
        items = []
        for m in (media or [])[:10]:
            if not isinstance(m, dict) or m.get("type") not in (
                    "photo", "video", "audio", "document") or not m.get("media"):
                raise ValueError("media items need type + media (file_id/URL)")
            item = {"type": m["type"], "media": m["media"]}
            if m.get("caption"):
                item["caption"] = str(m["caption"])[:1024]
            items.append(item)
        if not (2 <= len(items) <= 10):
            raise ValueError("media group needs 2-10 items")
        if caption and "caption" not in items[0]:
            items[0]["caption"] = caption[:1024]
        return self.call("sendMediaGroup", {
            "chat_id": chat_id, "media": items,
            "message_thread_id": message_thread_id,
            "reply_to_message_id": reply_to_message_id}) or []


    def delete_message(self, chat_id: int, message_id: int) -> bool:
        """deleteMessage: delete a message in a chat.

        Telegram only lets a bot delete its own messages (plus, with the
        right admin rights, others' in groups/channels; incoming messages
        in private chats too). Errors propagate untouched — 429 stays a
        hard stop, and a failure must never be reported as deleted.
        """
        if chat_id is None or message_id is None:
            raise ValueError("chat_id and message_id required")
        return bool(self.call("deleteMessage", {
            "chat_id": chat_id, "message_id": message_id}))

    def forward_message(self, chat_id: int, from_chat_id: int,
                        message_id: int) -> dict:
        """forwardMessage: deliver an existing message intact to a chat."""
        if chat_id is None or from_chat_id is None or message_id is None:
            raise ValueError("chat_id, from_chat_id and message_id required")
        return self.call("forwardMessage", {
            "chat_id": chat_id, "from_chat_id": from_chat_id,
            "message_id": message_id})

    def answer_callback_query(self, callback_query_id: str,
                              text: str | None = None) -> bool:
        return bool(self.call("answerCallbackQuery", {
            "callback_query_id": callback_query_id, "text": text}))

    def send_message_draft(self, chat_id: int, draft_id: int, text: str,
                           message_thread_id: int | None = None) -> bool:
        """Ephemeral private-chat activity/status preview (sendMessageDraft)."""
        if not draft_id:
            raise ValueError("draft_id must be non-zero")
        return bool(self.call("sendMessageDraft", {
            "chat_id": chat_id, "draft_id": draft_id,
            "text": (text or "")[:4096],
            "message_thread_id": message_thread_id}))

    def edit_message_reply_markup(self, chat_id: int, message_id: int,
                                  buttons: list | None = None) -> dict:
        return self.call("editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": message_id,
            "reply_markup": {"inline_keyboard": buttons or []}})

    # -- bot profile ---------------------------------------------------
    def set_my_description(self, description: str) -> bool:
        if len(description) > 512:
            raise ValueError("description exceeds Telegram's 512-char limit")
        return bool(self.call("setMyDescription",
                              {"description": description}))

    def get_my_description(self) -> dict:
        return self.call("getMyDescription")

    def set_my_short_description(self, short_description: str) -> bool:
        if len(short_description) > 120:
            raise ValueError("short description exceeds Telegram's 120-char limit")
        return bool(self.call("setMyShortDescription",
                              {"short_description": short_description}))

    def get_my_short_description(self) -> dict:
        return self.call("getMyShortDescription")

    def set_my_name(self, name: str) -> bool:
        name = (name or "").strip()
        if not name or len(name) > 64:
            raise ValueError("name must be 1-64 characters")
        return bool(self.call("setMyName", {"name": name}))

    def get_my_name(self) -> dict:
        return self.call("getMyName")

    def set_my_commands(self, commands: list) -> bool:
        validate_commands(commands)
        return bool(self.call("setMyCommands", {"commands": commands}))

    def get_my_commands(self) -> list:
        return self.call("getMyCommands") or []

    def set_my_profile_photo(self, path: str | Path) -> bool:
        """setMyProfilePhoto with a static JPG upload (Bot API 9.4+).

        The photo parameter is an InputProfilePhotoStatic JSON object whose
        ``photo`` field references the multipart file part via attach://.
        The file part name must differ from the parameter name.
        """
        path = validate_attachment_path(path, self.attachment_root)
        if path.suffix.lower() not in (".jpg", ".jpeg"):
            raise ValueError("profile photo must be a static .jpg upload")
        payload = {"photo": json.dumps(
            {"type": "static", "photo": "attach://profile_photo"})}
        return bool(self.call(
            "setMyProfilePhoto", payload,
            files=("profile_photo", path.name, path.read_bytes(),
                   "image/jpeg")))

    def get_user_profile_photos(self, user_id: int, limit: int = 1) -> dict:
        return self.call("getUserProfilePhotos",
                         {"user_id": user_id, "limit": limit})

    def answer_inline_query(self, inline_query_id: str, results: list,
                            *, cache_time: int = 0, is_personal: bool = True,
                            button: dict | None = None) -> bool:
        # Current Bot API: the old switch_pm_text/switch_pm_parameter
        # fields were replaced by a single InlineQueryResultsButton
        # ({"text": ..., "start_parameter": ...} deep-links to /start).
        return bool(self.call("answerInlineQuery", {
            "inline_query_id": inline_query_id, "results": results,
            "cache_time": cache_time, "is_personal": is_personal,
            "button": button}))

    def answer_guest_query(self, guest_query_id: str, text: str,
                           *, parse_mode: str | None = None) -> dict:
        """answerGuestQuery: reply in a chat the bot is not a member of.

        Guest Chat Mode (Bot API 10.0). The result is an inline-style
        article whose message text is the answer; capped at 4096 chars.
        Returns SentGuestMessage (with inline_message_id).
        """
        if not text:
            raise ValueError("text must not be empty")
        content = {"message_text": text[:MAX_TEXT_LEN]}
        if parse_mode:
            content["parse_mode"] = parse_mode
        result = {"type": "article", "id": "guest-answer",
                  "title": "🐱 Assistant", "input_message_content": content}
        return self.call("answerGuestQuery", {
            "guest_query_id": guest_query_id, "result": result})

    def send_chat_action(self, chat_id: int, action: str = "typing",
                         message_thread_id: int | None = None) -> bool:
        if action not in CHAT_ACTIONS:
            raise ValueError(f"unknown chat action: {action}")
        return bool(self.call("sendChatAction", {
            "chat_id": chat_id, "action": action,
            "message_thread_id": message_thread_id}))

    def set_reaction(self, chat_id: int, message_id: int, emoji: str = "👀",
                     is_big: bool = False) -> bool:
        return bool(self.call("setMessageReaction", {
            "chat_id": chat_id, "message_id": message_id,
            "reaction": [{"type": "emoji", "emoji": emoji}],
            "is_big": is_big or None}))

    def get_chat(self, chat_id: int) -> dict:
        return self.call("getChat", {"chat_id": chat_id})

    def get_chat_member(self, chat_id: int, user_id: int) -> dict:
        """getChatMember: member status + admin rights (e.g.
        can_delete_messages) for one user in a chat."""
        if chat_id is None or user_id is None:
            raise ValueError("chat_id and user_id required")
        return self.call("getChatMember", {
            "chat_id": chat_id, "user_id": user_id})

    def leave_chat(self, chat_id: int) -> bool:
        return bool(self.call("leaveChat", {"chat_id": chat_id}))

    def restrict_chat_member(self, chat_id: int, user_id: int, *,
                             can_send_messages: bool = False,
                             until_date: int | None = None) -> bool:
        """restrictChatMember (moderation; bot needs admin restrict
        rights). Permissions object per Bot API ChatPermissions."""
        perms = {"can_send_messages": bool(can_send_messages),
                 "can_send_polls": bool(can_send_messages),
                 "can_send_other_messages": bool(can_send_messages),
                 "can_add_web_page_previews": bool(can_send_messages)}
        payload = {"chat_id": chat_id, "user_id": user_id,
                   "permissions": perms}
        if until_date:
            payload["until_date"] = int(until_date)
        return bool(self.call("restrictChatMember", payload))

    def ban_chat_member(self, chat_id: int, user_id: int, *,
                        until_date: int | None = None) -> bool:
        payload = {"chat_id": chat_id, "user_id": user_id}
        if until_date:
            payload["until_date"] = int(until_date)
        return bool(self.call("banChatMember", payload))

    def unban_chat_member(self, chat_id: int, user_id: int) -> bool:
        return bool(self.call("unbanChatMember", {
            "chat_id": chat_id, "user_id": user_id,
            "only_if_banned": True}))

    def get_file(self, file_id: str) -> dict:
        return self.call("getFile", {"file_id": file_id})

    def download_file(self, dest: str | Path, *, file_id: str | None = None,
                      file_path: str | None = None,
                      max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
                      overwrite: bool = False) -> dict:
        """Download a Telegram file to ``dest`` atomically (tmp + rename)."""
        dest = Path(dest)
        if dest.exists() and not overwrite:
            raise TelegramError(f"destination exists (use overwrite): {dest}")
        meta = {}
        if file_path is None:
            if not file_id:
                raise ValueError("file_id or file_path is required")
            meta = self.get_file(file_id) or {}
            file_path = meta.get("file_path")
            if not file_path:
                raise TelegramError("getFile returned no file_path")
            size = meta.get("file_size")
            if size is not None and size > max_bytes:
                raise TelegramError(
                    f"file too large: {size} bytes > limit {max_bytes}")
        quoted = validate_file_path(file_path)
        if self._download_transport is not None:
            data = self._download_transport(file_path)
            if len(data) > max_bytes:
                raise TelegramError("downloaded file exceeds size limit")
            chunks = [data]
            response = None
        else:
            url = self._api_url(
                f"https://{API_HOST}/file/bot{{}}/{quoted}")
            request = urllib.request.Request(url, method="GET")
            try:
                response = self._opener.open(request, timeout=self.http_timeout)
            except urllib.error.HTTPError as exc:
                _parse_api_payload(exc.code, exc.read(), exc.headers)
                raise TelegramError(f"file download HTTP {exc.code}",
                                    error_code=exc.code) from None
            except urllib.error.URLError as exc:
                raise TelegramError(f"network error downloading file: {exc.reason}") from None
            chunks = None
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + f".tmp-{uuid.uuid4().hex[:8]}")
        written = 0
        try:
            with open(tmp, "wb") as fh:
                if chunks is not None:
                    iterable = chunks
                else:
                    def _iter():
                        while True:
                            block = response.read(65536)
                            if not block:
                                break
                            yield block
                    iterable = _iter()
                for block in iterable:
                    written += len(block)
                    if written > max_bytes:
                        raise TelegramError("downloaded file exceeds size limit")
                    fh.write(block)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, dest)
        finally:
            if response is not None:
                response.close()
            if tmp.exists():
                tmp.unlink()
        return {"path": str(dest), "bytes": written,
                "file_path": file_path, "file_id": meta.get("file_id", file_id),
                "file_unique_id": meta.get("file_unique_id")}

    def _send_file(self, method: str, field: str, chat_id: int,
                   path: str | Path, caption: str | None,
                   reply_to_message_id: int | None,
                   message_thread_id: int | None,
                   extra: dict | None = None) -> dict:
        path = validate_attachment_path(path, self.attachment_root)
        if caption is not None and len(caption) > MAX_CAPTION_LEN:
            raise TelegramError(
                f"caption too long: {len(caption)} > {MAX_CAPTION_LEN}")
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        payload = {"chat_id": chat_id, "caption": caption,
                   "reply_to_message_id": reply_to_message_id,
                   "message_thread_id": message_thread_id}
        if extra:
            payload.update(extra)
        return self.call(method, payload,
                         files=(field, path.name, path.read_bytes(), mime))

    def send_document(self, chat_id, path, caption=None,
                      reply_to_message_id=None, message_thread_id=None):
        return self._send_file("sendDocument", "document", chat_id, path,
                               caption, reply_to_message_id, message_thread_id)

    def send_photo(self, chat_id, path, caption=None,
                   reply_to_message_id=None, message_thread_id=None):
        return self._send_file("sendPhoto", "photo", chat_id, path,
                               caption, reply_to_message_id, message_thread_id)

    def send_voice(self, chat_id, path, caption=None,
                   reply_to_message_id=None, message_thread_id=None,
                   duration: int | None = None):
        # Telegram voice notes should be OGG/Opus; other formats may be
        # delivered as audio or rejected by Telegram.
        return self._send_file("sendVoice", "voice", chat_id, path,
                               caption, reply_to_message_id, message_thread_id,
                               extra={"duration": duration})


def _read_text_arg(args) -> str:
    if getattr(args, "text_stdin", False):
        return sys.stdin.read()
    if args.text is None:
        raise SystemExit("provide --text or --text-stdin")
    return args.text


def _record_sent_message(chat_id, result) -> None:
    """Best-effort: append bot-sent ids to the bridge sent-messages log.

    Lets the owner bulk-delete recent bot messages ("delete your
    messages") even for direct tg.py sends (reminders, DM copies).
    State dir: $TG_BRIDGE_STATE, else the bridge state dir next to this
    connector layout. Only records when that dir already exists, so
    standalone/test use writes nothing. Never raises.
    """
    try:
        items = result if isinstance(result, list) else [result]
        ids = [int(i["message_id"]) for i in items
               if isinstance(i, dict) and i.get("message_id")]
        if chat_id is None or not ids:
            return
        env_dir = os.environ.get("TG_BRIDGE_STATE")
        candidates = [Path(env_dir)] if env_dir else [
            Path.home() / "workspace/telegram-bridge/state",
            Path(__file__).resolve().parent.parent / "state"]
        state_dir = next((d for d in candidates if d.is_dir()), None)
        if state_dir is None:
            return
        import time as _time
        path = state_dir / "sent_messages.jsonl"
        with open(path, "a", encoding="utf-8") as fh:
            for mid in ids:
                fh.write(json.dumps({"chat_id": int(chat_id),
                                     "message_id": mid,
                                     "ts": _time.time()}) + "\n")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("get-me")

    p = sub.add_parser("send-message")
    p.add_argument("--chat-id", type=int, required=True)
    p.add_argument("--text")
    p.add_argument("--text-stdin", action="store_true")
    p.add_argument("--reply-to", type=int)
    p.add_argument("--parse-mode", choices=["HTML", "MarkdownV2"])
    p.add_argument("--thread-id", type=int)
    p.add_argument("--buttons",
                   help='inline keyboard as JSON rows of {text, callback_data}')
    p.add_argument("--rich", action="store_true",
                   help="try Rich Message first, fall back to plain/HTML")
    p.add_argument("--auto-rtl", action="store_true",
                   help="prefix RTL lines with RLM for right alignment")

    p = sub.add_parser("send-draft")
    p.add_argument("--chat-id", type=int, required=True)
    p.add_argument("--draft-id", type=int, required=True)
    p.add_argument("--text")
    p.add_argument("--text-stdin", action="store_true")
    p.add_argument("--empty", action="store_true")
    p.add_argument("--thread-id", type=int)

    p = sub.add_parser("send-buttons")
    p.add_argument("--chat-id", type=int, required=True)
    p.add_argument("--decision-id", required=True)
    p.add_argument("--text")
    p.add_argument("--text-stdin", action="store_true")
    p.add_argument("--reply-to", type=int)
    p.add_argument("--button", action="append", required=True,
                   help='repeatable, as "label=value" with an ASCII slug value')

    p = sub.add_parser("send-chat-action")
    p.add_argument("--chat-id", type=int, required=True)
    p.add_argument("--action", default="typing", choices=sorted(CHAT_ACTIONS))
    p.add_argument("--thread-id", type=int)

    p = sub.add_parser("set-reaction")
    p.add_argument("--chat-id", type=int, required=True)
    p.add_argument("--message-id", type=int, required=True)
    p.add_argument("--emoji", default="👀")

    p = sub.add_parser("get-updates")
    p.add_argument("--offset", type=int)
    p.add_argument("--timeout", type=int, default=50)
    p.add_argument("--limit", type=int, default=100)

    p = sub.add_parser("get-chat")
    p.add_argument("--chat-id", type=int, required=True)

    p = sub.add_parser("leave-chat", help="leave a group/channel chat")
    p.add_argument("--chat-id", type=int, required=True)

    p = sub.add_parser("get-file")
    p.add_argument("--file-id", required=True)

    p = sub.add_parser("download-file")
    p.add_argument("--file-id")
    p.add_argument("--file-path")
    p.add_argument("--dest")
    p.add_argument("--out", dest="dest_out")
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_DOWNLOAD_BYTES)

    for name in ("send-document", "send-photo", "send-voice"):
        p = sub.add_parser(name)
        p.add_argument("--chat-id", type=int, required=True)
        p.add_argument("--path")
        p.add_argument("--file", dest="path_file")
        p.add_argument("--caption")
        p.add_argument("--reply-to", type=int)
        p.add_argument("--thread-id", type=int)

    sub.add_parser("set-description",
                   help="set bot description (text from stdin, <=512 chars)")
    sub.add_parser("get-description")
    sub.add_parser("set-short-description",
                   help="set bot short description/bio (stdin, <=120 chars)")
    sub.add_parser("get-short-description")

    p = sub.add_parser("forward-message",
                       help="forward an existing message to another chat")
    p.add_argument("--from-chat-id", type=int, required=True)
    p.add_argument("--message-id", type=int, required=True)
    p.add_argument("--to-chat-id", type=int, required=True)

    p = sub.add_parser("delete-message",
                       help="delete a message (bot's own; deleteMessage)")
    p.add_argument("--chat-id", type=int, required=True)
    p.add_argument("--message-id", type=int, required=True)

    p = sub.add_parser("set-name", help="set bot name (--name or stdin)")
    p.add_argument("--name")
    sub.add_parser("get-name")
    p = sub.add_parser("set-commands",
                       help="register command menu (JSON list via stdin)")
    p.add_argument("--commands", help="JSON list; default reads stdin")
    sub.add_parser("get-commands")
    p = sub.add_parser("set-profile-photo",
                       help="set bot profile photo from a square .jpg")
    p.add_argument("--path", required=True)
    p = sub.add_parser("get-profile-photos")
    p.add_argument("--user-id", type=int, required=True)
    p.add_argument("--limit", type=int, default=1)

    p = sub.add_parser("answer-callback-query")
    p.add_argument("--callback-query-id", required=True)
    p.add_argument("--text")

    p = sub.add_parser(
        "edit-message",
        help="edit a message by --inline-message-id (inline mode, bot "
             "need not be in the chat) or --chat-id + --message-id")
    p.add_argument("--inline-message-id")
    p.add_argument("--chat-id", type=int)
    p.add_argument("--message-id", type=int)
    p.add_argument("--text")
    p.add_argument("--text-stdin", action="store_true")
    p.add_argument("--parse-mode", choices=["HTML", "MarkdownV2"])
    p.add_argument("--buttons",
                   help='inline keyboard JSON rows; "[]" removes it')

    p = sub.add_parser(
        "set-inline-feedback",
        help="chosen_inline_result share via setMySettings "
             "(1 = 100%%, 0 = off; BotFather /setinlinefeedback)")
    p.add_argument("--denominator", type=int, default=1,
                   choices=[0, 1, 10, 100, 1000])

    p = sub.add_parser(
        "set-inline-placeholder",
        help="inline query placeholder via setMySettings")
    p.add_argument("--text", required=True)

    p = sub.add_parser("send-rich", help="Rich Message (fallback: send-message --rich)")
    p.add_argument("--chat-id", type=int, required=True)
    p.add_argument("--text"); p.add_argument("--text-stdin", action="store_true")
    p.add_argument("--reply-to", type=int); p.add_argument("--thread-id", type=int)

    p = sub.add_parser("send-poll", help="poll/quiz; options repeatable")
    p.add_argument("--chat-id", type=int, required=True)
    p.add_argument("--question", required=True)
    p.add_argument("--option", action="append", required=True)
    p.add_argument("--quiz", action="store_true")
    p.add_argument("--correct", type=int); p.add_argument("--explanation")
    p.add_argument("--multiple", action="store_true")
    p.add_argument("--open-period", type=int); p.add_argument("--thread-id", type=int)

    p = sub.add_parser("stop-poll"); p.add_argument("--chat-id", type=int, required=True); p.add_argument("--message-id", type=int, required=True)
    p = sub.add_parser("send-location"); p.add_argument("--chat-id", type=int, required=True); p.add_argument("--lat", type=float, required=True); p.add_argument("--lon", type=float, required=True); p.add_argument("--thread-id", type=int)
    p = sub.add_parser("send-venue"); p.add_argument("--chat-id", type=int, required=True); p.add_argument("--lat", type=float, required=True); p.add_argument("--lon", type=float, required=True); p.add_argument("--title", required=True); p.add_argument("--address", required=True)
    p = sub.add_parser("send-dice"); p.add_argument("--chat-id", type=int, required=True); p.add_argument("--emoji", default="🎲")
    p = sub.add_parser("send-sticker"); p.add_argument("--chat-id", type=int, required=True); p.add_argument("--sticker", required=True, help="file_id or URL"); p.add_argument("--emoji"); p.add_argument("--thread-id", type=int)
    p = sub.add_parser("get-sticker-set"); p.add_argument("--name", required=True)
    p = sub.add_parser("send-contact"); p.add_argument("--chat-id", type=int, required=True); p.add_argument("--phone", required=True); p.add_argument("--first-name", required=True); p.add_argument("--last-name")
    p = sub.add_parser("pin-message"); p.add_argument("--chat-id", type=int, required=True); p.add_argument("--message-id", type=int, required=True)
    p = sub.add_parser("unpin-message"); p.add_argument("--chat-id", type=int, required=True); p.add_argument("--message-id", type=int)
    p = sub.add_parser("unpin-all"); p.add_argument("--chat-id", type=int, required=True)
    p = sub.add_parser("copy-message"); p.add_argument("--chat-id", type=int, required=True); p.add_argument("--from-chat-id", type=int, required=True); p.add_argument("--message-id", type=int, required=True); p.add_argument("--caption")
    p = sub.add_parser("send-media-group", help="album out; --media-json list of {type,media}")
    p.add_argument("--chat-id", type=int, required=True); p.add_argument("--media-json", required=True); p.add_argument("--caption"); p.add_argument("--thread-id", type=int)

    args = parser.parse_args(argv)
    client = TelegramClient()
    try:
        if args.command == "get-me":
            result = client.get_me()
        elif args.command == "send-message":
            buttons = json.loads(args.buttons) if args.buttons else None
            result = client.send_message(
                args.chat_id, _read_text_arg(args), reply_to_message_id=args.reply_to,
                parse_mode=args.parse_mode, message_thread_id=args.thread_id,
                buttons=buttons, rich=args.rich, auto_rtl=args.auto_rtl)
        elif args.command == "send-draft":
            text = "" if args.empty else _read_text_arg(args)
            result = client.send_message_draft(
                args.chat_id, args.draft_id, text,
                message_thread_id=args.thread_id)
            if text:
                state_dir = Path(os.environ.get(
                    "TG_BRIDGE_STATE",
                    Path(__file__).resolve().parent.parent / "state"))
                marker_dir = state_dir / "drafts"
                marker_dir.mkdir(parents=True, exist_ok=True)
                (marker_dir / f"{args.draft_id}.json").write_text(
                    json.dumps({"draft_id": args.draft_id}), encoding="utf-8")
        elif args.command == "send-buttons":
            if not (1 <= len(args.button) <= 8):
                parser.error("send-buttons needs between 1 and 8 buttons")
            if not all(ch.isascii() and (ch.isalnum() or ch in "-_")
                       for ch in args.decision_id):
                parser.error("--decision-id must be an ASCII slug")
            rows = []
            for spec in args.button:
                label, sep, value = spec.rpartition("=")
                label, value = label.strip(), value.strip()
                if not sep or not label or not value:
                    parser.error('each --button must be "label=value"')
                if not all(ch.isascii() and (ch.isalnum() or ch in "-_")
                           for ch in value):
                    parser.error("button values must be ASCII slugs")
                callback_data = f"pishi:{args.decision_id}:{value}"
                if len(callback_data.encode("utf-8")) > 64:
                    parser.error("decision-id plus button value is too long")
                rows.append([{"text": label, "callback_data": callback_data}])
            result = client.send_message(
                args.chat_id, _read_text_arg(args),
                reply_to_message_id=args.reply_to, buttons=rows)
        elif args.command == "send-chat-action":
            result = client.send_chat_action(args.chat_id, args.action, args.thread_id)
        elif args.command == "set-reaction":
            result = client.set_reaction(args.chat_id, args.message_id, args.emoji)
        elif args.command == "get-updates":
            result = client.get_updates(offset=args.offset, timeout=args.timeout,
                                        limit=args.limit)
        elif args.command == "get-chat":
            result = client.get_chat(args.chat_id)
        elif args.command == "leave-chat":
            result = client.leave_chat(args.chat_id)
        elif args.command == "get-file":
            result = client.get_file(args.file_id)
        elif args.command == "download-file":
            dest = args.dest or args.dest_out
            if not dest:
                parser.error("download-file needs --dest or --out")
            result = client.download_file(
                dest, file_id=args.file_id, file_path=args.file_path,
                max_bytes=args.max_bytes, overwrite=args.overwrite)
        elif args.command == "send-document":
            result = client.send_document(args.chat_id, args.path or args.path_file, args.caption,
                                          args.reply_to, args.thread_id)
        elif args.command == "send-photo":
            result = client.send_photo(args.chat_id, args.path or args.path_file, args.caption,
                                       args.reply_to, args.thread_id)
        elif args.command == "send-voice":
            result = client.send_voice(args.chat_id, args.path or args.path_file, args.caption,
                                       args.reply_to, args.thread_id)
        elif args.command == "set-description":
            result = client.set_my_description(sys.stdin.read().strip())
        elif args.command == "get-description":
            result = client.get_my_description()
        elif args.command == "set-short-description":
            result = client.set_my_short_description(sys.stdin.read().strip())
        elif args.command == "get-short-description":
            result = client.get_my_short_description()
        elif args.command == "forward-message":
            result = client.forward_message(
                args.to_chat_id, args.from_chat_id, args.message_id)
        elif args.command == "delete-message":
            result = client.delete_message(args.chat_id, args.message_id)
        elif args.command == "set-name":
            result = client.set_my_name(args.name or sys.stdin.read())
        elif args.command == "get-name":
            result = client.get_my_name()
        elif args.command == "set-commands":
            raw = args.commands if args.commands else sys.stdin.read()
            result = client.set_my_commands(json.loads(raw))
        elif args.command == "get-commands":
            result = client.get_my_commands()
        elif args.command == "set-profile-photo":
            result = client.set_my_profile_photo(args.path)
        elif args.command == "get-profile-photos":
            result = client.get_user_profile_photos(args.user_id, args.limit)
        elif args.command == "answer-callback-query":
            result = client.answer_callback_query(args.callback_query_id, args.text)
        elif args.command == "edit-message":
            result = client.edit_message_text(
                _read_text_arg(args),
                inline_message_id=args.inline_message_id,
                chat_id=args.chat_id, message_id=args.message_id,
                parse_mode=args.parse_mode,
                buttons=json.loads(args.buttons) if args.buttons else None)
        elif args.command == "set-inline-feedback":
            result = client.set_inline_feedback(args.denominator)
        elif args.command == "set-inline-placeholder":
            result = client.set_inline_placeholder(args.text)

        elif args.command == "send-rich":
            result = client.send_message(args.chat_id, _read_text_arg(args),
                reply_to_message_id=args.reply_to,
                message_thread_id=args.thread_id, rich=True, auto_rtl=True)
        elif args.command == "send-poll":
            result = client.send_poll(args.chat_id, args.question, args.option,
                quiz=args.quiz, correct_option_id=args.correct,
                explanation=args.explanation, multiple=args.multiple,
                open_period=args.open_period, message_thread_id=args.thread_id)
        elif args.command == "stop-poll":
            result = client.stop_poll(args.chat_id, args.message_id)
        elif args.command == "send-location":
            result = client.send_location(args.chat_id, args.lat, args.lon, message_thread_id=args.thread_id)
        elif args.command == "send-venue":
            result = client.send_venue(args.chat_id, args.lat, args.lon, args.title, args.address)
        elif args.command == "send-dice":
            result = client.send_dice(args.chat_id, args.emoji)
        elif args.command == "send-sticker":
            result = client.send_sticker(args.chat_id, args.sticker, emoji=args.emoji, message_thread_id=args.thread_id)
        elif args.command == "get-sticker-set":
            result = client.get_sticker_set(args.name)
        elif args.command == "send-contact":
            result = client.send_contact(args.chat_id, args.phone, args.first_name, args.last_name)
        elif args.command == "pin-message":
            result = client.pin_message(args.chat_id, args.message_id)
        elif args.command == "unpin-message":
            result = client.unpin_message(args.chat_id, args.message_id)
        elif args.command == "unpin-all":
            result = client.unpin_all_messages(args.chat_id)
        elif args.command == "copy-message":
            result = client.copy_message(args.chat_id, args.from_chat_id, args.message_id, caption=args.caption)
        elif args.command == "send-media-group":
            result = client.send_media_group(args.chat_id, json.loads(args.media_json), caption=args.caption, message_thread_id=args.thread_id)
        else:  # pragma: no cover
            parser.error(f"unknown command {args.command}")
    except RateLimitError as exc:
        print(json.dumps({"ok": False, "error_code": 429,
                          "retry_after": exc.retry_after,
                          "error": str(exc)}), file=sys.stderr)
        return 75  # EX_TEMPFAIL; caller must wait retry_after, no auto-retry
    except (TelegramError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1
    if args.command in ("send-message", "send-buttons", "send-document",
                        "send-photo", "send-voice", "send-rich", "send-poll",
                        "send-location", "send-venue", "send-dice",
                        "send-contact", "send-sticker", "copy-message", "send-media-group"):
        _record_sent_message(args.chat_id, result)
    elif args.command == "forward-message":
        _record_sent_message(args.to_chat_id, result)
    print(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
