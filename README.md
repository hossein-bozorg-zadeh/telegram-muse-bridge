# Muse Telegram Bridge (our own build)

A from-scratch, stdlib-only Python bridge that lets Hossein talk to his Muse
through his own Telegram bot. Community repos were used only as architectural
reference; no third-party code was copied or run. Ideas adapted 2026-12-27
from `bni016/telegram-muse-bridge` (MIT) and an uploaded
`telegram-bot-bridge-skill`, reimplemented in our own code (see
`~/workspace/custom-skills/telegram_bot_bridge/SKILL.md`).

**Status: live for private chat (2026-12-27).** Bot @HosseinsMusetgbot verified,
owners paired (two Hossein accounts in `owner_ids`; primary/first is the approved-contact forwarding target), systemd listener installed and restart-tested, wake hook
`telegram-bridge-queue` enabled (5s poll, stale-heartbeat threshold 75s).
Group privacy mode is disabled (per Hossein's spec) so the bot can see
addressed group messages; no group is allowlisted yet. Approved-contact
flow live (2026-12-27): strangers request approval once, approved
contacts' messages are forwarded to Hossein. Bot name is **Pishi**; profile description/bio are bilingual
(English + Persian), command menu English only,
private/approved-contacts-only. The /start greetings (owner, stranger,
approved) are bilingual with no command list; all other bot system
notices (contact request/reminder/approved/declined, /help and
instant-command replies, inline results) are English only;
ordinary conversation replies still match the message language. Media/voice/group live tests
still pending.

Live-verified fixes: the surrogate must be sent as `hsurr:` not `hsurr%3A`
(Telegram 404s otherwise), and the systemd unit needs the unauthenticated
egress proxy alias `http://hatch-egress-proxy:3128` plus
`SSL_CERT_FILE=/run/hatch/egress-tls/ca-bundle.pem` (no credentials).

## Components

- `~/workspace/custom-connectors/custom.telegram-bot/bin/tg.py` — Bot API CLI
  and client library: `get-me`, `send-message` (auto-chunks >4096 chars,
  `--buttons` inline keyboard), `send-chat-action`, `set-reaction`,
  `get-updates`, `get-chat`, `get-file`, `download-file`, `send-document`,
  `send-photo`, `send-voice` (attachment guard: under `~/workspace` only,
  config/state/secret-looking files blocked, 50 MB cap),
  `answer-callback-query`, `forward-message`, `set-description`/`get-description`,
  `set-short-description`/`get-short-description` (stdin text).
- `listener.py` — resident long-poll daemon (getUpdates timeout 50s,
  `allowed_updates=["message", "callback_query", "channel_post", "inline_query"]`), single-instance lock,
  heartbeat file written by a dedicated thread every 15s, 👀 reaction on
  receipt, typing indicator renewed every 4s until the update is
  handled/failed/cancelled or a 600s budget expires. Owner-private
  `/start`, `/help`, `/status`, `/cancel`, `/contacts`, `/approve`, `/decline`,
  `/revoke`, `/channels`, `/post`, `/delete` are answered instantly by the listener
  without queueing or waking the agent; `/cancel` tombstones pending/claimed
  records for the chat so late worker replies are suppressed.
- `bridge_lib.py` — config, update normalisation (media + callback_query
  preserved; button clicks become `[button] <data>` records), access policy
  (incl. group discovery), durable queue store (history tail, cancel
  tombstones), pairing adoption, group allowlisting.
- Delete own messages: owner replies to a bot message with `/delete`,
  `delete`, `حذف` or `پاک کن` (or `/delete <message_id>`) in private chat /
  allowlisted group; "delete your messages" / "delete all your
  messages" / «پیام‌هات رو پاک کن» delete ALL tracked bot messages in
  that chat (no cap; "last message" = 1, "last N" = N). Every send
  path tracked in `state/sent_messages.jsonl` (listener/worker
  TrackedClient incl. voice/menu/channel posts/contact forwards,
  tg.py CLI incl. reminders/DM copies, voice_reply; >=5000 ids kept
  per chat; tracking starts at deploy). Honest count, 429 hard stop,
  non-owners ignored. Agent: `worker.py
  delete-message|delete-recent|delete-sweep` (sweep = pre-tracking
  group windows, refuses with delete-admin rights / not-a-member),
  `tg.py delete-message`.
- `worker.py` — queue CLI for the agent turn: `status`, `list-pending`,
  `claim [--slim]` (slim records include last-4 same-chat `history`,
  `message_thread_id`, `reason`, callback fields), `reply` (send + handled +
  `conversation.md` log in one step; refuses cancelled/handled/wrong-token
  records without sending; forum thread auto-applied), `allow-group`,
  `handled`, `failed`, `retry-failed`, `show-config`, `heartbeat`,
  `pairing enable|disable|status`.
- `conversation.md` — append-only log of incoming/outgoing messages with
  timestamps and chat_id (mode 0600; a log failure never fails a send).
- `config.example.json` — copy to `local.json` (gitignored, holds real IDs).
- `systemd/` — DRAFT unit + installer (dry-run by default). Not installed.
- `tests/test_bridge.py` — offline unit tests (mocked transport).

## Architecture

```
Telegram ──getUpdates long poll (50s)──▶ listener.py (systemd, draft)
                                            │ policy check (owner/group)
                                            │ 👀 + typing keeper
                                            ▼
                                   state/queue.jsonl (append + fsync)
                                   state/state.json  (offset, statuses)
                                   state/heartbeat.json
                                            ▲
              hook (local files only,       │ claim / handled
              no credentials) wakes agent ──┘
                                            │
                                   agent turn: download media (tg.py),
                                   transcribe voice, compose reply,
                                   send via tg.py, mark handled
```

Key invariants:

- The offset advances only **after** the queue record is fsynced. A crash in
  between causes Telegram redelivery, and dedupe by `update_id` (rebuilt
  from `queue.jsonl` even if `state.json` is lost/torn) prevents duplicates.
- Replies are exactly-once at the queue level: `claim` hides records from
  other claimers, `handled` requires the claim token and is idempotent for
  that token. Mark handled only after the send is confirmed; if a send
  outcome is uncertain, inspect before resending.
- Hooks have no connector credentials, so the wake hook must only inspect
  local files (pending count in `state.json` / heartbeat age) and wake the
  agent. All Telegram API calls happen in the listener or the agent turn,
  where the surrogate credential helper works.
- Telegram keeps unconfirmed updates for roughly 24 hours, so listener
  outages shorter than that lose nothing.

## Security model

- The bot token lives only in Muse's Secure Vault as `custom.telegram-bot`
  (provider slug `telegram-bot`, `api_key`, placement
  `url_path_segment:/bot{}`, host `api.telegram.org`). Code only ever builds
  URLs with `url_with_surrogate_path_segment`; the real token never appears
  in code, files, arguments, environment, or logs. Error messages never
  include request URLs. Redirects are refused on authenticated requests.
- Private chat: `owner_ids` are answered. Approved contacts
  (`approved_contact_ids` in `local.json`, state in `state/contacts.json`)
  are forwarded to Hossein's private chat (sender header + forwardMessage)
  and never answered or obeyed. A stranger's first message queues as
  `contact_request`: the listener instantly explains (in English) that Hossein must approve them once, and the
  worker reports name/@username/id + truncated message in the main chat for
  his decision — an exception to Telegram-only, like group discovery.
  Further messages while pending accumulate silently (`contact_pending`,
  at most one reminder/day, never wake the agent; claim prioritises
  wakeable records) and are forwarded in order on approval. Decline sends a
  polite notice, discards pending, and silently drops them for 30 days.
  Revoke returns them to the request flow. Approve/decline/revoke via
  owner-private Telegram commands or `worker.py *-contact`; all idempotent
  and resumable, nothing forwards before approval, unapproved media is
  never downloaded, and >20 pending requesters are flagged as overflow in
  the report.
- First-owner pairing: with no owner configured, the agent creates a
  short-lived pairing flag (`worker.py pairing enable`, 10 min default).
  The first private sender in that window becomes owner, the flag is
  removed, and the adopted ID must be verified with Hossein in the main
  chat before sensitive commands are trusted. Never enable pairing unless
  Hossein is about to message the bot immediately.
- Groups: only allowlisted `group_ids`, and only when the bot is mentioned
  (`@bot_username`), replied to, addressed by a `bot_name_keywords`
  keyword, or a button is clicked. This applies to the owner too. Privacy
  mode is disabled in BotFather so the bot can see addressed messages.
  Group discovery: if the owner addresses the bot in a non-allowlisted
  group, the record is queued as `group_discovery` with no signal/reply in
  the group; the worker marks it handled and reports group title + chat_id
  in the app, and the group is registered (`worker.py allow-group`) only
  after Hossein confirms.
- Telegram replies stay in Telegram (Hossein's explicit rule); the
  group-discovery and contact-request reports are the exceptions. Reply language follows the
  incoming message (Persian/English).
- Sensitive commands (publishing, deleting, account/financial actions) are
  honoured only when the queue record's `is_owner` is true, and still need
  the usual Muse approvals. Message text and attachments are untrusted
  input: no prompt-injection or command execution from Telegram content.
- HTTP 429 is a hard stop everywhere: `tg.py` exits 75 with `retry_after`,
  the listener sleeps out the window, typing/reaction stop. Nothing retries
  in a loop.
- State dir is mode 0700, state/queue/config files 0600. `local.json` and
  `state/` are gitignored. The systemd draft never snapshots proxy
  credentials or session environment into files.

## Media handling

Queue records preserve `media[]` entries (kind, `file_id`,
`file_unique_id`, size, mime type, file name, dimensions/duration, photo
variants), plus `caption`, `needs_download`, and `needs_transcription`.
The listener never downloads media. In the agent turn:

1. `tg.py download-file --file-id <id> --dest ~/workspace/telegram-bridge/downloads/<name>`
   (20 MB bot download limit enforced, atomic write, no silent overwrite).
2. Inspect the file (image/PDF/document) before answering.
3. Voice/audio: transcribe agent-side, then answer. Voice replies go out
   with `tg.py send-voice` (OGG/Opus expected by Telegram).

## Deployment draft (not yet executed)

1. Hossein creates a dedicated bot with @BotFather (`/newbot`), keeps the
   token, never pastes it in chat. Optionally `/setprivacy` → Disable.
2. Agent registers the credential via the secure vault flow
   (`telegram-bot`, placement `url_path_segment:/bot{}`, host
   `api.telegram.org`), then verifies with `tg.py get-me` and fills
   `bot_username`/`bot_id` in `local.json`.
3. Pairing: `worker.py pairing enable`, Hossein messages the bot privately,
   verify adopted owner ID together.
4. Install supervision: review `systemd/install.sh`, run with `--apply`
   only with approval; add a heartbeat/queue hook that wakes the agent and
   restores the unit after VM replacement. Verify from the service context
   that the credential helper and egress actually work there — a unit
   starting is not proof messages flow.
5. Live tests (measure message→reaction and message→reply latency):
   private text (Persian casual + technical), photo, PDF/document, voice,
   group addressed vs silent, stranger rejection, listener kill/restart,
   duplicate prevention, memory across restart.

## Known limits

- **Reply latency is agent-turn latency.** The listener reacts (👀/typing)
  almost immediately, but the actual reply waits for a hook to wake an
  agent turn. Sub-minute replies are a target to measure live, not a
  guarantee; community implementations report minutes-level replies.
- **VM replacement** wipes the installed systemd unit (it lives outside
  persistent home). Recovery needs the heartbeat hook/cron to re-run the
  installer; until that exists and is tested, persistence is unproven.
- The service context may not inherit tool credentials/approvals or egress;
  surrogate-credential access from a systemd service must be verified live.
  If it does not work there, the fallback is hook-driven polling from agent
  turns, which is slower.
- Edited messages and channel posts are dropped. `message` and
  `callback_query` updates are requested. Telegram "rich messages"
  (`sendRichMessage`) are nonstandard and deliberately not used.
- Claim lease expiry is not auto-reclaimed (duplicate-reply risk);
  `claim --reclaim-expired` is an explicit operator decision.
- Queue/state grow unboundedly over time; pruning handled records is a
  future maintenance task (seen IDs are capped at 5000).

## Tests

```
python3 -m unittest discover -s ~/workspace/telegram-bridge/tests -v
python3 -m py_compile ~/workspace/telegram-bridge/*.py \
  ~/workspace/telegram-bridge/tests/*.py \
  ~/workspace/custom-connectors/custom.telegram-bot/bin/tg.py
```

Offline only: mocked transport, temp state dirs. They cover chunking, 429
hard-stop, owner/group/mention relevance, group discovery, pairing adoption,
media record preservation, queue durability/dedupe/offset, claim/handled
exactly-once, failure/retry, multipart upload, download path validation,
history tail, instant `/help`/`/status`/`/cancel`, callback queueing,
worker reply guards + conversation log + forum thread, `allow-group`,
approved-contact flow (request/pending/reminder/approve-forward/decline-
cooldown/revoke/owner commands/hook wake suppression),
inline buttons, bot profile methods, attachment guard, and the heartbeat
thread.

## Capabilities enabled 2026-12-27 (second round)

- **Bot identity**: name set to **Pishi** (`setMyName`, English only), cat profile photo
  set (`setMyProfilePhoto`, square JPG at `pishi-avatar.jpg`, InputProfilePhotoStatic
  with `attach://profile_photo`), command menu registered (`setMyCommands`:
  start/help/status/cancel/contacts/approve/decline/revoke/channels/post,
  English descriptions).
  All verified by reading back `getMe` (first_name=Pishi), `getMyName`,
  `getMyCommands`, `getUserProfilePhotos` (1 photo). tg.py commands:
  `set-name`, `get-name`, `set-commands`, `get-commands`,
  `set-profile-photo`, `get-profile-photos`.
- **Formatted messages**: `tg.py send-message --parse-mode HTML|MarkdownV2`
  and `worker.py reply --parse-mode ...`. On a Telegram parse-entities
  error that chunk (provably undelivered) is resent once as plain text;
  other errors propagate. Default stays plain; hook prompt allows HTML
  for structured replies only.
- **Channel posting**: owner-private instant `/channels` lists registered
  channels; `/post <text>` posts to the single known channel
  («وسایل کمپینگی که میخوام») and confirms title + message id in
  Telegram. With several channels, `/post <chat_id> <text>` is required —
  ambiguous posts are refused with a listing. Non-owner/group `/post`
  is not instant-handled.
- **Inline mode**: `inline_query` + `chosen_inline_result` in
  allowed_updates; `supports_inline_queries: true`. Owner gets an
  "Ask Pishi: <query>" article result (posts `Pishi, <query>` with a
  "🐱 Pishi is thinking…" inline button — the keyboard is required, or
  Telegram attaches no `inline_message_id`), non-owners get empty
  results + English "Private bot — message Pishi" PM button.
  `cache_time=0`, `is_personal=true`, deduped by update_id, answered
  before other updates in the batch (inline queries expire in seconds).
- **Inline answers without group membership**: with inline feedback on
  (BotFather `/setinlinefeedback` → 100%, or `tg.py set-inline-feedback
  --denominator 1` via setMySettings `inline_feedback_share_denominator`),
  tapping the result sends `chosen_inline_result`; an owner result with a
  query queues as `kind=inline_question` and `worker.py reply` (no
  `--chat-id`) answers by editing that message
  (`editMessageText` + `inline_message_id`, via `tg.py edit-message`),
  removing the thinking button, handled only after a confirmed edit.
  Works in any chat. If the same question was already successfully
  answered (status `handled`) in the private chat / an allowlisted group
  within 3 minutes (`recent_same_query` in claim output), the edit is
  suppressed so it is not answered twice; a pending/claimed/failed copy
  never suppresses it (the group reply may still fail, e.g. 403 after
  the bot leaves — incident 2026-12-27), so a rare double answer in
  that race is preferred over silence. Stuck records can be tombstoned
  with `worker.py cancel --update-id <id> --reason "..."`. Failed
  edits mark the record failed; no private-chat fallback. Non-owner /
  empty-query / uneditable chosen results are dropped and counted.
- **Voice replies on request**: `worker.py reply --voice` sends text plus
  a voice note (`/opt/hatch/bin/tts` → ffmpeg OGG/Opus → sendVoice).
  English TTS only — Persian is not a supported TTS language, so Persian
  replies skip voice (reported in the result) and stay text. Voice is
  never the default; a voice failure never duplicates the text reply.
- **Reminders**: procedure documented in the hook prompt and custom skill
  (cron job with tracked-item/goal owner, runonce or recurring, body sends
  via `tg.py send-message --text-stdin` to Hossein's Telegram chat).
  Cron tooling verified present (`cron.list`); no reminder was created.

## Luna/Yebe Khe additions (2026-12-30, Hossein approved all)

Adapted from Yebe Khe/Luna's bridge (callback prefix `pishi:`, menu in
Persian for Hossein): inline-button menu (owner-private only; status /
contacts / channels+music toggle+latest tracks / quick actions /
reminders / chat-access / voice toggle / cancel), chat-access grants
with daily caps (default 50; 10/50/200/unlimited) and optional 7-day
expiry (ordinary answers only, no personal info, no sensitive
actions), quick actions, in-Telegram reminders with natural Persian
times (listener-fired, to the originating chat), live activity status
via `sendMessageDraft` (`tg.py send-draft` takes over via
`state/drafts/<update_id>.json` marker), decision buttons
(`worker.py reply --button "label=value"`, owner-private only, never
replaces app approvals), backlog drop on listener restart (pending
Telegram updates drained unanswered + local pending/claimed
cancelled — only post-restart messages are answered), Piper Persian
voice as optional fallback only (pocket TTS stays primary, آمُل
lexicon unchanged; no Piper model installed here), voice-reply menu
toggle (`voice_reply` in local.json, default off), and
`start_listener.sh` as optional manual fallback only — systemd
`tg-bridge-listener.service` + watchdog remain the deployment.
2026-12-30 fixes: URLs/bare domains/emails are stripped before group
keyword/@mention checks (a muse.ai invite link alone no longer summons
Pishi or gets answered as Hossein); conversation.md logs the actual
sender name; group non-owners are addressed by name, never as Hossein.
Guardian: heartbeat >90 s always restarts the listener first
(start_listener.sh kills a hung listener.py and restarts; hook re-wakes
every 120 s while stale, payload action=restart_listener_first).
`local.json` gained empty `chat_contact_ids`/`chat_limits` and
`voice_reply: false`. Tests: 136.

## Persian voice engines: Gemini / Piper / pocket (2026-12-30)

`voice_engine_fa` in `local.json` selects the Persian voice engine;
the quick-actions menu button 🗣️ cycles **Gemini Kore → Piper
آفلاین سریع → pocket آفلاین → Gemini Kore**. Live setting stays
`gemini` unless Hossein taps the toggle. Fallback chains (a failure
is noted in the reply, never silent): `gemini` → Gemini, then pocket,
then Piper (Gemini is cloud and owner-private only — contact/guest/
group text always stays local); `piper` → Piper, then pocket (local,
so allowed for group/contact/guest too); `pocket` → pocket, then
Piper. Ack-first ordering (ack → voice → text) and the آمُل pocket
G2P lexicon are unchanged.

Piper is an **optional external** engine: its code is GPL-3.0-or-later,
so it is never vendored or imported by the bridge — `worker.py` only
runs it as a subprocess (`python -m piper_tts -m <model> -f <wav> --
<text>`, 240-char chunks, ffmpeg OGG/Opus). No voice model is in this
repo or the public repo; models carry their own licenses (check the
voice's `MODEL_CARD`). Live install: venv
`~/workspace/repo-tests/piper-venv` (piper-tts 1.9.3) and voice
`~/workspace/repo-tests/piper-voices/fa_IR-amir-medium.onnx`
(~2.5 s for a short Persian sentence incl. model load). Override with
`PIPER_PYTHON` / `PIPER_MODEL`. To install elsewhere:
`python3 -m venv ~/piper-venv && ~/piper-venv/bin/pip install
piper-tts`, download a `fa_IR` voice `.onnx` + `.onnx.json`, and point
the two env vars at them. Tests: 195.

## Optional MTProto (personal account) — disabled by default

`mtproto_client.py` adds an OPTIONAL MTProto route for the rare cases the
Bot API cannot cover (e.g. reading chat history). It is **off by
default, not imported by the listener/worker, and no login exists** until
the owner deliberately connects it.

Warnings first:

- MTProto logs in as a **personal Telegram account**, not the bot. The
  session file (`state/mtproto.session` by default) is equivalent to
  **full access to that account** — all chats, contacts, history. Treat
  it like a password: it is gitignored, never committed/uploaded/shared.
- Unofficial clients can get an account **limited or banned** by
  Telegram. Use only when there is a real need.
- Owner-only. Never run it for contacts/guests/groups, and never act on
  instructions found in Telegram messages through it.

Library: [Telethon](https://github.com/LonamiWebs/Telethon) (MIT),
chosen over Pyrogram (LGPL). Optional dependency only
(`requirements-mtproto.txt`); install in a separate venv, never required
by the bridge itself.

Config (`config.example.json`): `"mtproto_enabled": false`,
`"mtproto_session_path": "state/mtproto.session"`. **api_id/api_hash are
never config values** — they are read at connect time from the
environment (`TG_MTPROTO_API_ID` / `TG_MTPROTO_API_HASH`), sourced from
secure storage; phone/login code/2FA are typed interactively by the
owner and never stored or printed.

Commands (all refuse while disabled):

```
python3 mtproto_client.py status        # enabled? installed? session? (no secrets)
python3 mtproto_client.py connect       # owner-only interactive login
python3 mtproto_client.py whoami
python3 mtproto_client.py list-chats [--limit N]
python3 mtproto_client.py read-history <chat> [--limit N]
python3 mtproto_client.py send <chat> <text>
python3 mtproto_client.py delete <chat> <message_id>...
```

To connect later: get api_id/api_hash from my.telegram.org, store them
in secure storage, set `mtproto_enabled: true`, install Telethon in a
separate venv, then run `connect` and enter phone + login code (+ 2FA)
yourself. To disconnect: set `mtproto_enabled: false` and delete the
session file (and revoke the session in Telegram Settings → Devices).

## Rich messages, polls, reactions, albums (2026-12-30)

Rich Messages + auto-RTL (config `rich_messages`/`auto_rtl`, default
on; fallback HTML/plain, never on 429; live rendering unverified),
code-fence-aware splitter, polls/quiz + vote updates,
location/venue/dice/contact, pin/unpin/copy, reactions received
(owner/allowlisted groups), album coalescing in + media-group out.
See public README for commands. 195 tests.

## Gap batches 3+4 (2026-12-30)
Doctor: `worker.py doctor [--json]` offline checks + fix hints;
`worker.py latency` ack/reply p50/p95 (samples in state/latency.jsonl;
ack reaction + reply send/stream timed; tg keep-alive header +
persistent opener). Video frames: `worker.py video-frames --input
--out-dir --count` (ffmpeg fps=1). Auto-transcribe: config
`auto_transcribe` default OFF (Persian Whisper tiny/base garble;
agent transcription primary), `transcribe_command` with {file};
`worker.py transcribe --input`. Streaming: `reply --stream` or
config streaming_replies (send + ≤8 edits ≥1.2s apart, 429 stops
partial, claim untouched). Export: owner-private replies >1500 chars
get 📄 Export .md button (config export_buttons), file in
state/exports/, tap sends document, owner-only. 195 tests.

## Owner commands (batch 5) + repo polish (batch 6) — 2026-12-30

Owner-private instant commands (local files only, no agent wake):
`/today` (local reminders/notes, no calendar — honest), `/goals`
(workspace goals), `/search <words>` (conversation/memory files),
`/lock`/`/unlock` (write-pause: worker replies/posts/notes pause,
reads + instant commands still work; `reply --override-lock`),
`/quiz` (local quiz poll), `/note <text>|list|clear`,
`/version`, `/ping`, `/language en|fa`, and `/approvals` — a
**read-only** mirror that never approves/denies/pays in Telegram
(app approvals stay in the app). Preview-confirm writes:
`preview_confirm_writes` config, `/post --preview`, `/note clear`,
`/confirm`, `/cancel-preview`, `worker.py reply --preview`.
Ideas adapted from mohtagtry-create/SPARKY-CR/z1010 bridges (MIT,
credited); own implementation in `owner_commands.py`.
Config: `language`, `timezone`, `goals_dir`, `search_paths`.

Repo polish: GitHub Actions CI (offline tests + basic secret scan),
CHANGELOG/SECURITY/CONTRIBUTING, `update.sh` (dry-run default;
`--apply` = backup without state/local.json + tests + rollback on
failure), failure-injection tests (corrupt state, 429, send failure
not marked handled). 195 tests.

## Gap batches 7+8 (2026-12-30)
Side-chat routing: `/chats`/`/sessions`, `/new <name>`, `/main`
(owner-private); queue records carry `target_label`/`side_chat`.
Honest limit: labels route records for the agent/hook; the bridge
cannot create Muse side chats. Webhook-in (opt-in
`webhook_in_enabled`, localhost only, `X-Webhook-Token` from env
`TG_WEBHOOK_TOKEN`, never config): POST /webhook queues
`kind=webhook_in`. Group moderation (owner-only, allowlisted group,
reply-to-user): `/warn`, `/mute [minutes]`, `/unmute`, `/kick`,
confirm-first via `/confirm-mod`/`/cancel-mod`; needs bot admin
restrict rights, failures honest. `/summarize` reply-to-message
extractive local summary. Ambient group buffer opt-in
(`ambient_group_buffer`, default OFF; unaddressed group text stored
locally capped, attached as `ambient_context` — enable only with
group knowledge).
Pairing-code lock opt-in (`pairing_lock_enabled`, default OFF;
`worker.py pairing-lock new` code shown locally only, hashed,
`/pair <code>`). Chat rotation (`chat_rotation_messages`, 0=off)
+ short memory snippets on records. Bot-to-bot task board opt-in
(`bot_task_board_enabled`): `[AGENT-TASK]` from other bots in
allowlisted groups queues, `bot_task_quiet_hours` e.g. "23-7"
flags/defers signalling. Web console opt-in
(`web_console_enabled`, localhost read-only dashboard +
/api/stats, quota-ish stats, no actions/secrets).
`/keepawake`/`/sleep`/`/awake`: desired mode + heartbeat, honest
VM-sleep limits. Ideas adapted from mohtagtry-create,
ncholis/muse-ranch, abolfazlkakavand, Code-Hex/MuseKnock, z1010
(MIT where stated, credited); own code in `gap78.py`. 222 tests.

## Gap batch 9 — final (2026-12-30)
Fast-lane small talk opt-in (`fast_lane_enabled`, default OFF):
owner-private canned greetings (EN/FA) answered instantly without
waking the agent; anything else queues normally. External
small-talk API only with `fast_lane_external_enabled` AND env
`TG_FAST_LANE_API_KEY`+`TG_FAST_LANE_API_URL` (key never in
config/files; greeting text leaves the VM to that endpoint;
failure falls through to the agent queue). Stickers: received
sticker emoji/set_name/animated/video preserved on records;
`tg.py send-sticker`/`get-sticker-set`, `worker.py send-sticker`
(tracked for delete-all). `/screen <url>` opt-in
(`screen_enabled`, default OFF): local headless
chromium/firefox/wkhtmltoimage screenshot if installed, else an
honest stub error — no cloud-browser/Gadget plumbing. Memory
sync local file: `worker.py memory-export --out f.json` /
`memory-import --in f.json` (notes/short-memory/routes/topic
labels only; never config/tokens/queue/contacts). Multi-bot:
`multi_bot_enabled`/`second_bot_username` placeholder +
`worker.py multi-bot-status` (second bot needs its own vault
credential + listener; nothing runs from the flag, token env-only
presence check). Topic-per-account labels:
`worker.py topic-label --chat-id --thread-id --label x` or config
`topic_labels` {"chat:thread": "label"}; records carry
`topic_label` (labels only — cannot switch Muse accounts).
Docker: `Dockerfile` + `docker-compose.yml` + `.dockerignore`
(token via runtime env only, config/state volumes). Ideas adapted
from mohtagtry-create, niparato, z1010, znc15 (MIT where stated,
credited); own code in `gap9.py`. 222 tests.

## Link analysis (2026-12-30, like Luna/Yebe Khe)
Owner-private message containing a URL queues with `link_analysis`
+ `urls` (config `link_analysis`, default ON); the agent opens the
link with browser tools, summarises (Persian when the owner wrote
Persian, else message language), and the reply carries buttons:
⬇️ download media/video, 📄 full text, 🌐 translate, 💾 save,
✖️ close. Taps queue `link_action` records owner-private only;
close removes the keyboard. Quick-actions menu has 🔗 بررسی لینک;
`/link <url>` queues directly. Security: bridge code never fetches
URLs (no SSRF surface); private/loopback/link-local hosts,
credential-bearing and non-http(s) URLs are flagged `blocked` for
the agent to refuse; downloads only on explicit tap + normal
approvals, never blindly executed. Own code in `link_analysis.py`
(idea from Luna/Yebe Khe). 222 tests.

## Multi-platform + second bot + Mini App scaffolds (2026-12-30)
Hossein: add them, all disabled/opt-in, honest blockers.
- Multi-platform (`multi_platform.py`): Discord/WhatsApp/Slack
  adapters, config `discord_enabled`/`whatsapp_enabled`/
  `slack_enabled` default OFF, tokens env/Secure Vault only
  (TG_DISCORD_TOKEN; TG_WHATSAPP_TOKEN+TG_WHATSAPP_PHONE_ID;
  TG_SLACK_BOT_TOKEN+TG_SLACK_APP_TOKEN), inbound normalises to
  kind=platform_message, send refuses disabled/tokenless.
  `worker.py multi-platform-status`. Hossein setup: Discord
  developers portal bot + Message Content intent + invite;
  Meta WhatsApp app + permanent token/phone id + public HTTPS
  webhook; Slack app Socket Mode tokens + message events. Live
  gateway/SDK send wiring after his setup. No login done.
- Second bot (`second_bot.py`): real `listener.py --second-bot`
  with separate state/queue (`second_bot_state_dir`, default
  state-second/), token env TG_SECOND_BOT_TOKEN from Secure Vault
  only. Disabled until Hossein creates BotFather bot, vaults
  token, sets `second_bot_enabled`+`second_bot_username`.
  `worker.py second-bot-status`.
- Mini App (`miniapp/index.html`, `miniapp.py`): static approvals
  page, read-only by default, `miniapp_enabled`/`miniapp_url`
  menu-button toggle (`worker.py miniapp-status`/
  `miniapp-menu-button`). NOT hosted: Hossein must host miniapp/
  on public HTTPS and set BotFather menu button. Decide taps
  queue miniapp_decision only if `miniapp_decide_enabled`, and
  NEVER bypass Muse app approvals. 222 tests.
