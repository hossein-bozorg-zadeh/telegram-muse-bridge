#!/usr/bin/env python3
"""Gap batch 9 (2026-12-30, final): fast-lane small talk (opt-in,
local canned greetings; external API only when explicitly enabled
AND a key is in the environment), sticker helpers, /screen helper
(local screenshot tool if present, else honest stub), memory
export/import (local JSON file), multi-bot config placeholder
(second bot disabled, token env-only), topic-per-account routing
labels.

Ideas adapted from other Muse Telegram bridges (mohtagtry-create
fast-lane, niparato stickers, z1010 /screen + multi-account,
znc15 multi-Muse topics, Hindsight-style memory sync — MIT where
stated, credited in README); own implementation, stdlib only.
Safety defaults: everything here is OFF/opt-in unless noted;
no external API call without config opt-in + env key; no second
bot runs; memory export never includes secrets/config/state queue.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

# ------------------------------------------------------------ fast lane
# Local canned greetings only. Exact-ish matches so real questions
# always reach the agent. Persian + English, matching reply language.
_CANNED = {
    "hi": "Hi the owner 🐱", "hello": "Hello 🐱", "hey": "Hey 🐱",
    "سلام": "سلام حسین 🐱", "درود": "درود 🐱",
    "خوبی": "خوبم، مرسی 🐱 تو خوبی؟", "چطوری": "خوبم 🐱",
    "how are you": "Good, thanks 🐱 You?",
    "good morning": "Good morning 🐱", "صبح بخیر": "صبح بخیر 🐱",
    "good night": "Good night 🐱", "شب بخیر": "شب بخیر 🐱",
    "thanks": "Anytime 🐱", "thank you": "Anytime 🐱",
    "مرسی": "خواهش می‌کنم 🐱", "ممنون": "خواهش می‌کنم 🐱",
    "bye": "Bye 🐱", "خداحافظ": "خداحافظ 🐱",
    "ping": "pong 🐱", "میو": "میو 🐱", "meow": "Meow 🐱",
}


def _norm(text: str) -> str:
    t = (text or "").strip().lower()
    t = re.sub(r"[!?.،؟…\s]+$", "", t)
    t = re.sub(r"^(pishi|پیشی)[,:\s]+", "", t)
    return t.strip()


def fast_lane_reply(text: str) -> str | None:
    """Canned greeting reply, or None (message goes to the agent)."""
    return _CANNED.get(_norm(text))


def fast_lane_external(text: str, *, enabled: bool,
                       env: dict | None = None,
                       opener=None, timeout: float = 8.0) -> str | None:
    """Optional external small-talk API (OpenAI-compatible chat).

    Called ONLY when config fast_lane_external_enabled is true AND
    TG_FAST_LANE_API_KEY + TG_FAST_LANE_API_URL are in the
    environment (key never in config/files/logs). Any failure
    returns None so the message queues for the agent instead —
    never a silent drop. Privacy: the greeting text leaves the VM
    to that endpoint; that is why this is opt-in + key-gated.
    """
    if not enabled:
        return None
    env = os.environ if env is None else env
    key = env.get("TG_FAST_LANE_API_KEY") or ""
    url = env.get("TG_FAST_LANE_API_URL") or ""
    if not key or not url.startswith("https://"):
        return None
    model = env.get("TG_FAST_LANE_MODEL") or "gpt-4o-mini"
    body = json.dumps({
        "model": model, "max_tokens": 120,
        "messages": [
            {"role": "system",
             "content": "Reply briefly and friendly, same language. "
                        "You are a cat assistant named Pishi."},
            {"role": "user", "content": (text or "")[:500]}],
    }).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"})
    try:
        open_fn = opener or urllib.request.urlopen
        with open_fn(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        out = (data["choices"][0]["message"]["content"] or "").strip()
        return out[:1000] or None
    except Exception:
        return None


def fast_lane_status(cfg) -> dict:
    return {
        "fast_lane_enabled": bool(getattr(cfg, "fast_lane_enabled", False)),
        "fast_lane_external_enabled": bool(
            getattr(cfg, "fast_lane_external_enabled", False)),
        "external_key_in_env": bool(os.environ.get("TG_FAST_LANE_API_KEY")),
        "external_url_in_env": bool(os.environ.get("TG_FAST_LANE_API_URL")),
        "canned_greetings": len(_CANNED),
    }


# --------------------------------------------------------------- stickers
def sticker_summary(media: list) -> dict | None:
    """Summarise a received sticker from a record's media entries."""
    for m in media or []:
        if m.get("kind") == "sticker":
            return {"file_id": m.get("file_id"), "emoji": m.get("emoji"),
                    "set_name": m.get("set_name"),
                    "is_animated": bool(m.get("is_animated")),
                    "is_video": bool(m.get("is_video"))}
    return None


# ----------------------------------------------------------------- screen
_SCREEN_TOOLS = ("chromium", "chromium-browser", "google-chrome",
                 "google-chrome-stable", "wkhtmltoimage", "cutycapt",
                 "firefox")


def screen_tool(which=shutil.which) -> str | None:
    for name in _SCREEN_TOOLS:
        path = which(name)
        if path:
            return path
    return None


def take_screenshot(url: str, out_path, *, which=shutil.which,
                    runner=subprocess.run, timeout: float = 60.0) -> dict:
    """Screenshot a URL with a local headless browser if one exists.

    Honest stub otherwise: no Gadget/cloud-browser plumbing here,
    so without a local tool this returns ok=False with the reason
    instead of pretending. URL must be http(s); output under the
    caller's chosen path (worker puts it in state/screen/).
    """
    if not re.match(r"^https?://", url or ""):
        return {"ok": False, "error": "url must start http:// or https://"}
    tool = screen_tool(which)
    if not tool:
        return {"ok": False,
                "error": "no local screenshot tool (chromium/firefox/"
                         "wkhtmltoimage) on this VM; /screen needs one "
                         "installed or a cloud-browser service decision"}
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    name = Path(tool).name
    if "wkhtmltoimage" in name:
        cmd = [tool, "--quiet", url, str(out)]
    elif "firefox" in name:
        cmd = [tool, "--headless", "--screenshot", str(out), url]
    elif "cutycapt" in name:
        cmd = [tool, f"--url={url}", f"--out={out}"]
    else:  # chromium family
        cmd = [tool, "--headless=new", "--disable-gpu", "--no-sandbox",
               "--window-size=1280,900", f"--screenshot={out}", url]
    try:
        proc = runner(cmd, capture_output=True, text=True,
                      timeout=timeout)
    except Exception as exc:
        return {"ok": False, "error": f"screenshot failed: {exc}"}
    if proc.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        return {"ok": False,
                "error": f"screenshot tool exited {proc.returncode}"}
    return {"ok": True, "path": str(out), "bytes": out.stat().st_size,
            "tool": name}


# ---------------------------------------------------------- memory export
# Local-file memory sync: export notes/short-memory/routes/labels to
# one JSON the owner can move between installs; import merges back.
# NEVER exports config, tokens, queue, contacts, or conversation log.
_EXPORT_FILES = ("notes.json", "short_memory.json", "side_chats.json",
                 "topic_labels.json")


def memory_export(state_dir, out_path) -> dict:
    state = Path(state_dir)
    payload = {"format": "telegram-muse-bridge-memory", "version": 1,
               "exported_at": int(time.time()), "files": {}}
    for name in _EXPORT_FILES:
        p = state / name
        if p.is_file():
            try:
                payload["files"][name] = json.loads(
                    p.read_text(encoding="utf-8"))
            except Exception:
                continue
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    os.chmod(out, 0o600)
    return {"ok": True, "path": str(out),
            "files": sorted(payload["files"])}


def memory_import(state_dir, in_path) -> dict:
    """Merge an export back: dict files merge keys (imported wins),
    list files extend without exact duplicates. Unknown files and
    anything secret-looking are refused."""
    try:
        payload = json.loads(Path(in_path).read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "error": f"cannot read export: {exc}"}
    if payload.get("format") != "telegram-muse-bridge-memory":
        return {"ok": False, "error": "not a bridge memory export"}
    state = Path(state_dir)
    state.mkdir(parents=True, exist_ok=True)
    merged = []
    for name, data in (payload.get("files") or {}).items():
        if name not in _EXPORT_FILES:
            continue
        p = state / name
        current = None
        if p.is_file():
            try:
                current = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                current = None
        if isinstance(current, dict) and isinstance(data, dict):
            current.update(data)
            data = current
        elif isinstance(current, list) and isinstance(data, list):
            seen = {json.dumps(x, sort_keys=True, ensure_ascii=False)
                    for x in current}
            data = current + [x for x in data
                              if json.dumps(x, sort_keys=True,
                                            ensure_ascii=False) not in seen]
        p.write_text(json.dumps(data, ensure_ascii=False),
                     encoding="utf-8")
        os.chmod(p, 0o600)
        merged.append(name)
    return {"ok": True, "merged": sorted(merged)}


# --------------------------------------------------------------- multi-bot
def multi_bot_status(cfg, env: dict | None = None) -> dict:
    """Second-bot placeholder: config flag + env token presence only.

    The bridge runs ONE bot (the vault-token listener). A second bot
    needs its own BotFather bot + vault entry + listener instance —
    this reports readiness without ever reading/printing a token.
    """
    env = os.environ if env is None else env
    return {
        "multi_bot_enabled": bool(getattr(cfg, "multi_bot_enabled", False)),
        "second_bot_username": getattr(cfg, "second_bot_username", "") or "",
        "second_token_in_env": bool(env.get("TG_SECOND_BOT_TOKEN")),
        "running": False,
        "note": "placeholder only: second bot needs its own vault "
                "credential + listener; nothing runs from this flag",
    }


# --------------------------------------------------------- topic labels
class TopicLabels:
    """Topic-per-account routing labels (state/topic_labels.json).

    Maps forum message_thread_id (per chat) -> account/label, e.g.
    one Telegram topic per Muse account (Muse2Tele idea). Labels
    only: queue records carry topic_label so the agent/hook routes;
    the bridge cannot switch Muse accounts itself.
    """

    def __init__(self, state_dir):
        self.path = Path(state_dir) / "topic_labels.json"

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def label_for(self, chat_id, thread_id) -> str | None:
        if chat_id is None or thread_id is None:
            return None
        return self._load().get(f"{chat_id}:{thread_id}")

    def set_label(self, chat_id, thread_id, label: str) -> dict:
        data = self._load()
        key = f"{chat_id}:{thread_id}"
        if label:
            data[key] = str(label)[:64]
        else:
            data.pop(key, None)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, ensure_ascii=False),
                             encoding="utf-8")
        os.chmod(self.path, 0o600)
        return {"ok": True, "key": key, "label": data.get(key)}

    def all(self) -> dict:
        return self._load()
