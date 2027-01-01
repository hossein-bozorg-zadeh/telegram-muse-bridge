"""Mini App approvals scaffold (read-only by default, opt-in).

the owner 2026-12-30: add the mini app. Static page in miniapp/
(index.html) + menu-button toggle. NOT hosted/deployed: Telegram
Mini Apps need public HTTPS hosting + BotFather /setmenubutton
(or setChatMenuButton with the hosted URL) — the owner's steps in
README. Approvals display is READ-ONLY; decide taps only queue an
owner-private miniapp_decision record when miniapp_decide_enabled
is explicitly on, and even then NEVER bypass Muse app approvals:
the agent must still get normal approval in the app.
"""

from __future__ import annotations

import json
import os


def miniapp_status(cfg, env: dict | None = None) -> dict:
    env = os.environ if env is None else env
    url = getattr(cfg, "miniapp_url", "") or env.get("TG_MINIAPP_URL", "")
    return {
        "miniapp_enabled": bool(getattr(cfg, "miniapp_enabled", False)),
        "miniapp_url_set": bool(url),
        "miniapp_url_https": url.startswith("https://"),
        "miniapp_decide_enabled": bool(
            getattr(cfg, "miniapp_decide_enabled", False)),
        "hosted": False,
        "note": "scaffold only: host miniapp/ on public HTTPS, set "
                "miniapp_url + miniapp_enabled, BotFather menu button; "
                "decisions never bypass app approvals",
    }


def parse_web_app_data(record: dict, cfg):
    """Owner-private web_app_data -> decision record or refusal.

    Returns (record_or_None, notice). Decide disabled (default):
    refusal notice, nothing queued. Enabled: queue miniapp_decision
    for the agent, which still needs normal app approval to act.
    """
    raw = record.get("web_app_data") or ""
    try:
        data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except Exception:
        return None, "Mini App data unreadable."
    if data.get("action") != "miniapp_decide" \
            or data.get("decision") not in ("approve", "deny") \
            or not data.get("id"):
        return None, "Unknown Mini App action."
    if not getattr(cfg, "miniapp_decide_enabled", False):
        return None, ("Mini App decisions are read-only here — "
                      "approve/deny in the Muse app 🐱")
    return {
        "kind": "miniapp_decision", "reason": "owner_private",
        "miniapp_decision": {"id": str(data["id"])[:100],
                             "decision": data["decision"]},
        "text": (f"[miniapp] {data['decision']} approval "
                 f"{str(data['id'])[:100]} — still requires normal "
                 f"app approval before acting"),
    }, None


def menu_button_payload(cfg, env: dict | None = None) -> dict:
    """setChatMenuButton payload, or honest error dict."""
    env = os.environ if env is None else env
    url = getattr(cfg, "miniapp_url", "") or env.get("TG_MINIAPP_URL", "")
    if not getattr(cfg, "miniapp_enabled", False):
        return {"ok": False, "error": "miniapp_enabled is off"}
    if not url.startswith("https://"):
        return {"ok": False, "error": "miniapp_url must be public https:// "
                "(host miniapp/ first; no hosting deployed)"}
    return {"ok": True, "menu_button": {
        "type": "web_app", "text": "Approvals",
        "web_app": {"url": url}}}
