"""Multi-platform adapters scaffold (Discord/WhatsApp/Slack), opt-in.

the owner 2026-12-30: "Dont need the multi platform but add it" — so
adapters exist, all DISABLED by default, no login, no credentials
collected. Tokens only via env/Secure Vault placeholders:
  Discord:  TG_DISCORD_TOKEN
  WhatsApp: TG_WHATSAPP_TOKEN + TG_WHATSAPP_PHONE_ID (Meta Cloud API)
  Slack:    TG_SLACK_BOT_TOKEN + TG_SLACK_APP_TOKEN (Socket Mode)

Inbound payloads normalise to queue records kind=platform_message,
reason=platform_<name>. Platform senders never get owner authority
unless their platform id is listed in config platform_owner_ids,
and even then sensitive actions keep normal app approvals.
Outbound send refuses while disabled/tokenless; live sending needs
each platform's SDK/gateway wired by the owner's setup (see README).
"""

from __future__ import annotations

import os
import time

PLATFORMS = {
    "discord": {"env": ("TG_DISCORD_TOKEN",),
                "setup": "discord.com/developers -> New Application -> "
                         "Bot -> token to Secure Vault as TG_DISCORD_TOKEN; "
                         "enable Message Content intent; invite bot to server"},
    "whatsapp": {"env": ("TG_WHATSAPP_TOKEN", "TG_WHATSAPP_PHONE_ID"),
                 "setup": "developers.facebook.com -> WhatsApp app -> "
                          "permanent token + phone-number-id to Secure Vault "
                          "(TG_WHATSAPP_TOKEN/TG_WHATSAPP_PHONE_ID); "
                          "webhook needs public HTTPS"},
    "slack": {"env": ("TG_SLACK_BOT_TOKEN", "TG_SLACK_APP_TOKEN"),
              "setup": "api.slack.com/apps -> create app -> Socket Mode "
                       "app token + bot token to Secure Vault "
                       "(TG_SLACK_APP_TOKEN/TG_SLACK_BOT_TOKEN); "
                       "subscribe message events"},
}


def platform_status(cfg, env: dict | None = None) -> dict:
    env = os.environ if env is None else env
    out = {}
    for name, spec in PLATFORMS.items():
        enabled = bool(getattr(cfg, f"{name}_enabled", False))
        present = {k: bool(env.get(k)) for k in spec["env"]}
        out[name] = {
            "enabled": enabled,
            "token_env_present": present,
            "ready": enabled and all(present.values()),
            "running": False,
            "setup": spec["setup"],
        }
    return {"platforms": out,
            "note": "scaffold: disabled by default, no login; live "
                    "gateway/SDK wiring needs the owner's platform setup"}


def _record(platform, msg_id, chat_id, from_id, from_name, text, cfg):
    owners = (getattr(cfg, "platform_owner_ids", {}) or {}).get(platform, [])
    return {
        "update_id": None, "received_at": time.time(),
        "kind": "platform_message", "reason": f"platform_{platform}",
        "platform": platform, "platform_message_id": str(msg_id or ""),
        "chat_id": str(chat_id or ""), "chat_type": "platform",
        "from_id": str(from_id or ""), "from_name": from_name,
        "from_is_bot": False, "text": text or "", "caption": "",
        "media": [], "needs_download": False,
        "needs_transcription": False,
        "is_owner": str(from_id) in [str(x) for x in owners],
    }


def normalize_platform_payload(platform: str, payload: dict, cfg):
    """Platform webhook/gateway payload -> queue record (or None)."""
    if platform not in PLATFORMS or not isinstance(payload, dict):
        return None
    if platform == "discord":
        author = payload.get("author") or {}
        if author.get("bot"):
            return None
        return _record(platform, payload.get("id"),
                       payload.get("channel_id"), author.get("id"),
                       author.get("username"), payload.get("content"), cfg)
    if platform == "slack":
        event = payload.get("event") or payload
        if event.get("bot_id") or event.get("subtype"):
            return None
        return _record(platform, event.get("ts"), event.get("channel"),
                       event.get("user"), event.get("user"),
                       event.get("text"), cfg)
    # whatsapp Cloud API webhook shape
    try:
        value = payload["entry"][0]["changes"][0]["value"]
        msg = value["messages"][0]
        contact = (value.get("contacts") or [{}])[0]
        name = ((contact.get("profile") or {}).get("name"))
        text = ((msg.get("text") or {}).get("body"))
        return _record(platform, msg.get("id"), msg.get("from"),
                       msg.get("from"), name, text, cfg)
    except Exception:
        return None


class PlatformAdapter:
    """Generic adapter: status + inbound normalize + guarded send."""

    def __init__(self, platform: str, cfg, env: dict | None = None):
        if platform not in PLATFORMS:
            raise ValueError(f"unknown platform {platform!r}")
        self.platform, self.cfg = platform, cfg
        self.env = os.environ if env is None else env

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.cfg, f"{self.platform}_enabled", False))

    def send_message(self, chat_id, text) -> dict:
        if not self.enabled:
            return {"ok": False, "error": f"{self.platform} disabled "
                    f"(config {self.platform}_enabled)"}
        missing = [k for k in PLATFORMS[self.platform]["env"]
                   if not self.env.get(k)]
        if missing:
            return {"ok": False, "error": "missing env/vault token(s): "
                    + ", ".join(missing)}
        return {"ok": False, "error": f"{self.platform} live send not "
                "wired yet: needs platform SDK/gateway setup by owner "
                "(see README multi-platform section)"}
