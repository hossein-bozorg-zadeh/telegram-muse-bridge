#!/usr/bin/env python3
"""Read a Telegram Desktop JSON chat export. Pure stdlib, no network, read-only.

Supports:
  * Single-chat export: {"name": ..., "type": ..., "id": ..., "messages": [...]}
    (Telegram Desktop: open chat -> menu -> Export chat history -> JSON)
  * Full account export: {"chats": {"list": [ {chat}, ... ]}}
    (Telegram Desktop: Settings -> Advanced -> Export Telegram data -> JSON)

Examples:
  read_export.py result.json
  read_export.py result.json --stats
  read_export.py result.json --search "book" --context 2
  read_export.py result.json --from 2026-01-01 --to 2026-06-30 --sender Owner
  read_export.py full.json --list-chats
  read_export.py full.json --chat "Some Name" --format json --tail 50
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path


class ExportError(Exception):
    """User-facing error (bad file/format/selection)."""


# --------------------------------------------------------------------------
# Loading / chat selection
# --------------------------------------------------------------------------

def load_export(path: str) -> dict:
    p = Path(path)
    if not p.is_file():
        raise ExportError(f"file not found: {path}")
    if p.suffix.lower() in {".html", ".htm"}:
        raise ExportError(
            "this looks like an HTML export. Re-export as JSON: in Telegram "
            "Desktop open the chat -> menu (⋮) -> Export chat history -> "
            "set Format to 'Machine-readable JSON', then pass result.json here."
        )
    try:
        raw = p.read_bytes()
    except OSError as exc:
        raise ExportError(f"cannot read {path}: {exc}") from exc
    head = raw[:512].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        raise ExportError(
            "this is an HTML export, not JSON. Re-export as JSON: in Telegram "
            "Desktop open the chat -> menu (⋮) -> Export chat history -> "
            "set Format to 'Machine-readable JSON', then pass result.json here."
        )
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExportError(
            f"not valid JSON ({exc}). Expected a Telegram Desktop JSON export "
            "(result.json). If you exported HTML, re-export with Format = "
            "'Machine-readable JSON'."
        ) from exc
    if not isinstance(data, dict):
        raise ExportError("unexpected export format: top level is not an object")
    return data


def is_full_export(data: dict) -> bool:
    chats = data.get("chats")
    return isinstance(chats, dict) and isinstance(chats.get("list"), list)


def list_chats(data: dict) -> list[dict]:
    """[{name, type, id, messages: count}] for full or single export."""
    if is_full_export(data):
        chats = data["chats"]["list"]
    elif isinstance(data.get("messages"), list):
        chats = [data]
    else:
        raise ExportError(
            "unrecognized export: expected single-chat export with 'messages' "
            "or full export with 'chats.list'"
        )
    out = []
    for chat in chats:
        if not isinstance(chat, dict):
            continue
        out.append({
            "name": chat.get("name") or "(unnamed)",
            "type": chat.get("type") or "?",
            "id": chat.get("id"),
            "messages": len(chat.get("messages") or []),
        })
    return out


def select_chat(data: dict, selector: str | None) -> dict:
    if isinstance(data.get("messages"), list) and not is_full_export(data):
        if selector is not None:
            name = str(data.get("name") or "")
            if selector not in (name, str(data.get("id"))):
                raise ExportError(
                    f"single-chat export is {name!r} (id {data.get('id')}), "
                    f"not {selector!r}"
                )
        return data
    if not is_full_export(data):
        raise ExportError(
            "unrecognized export: expected single-chat export with 'messages' "
            "or full export with 'chats.list'"
        )
    chats = [c for c in data["chats"]["list"] if isinstance(c, dict)]
    if selector is None:
        names = ", ".join(repr(c.get("name")) for c in chats[:20])
        raise ExportError(
            f"full account export with {len(chats)} chats; pick one with "
            f"--chat NAME_OR_ID (or --list-chats). Chats: {names}"
        )
    exact = [c for c in chats
             if str(c.get("name") or "") == selector
             or str(c.get("id")) == selector]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ExportError(
            f"{len(exact)} chats match {selector!r}; select by numeric id "
            "(see --list-chats)"
        )
    partial = [c for c in chats
               if selector.casefold() in str(c.get("name") or "").casefold()]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(
            f"{c.get('name')!r} (id {c.get('id')})" for c in partial[:20])
        raise ExportError(f"ambiguous --chat {selector!r}; matches: {names}")
    raise ExportError(f"no chat matches {selector!r} (try --list-chats)")


# --------------------------------------------------------------------------
# Normalization
# --------------------------------------------------------------------------

def flatten_text(text) -> str:
    """Export 'text' is a string or a list of strings / entity dicts."""
    if text is None:
        return ""
    if isinstance(text, str):
        return text
    if isinstance(text, list):
        parts = []
        for part in text:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                parts.append(str(part.get("text") or ""))
        return "".join(parts)
    return str(text)


def media_placeholder(msg: dict) -> str | None:
    if msg.get("photo"):
        return f"[photo: {msg['photo']}]"
    media_type = msg.get("media_type")
    file_name = msg.get("file_name") or msg.get("file")
    if media_type == "sticker" or msg.get("sticker_emoji"):
        emoji = msg.get("sticker_emoji") or ""
        return f"[sticker{(' ' + emoji) if emoji else ''}]"
    if media_type in {"voice_message", "audio_file"}:
        dur = msg.get("duration_seconds")
        label = "voice" if media_type == "voice_message" else "audio"
        extra = f" {dur}s" if dur else ""
        return f"[{label}{extra}: {file_name}]" if file_name else f"[{label}{extra}]"
    if media_type == "video_message":
        return f"[video message: {file_name}]" if file_name else "[video message]"
    if media_type in {"video_file", "animation"}:
        label = "video" if media_type == "video_file" else "GIF"
        return f"[{label}: {file_name}]" if file_name else f"[{label}]"
    if file_name:
        return f"[file: {file_name}]"
    if msg.get("contact_information"):
        info = msg["contact_information"]
        name = " ".join(filter(None, [info.get("first_name"),
                                       info.get("last_name")]))
        return f"[contact: {name or info.get('phone_number') or '?'}]"
    if msg.get("location_information"):
        loc = msg["location_information"]
        return f"[location: {loc.get('latitude')}, {loc.get('longitude')}]"
    if msg.get("poll"):
        return f"[poll: {msg['poll'].get('question') or ''}]"
    return None


def media_kind(msg: dict) -> str | None:
    if msg.get("photo"):
        return "photo"
    media_type = msg.get("media_type")
    if media_type:
        return str(media_type)
    if msg.get("file_name") or msg.get("file"):
        return "file"
    return None


def service_text(msg: dict) -> str:
    action = str(msg.get("action") or "service")
    actor = msg.get("actor") or "?"
    details = []
    if msg.get("title"):
        details.append(f"title={msg['title']!r}")
    if msg.get("members"):
        details.append("members=" + ", ".join(map(str, msg["members"])))
    if msg.get("discard_reason"):
        details.append(str(msg["discard_reason"]))
    suffix = f" ({'; '.join(details)})" if details else ""
    return f"* {actor}: {action}{suffix}"


def parse_date(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def normalize_message(msg: dict) -> dict:
    when = parse_date(msg.get("date"))
    is_service = msg.get("type") == "service"
    text = flatten_text(msg.get("text"))
    media = None if is_service else media_placeholder(msg)
    if is_service:
        display = service_text(msg)
    elif media and text:
        display = f"{media} {text}"
    else:
        display = media or text
    reactions = []
    for r in msg.get("reactions") or []:
        if isinstance(r, dict):
            reactions.append({
                "emoji": r.get("emoji") or r.get("document_id"),
                "count": r.get("count"),
            })
    return {
        "id": msg.get("id"),
        "date": msg.get("date"),
        "datetime": when,
        "sender": (msg.get("actor") if is_service else msg.get("from"))
                  or msg.get("from_id") or msg.get("actor_id") or "?",
        "sender_id": msg.get("from_id") or msg.get("actor_id"),
        "type": "service" if is_service else "message",
        "action": msg.get("action") if is_service else None,
        "text": text,
        "display": display,
        "media": None if is_service else media_kind(msg),
        "file": msg.get("file") or msg.get("photo"),
        "forwarded_from": msg.get("forwarded_from"),
        "reply_to_message_id": msg.get("reply_to_message_id"),
        "edited": msg.get("edited"),
        "reactions": reactions,
    }


def normalize_chat(chat: dict) -> list[dict]:
    messages = chat.get("messages")
    if not isinstance(messages, list):
        raise ExportError("chat has no 'messages' list")
    return [normalize_message(m) for m in messages if isinstance(m, dict)]


# --------------------------------------------------------------------------
# Filters / output
# --------------------------------------------------------------------------

def parse_filter_date(value: str, *, end: bool = False) -> datetime:
    try:
        d = date.fromisoformat(value)
    except ValueError:
        try:
            return datetime.fromisoformat(value)
        except ValueError as exc:
            raise ExportError(
                f"bad date {value!r}; use YYYY-MM-DD") from exc
    return datetime(d.year, d.month, d.day, 23, 59, 59) if end \
        else datetime(d.year, d.month, d.day)


def apply_filters(messages, *, date_from=None, date_to=None, sender=None,
                  limit=None, tail=None):
    out = messages
    if date_from is not None:
        out = [m for m in out if m["datetime"] and m["datetime"] >= date_from]
    if date_to is not None:
        out = [m for m in out if m["datetime"] and m["datetime"] <= date_to]
    if sender:
        needle = sender.casefold()
        out = [m for m in out if needle in str(m["sender"]).casefold()]
    if tail is not None:
        out = out[-tail:] if tail > 0 else []
    if limit is not None:
        out = out[:limit]
    return out


def format_transcript(messages) -> str:
    lines = []
    for m in messages:
        stamp = m["datetime"].strftime("%Y-%m-%d %H:%M") if m["datetime"] \
            else str(m["date"] or "?")
        prefix = ""
        if m["forwarded_from"]:
            prefix += f"[forwarded from {m['forwarded_from']}] "
        if m["reply_to_message_id"]:
            prefix += f"[reply to #{m['reply_to_message_id']}] "
        suffix = ""
        if m["edited"]:
            suffix += " (edited)"
        if m["reactions"]:
            reacts = " ".join(
                f"{r['emoji']}×{r['count']}" if r["count"] else str(r["emoji"])
                for r in m["reactions"])
            suffix += f"  [{reacts}]"
        lines.append(f"{stamp} {m['sender']}: {prefix}{m['display']}{suffix}")
    return "\n".join(lines)


def format_json(messages) -> str:
    out = []
    for m in messages:
        row = {k: v for k, v in m.items() if k not in ("datetime", "display")}
        out.append(row)
    return json.dumps(out, ensure_ascii=False, indent=2)


def format_stats(chat: dict, messages) -> str:
    senders = Counter(m["sender"] for m in messages)
    media = Counter(m["media"] for m in messages if m["media"])
    days = Counter(m["datetime"].date().isoformat()
                   for m in messages if m["datetime"])
    dated = [m["datetime"] for m in messages if m["datetime"]]
    lines = [
        f"Chat: {chat.get('name') or '(unnamed)'} "
        f"({chat.get('type') or '?'}, id {chat.get('id')})",
        f"Messages: {len(messages)} "
        f"({sum(1 for m in messages if m['type'] == 'service')} service)",
    ]
    if dated:
        lines.append(f"Range: {min(dated):%Y-%m-%d %H:%M} .. "
                     f"{max(dated):%Y-%m-%d %H:%M}")
    lines.append("Senders:")
    for name, count in senders.most_common():
        lines.append(f"  {name}: {count}")
    if media:
        lines.append("Media:")
        for kind, count in media.most_common():
            lines.append(f"  {kind}: {count}")
    if days:
        lines.append("Most active days:")
        for day, count in days.most_common(5):
            lines.append(f"  {day}: {count}")
    return "\n".join(lines)


def search_messages(messages, pattern: str, context: int = 0) -> str:
    try:
        regex = re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ExportError(f"bad --search regex: {exc}") from exc
    hits = [i for i, m in enumerate(messages)
            if regex.search(m["display"]) or regex.search(str(m["sender"]))]
    if not hits:
        return f"no matches for {pattern!r}"
    shown: set[int] = set()
    blocks = []
    for i in hits:
        lo, hi = max(0, i - context), min(len(messages), i + context + 1)
        block = []
        for j in range(lo, hi):
            if j in shown and j != i:
                continue
            shown.add(j)
            marker = ">" if j == i else " "
            block.append(marker + " " + format_transcript([messages[j]]))
        blocks.append("\n".join(block))
    header = f"{len(hits)} match(es) for {pattern!r}"
    return header + "\n" + "\n--\n".join(blocks)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Read a Telegram Desktop JSON chat export (read-only).")
    p.add_argument("export", help="result.json from Telegram Desktop export")
    p.add_argument("--chat", metavar="NAME_OR_ID",
                   help="chat to read from a full account export")
    p.add_argument("--list-chats", action="store_true",
                   help="list chats in the export and exit")
    p.add_argument("--format", choices=["transcript", "json"],
                   default="transcript")
    p.add_argument("--stats", action="store_true",
                   help="counts per sender, date range, media, active days")
    p.add_argument("--search", metavar="REGEX",
                   help="search message text (case-insensitive regex)")
    p.add_argument("--context", type=int, default=0, metavar="N",
                   help="context lines around each --search hit")
    p.add_argument("--from", dest="date_from", metavar="YYYY-MM-DD")
    p.add_argument("--to", dest="date_to", metavar="YYYY-MM-DD")
    p.add_argument("--sender", metavar="NAME",
                   help="only messages from sender containing NAME")
    p.add_argument("--limit", type=int, metavar="N", help="first N messages")
    p.add_argument("--tail", type=int, metavar="N", help="last N messages")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        data = load_export(args.export)
        if args.list_chats:
            for c in list_chats(data):
                print(f"{c['id']}\t{c['type']}\t{c['messages']} msgs\t{c['name']}")
            return 0
        chat = select_chat(data, args.chat)
        messages = normalize_chat(chat)
        messages = apply_filters(
            messages,
            date_from=parse_filter_date(args.date_from) if args.date_from else None,
            date_to=parse_filter_date(args.date_to, end=True) if args.date_to else None,
            sender=args.sender, limit=args.limit, tail=args.tail)
        if args.stats:
            print(format_stats(chat, messages))
        elif args.search:
            print(search_messages(messages, args.search, args.context))
        elif args.format == "json":
            print(format_json(messages))
        else:
            text = format_transcript(messages)
            if text:
                print(text)
        return 0
    except ExportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except MemoryError:
        print("error: export too large to load into memory; export a single "
              "chat or a shorter date range from Telegram Desktop.",
              file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
