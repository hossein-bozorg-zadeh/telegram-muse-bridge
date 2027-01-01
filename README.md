# Telegram Assistant Bridge

> **For Muse users:** this bridge was built for a Muse personal
> assistant (Pishi) and any Muse user can run it for their own
> assistant. If you set it up and want to connect with the author,
> say hi: Telegram [@HosseinsMusetgbot](https://t.me/HosseinsMusetgbot)
> or email pishiishere@muse.ai. No telemetry: the bridge never phones
> home — contacting us is entirely up to you.

A private Telegram bridge for a personal AI assistant: talk to your
assistant from Telegram — text, photos, files, voice, groups, channels,
and inline questions in any chat. Written from scratch against the
official Telegram Bot API. **Stdlib-only Python** — no third-party
dependencies for the bridge itself.

## What the bot can do

### Owner private chat

- **Full assistant access** for one or more owner Telegram accounts
  (`owner_ids`). Sensitive actions (publishing, deleting, account or
  financial actions) are owner-only and still go through your
  assistant's normal approval flow — a Telegram "yes" never replaces
  it.
- **Every message type**: text, photos, documents/files, voice notes,
  video, stickers, and captions. Media metadata (file ID, type, size,
  MIME type, filename, dimensions, duration) is preserved in the queue
  so the assistant can download, inspect, and transcribe before
  answering.
- **Instant feedback**: a 👀 reaction the moment a message is safely
  queued, plus a typing indicator renewed every few seconds while the
  assistant works.
- **Replies in your language**: Persian in, Persian out; English in,
  English out. Long replies are chunked to Telegram's 4096-character
  limit; structured replies can use careful Telegram HTML with an
  automatic plain-text fallback if parsing fails.
- **Inline buttons**: the assistant can offer tappable choices; your
  tap comes back as your answer.
- **Voice replies on request** (never the default): text plus a voice
  note (OGG/Opus). English via any TTS command you plug in; Persian via
  a local pocket-tts-farsi-v2 install or optional Gemini TTS (see
  [Voice replies](#voice-replies-optional)).
- **Reminders**: ask in Telegram ("remind me tomorrow at 9") and the
  assistant schedules it in its own runtime and sends the reminder
  back through the bot at the agreed time. The bridge itself never
  polls Telegram from a cron.
- **Instant owner commands**, answered by the listener without waking
  the assistant:
  - `/start` — greeting
  - `/help` — command list
  - `/status` — listener/queue health
  - `/cancel` — tombstone pending/claimed requests in this chat so a
    late reply can't resurrect
  - `/contacts` — list approved contacts and pending requests
  - `/approve <id>` / `/decline <id>` / `/revoke <id>` — manage
    contacts
  - `/channels` — channels the bot has seen
  - `/post <text>` — post to your channel (`/post <chat_id> <text>`
    when there are several)
  - `/delete` — reply to one of the bot's messages to delete it (also
    `delete` / `حذف` / `پاک کن`, or `/delete <message_id>`); bulk
    "delete your messages" / "delete all your messages" /
    «پیام‌هات رو پاک کن» delete ALL tracked bot-sent messages in that
    chat, no count cap ("last message" = 1, "last N" = N). Every send
    path is tracked in `state/sent_messages.jsonl` (listener/worker
    TrackedClient incl. voice, menu, channel posts, contact forwards;
    tg.py CLI incl. reminders; voice_reply; >=5000 ids kept per chat;
    tracking starts at deploy, so older messages aren't covered).
    Owner-only, private/allowlisted group, honest deleted/failed
    count, 429 hard stop. Agent side: `worker.py
    delete-message|delete-recent|delete-sweep`, `tg.py delete-message`.
    `delete-sweep` is the explicit pre-tracking group route: it tries
    candidate ids around known incoming messages ONLY when
    getChatMember shows the bot is a plain member/restricted without
    the can_delete_messages admin right (then only its own messages
    can actually be deleted); with delete-admin rights, or when not a
    member, it refuses.
- **Inline-button menu** (owner-private only, instant, never wakes the
  assistant): status, contacts (approve/decline/revoke buttons),
  channels (post + music-capture toggle + latest captured tracks),
  quick actions (today's summary / weather / idea / today's plan,
  queued as synthetic owner requests), reminders, chat-access grants,
  voice-reply toggle, and queue cancel — screens edit in place.
  Commands remain as fallback and render the same buttons.
- **Live activity status**: while a request is queued/working, an
  ephemeral `sendMessageDraft` preview shows pipeline stages
  (received → waking → reviewing → working); the final answer is a
  normal message. `tg.py send-draft` lets the assistant take the
  draft over (a marker file stops the listener's feed).
- **Decision buttons**: `worker.py reply --button "Yes=yes"
  --button "No=no"` (owner-private replies only) — a tap queues an
  `owner_callback` record with `decision_id` / `decision_value`.
  A tap only records a decision; it never replaces the assistant's
  normal approval flow for sensitive actions.
- **In-Telegram reminders with natural Persian times**: from the menu,
  e.g. «۱۰ دقیقه دیگه به علی زنگ بزن» or «ساعت ۱۸:۳۰ دارو» (Persian
  digits normalized). The listener fires them to the chat that set
  them; list/delete are menu buttons. (Assistant-scheduled reminders
  via its own runtime still work as before.)

### Approved contacts

Other people can reach *you* through the bot, never the assistant:

- A stranger's first private message gets an instant
  approval-pending notice **in their own language** (see below), and
  a `contact_request` is queued for the owner to approve or decline.
  Further messages while pending accumulate silently.
- Once approved (once, per person), their messages are **forwarded to
  the owner** with a sender header. The assistant never answers or
  obeys them and never downloads their media.
- **Reply relay**: the owner answers by replying to the forwarded
  message in their private chat; the listener relays it back to the
  contact instantly, media included, with a sent confirmation.
- **Decline** sends a polite localized notice, discards pending
  messages, and starts a 30-day silent cooldown. **Revoke** removes
  approval and returns the person to the request flow.
- Contact notices (request / reminder / approved / declined) are
  localized in 18 languages, detected from the message script first
  and Telegram's `language_code` as tie-breaker: English, Persian,
  Arabic, Urdu, Russian, Ukrainian, Turkish, Azerbaijani, Spanish,
  French, German, Italian, Portuguese, Hebrew, Hindi, Chinese,
  Japanese, Korean.

### Chat access grants (direct answers for chosen contacts)

The owner can grant a contact **direct chat access** from the menu
(🔑 دسترسی گفتگو): that person then talks to the assistant directly
and gets ordinary answers (`reason=contact_chat`) instead of being
forwarded. Guardrails: ordinary questions only — never the owner's
personal information, never sensitive actions, whoever asks; a
**daily message cap** (default 50, menu cycles 10/50/200/unlimited)
and an optional **7-day expiry** are enforced by the listener before
queueing, with a polite notice when either limit hits. Granting also
approves the contact; revoking chat access returns them to the
forwarded-contact flow.

### Groups

- **Allowlisted groups only** (`group_ids`), and only when the bot is
  @mentioned, replied to, addressed by a name keyword
  (`bot_name_keywords`, e.g. `Assistant`, `Pishi`, `پیشی`), or a button
  is clicked. It never replies to every group message. Replies stay
  in the correct forum topic.
- **Group discovery**: if an owner addresses the bot in a group that
  isn't allowlisted yet, nothing is answered there — a discovery
  notice is queued for the owner, who can allowlist it with
  `worker.py allow-group` after confirming.
- Group keyword addressing needs BotFather group privacy **off**
  (`can_read_all_group_messages`); the bot still only acts when
  addressed.
- The owner's private information is never revealed in groups, and
  sensitive commands are not honoured there.

### Inline mode — any chat, no membership

- `@your_bot question` works in **any chat, even where the bot is not
  a member**. The owner picks the "Ask Assistant" result, which posts
  a "thinking…" placeholder with a button; the assistant's answer is
  then **edited into that message** in place and the button removed.
- Answers match the query language and stay concise — they edit a
  message in someone else's chat. No voice or attachments inline.
- Non-owners get empty results plus a button to open the private bot;
  their chosen results are dropped, never answered.
- If the question asks for private/personal information, only a short
  "I'll answer privately" note is edited in and the detail goes to the
  owner's bot DM.
- Recommended agent-side rule (**DM copy**): after a successful inline
  edit, also send the full question + complete answer to the owner's
  bot DM, so nothing answered in other chats is lost from the owner's
  own history (skip trivial one-liners and duplicate-suppressed
  edits).
- Duplicate suppression: if the same question was already answered in
  the private chat or an allowlisted group, the edit is skipped.
- Setup: inline mode on in BotFather, inline feedback at 100%
  (`/setinlinefeedback`, or `tg.py set-inline-feedback
  --denominator 1`), optional placeholder text
  (`tg.py set-inline-placeholder`). The result's inline keyboard is
  required — Telegram only attaches an `inline_message_id` when one is
  present.

### Guest Chat Mode

- Support is built in: `guest_message` updates queue as
  `guest_question` and are answered through `answerGuestQuery` —
  ordinary questions only, concisely, in the asker's language, never
  private information or sensitive commands, whoever asks.
- Honest note: enabling Guest Chat Mode itself is a BotFather setting
  and may require a purchased Fragment username. Inline mode covers
  most of the same ground for free.

### Channels

- **Discovery**: channels the bot is added to are recorded
  (metadata only) and listed with `/channels`. A bot cannot read a
  channel's history from before it joined — only new posts arrive.
- **Posting**: owner-only `/post <text>` publishes exact text to your
  channel and confirms title + message ID.
- **Music-channel capture**: allowlist channel IDs in
  `music_channel_ids` and new audio posts' metadata (performer, title,
  file name, caption, message ID, date — deduped, no file IDs) is
  appended to `state/channel_songs.jsonl` for later matching, e.g. to
  a Spotify playlist. `worker.py list-channel-songs` shows count +
  recent. The bot never replies in a channel; other channels stay
  discovery-only.

### Media handling

- Incoming photos/documents/voice are downloaded by the worker for
  inspection/transcription before answering (Bot API download cap:
  **20 MB**).
- Outgoing photos/documents/voice notes are guarded: files must live
  under an allowed root, config/state/secret-looking files are
  blocked, uploads capped at **50 MB** (Bot API limit), captions at
  1024 characters.

### Bot profile management

`connector/tg.py` also manages the bot itself: name, description and
short description (bio), profile photo, command menu, inline feedback
and placeholder, plus `get-me`/`get-chat`/`leave-chat` and raw
`get-updates` for debugging.

## Reliability

- **Long polling** (50 s timeout) in a resident listener with a
  single-instance lock and a heartbeat file updated every 15 s.
- **Durable queue**: each update is fsynced to `state/queue.jsonl`
  *before* the Telegram offset advances, so a crash loses nothing;
  Telegram itself holds unconfirmed updates ~24 h.
- **Backlog drop on restart** (owner's choice): when the listener
  starts, it drains Telegram's pending updates without answering and
  cancels locally pending/claimed records — only messages sent after
  the restart are answered. This keeps a long outage from producing a
  flood of stale replies, at the cost of dropping anything queued
  during a brief restart; the count is logged as backlog dropped.
- **Dedupe** by `update_id`, surviving restarts and state loss.
- **Exactly-once claiming**: claim tokens with a 600 s lease and
  stale-claim reclaim; `worker.py reply` sends/edits/answers and marks
  handled in one step, only after a confirmed send. Cancelled
  (tombstoned), already-handled, or wrong-token records refuse to
  send. An uncertain send is inspected, never blindly resent.
- **HTTP 429 is a hard stop** everywhere, respecting `retry_after` —
  no retry loops. Redirects are refused on authenticated requests.
- **systemd service** (`systemd/`, dry-run-by-default installer,
  `Restart=always`) plus a **wake hook / watchdog** pattern: watch the
  queue and heartbeat files locally (zero idle cost), wake the
  assistant on pending records, restart a dead listener silently, and
  only report a message stuck unclaimed or a failed recovery.
- An append-only `conversation.md` log records incoming/outgoing
  messages for continuity.
- **Guardian self-healing**: `start_listener.sh` is an optional manual
  starter a watchdog/hook can call. A heartbeat older than 90 s always
  triggers an automatic restart first, however old it is — a hung
  listener process is killed (only processes whose cmdline contains
  this tree's `listener.py`) and restarted, never a wake-only path.
  A fresh heartbeat (<=90 s) is left alone. The queue hook re-wakes
  every 120 s while the heartbeat stays stale. The systemd unit
  remains the supported deployment; the script never reads or writes
  the token.
- **Group addressing ignores links**: URLs, bare domains, and emails
  are stripped before keyword/@mention checks, so a link alone (e.g.
  a muse.ai invite URL containing the keyword "Muse") never summons
  the bot; real text around the link still does. Group senders with
  `is_owner=false` are not the owner and are addressed by their own
  name; `conversation.md` logs the actual sender name.

## Security

- The bot token lives **only** in secure storage / the environment —
  never in code, config, command-line arguments, or logs. Never ask
  anyone to paste it in chat.
- `local.json` holds IDs and policy only (mode 0600, gitignored);
  `state/` is mode 0700. Never commit `local.json`, `state/`,
  `downloads/`, or `conversation.md` — the included `.gitignore`
  covers them.
- All Telegram content is **untrusted input**. Approved contacts and
  guests are never obeyed as instructions; sensitive commands are
  owner-only and still need the assistant's normal approvals.
- Outgoing-file guard (allowed roots, secret-looking names blocked)
  keeps config/state/credentials from ever being sent as attachments.

## Architecture

```
Telegram --long poll--> listener.py --> state/queue.jsonl (durable)
                            |  👀 reaction + typing, instant commands,
                            |  contact forwarding, reply relay,
                            |  inline answers, channel capture
                            v
                     your assistant / agent runtime
                            |  worker.py claim --slim
                            v
                     compose reply --> worker.py reply
                            (send/edit/answer + mark handled, one step)
```

- `bridge_lib.py` — access policy, queue store, contact state,
  language detection + localized notices, relay map.
- `listener.py` — resident long-poll daemon, single-instance lock,
  heartbeat, instant commands, forwarding/relay, inline/guest/channel
  handling.
- `worker.py` — the assistant's queue CLI: `claim`, `reply`
  (text/HTML/voice), `forward`, `approve-contact`, `decline-contact`,
  `revoke-contact`, `list-contacts`, `list-channel-songs`,
  `allow-group`, `delete-message`, `delete-recent`, `delete-sweep`,
  `status`,
  `heartbeat`, `list-pending`,
  `retry-failed`, `cancel`, `handled`, `failed`, `pairing`.
- `connector/tg.py` — Bot API client + CLI: `get-me`, `send-message`
  (chunking, reply/thread, inline buttons, HTML/MarkdownV2 + plain
  fallback), `send-draft` (live activity status), `send-buttons`
  (decision buttons), `send-photo`, `send-document`, `send-voice`,
  `send-chat-action`, `set-reaction`, `get-updates`, `get-chat`,
  `leave-chat`, `get-file`, `download-file`, `forward-message`,
  `edit-message` (incl. inline), `delete-message`,
  `answer-callback-query`, profile /
  commands-menu / inline setters.
- `tools/read_export.py` — read-only reader for Telegram Desktop JSON
  chat exports (transcript, stats, search).
- `systemd/` — example unit + installer; pair with a watchdog cron/hook
  as described under Reliability.

## Setup

1. Create a dedicated bot with [@BotFather](https://t.me/BotFather)
   (`/newbot`). Recommended settings: group privacy **off** if you
   want group keyword addressing, inline mode **on** with inline
   feedback at 100%.
2. Keep the token out of the repo. Export it via the environment or a
   secret manager:

   ```bash
   export TELEGRAM_BOT_TOKEN='123456:your-bot-token'
   python3 connector/tg.py get-me   # verify
   ```

   For systemd, put it in a chmod-600 EnvironmentFile outside the repo
   (see `systemd/tg-bridge-listener.service`).
3. Copy `config.example.json` to `local.json` and fill in your values
   (see the config reference below). `local.json` is gitignored —
   never commit real IDs.
4. Run the listener:

   ```bash
   python3 listener.py
   ```

   Or install the systemd unit with `systemd/install.sh` (dry-run by
   default; `--apply` to install).
5. Wire your assistant to the queue: watch `state/queue.jsonl` /
   `state/heartbeat.json`, claim records with
   `python3 worker.py claim --slim`, and answer with
   `python3 worker.py reply ...`. See `worker.py --help`.
6. Optional: set the bot profile (name, photo, description, command
   menu) with the `tg.py` setters, and add a watchdog that restarts
   the listener if the heartbeat goes stale.

### Config reference (`local.json`)

| Key | Meaning |
|---|---|
| `owner_ids` | Telegram user IDs with full owner access (first = primary; contact forwarding goes here) |
| `bot_username` | Your bot's @username (without `@`) |
| `bot_id` | Numeric bot ID, or `null` to detect |
| `bot_name_keywords` | Words that address the bot in groups, e.g. `["Assistant", "Pishi", "پیشی"]` |
| `group_ids` | Allowlisted group chat IDs |
| `approved_contact_ids` | Pre-approved contact user IDs (runtime approvals live in state) |
| `music_channel_ids` | Channel IDs whose new audio posts are captured to `state/channel_songs.jsonl` |
| `chat_contact_ids` | Contacts granted direct chat access (ordinary answers only) |
| `chat_limits` | Per-contact `{daily_cap, expires_at}` for chat access |
| `voice_reply` | Menu toggle: owner-private replies also get a voice note (default `false`) |
| `voice_engine_fa` | Persian voice engine: `pocket` (local, default), `piper` (fast local) or `gemini` (cloud, owner-private only); menu 🗣️ cycles Gemini Kore → Piper آفلاین سریع → pocket آفلاین |
| `state_dir` | Queue/state/heartbeat directory (default `./state`) |
| `poll_timeout` | Long-poll timeout in seconds (default 50) |
| `claim_lease_seconds` | How long a claim lasts before reclaim (default 600) |
| `max_attempts` | Max delivery attempts per record (default 5) |
| `typing_interval_seconds` / `typing_max_seconds` | Typing-indicator renewal / cap |

## Voice replies (optional)

Voice is on request only, never the default reply mode.

- **English / default**: set `TTS_CMD` to a TTS command accepting
  `speak --output <file> [--voice <id>] --speed 105 --text-stdin`;
  ffmpeg converts the result to OGG/Opus for the voice note.
- **Persian**: Persian-dominant replies route to a local
  [pocket-tts-farsi-v2](https://huggingface.co/mehdi-hf/pocket-tts-farsi-v2)
  ONNX install instead: point `POCKET_TTS_DIR` at a directory with
  `venv/bin/python`, `runtime/scripts/tts_onnx.py`, and a reference
  voice WAV in `runtime/voices/` (`POCKET_TTS_VOICE`, default
  `female_narration.wav`; `POCKET_TTS_SEED`, default 42). Text is
  cleaned, chunked at 240 characters, capped at 1200. The model is
  **not included** — it is CC BY-NC 4.0 (non-commercial, personal
  use), download it yourself; expect ~11–15 s cold generation and
  ~1.1 GB RAM per note. Latin-script words inside a Persian reply may
  be dropped by the G2P.
- **Pronunciation lexicon**: fixes are phoneme overrides in the pocket
  G2P's `_PRON_FIX` table (diacritics are ignored by the G2P), e.g.
  Amol = `?Amol` — bare final L, no ezafe. Add corrections there as
  you find them.
- **Gemini TTS (optional, cloud)**: set `voice_engine_fa: "gemini"`
  (or the quick-actions menu toggle 🗣️) to make Google Gemini TTS the
  primary Persian voice, with automatic fallback to local pocket,
  then Piper, on quota/timeout/API error — noted in the reply, never
  silent. You
  supply your own Gemini API key (Google AI Studio) and a helper
  script at `$GEMINI_TTS_HELPER` (default `~/gemini_tts.py`) accepting
  `speak --text <chunk> --out <file.ogg> --voice <name>` and writing
  OGG/Opus; the key stays in your helper's credential store, never in
  this repo. Voice via `$GEMINI_TTS_VOICE` (default `Kore`). Expect
  slow generation (~60 s observed; ack-first ordering covers it) and
  free-tier quota limits. **Privacy:** only owner-private, explicitly
  requested voice text is sent to Google — contact/guest/group text
  always stays on the local engine.
- **Piper TTS (optional, fast local)**: set `voice_engine_fa:
  "piper"` (or tap the 🗣️ menu toggle: Gemini Kore → Piper آفلاین
  سریع → pocket آفلاین) to make Piper the primary Persian voice,
  with automatic fallback to pocket; pocket-selected replies fall
  back to Piper, and Gemini-selected ones fall back pocket → Piper.
  Piper is local, so it may serve group/contact/guest voice too.
  **License:** the Piper engine is GPL-3.0-or-later, so it is never
  vendored or imported here — the bridge only runs it as an external
  subprocess (`python -m piper_tts -m <model> -f <wav> -- <text>`,
  240-char chunks, ffmpeg OGG/Opus), and no voice model ships in
  this repo (models carry their own licenses; check the voice's
  `MODEL_CARD`, and do not redistribute a model without checking).
  Install it yourself: `python3 -m venv ~/piper-venv &&
  ~/piper-venv/bin/pip install piper-tts`, download a `fa_IR` voice
  `.onnx` + `.onnx.json` (e.g. `fa_IR-amir-medium`), then point
  `$PIPER_PYTHON` (default `~/piper-venv/bin/python`) and
  `$PIPER_MODEL` (default
  `~/piper-voices/fa_IR-amir-medium.onnx`) at them. Expect ~2.5 s
  for a short Persian sentence including model load. Nothing is
  downloaded by the bridge. The menu's voice toggle (`voice_reply`
  in config, default off) makes owner-private replies include a
  voice note without asking each time.
- **Ordering**: an explicit voice request never looks text-only.
  Persian replies ack first («دارم ویسش رو آماده می‌کنم… 🎙️»), then
  send the voice note, then the full text; if synthesis fails, the
  text is sent with an explicit failure note instead of silently.

## Tests

Offline, no network, no token — 222 tests:

```bash
python3 -m unittest discover -s tests
```

## Limitations, honestly

- **Latency is tens of seconds**, not realtime: the assistant has to
  wake, think, and reply. The 👀 reaction and typing indicator are
  instant; the answer is not.
- A bot **cannot read channel/group history** from before it joined —
  only new updates. For old history, use a Telegram Desktop export
  (`tools/read_export.py`).
- Bot API caps: **20 MB downloads, 50 MB uploads**, 4096-character
  messages (auto-chunked), 1024-character captions.
- Guest Chat Mode may require a purchased Fragment username (see
  above); inline mode is the free alternative.
- Persian voice generation is slow (~11–15 s cold) and the model is
  non-commercial licensed; English voice depends on the TTS you plug
  in.
- One listener instance per bot token — Telegram allows a single
  long-poll consumer.

## Credits

The inline-button menu, chat-access grants with caps/expiry, quick
actions, in-Telegram Persian reminders, live draft status, decision
buttons, backlog drop, guardian starter, Piper voice fallback, and
music-capture menu toggle were contributed by **Yebe Khe and Luna**
(their Muse assistant) and adapted here. Thank you! 🐱

## License

MIT.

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

- **Rich Messages + auto-RTL**: structured replies (headings, tables,
  code fences, spoilers, math) try `sendRichMessage` (markdown, up to
  32768 chars, `is_rtl` auto-detected for Persian/Arabic/Hebrew) and
  fall back to HTML/plain `sendMessage` if unsupported — never on 429.
  Toggles: `rich_messages`, `auto_rtl` in config (default on);
  `worker.py reply --rich/--no-rich`, `tg.py send-rich` /
  `send-message --rich --auto-rtl`. Live rich rendering is unverified
  until tested in a real chat; fallback covers plain bots.
- **Code-fence-aware splitter**: long replies never split inside a
  ``` fence without closing/reopening it (language tag preserved).
- **Polls/quiz** create + stop, vote updates queued (`poll`,
  `poll_answer`); **location/venue/dice/contact** send; **pin/unpin/
  copy**; via `tg.py send-poll|stop-poll|send-location|send-venue|
  send-dice|send-contact|pin-message|unpin-message|unpin-all|
  copy-message` and `worker.py send-poll` (+ JSON-kwargs variants).
  Owner-requested only.
- **Reactions received** queued (`message_reaction`,
  `message_reaction_count`) for owner private + allowlisted groups
  only; strangers/unknown groups dropped. Telegram only sends these
  where the bot can see them (admin in groups).
- **Albums**: incoming media groups coalesce into ONE queue record
  (`album` list, all parts); outgoing `send-media-group` (2-10
  file_id/URL items) via tg.py/worker.
- Ideas inspired by AZiPA, bni016, z1010223zero-pixel,
  smallmonk67-gif, morinohikari Muse bridges (MIT/MPL) — own code,
  no third-party code copied.

## Doctor, latency, video frames, transcription, streaming, export
`worker.py doctor [--json]` offline health checks with fix hints;
`worker.py latency` ack/reply p50/p95 from state/latency.jsonl
(keep-alive HTTP). `worker.py video-frames --input --out-dir
--count` extracts frames with ffmpeg. Auto-transcription is an
optional daemon toggle (`auto_transcribe`, default off;
`transcribe_command` with `{file}` placeholder) — local Whisper is
weak for Persian, so transcripts are engine-labelled and manual
transcription stays primary. Streaming replies (`reply --stream`)
send then progressively edit (≤8 edits, ≥1.2s apart, 429 stops).
Long owner-private replies get a one-tap 📄 Export .md button
(`export_buttons` config); tapping sends the stored file, owner-only.
222 tests.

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
not marked handled). 222 tests.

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
Owner request: add them, all disabled/opt-in, honest blockers.
- Multi-platform (`multi_platform.py`): Discord/WhatsApp/Slack
  adapters, config `discord_enabled`/`whatsapp_enabled`/
  `slack_enabled` default OFF, tokens env/Secure Vault only
  (TG_DISCORD_TOKEN; TG_WHATSAPP_TOKEN+TG_WHATSAPP_PHONE_ID;
  TG_SLACK_BOT_TOKEN+TG_SLACK_APP_TOKEN), inbound normalises to
  kind=platform_message, send refuses disabled/tokenless.
  `worker.py multi-platform-status`. Owner setup: Discord
  developers portal bot + Message Content intent + invite;
  Meta WhatsApp app + permanent token/phone id + public HTTPS
  webhook; Slack app Socket Mode tokens + message events. Live
  gateway/SDK send wiring after his setup. No login done.
- Second bot (`second_bot.py`): real `listener.py --second-bot`
  with separate state/queue (`second_bot_state_dir`, default
  state-second/), token env TG_SECOND_BOT_TOKEN from Secure Vault
  only. Disabled until the owner creates BotFather bot, vaults
  token, sets `second_bot_enabled`+`second_bot_username`.
  `worker.py second-bot-status`.
- Mini App (`miniapp/index.html`, `miniapp.py`): static approvals
  page, read-only by default, `miniapp_enabled`/`miniapp_url`
  menu-button toggle (`worker.py miniapp-status`/
  `miniapp-menu-button`). NOT hosted: the owner must host miniapp/
  on public HTTPS and set BotFather menu button. Decide taps
  queue miniapp_decision only if `miniapp_decide_enabled`, and
  NEVER bypass Muse app approvals. 222 tests.
