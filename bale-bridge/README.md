# Bale bridge
Owner-only initially. the owner sends /start to ble.ir/the ownersmusebot, hook reports sender, confirm identity, set owner_ids in local.json (0600).
Listener: bale-bridge-listener.service, long polling, durable queue state/queue.jsonl, heartbeat state/heartbeat.json.
Worker: status / claim / reply / handled.
Hook: bale-bridge-queue (5s, local files).
Reference ideas adapted (not installed): loop prevention, sender attribution, /link pairing reserved.
No GitHub sync yet.

## Bale <-> Telegram mirror (2026-12-31)
mirror.py, hooked into both listeners (TG: live only, not second bot/tests).
- Private: the owner's own Bale messages -> Telegram private "[Bale] ...",
  Telegram -> Bale "[Telegram] ...". Commands not mirrored. Pishi replies
  stay in originating platform. Bot/prefixed messages never re-mirror; dedupe
  state/mirror_seen.jsonl.
- Reply mirroring (2027-01-01): replying in Bale to a mirrored TG message
  sends to TG as a reply to the original (and vice versa), resolved via
  state/mirror_map.jsonl both ways (copy->original, original->copy);
  unmapped replies carry a ↩️ quote. Text + media.
- Groups/channels: pairs in local.json group_pairs/channel_pairs
  [{"bale": id, "telegram": id, "label": "..."}], sender attribution.
  Empty initially. Unpaired group/channel = candidate recorded once in
  state/mirror_candidates.jsonl + notice to the owner private on that platform;
  no mirroring until paired+approved. TG channels پیشولی -1001690672673 and
  وسایل کمپینگی -1003912102874 NOT mirrored until a Bale channel is paired.
- Add a pair: add bot as admin/member to both sides, send a message/post so
  candidate ids appear, then edit local.json pairs (0600) — listeners reload
  config each batch (Bale) / mirror reads config per message (TG), no restart
  needed for pairing.
- Media best-effort photo/document/voice/audio/video <=20MB download+resend,
  else "[media not mirrored]" note. Bale group queue: agent only if addressed
  (@YourBaleBot / Pishi / پیشی / reply); channel posts never queue.

## All GitHub Bale-bot features (2026-12-31, own code, refs not installed)
features.py + mirror.py extensions. Done: /link code linking (10min, 1 TG<->1 Bale,
hashed codes state/link_codes.json, links state/account_links.json 0600),
/status /unlink /help instant private both platforms (TG /link+/unlink owner),
commands menu set on Bale (setMyCommands verified True), rate limiter
(burst2, 2/s, 120/min per chat), media photo/document/voice/audio/video/
animation/sticker/video_note (sticker/video_note as document), poll/location/
venue/contact/dice forwarding, edit sync (edited_message/channel_post both
listeners -> edit mirrored copy via state/mirror_map.jsonl), reaction sync
best-effort, delete sync function (Bot APIs give no delete update -> only
callable/agent-triggered), >20MB: chunk plan (<=10 parts) + note, Arvan S3
config arvan_s3.enabled=false scaffold.
Scaffolds OFF: Bale Business API (needs business account), webhook (needs
public HTTPS; long polling active).
MTProto prepared/disabled: telegram-bridge/mtproto_client.py. Connect needs
the owner: api_id/api_hash from my.telegram.org via Secure Vault entry (never
chat/files), set mtproto_enabled, install Telethon, he enters phone+code+2FA
himself. Session = full account access, ban risk.
Live-unverified: Bale edit/reaction/poll/location shapes, structured dest ids
(edit sync unmapped for poll/location), chunk reassembly is note-only until
large-file download path exists (Bot API download cap 20MB; MTProto would lift).

## Mirror menu (2026-12-31)
Bale owner-private `/mirror` -> inline buttons Start/Stop mirror (persisted
`mirror_enabled` in local.json, mirror.py skips everything when off), List
pairs, How to add, Refresh. Commands (Bale + Telegram owner-private):
`/mirror list`, `/mirror on|off`, `/mirror add group|channel <bale_id>
<telegram_id> [name]`, `/mirror remove group|channel <id>`. Candidate
notices now include the exact add command. Callback data mirror:on/off/list/
help/menu, owner-private only.

## Private + contacts only (2026-12-31, core; mirror is main job)
contacts.py + listener policy, like Telegram: owner 333333333 full private
(queued for agent, mirrored); approved contacts forwarded to owner in Bale
(header + forwardMessage, copy fallback), never queued/answered/obeyed,
owner reply to forwarded message relays back ("حسین: "/"the owner: " + 📨
confirmation); strangers get approval-pending notice in their language
(Telegram CONTACT_TEXTS reused, script+language_code), first message queued
kind=contact_request status=pending (wakes main chat), later pending
accumulate silently status=contact_pending, declined = 30-day silent
cooldown. Owner-private instant: /approve /decline /revoke /contacts
(approve forwards accumulated pending + notifies contact; decline notifies).
State state/contacts.json + state/relay.json (0600). Groups: agent only if
allowlisted (group_pairs bale side or group_ids) AND addressed
(@YourBaleBot/Pishi/پیشی/reply, URLs stripped); mirror/candidate
unaffected. Channels: discovery/mirror only, never queued. Callbacks
owner-private only. Bridge commands (/mirror /link /status...) owner-only
in private now. Tests tests/test_contacts.py; 21/21 total.
Live-unverified: real stranger/contact flow, Bale forwardMessage shape.

## Group/channel greeting + per-mirror toggle (2026-12-31)
When the bot is added to a Bale group/channel (my_chat_member /
new_chat_members) or sees its first message there, it sends a one-time
Persian greeting in that chat with the chat name + Bale ID and the
`/mirror add group|channel <bale_id> <telegram_id>` instruction, records
an unpaired candidate, and notifies the owner in Bale private. Once per
chat (`state/greeted_chats.jsonl`), no spam; a failed send is not marked
greeted and retries on next entry/message.
The greeting carries an owner-only inline button to enable/disable that
specific mirror pair (persisted as pair `enabled` + `mirror_toggles` in
local.json); mirror.decide and the Telegram channel watcher respect the
per-item toggle in addition to the global mirror switch. Channel-watch
items toggle via `mirror_watch:on|off:<username>` callback /
`enabled` in `telegram_channel_watch`.

## Unpaired picker in greeting (2026-12-31)
If the new Bale group/channel is not paired yet, the greeting lists the
unpaired Telegram items (channel-watch example_channel/example_channel2/example_group +
Telegram candidates) as owner-only 🔗 buttons. Tapping one pairs it with
that Bale chat and confirms in place: watch channels get `bale_chat_id`
in local.json and the watcher then forwards their posts to that Bale
group instead of the owner's private; Telegram group/channel candidates
become a normal bidirectional pair (both pair lists if kinds differ).
Already-paired items are refused/moved with a note. `/mirror unpaired`
(owner private, also 🔗 Unpaired button in /mirror menu) lists unpaired
watch + Telegram candidates + Bale candidates. Tests
tests/test_unpaired.py; 29/29 total.

## Auto link confirmation (2027-01-01)
Links the owner sends to his 2nd account chat are polled (60s, same MTProto
client as channel watcher — no second session) by link_watcher.py.
New t.me channel/group -> pending list + confirmation buttons in Bale
private and Telegram private; confirm on either adds to
telegram_channel_watch (Bale private until paired via group picker),
decline removes. First decision wins, other side edited.

## Mirror encryption (2027-01-01, default OFF)
mirror_crypto.py, stdlib only (no AES lib on VM): HMAC-SHA256 counter-mode
keystream + encrypt-then-MAC tag. Key generated server-side, 32 bytes in
state/mirror_key (0600), never shown in chat/logs. Toggle owner-only:
`/mirror encrypt on|off` or 🔐 button in /mirror menu. When ON, mirrored
text/captions + channel-watch posts cross as `[Telegram] 🔐 ENC1:...`
(media files themselves are not encrypted; structured poll/location/etc.
fall back to encrypted text). Read: in Bale private (owner only) reply to
the encrypted message with `/decrypt`, or `/decrypt <ENC1:...>`.
⚠️ If state/mirror_key is lost, encrypted messages are unreadable forever.
Tests tests/test_encrypt.py; 44/44 total.

## Files both ways + /files (2027-01-01)
Owner-private media crosses Telegram<->Bale automatically (mirror) and is
kept in `state/downloads/` indexed in `state/downloads.jsonl`
(path/name/size/source/url/status). `/download <url>` (both privates) and a
bare file link sent to the Bale bot download server-side (500MB cap, >15MB
chunked to Bale) and are indexed pending->done/failed. `/files` in Bale or
Telegram private lists the latest 15 with ⬇️ buttons (`files:get:<id>`,
owner-only) re-sending to the requesting platform (Bale chunked if large;
Telegram >49MB points to Bale).
