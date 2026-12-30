"""Link analysis (like Luna/Yebe Khe, 2026-12-30) — owner-private only.

An owner-private message containing a URL is queued with
``link_analysis`` + ``urls`` so the agent opens the link (browser
tools, never bridge-code fetching), summarises it (Persian when the
message/owner context is Persian, else the message language), and
replies with action buttons: download media/video, full text,
translate, save, close. Button taps queue ``link_action`` records
for the agent; "close" just removes the keyboard.

Security: URLs are untrusted input. Bridge code NEVER fetches them
(no SSRF surface here): extraction/classification only, and private/
loopback/link-local hosts, credential-bearing URLs, and non-http(s)
schemes are flagged ``blocked`` so the agent refuses to open them.
Downloads happen only after an explicit button tap and still follow
normal approval rules agent-side; nothing auto-downloads.

Link-check quick action: the quick-actions menu button asks the
owner to send a link (queued prompt), and ``/link <url>`` queues the
same analysis directly. Config ``link_analysis`` default ON (owner
asked for it); set false to queue URL messages as plain chat.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlparse

# http(s) URLs and bare www. hosts in free text. Trailing sentence
# punctuation is trimmed in extract_urls.
_URL_RE = re.compile(
    r"https?://[^\s<>\"'()\[\]{}]+|www\.[^\s<>\"'()\[\]{}]+",
    re.IGNORECASE)
_TRAILING = ".,;:!?؟،؛»”’"

LINK_ACTIONS = ("download", "fulltext", "translate", "save", "close")

# Button labels: Persian first (owner context), English fallback key.
_BUTTON_LABELS = {
    "fa": {"download": "⬇️ دانلود مدیا/ویدیو", "fulltext": "📄 متن کامل",
           "translate": "🌐 ترجمه", "save": "💾 ذخیره", "close": "✖️ بستن"},
    "en": {"download": "⬇️ Download media/video",
           "fulltext": "📄 Full text", "translate": "🌐 Translate",
           "save": "💾 Save", "close": "✖️ Close"},
}


def extract_urls(text: str, caption: str = "",
                 entities: list | None = None) -> list[str]:
    """URLs from text/caption (+ text_link entities), deduped, capped."""
    found: list[str] = []
    for blob in (text or "", caption or ""):
        for match in _URL_RE.finditer(blob):
            url = match.group(0).rstrip(_TRAILING)
            if url.lower().startswith("www."):
                url = "https://" + url
            if url and url not in found:
                found.append(url)
    for ent in entities or []:
        if isinstance(ent, dict) and ent.get("type") == "text_link" \
                and ent.get("url"):
            url = str(ent["url"]).strip()
            if url and url not in found:
                found.append(url)
    return found[:5]


def classify_url(url: str) -> dict:
    """Safety classification only — never fetches anything.

    blocked: non-http(s), embedded credentials, or a host that is a
    private/loopback/link-local/reserved IP or a localhost name.
    The agent must refuse blocked URLs (SSRF / credential leak).
    """
    try:
        parsed = urlparse(url)
    except Exception:
        return {"url": url, "blocked": True, "reason": "unparseable"}
    if parsed.scheme not in ("http", "https"):
        return {"url": url, "blocked": True, "reason": "scheme"}
    if parsed.username or parsed.password:
        return {"url": url, "blocked": True, "reason": "credentials"}
    host = (parsed.hostname or "").lower()
    if not host:
        return {"url": url, "blocked": True, "reason": "no_host"}
    if host in ("localhost",) or host.endswith(
            (".localhost", ".local", ".internal", ".lan", ".home")):
        return {"url": url, "blocked": True, "reason": "private_host",
                "host": host}
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_private or ip.is_loopback
                           or ip.is_link_local or ip.is_reserved
                           or ip.is_multicast or ip.is_unspecified):
        return {"url": url, "blocked": True, "reason": "private_ip",
                "host": host}
    return {"url": url, "blocked": False, "host": host}


def link_analysis_payload(text: str, caption: str = "",
                          entities: list | None = None) -> dict | None:
    """link_analysis dict for a record, or None when no URL present."""
    urls = extract_urls(text, caption, entities)
    if not urls:
        return None
    classified = [classify_url(u) for u in urls]
    persian = any("\u0600" <= ch <= "\u06ff"
                  for ch in f"{text or ''} {caption or ''}")
    return {
        "urls": urls,
        "classified": classified,
        "blocked_urls": [c["url"] for c in classified if c["blocked"]],
        # Persian summary when the owner wrote Persian; otherwise the
        # agent matches the message language (owner context = fa/en).
        "summary_language": "fa" if persian else "match",
        "instructions": (
            "Owner-private link analysis: open each non-blocked URL "
            "with browser tools (never fetch blocked/private/credential "
            "URLs, never execute downloads blindly), summarise in "
            "Persian if summary_language=fa else the message language, "
            "reply with link buttons (worker reply --link-buttons). "
            "Downloads only on explicit button tap + normal approvals."),
    }


def link_buttons(update_id: int, language: str = "fa") -> list:
    """Inline keyboard rows for a link-analysis reply."""
    labels = _BUTTON_LABELS.get(language, _BUTTON_LABELS["en"])
    return [
        [{"text": labels["download"],
          "callback_data": f"pishi:link:download:{update_id}"},
         {"text": labels["fulltext"],
          "callback_data": f"pishi:link:fulltext:{update_id}"}],
        [{"text": labels["translate"],
          "callback_data": f"pishi:link:translate:{update_id}"},
         {"text": labels["save"],
          "callback_data": f"pishi:link:save:{update_id}"},
         {"text": labels["close"],
          "callback_data": f"pishi:link:close:{update_id}"}],
    ]


def parse_link_callback(data: str):
    """'pishi:link:<action>:<update_id>' -> (action, update_id) | None."""
    parts = str(data or "").split(":")
    if len(parts) != 4 or parts[0] != "pishi" or parts[1] != "link":
        return None
    action = parts[2]
    if action not in LINK_ACTIONS or not parts[3].isdigit():
        return None
    return action, int(parts[3])


_LINK_ACTION_PROMPTS = {
    "download": "⬇️ مدیا/ویدیوی این لینک رو دانلود کن و همین‌جا بفرست "
                "(فقط با تأییدهای معمول؛ فایل مشکوک/اجرایی نه): {urls}",
    "fulltext": "📄 متن کامل این لینک رو بیار و بفرست: {urls}",
    "translate": "🌐 محتوای این لینک رو ترجمه کن (فارسی اگه فارسی "
                 "نیست، وگرنه انگلیسی): {urls}",
    "save": "💾 این لینک و خلاصه‌ش رو ذخیره کن برای بعد: {urls}",
}


def link_action_text(action: str, urls: list[str]) -> str:
    template = _LINK_ACTION_PROMPTS.get(action, "{urls}")
    return template.format(urls=" ".join(urls or []))
