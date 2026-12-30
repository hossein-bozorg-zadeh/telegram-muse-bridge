#!/usr/bin/env python3
"""Owner-private instant commands (gap batch 5, 2026-12-30).

Adapted ideas from other Muse Telegram bridges (mohtagtry-create,
SPARKY-CR, z1010 — MIT, credited in README); own implementation.
Everything here is local-file only: no network, no secrets, no
approving anything. /approvals is a READ-ONLY mirror: it lists
pending items from a local file if one exists and never approves,
denies, or pays — Muse app approvals stay in the app.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

BRIDGE_VERSION = "1.6.0"
OWNER_COMMANDS = ("/today", "/goals", "/search", "/lock", "/unlock",
                  "/quiz", "/note", "/version", "/ping", "/language",
                  "/approvals", "/confirm", "/cancel-preview",
                  "/chats", "/sessions", "/new", "/main",
                  "/summarize", "/summary", "/pair",
                  "/keepawake", "/sleep", "/awake",
                  "/console", "/webhook")

TEXTS = {
    "en": {
        "pong": "🏓 Pong! Bridge {version}, heartbeat {age}s old, "
                "queue pending {pending}.",
        "version": "🐱 Telegram bridge v{version} (owner commands, "
                   "rich messages, delete-all, MTProto optional).",
        "locked": "🔒 Write lock ON: bot writes (replies, posts, "
                  "notes) pause until /unlock. Reads still work.",
        "unlocked": "🔓 Write lock OFF. Writes resume.",
        "is_locked": "🔒 Locked — writes paused. /unlock to resume.",
        "lang": "🌐 Language: {lang} (en/fa). System text follows "
                "this where supported; chat replies still match "
                "your message language.",
        "lang_bad": "Usage: /language en|fa",
        "note_saved": "📝 Note saved ({count} total). /note list",
        "note_empty": "No notes yet. /note <text> to add one.",
        "note_usage": "Usage: /note <text> · /note list · "
                      "/note clear (preview-confirm)",
        "search_usage": "Usage: /search <words>",
        "search_none": "🔎 No local matches for “{q}”.",
        "goals_none": "🎯 No goals found locally (goals_dir empty "
                      "or missing).",
        "today_head": "📅 Today — {date} ({tz})",
        "approvals_head": "🛡️ Pending approvals (read-only mirror)",
        "approvals_none": "No pending approvals recorded locally. "
                          "Approvals always happen in the Muse app, "
                          "never here.",
        "approvals_foot": "Read-only: approve/deny in the Muse app "
                          "only. This bot never approves or pays.",
        "preview": "👀 Preview — nothing sent yet:\n\n{body}\n\n"
                   "/confirm to do it · /cancel-preview to drop it",
        "preview_none": "Nothing waiting for confirmation.",
        "preview_dropped": "🗑️ Preview dropped, nothing done.",
        "quiz_q": "🐱 Quick quiz: which is correct?",
        "write_blocked": "🔒 Write lock is on — that write is "
                         "paused. /unlock first.",
    },
    "fa": {
        "pong": "🏓 پونگ! نسخه {version}، ضربان {age} ثانیه پیش، "
                "صف {pending}.",
        "version": "🐱 پل تلگرام نسخه {version}.",
        "locked": "🔒 قفل نوشتن روشن شد: ارسال‌ها تا /unlock متوقفن.",
        "unlocked": "🔓 قفل نوشتن خاموش شد.",
        "is_locked": "🔒 قفله — ارسال‌ها متوقفن. /unlock",
        "lang": "🌐 زبان: {lang} (en/fa).",
        "lang_bad": "استفاده: /language en|fa",
        "note_saved": "📝 یادداشت ذخیره شد ({count}). /note list",
        "note_empty": "یادداشتی نیست. /note <متن>",
        "note_usage": "استفاده: /note <متن> · /note list · /note clear",
        "search_usage": "استفاده: /search <کلمه‌ها>",
        "search_none": "🔎 چیزی برای «{q}» پیدا نشد.",
        "goals_none": "🎯 هدفی به‌صورت محلی پیدا نشد.",
        "today_head": "📅 امروز — {date} ({tz})",
        "approvals_head": "🛡️ تأییدهای در انتظار (فقط خواندنی)",
        "approvals_none": "تأیید در انتظاری محلی ثبت نشده. تأییدها "
                          "همیشه توی اپ Muse انجام می‌شن، نه اینجا.",
        "approvals_foot": "فقط خواندنی: تأیید/رد فقط توی اپ Muse. "
                          "این ربات هیچ‌وقت تأیید یا پرداخت نمی‌کنه.",
        "preview": "👀 پیش‌نمایش — هنوز چیزی ارسال نشده:\n\n{body}\n\n"
                   "/confirm برای انجام · /cancel-preview برای لغو",
        "preview_none": "چیزی منتظر تأیید نیست.",
        "preview_dropped": "🗑️ پیش‌نمایش حذف شد.",
        "quiz_q": "🐱 کوئیز سریع: کدوم درسته؟",
        "write_blocked": "🔒 قفل نوشتن روشنه — اول /unlock کن.",
    },
}


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


class OwnerCommands:
    """Stateful local helpers; listener owns sending."""

    def __init__(self, state_dir, cfg=None, *, home=None, now=None):
        self.dir = Path(state_dir)
        self.cfg = cfg
        self.home = Path(home or Path.home())
        self._now = now or time.time

    # -- language / lock -------------------------------------------------
    def language(self) -> str:
        lang = _read_json(self.dir / "language.json", {}).get("language")
        if lang in TEXTS:
            return lang
        cfg_lang = getattr(self.cfg, "language", "en")
        return cfg_lang if cfg_lang in TEXTS else "en"

    def set_language(self, lang: str) -> bool:
        if lang not in TEXTS:
            return False
        _write_json(self.dir / "language.json", {"language": lang})
        return True

    def t(self, key: str, **kw) -> str:
        return TEXTS[self.language()][key].format(**kw)

    def write_locked(self) -> bool:
        return bool(_read_json(self.dir / "write_lock.json", {})
                    .get("locked"))

    def set_write_lock(self, locked: bool) -> None:
        _write_json(self.dir / "write_lock.json",
                    {"locked": bool(locked), "at": self._now()})

    # -- notes ------------------------------------------------------------
    def _notes_path(self):
        return self.dir / "notes.jsonl"

    def notes(self) -> list[dict]:
        out = []
        try:
            for line in self._notes_path().read_text(
                    encoding="utf-8").splitlines():
                if line.strip():
                    out.append(json.loads(line))
        except Exception:
            pass
        return out

    def add_note(self, text: str) -> int:
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self._notes_path(), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"text": text[:2000],
                                 "at": self._now()},
                                ensure_ascii=False) + "\n")
        os.chmod(self._notes_path(), 0o600)
        return len(self.notes())

    def clear_notes(self) -> int:
        count = len(self.notes())
        try:
            self._notes_path().unlink()
        except FileNotFoundError:
            pass
        return count

    # -- preview-confirm writes -------------------------------------------
    def set_preview(self, action: dict) -> None:
        _write_json(self.dir / "pending_preview.json",
                    {**action, "at": self._now()})

    def take_preview(self, max_age: float = 600) -> dict | None:
        data = _read_json(self.dir / "pending_preview.json", None)
        try:
            (self.dir / "pending_preview.json").unlink()
        except FileNotFoundError:
            pass
        if not data or self._now() - float(data.get("at", 0)) > max_age:
            return None
        return data

    def peek_preview(self) -> dict | None:
        return _read_json(self.dir / "pending_preview.json", None)

    # -- today / goals / search / approvals --------------------------------
    def _tz(self):
        name = getattr(self.cfg, "timezone", "") or "Asia/Tehran"
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name), name
        except Exception:
            from datetime import timezone
            return timezone.utc, "UTC"

    def today_text(self, reminders=(), queue_pending=0) -> str:
        tz, tz_name = self._tz()
        now = datetime.fromtimestamp(self._now(), tz)
        lines = [self.t("today_head", date=now.strftime("%A %Y-%m-%d"),
                        tz=tz_name)]
        due = []
        for item in reminders or ():
            try:
                when = datetime.fromtimestamp(float(item["due_at"]), tz)
            except Exception:
                continue
            if when.date() == now.date():
                due.append(f"⏰ {when:%H:%M} {item.get('text', '')[:120]}")
        lines += due or ["⏰ No reminders due today (local list)."]
        todays_notes = [n for n in self.notes()
                        if datetime.fromtimestamp(
                            float(n.get("at", 0)), tz).date() == now.date()]
        if todays_notes:
            lines.append(f"📝 Notes today: {len(todays_notes)}")
        lines.append(f"📥 Queue pending: {queue_pending}")
        lines.append("🗓️ No calendar connected — this is local "
                     "reminders/notes only, honestly.")
        return "\n".join(lines)

    def goals_text(self) -> str:
        configured = getattr(self.cfg, "goals_dir", "") or ""
        root = (Path(configured).expanduser() if configured
                else self.home / "workspace" / "goals")
        goals = []
        try:
            for goal_md in sorted(root.glob("*/GOAL.md"))[:30]:
                title = goal_md.parent.name
                try:
                    for line in goal_md.read_text(
                            encoding="utf-8", errors="ignore").splitlines():
                        if line.startswith("# "):
                            title = line[2:].strip() or title
                            break
                except Exception:
                    pass
                goals.append(f"🎯 {title}")
        except Exception:
            pass
        return "\n".join(goals) if goals else self.t("goals_none")

    def search_text(self, query: str, *, limit: int = 8) -> str:
        q = (query or "").strip()
        if not q:
            return self.t("search_usage")
        paths = []
        for raw in (getattr(self.cfg, "search_paths", None) or []):
            paths.append(Path(raw).expanduser())
        if not paths:
            paths = [self.dir.parent / "conversation.md",
                     self.home / "MEMORY.md", self.home / "memory"]
        needle = q.lower()
        hits = []
        for base in paths:
            files = ([base] if base.is_file()
                     else sorted(base.rglob("*.md"))[:200]
                     if base.is_dir() else [])
            for path in files:
                try:
                    if path.stat().st_size > 5_000_000:
                        continue
                    for i, line in enumerate(path.read_text(
                            encoding="utf-8", errors="ignore")
                            .splitlines(), 1):
                        if needle in line.lower() and line.strip():
                            hits.append(f"• {path.name}:{i} "
                                        f"{line.strip()[:160]}")
                            if len(hits) >= limit:
                                break
                except Exception:
                    continue
                if len(hits) >= limit:
                    break
            if len(hits) >= limit:
                break
        if not hits:
            return self.t("search_none", q=q)
        return f"🔎 “{q}” (local files only):\n" + "\n".join(hits)

    def approvals_text(self) -> str:
        """Read-only mirror. Never approves/denies/pays."""
        items = _read_json(self.dir / "pending_approvals.json", [])
        if isinstance(items, dict):
            items = items.get("pending", [])
        lines = [self.t("approvals_head")]
        shown = 0
        for item in (items or [])[:20]:
            if isinstance(item, dict):
                label = str(item.get("title") or item.get("summary")
                            or item.get("id") or "approval")[:160]
            else:
                label = str(item)[:160]
            lines.append(f"• {label}")
            shown += 1
        if not shown:
            lines.append(self.t("approvals_none"))
        lines.append(self.t("approvals_foot"))
        return "\n".join(lines)

    def quiz_poll(self, topic: str = "") -> dict:
        """A tiny local quiz poll; agent quizzes stay ordinary chat."""
        if self.language() == "fa":
            return {"question": self.t("quiz_q"),
                    "options": ["آمل توی مازندرانه", "آمل توی گیلانه",
                                "آمل پایتخته"],
                    "correct_option_id": 0,
                    "explanation": "آمل توی مازندرانه 🐱"}
        return {"question": self.t("quiz_q"),
                "options": ["Amol is in Mazandaran",
                            "Amol is in Gilan", "Amol is the capital"],
                "correct_option_id": 0,
                "explanation": "Amol is in Mazandaran 🐱"}
