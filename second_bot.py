"""Second Telegram bot support (real listener, disabled by default).

the owner 2026-12-30: add the second bot. It stays OFF until he
creates a BotFather bot and puts its token in Secure Vault, exposed
to the listener process as env TG_SECOND_BOT_TOKEN (never config/
files/logs/chat). Run: listener.py --second-bot — separate state/
queue dir (config second_bot_state_dir, default state-second/),
same owner ids/policy, own single-instance lock + heartbeat.
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from pathlib import Path


def second_bot_enabled(cfg) -> bool:
    return bool(getattr(cfg, "second_bot_enabled", False)
                or getattr(cfg, "multi_bot_enabled", False))


def second_bot_status(cfg, env: dict | None = None) -> dict:
    env = os.environ if env is None else env
    enabled = second_bot_enabled(cfg)
    token = bool(env.get("TG_SECOND_BOT_TOKEN"))
    return {
        "second_bot_enabled": enabled,
        "second_bot_username": getattr(cfg, "second_bot_username", "") or "",
        "second_token_in_env": token,
        "second_state_dir": str(second_state_dir(cfg)),
        "ready": enabled and token,
        "running": False,
        "note": "disabled until the owner creates a BotFather bot + "
                "Secure Vault token (TG_SECOND_BOT_TOKEN env) and "
                "enables second_bot_enabled; then listener.py "
                "--second-bot runs it with separate state/queue",
    }


def second_state_dir(cfg) -> Path:
    raw = getattr(cfg, "second_bot_state_dir", "") or ""
    if raw:
        return Path(raw).expanduser()
    return Path(cfg.state_dir).parent / "state-second"


def build_second_config(cfg):
    """Config clone for bot 2: separate state, second username."""
    from bridge_lib import Config
    data = dict(getattr(cfg, "_raw", {}) or {})
    data["state_dir"] = str(second_state_dir(cfg))
    if getattr(cfg, "second_bot_username", ""):
        data["bot_username"] = cfg.second_bot_username
    data["bot_id"] = None
    return Config(data, path=cfg.path)


def env_token_transport(env: dict | None = None, opener=None):
    """Bot API transport using TG_SECOND_BOT_TOKEN from env only.

    Token is read at call time, never logged/printed. Raises if
    absent so a misconfigured second listener fails loudly.
    """
    env = os.environ if env is None else env

    def transport(method, payload, files=None):
        token = (env.get("TG_SECOND_BOT_TOKEN") or "").strip()
        if not token:
            raise RuntimeError(
                "TG_SECOND_BOT_TOKEN not set (Secure Vault env); "
                "second bot cannot start")
        if files:
            raise RuntimeError("second-bot file upload not wired in "
                               "env transport scaffold")
        url = ("https://api.telegram.org/bot"
               + urllib.parse.quote(token, safe=":") + "/" + method)
        body = json.dumps(payload or {}).encode()
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/json"})
        open_fn = opener or urllib.request.urlopen
        with open_fn(req, timeout=60) as resp:
            data = json.loads(resp.read().decode())
        if not data.get("ok"):
            raise RuntimeError(
                f"Telegram API error: {data.get('description')}")
        return data.get("result")

    return transport
