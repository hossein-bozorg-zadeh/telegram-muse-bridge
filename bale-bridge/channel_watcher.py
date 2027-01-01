#!/usr/bin/env python3
"""Watch Telegram channels (MTProto, the owner's 2nd account) -> Bale private.

Channels in local.json `telegram_channel_watch`: [{username,title}].
Respects `mirror_enabled` toggle (off = advance watermark, send nothing).
First run initializes watermark to latest post (no backfill flood).
api_id/hash: env TG_MTPROTO_API_ID/HASH if set; otherwise placeholder —
verified 2026-12-31 the authorized session alone connects (whoami OK).
No credentials are stored in files.
Run with telegram-bridge/.venv-mtproto/bin/python.
"""
from __future__ import annotations
import asyncio, importlib.util, json, os, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state" / "channel_watch.json"
TG_ROOT = Path.home() / "workspace/telegram-bridge"
sys.path.insert(0, str(TG_ROOT))
os.environ.setdefault("TG_MTPROTO_API_ID", "1")
os.environ.setdefault("TG_MTPROTO_API_HASH", "0" * 32)
os.environ.setdefault("https_proxy", "http://hatch-egress-proxy:3128")
import mtproto_client as mt  # noqa: E402

def load_bale():
    p = Path.home() / "workspace/custom-connectors/custom.bale-bot/bin/bale.py"
    spec = importlib.util.spec_from_file_location("bale", p)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod.BaleClient()

def config():
    return json.loads((ROOT / "local.json").read_text())

def load_state():
    try: return json.loads(STATE.read_text())
    except Exception: return {}

def save_state(s):
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(s)); STATE.chmod(0o600)

def format_post(title, username, msg):
    text = (msg.message or "").strip()
    link = f"https://t.me/{username}/{msg.id}"
    head = f"[Telegram] {title} (@{username})"
    return f"{head}\n{text}\n{link}" if text else f"{head}\n{link}"

async def poll_once(client, bale, cfg, state):
    enabled = cfg.get("mirror_enabled", True)
    toggles = cfg.get("mirror_toggles") or {}
    owner = cfg["owner_ids"][0]
    sent = 0
    for ch in cfg.get("telegram_channel_watch", []):
        user = ch["username"]
        entity = await client.get_entity(user)
        msgs = await client.get_messages(entity, limit=20)
        if not msgs: continue
        last = state.get(user)
        if last is None:
            state[user] = msgs[0].id; continue
        new = sorted([m for m in msgs if m.id > last], key=lambda m: m.id)
        item_on = ch.get("enabled", True) and toggles.get(f"watch:{user}") is not False
        dest = ch.get("bale_chat_id") or owner  # paired Bale group, else private
        for m in new:
            if enabled and item_on:
                await forward(client, bale, dest, ch, m); sent += 1
            state[user] = m.id
    save_state(state)
    return sent

async def forward(client, bale, owner, ch, m):
    text = format_post(ch.get("title", ch["username"]), ch["username"], m)
    if config().get("mirror_encrypt_enabled"):
        sys.path.insert(0, str(ROOT))
        import mirror_crypto as _C
        label, _, body = text.partition(" ")
        text = f"{label} {_C.encrypt_text(body)}" if body else _C.encrypt_text(text)
    if m.media and getattr(m.file, "size", 0) and m.file.size <= 20*1024*1024:
        try:
            path = await client.download_media(m, file=str(ROOT/"state"/"dl"))
            if path:
                kind = "photo" if m.photo else "voice" if m.voice else \
                       "video" if m.video else "audio" if m.audio else "document"
                bale.send_media(owner, kind, path,
                                caption=text if len(text) <= 1024 else None)
                Path(path).unlink(missing_ok=True)
                if len(text) > 1024: bale.send_message(owner, text)
                return
        except Exception as e:
            text += f"\n[media not mirrored: {type(e).__name__}]"
    bale.send_message(owner, text)

async def main():
    once = "--once" in sys.argv
    client = mt.make_client(mt.load_config())
    await client.connect()
    assert await client.is_user_authorized(), "MTProto session not authorized"
    bale = load_bale()
    # Single MTProto client: also poll the owner's 2nd-account chat for
    # new t.me links -> confirmation in Bale + Telegram (link_watcher).
    import link_watcher as LW
    tg = LW.load_tg()
    while True:
        try:
            n = await poll_once(client, bale, config(), load_state())
            asked = await LW.poll_once(client, bale, tg)
            print(f"poll ok sent={n} asked={asked} {time.strftime('%H:%M:%S')}", flush=True)
        except Exception as e:
            print(f"poll error {type(e).__name__}: {e}", flush=True)
        if once: break
        await asyncio.sleep(60)
    await client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())
