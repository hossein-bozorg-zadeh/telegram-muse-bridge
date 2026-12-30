#!/usr/bin/env python3
"""Gap batches 7+8 (2026-12-30): routing, webhook-in, moderation,
ambient buffer, pairing lock, rotation/short memory, bot-to-bot task
board, local web console, keepawake status.

Ideas adapted from other Muse Telegram bridges (mohtagtry-create,
ncholis/muse-ranch, abolfazlkakavand, Code-Hex/MuseKnock, z1010 —
MIT where stated, credited in README); own implementation, stdlib
only. Safety defaults: webhook/console/pairing/ambient/task-board
OFF unless config enables them; webhook + console bind localhost
only; moderation is owner-only, allowlisted-group only, confirm-first,
and needs bot admin rights; nothing here approves Muse app actions.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ---------------------------------------------------------------- helpers

def _read_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def slugify(label: str, *, fallback: str = "chat") -> str:
    slug = re.sub(r"[^0-9A-Za-z_\-\u0600-\u06ff]+", "-",
                  (label or "").strip()).strip("-").lower()
    return (slug or fallback)[:48]


# ------------------------------------------------------- side-chat routing

class RouteStore:
    """Per-chat side-chat target labels (state/side_chats.json).

    Honest limit: this labels queue records with target_label so the
    agent/hook can route work to a named side chat; the bridge itself
    cannot create Muse side chats — routing is by label only.
    """

    def __init__(self, state_dir, *, now=None):
        self.dir = Path(state_dir)
        self.path = self.dir / "side_chats.json"
        self._now = now or time.time

    def _load(self) -> dict:
        data = _read_json(self.path, {})
        if not isinstance(data, dict):
            data = {}
        data.setdefault("current", {})
        data.setdefault("sessions", [])
        return data

    def current(self, chat_id) -> str:
        return self._load()["current"].get(str(chat_id), "main")

    def switch(self, chat_id, label: str) -> str:
        label = slugify(label, fallback="main")
        data = self._load()
        data["current"][str(chat_id)] = label
        if label != "main" and not any(
                s.get("label") == label and s.get("chat_id") == chat_id
                for s in data["sessions"]):
            data["sessions"].append(
                {"label": label, "chat_id": chat_id,
                 "created_at": self._now(), "messages": 0})
        _write_json(self.path, data)
        return label

    def new_session(self, chat_id, name: str = "") -> str:
        data = self._load()
        base = slugify(name) if name else "chat"
        existing = {s.get("label") for s in data["sessions"]}
        label, n = base, 2
        while label in existing or label == "main":
            label = f"{base}-{n}"; n += 1
        data["sessions"].append(
            {"label": label, "chat_id": chat_id,
             "created_at": self._now(), "messages": 0})
        data["current"][str(chat_id)] = label
        _write_json(self.path, data)
        return label

    def bump(self, chat_id, label: str) -> int:
        data = self._load()
        count = 0
        for s in data["sessions"]:
            if s.get("label") == label and s.get("chat_id") == chat_id:
                s["messages"] = int(s.get("messages") or 0) + 1
                count = s["messages"]
        _write_json(self.path, data)
        return count

    def sessions(self, chat_id=None) -> list[dict]:
        rows = self._load()["sessions"]
        if chat_id is not None:
            rows = [s for s in rows if s.get("chat_id") == chat_id]
        return rows

    def chats_text(self, chat_id) -> str:
        cur = self.current(chat_id)
        lines = ["🧵 Side chats (queue routing labels)",
                 f"Current: {cur}"]
        for s in self.sessions(chat_id)[-20:]:
            mark = "▶️" if s.get("label") == cur else "•"
            lines.append(f"{mark} {s.get('label')} "
                         f"({s.get('messages', 0)} msgs)")
        lines.append("/new <name> start · /main back to main")
        lines.append("Honest limit: labels route queue records; "
                     "the bridge can't create Muse side chats.")
        return "\n".join(lines)


# --------------------------------------------------------- ambient buffer

class AmbientBuffer:
    """Opt-in unaddressed group context (config default OFF).

    When enabled, unaddressed allowlisted-group messages are kept in
    a capped local file (no queue, no wake) and the last few attach
    as ambient_context to the next addressed record. Privacy: group
    members' unaddressed text is stored locally — enable only with
    the group's knowledge.
    """

    def __init__(self, state_dir, *, max_items: int = 50):
        self.dir = Path(state_dir)
        self.max_items = max(1, min(500, int(max_items or 50)))

    def _path(self, chat_id) -> Path:
        return self.dir / f"ambient_{chat_id}.jsonl"

    def append(self, record: dict) -> None:
        text = (record.get("text") or record.get("caption") or "").strip()
        if not text:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self._path(record.get("chat_id"))
        rows = self.recent(record.get("chat_id"), limit=self.max_items)
        rows.append({"from_name": record.get("from_name"),
                     "from_id": record.get("from_id"),
                     "text": text[:1000],
                     "date": record.get("date")})
        rows = rows[-self.max_items:]
        tmp = path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                               for r in rows), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(path)

    def recent(self, chat_id, *, limit: int = 10) -> list[dict]:
        rows = []
        try:
            for line in self._path(chat_id).read_text(
                    encoding="utf-8").splitlines():
                if line.strip():
                    rows.append(json.loads(line))
        except Exception:
            pass
        return rows[-limit:]


# ------------------------------------------------------------ summarizing

def summarize_text(text: str, *, max_sentences: int = 5) -> str:
    """Extractive local summary (no LLM): first + keyword sentences."""
    clean = " ".join((text or "").split())
    if not clean:
        return "Nothing to summarize."
    if len(clean) <= 280:
        return clean
    sentences = [s.strip() for s in
                 re.split(r"(?<=[.!?؟۔])\s+|\n+", text or "") if s.strip()]
    if len(sentences) <= max_sentences:
        picked = sentences
    else:
        picked = [sentences[0]]
        scored = sorted(
            sentences[1:-1],
            key=lambda s: -sum(w in s.lower() for w in (
                "important", "deadline", "decision", "مهم", "تصمیم",
                "باید", "must", "please", "لطفا", "لطفاً")))
        for s in scored:
            if len(picked) >= max_sentences - 1:
                break
            if s not in picked:
                picked.append(s)
        picked.append(sentences[-1])
    return "📌 Summary (extractive, local):\n" + "\n".join(
        f"• {s[:300]}" for s in picked)


# ------------------------------------------------------------ pairing lock

class PairingLock:
    """Optional 8-digit pairing-code lock (config default OFF).

    When enabled, owner-private chat must pair once per chat with a
    code generated locally (worker.py pairing-lock new — code shown
    only in that local terminal, stored hashed, 10-min expiry).
    Protects against a stolen unlocked phone session; it is NOT a
    replacement for Telegram account security. /pair <code> pairs.
    """

    def __init__(self, state_dir, *, now=None):
        self.dir = Path(state_dir)
        self.path = self.dir / "pairing_lock.json"
        self._now = now or time.time

    def _load(self) -> dict:
        data = _read_json(self.path, {})
        return data if isinstance(data, dict) else {}

    def new_code(self, *, ttl: float = 600) -> str:
        code = f"{secrets.randbelow(100_000_000):08d}"
        data = self._load()
        data["code_hash"] = hashlib.sha256(code.encode()).hexdigest()
        data["expires_at"] = self._now() + ttl
        data["attempts"] = 0
        _write_json(self.path, data)
        return code

    def is_paired(self, chat_id) -> bool:
        return chat_id in (self._load().get("paired_chats") or [])

    def try_pair(self, chat_id, code: str) -> bool:
        data = self._load()
        if not data.get("code_hash") or self._now() > float(
                data.get("expires_at") or 0):
            return False
        if int(data.get("attempts") or 0) >= 5:
            return False
        digest = hashlib.sha256((code or "").strip().encode()).hexdigest()
        if not hmac.compare_digest(digest, data["code_hash"]):
            data["attempts"] = int(data.get("attempts") or 0) + 1
            _write_json(self.path, data)
            return False
        paired = data.setdefault("paired_chats", [])
        if chat_id not in paired:
            paired.append(chat_id)
        data.pop("code_hash", None)
        data.pop("expires_at", None)
        _write_json(self.path, data)
        return True

    def unpair_all(self) -> None:
        data = self._load()
        data["paired_chats"] = []
        _write_json(self.path, data)


# ---------------------------------------------- rotation + short memory

class ShortMemory:
    """Capped local topic snippets carried across chat rotations."""

    def __init__(self, state_dir, *, cap: int = 20):
        self.path = Path(state_dir) / "short_memory.json"
        self.cap = cap

    def items(self) -> list[dict]:
        data = _read_json(self.path, [])
        return data if isinstance(data, list) else []

    def add(self, label: str, text: str) -> None:
        snippet = " ".join((text or "").split())[:200]
        if not snippet:
            return
        rows = self.items()
        rows.append({"label": label, "text": snippet, "at": time.time()})
        _write_json(self.path, rows[-self.cap:])

    def recent_texts(self, limit: int = 5) -> list[str]:
        return [r.get("text", "") for r in self.items()[-limit:]]


def maybe_rotate(routes: RouteStore, memory: ShortMemory, chat_id,
                 text: str, *, every: int) -> str | None:
    """Rotate to a fresh side-chat label every N owner messages.

    every<=0 disables. Returns new label on rotation, else None.
    Short memory keeps the last topic snippet across the rotation.
    """
    label = routes.current(chat_id)
    memory.add(label, text)
    if not every or every <= 0 or label == "main":
        return None
    count = routes.bump(chat_id, label)
    if count and count % every == 0:
        return routes.new_session(chat_id, f"{label}-next")
    return None


# ------------------------------------------------------- bot task board

def parse_agent_task(text: str) -> dict | None:
    """[AGENT-TASK] protocol (muse-ranch idea): first line marker,
    optional 'key: value' header lines, then the task body."""
    stripped = (text or "").strip()
    if not stripped.startswith("[AGENT-TASK]"):
        return None
    rest = stripped[len("[AGENT-TASK]"):].strip()
    headers, body_lines = {}, []
    for line in rest.splitlines():
        m = re.match(r"^(to|from|priority|id):\s*(.+)$", line.strip(),
                     re.IGNORECASE)
        if m and not body_lines:
            headers[m.group(1).lower()] = m.group(2).strip()[:120]
        else:
            body_lines.append(line)
    return {"headers": headers, "body": "\n".join(body_lines).strip()[:4000]}


def in_quiet_hours(spec: str, *, hour: int | None = None) -> bool:
    """spec like '23-7' (wraps midnight) or '' = never quiet."""
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", (spec or "").strip())
    if not m:
        return False
    start, end = int(m.group(1)) % 24, int(m.group(2)) % 24
    h = time.localtime().tm_hour if hour is None else hour % 24
    if start == end:
        return False
    if start < end:
        return start <= h < end
    return h >= start or h < end


# ------------------------------------------------------------- moderation

MOD_COMMANDS = ("/warn", "/mute", "/unmute", "/kick",
                "/confirm-mod", "/cancel-mod")


class Moderation:
    """Owner-only group moderation with confirm-first pending action.

    warn = message + local count; mute/unmute = restrictChatMember;
    kick = ban + immediate unban (can rejoin). All need the bot to
    be group admin with can_restrict_members; checked before acting
    and failures reported honestly. 429 propagates (hard stop).
    """

    def __init__(self, state_dir, *, now=None):
        self.dir = Path(state_dir)
        self._now = now or time.time

    def _warnings(self) -> dict:
        data = _read_json(self.dir / "warnings.json", {})
        return data if isinstance(data, dict) else {}

    def warn(self, chat_id, user_id) -> int:
        data = self._warnings()
        key = f"{chat_id}:{user_id}"
        data[key] = int(data.get(key) or 0) + 1
        _write_json(self.dir / "warnings.json", data)
        return data[key]

    def set_pending(self, action: dict) -> None:
        _write_json(self.dir / "pending_mod.json",
                    {**action, "at": self._now()})

    def take_pending(self, *, max_age: float = 120) -> dict | None:
        data = _read_json(self.dir / "pending_mod.json", None)
        try:
            (self.dir / "pending_mod.json").unlink()
        except FileNotFoundError:
            pass
        if not data or self._now() - float(data.get("at", 0)) > max_age:
            return None
        return data

    def peek_pending(self):
        return _read_json(self.dir / "pending_mod.json", None)


def execute_moderation(client, cfg, action: dict) -> str:
    """Run a confirmed moderation action; honest result text."""
    chat_id, user_id, kind = (action.get("chat_id"),
                              action.get("user_id"), action.get("kind"))
    member = client.get_chat_member(chat_id, cfg.bot_id)
    if member.get("status") not in ("administrator", "creator") or not (
            member.get("can_restrict_members")
            or member.get("status") == "creator"):
        return ("⚠️ I can't do that: I'm not a group admin with "
                "restrict-members permission here.")
    if kind == "mute":
        client.restrict_chat_member(
            chat_id, user_id, can_send_messages=False,
            until_date=int(time.time()) + int(action.get("seconds") or 3600))
        return f"🔇 Muted user {user_id}."
    if kind == "unmute":
        client.restrict_chat_member(chat_id, user_id,
                                    can_send_messages=True)
        return f"🔊 Unmuted user {user_id}."
    if kind == "kick":
        client.ban_chat_member(chat_id, user_id)
        client.unban_chat_member(chat_id, user_id)
        return f"👢 Kicked user {user_id} (can rejoin)."
    return "⚠️ Unknown moderation action."


# ------------------------------------------------------------- keepawake

def keepawake_status(state_dir) -> dict:
    data = _read_json(Path(state_dir) / "keepawake.json", {})
    return data if isinstance(data, dict) else {}


def set_keepawake(state_dir, mode: str) -> dict:
    data = {"mode": mode, "at": time.time()}
    _write_json(Path(state_dir) / "keepawake.json", data)
    return data


KEEP_AWAKE_NOTE = ("Honest limit: the bot can't control VM/host "
                   "sleep from Telegram — this records your desired "
                   "mode and reports listener heartbeat; the watchdog "
                   "restarts the listener after outages.")


# ------------------------------------------------- webhook-in + console

def _synthetic_id() -> int:
    return -int(time.time() * 1000)


def webhook_record(payload: dict) -> dict:
    source = str(payload.get("source") or "webhook")[:80]
    title = str(payload.get("title") or "")[:200]
    text = str(payload.get("text") or payload.get("body") or "")[:4000]
    return {"update_id": _synthetic_id(), "kind": "webhook_in",
            "reason": "webhook_in", "source": source, "title": title,
            "text": text, "chat_id": None, "chat_type": "webhook",
            "from_id": None, "from_name": source, "is_owner": False,
            "received_at": time.time(),
            "target_label": slugify(source, fallback="webhook")}


def make_webhook_handler(store, token_env: str = "TG_WEBHOOK_TOKEN"):
    """Localhost webhook-in: POST /webhook, X-Webhook-Token header
    must match env token (never config/file). Queues, never replies."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet
            pass

        def _reply(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path.split("?")[0] != "/webhook":
                return self._reply(404, {"ok": False})
            expected = os.environ.get(token_env) or ""
            given = self.headers.get("X-Webhook-Token") or ""
            if not expected or not hmac.compare_digest(given, expected):
                return self._reply(401, {"ok": False,
                                         "error": "bad token"})
            try:
                length = min(int(self.headers.get("Content-Length") or 0),
                             65536)
                payload = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(payload, dict):
                    raise ValueError
            except Exception:
                return self._reply(400, {"ok": False,
                                         "error": "bad json"})
            record = webhook_record(payload)
            result = store.ingest(record["update_id"], record)
            return self._reply(200, {"ok": True, "queued": True,
                                     "duplicate": result["duplicate"],
                                     "update_id": record["update_id"]})

        def do_GET(self):
            return self._reply(200, {"ok": True,
                                     "service": "webhook-in"})
    return Handler


def console_stats(store, cfg) -> dict:
    summary = store.summary()
    beat = store.read_heartbeat() or {}
    stats = {"queue": summary,
             "heartbeat_age_seconds": (
                 round(time.time() - float(beat["ts"]), 1)
                 if beat.get("ts") else None),
             "contacts": store.contacts_summary(),
             "channels": len(store.list_channels()),
             "routes": RouteStore(store.dir).sessions(),
             "keepawake": keepawake_status(store.dir),
             "config": {k: getattr(cfg, k, None) for k in (
                 "rich_messages", "auto_rtl", "auto_transcribe",
                 "ambient_group_buffer", "webhook_in_enabled",
                 "web_console_enabled", "pairing_lock_enabled",
                 "bot_task_board_enabled", "mtproto_enabled",
                 "voice_engine_fa")}}
    try:
        stats["latency"] = store.latency_stats()
    except Exception:
        stats["latency"] = {}
    return stats


def make_console_handler(store, cfg):
    """Read-only localhost dashboard (GET only, no actions/secrets)."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            stats = console_stats(store, cfg)
            if self.path.split("?")[0] == "/api/stats":
                body = json.dumps(stats, ensure_ascii=False).encode()
                ctype = "application/json"
            else:
                rows = "".join(
                    f"<tr><td>{html.escape(str(k))}</td>"
                    f"<td><pre>{html.escape(json.dumps(v, ensure_ascii=False, indent=1, default=str))}</pre></td></tr>"
                    for k, v in stats.items())
                body = ("<!doctype html><title>Bridge console</title>"
                        "<h1>🐱 Bridge console (read-only, localhost)</h1>"
                        f"<table>{rows}</table>"
                        "<p>Quota-ish stats only; no actions, no secrets."
                        "</p>").encode()
                ctype = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.send_response(405)
            self.end_headers()
    return Handler


def serve_localhost(handler_cls, port: int):
    """Bind 127.0.0.1 ONLY; returns server (caller threads it)."""
    return ThreadingHTTPServer(("127.0.0.1", int(port)), handler_cls)
