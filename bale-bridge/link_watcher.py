#!/usr/bin/env python3
"""Watch the owner's chat with his 2nd account (MTProto your_second_account) for
t.me channel/group links he sends. New link -> unpaired/pending list +
confirmation buttons in Bale private AND Telegram private; confirm on
either side mirrors it (see pending_links.decide, wired into both
listeners' callbacks). Watermark+dedupe; first run sets watermark to
latest message (no backfill). Placeholder api_id/hash + authorized
session (verified); no credentials in files.
Run with telegram-bridge/.venv-mtproto/bin/python.
"""
from __future__ import annotations
import asyncio, importlib.util, os, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
TG_ROOT = Path.home() / "workspace/telegram-bridge"
sys.path.insert(0, str(TG_ROOT))
os.environ.setdefault("TG_MTPROTO_API_ID", "1")
os.environ.setdefault("TG_MTPROTO_API_HASH", "0" * 32)
os.environ.setdefault("https_proxy", "http://hatch-egress-proxy:3128")
import mtproto_client as mt  # noqa: E402
import pending_links as P  # noqa: E402

PRIMARY = "your_username"  # the owner's primary account
BALE_OWNER = 333333333
TG_OWNER = 111111111

def _load_client(rel, cls):
    p = Path.home() / rel
    spec = importlib.util.spec_from_file_location(p.stem + "_lw", p)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return getattr(mod, cls)()

def load_bale():
    return _load_client(
        "workspace/custom-connectors/custom.bale-bot/bin/bale.py", "BaleClient")

def load_tg():
    return _load_client(
        "workspace/custom-connectors/custom.telegram-bot/bin/tg.py",
        "TelegramClient")

async def resolve(client, username):
    """-> (title, kind, tg_id) or (username,'channel',None) if unresolvable."""
    try:
        e = await client.get_entity(username)
        title = getattr(e, "title", None) or username
        kind = "group" if getattr(e, "megagroup", False) or \
            getattr(e, "gigagroup", False) else "channel"
        tg_id = getattr(e, "id", None)
        if tg_id and not str(tg_id).startswith("-100"):
            tg_id = int(f"-100{tg_id}")
        return title, kind, tg_id
    except Exception:
        return username, "channel", None

def ask_confirmation(bale, tg, pid, record):
    text, markup = P.confirm_text(record), P.confirm_markup(pid)
    bale_id = tg_id = None
    try:
        r = bale.send_message(BALE_OWNER, text, reply_markup=markup)
        bale_id = (r[0] if isinstance(r, list) else r).get("message_id")
    except Exception as e:
        print(f"bale ask failed {type(e).__name__}", flush=True)
    try:
        r = tg.send_message(TG_OWNER, text,
                            buttons=markup["inline_keyboard"], rich=False)
        tg_id = (r[0] if isinstance(r, list) else r).get("message_id")
    except Exception as e:
        print(f"tg ask failed {type(e).__name__}", flush=True)
    P.set_message_ids(pid, bale_id, tg_id)

async def poll_once(client, bale, tg):
    state = P.load_state()
    msgs = await client.get_messages(PRIMARY, limit=20)
    if not msgs:
        return 0
    watermark = state.get("watermark")
    if watermark is None:
        state["watermark"] = msgs[0].id; P.save_state(state)
        print(f"watermark init {msgs[0].id}", flush=True)
        return 0
    asked = 0
    for m in sorted([x for x in msgs if x.id > watermark],
                    key=lambda x: x.id):
        # Only the owner's own messages (either of his accounts in this chat).
        if m.sender_id in (111111111, 222222222):
            for username in P.extract_usernames(m.message or ""):
                if P.already_known(username):
                    continue
                title, kind, tg_id = await resolve(client, username)
                pid = P.add_pending(username, title, kind, tg_id)
                record = P.load_state()["pending"][pid]
                ask_confirmation(bale, tg, pid, record)
                asked += 1
                print(f"asked @{username}", flush=True)
        state = P.load_state(); state["watermark"] = m.id; P.save_state(state)
    return asked

async def main():
    once = "--once" in sys.argv
    client = mt.make_client(mt.load_config())
    await client.connect()
    assert await client.is_user_authorized(), "MTProto session not authorized"
    bale, tg = load_bale(), load_tg()
    while True:
        try:
            n = await poll_once(client, bale, tg)
            print(f"poll ok asked={n} {time.strftime('%H:%M:%S')}", flush=True)
        except Exception as e:
            print(f"poll error {type(e).__name__}: {e}", flush=True)
        if once:
            break
        await asyncio.sleep(60)
    await client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())
