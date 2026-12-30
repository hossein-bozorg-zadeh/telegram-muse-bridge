# Telegram Assistant Bridge

> **For Muse users:** this bridge was built for a Muse personal
> assistant (Pishi) and any Muse user can run it for their own
> assistant. If you set it up and want to connect with the author,
> say hi: Telegram [@HosseinsMusetgbot](https://t.me/HosseinsMusetgbot)
> or email pishiishere@muse.ai. No telemetry: the bridge never phones
> home — contacting us is entirely up to you.

A private Telegram bridge for a personal AI assistant: talk to your
assistant from Telegram, with photos/files/voice, group support, and
inline questions in any chat. Written from scratch against the official
Telegram Bot API. **Stdlib-only Python** — no third-party dependencies.

## Features

- **Owner access** — one or more owner Telegram accounts get full private
  access; sensitive actions still go through your assistant's normal
  approval flow.
- **Approved contacts** — strangers who message the bot get an
  approval-pending notice **in their own language** (18 languages,
  detected from message script + Telegram language code). Once approved,
  their messages are forwarded to the owner; the assistant never answers
  or obeys them. The owner can reply by replying to the forwarded
  message, and the reply is relayed back to the contact.
- **Groups** — allowlisted groups only, and only when the bot is
  mentioned, replied to, or addressed by a keyword. Replies stay in the
  correct forum topic. Addressing the bot in an unknown group queues a
  discovery notice for the owner instead of answering.
- **Inline mode** — `@your_bot question` works in any chat, even where
  the bot is not a member: the owner picks the "Ask Assistant" result
  and the answer is edited into that message. Recommended agent-side
  rule: after a successful inline edit, also send the full question +
  answer to the owner's bot DM, so nothing answered in other chats is
  lost from the owner's own history (skip trivial one-liners).
- **Guest Chat Mode ready** — `guest_message` updates are handled
  (ordinary questions only, answered in the asker's language, no private
  information). Enabling the mode itself is a BotFather setting and may
  require a Fragment username.
- **Durable queue** — long polling with fsync-before-offset, dedupe by
  `update_id`, claim leases with stale-claim reclaim, and tombstones so
  cancelled requests can't resurrect. Updates are marked handled only
  after a confirmed send/forward/edit; uncertain sends are never blindly
  resent.
- **Instant feedback** — 👀 reaction on receipt and a renewed typing
  indicator while the assistant works. Instant owner commands (`/start`,
  `/help`, `/status`, `/cancel`, `/contacts`, `/approve`, `/decline`,
  `/revoke`, `/channels`, `/post`) are answered by the listener without
  waking the assistant.
- **Music-channel capture** — allowlist channel IDs in
  `music_channel_ids` and new audio posts' metadata (performer/title/
  file name/caption, deduped, no file IDs) is appended to
  `state/channel_songs.jsonl` for later matching (e.g. to a Spotify
  playlist). Other channels stay discovery-only; the bot never replies
  in a channel. `worker.py list-channel-songs` shows count + recent.
- **Media** — photos, documents, and voice notes are preserved with file
  IDs and metadata for the worker to download/transcribe before
  answering. Outgoing attachments are guarded: allowed-root-only, with
  config/state/secret-looking files blocked.
- **Safety** — HTTP 429 is a hard stop (respect `retry_after`, no retry
  loops), redirects are refused on authenticated requests, and Telegram
  content is treated as untrusted input.

## Architecture

```
Telegram --long poll--> listener.py --> state/queue.jsonl (durable)
                            |  reaction + typing, instant commands,
                            |  contact forwarding, reply relay
                            v
                     your assistant / agent runtime
                            |  worker.py claim --slim
                            v
                     compose reply --> worker.py reply
                            (send/edit/answer + mark handled, one step)
```

- `bridge_lib.py` — access policy, queue store, contact state, language
  detection and localized contact notices, relay map.
- `listener.py` — resident long-poll daemon (50s poll timeout),
  single-instance lock, heartbeat every 15s.
- `worker.py` — claim/reply/forward/approve/decline/revoke/cancel CLI
  the assistant uses to answer queued records.
- `connector/tg.py` — Bot API client + CLI (`get-me`, `send-message`,
  `send-photo`, `send-document`, `send-voice`, `download-file`,
  `forward-message`, `edit-message`, inline/guest answers, profile and
  commands-menu setters, ...).
- `tools/read_export.py` — read-only reader for Telegram Desktop JSON
  chat exports (transcript, stats, search).
- `systemd/` — example unit + dry-run-by-default installer. A watchdog
  (cron/hook checking the heartbeat file) can restart the listener
  silently and only report stuck messages or failed recovery.

## Setup

1. Create a dedicated bot with [@BotFather](https://t.me/BotFather)
   (`/newbot`). Recommended BotFather settings: group privacy **off** if
   you want group keyword addressing, inline mode **on** with inline
   feedback at 100%.
2. Keep the token out of the repo. Export it via the environment or a
   secret manager:

   ```bash
   export TELEGRAM_BOT_TOKEN='123456:your-bot-token'
   python3 connector/tg.py get-me   # verify
   ```

   For systemd, put it in a chmod-600 EnvironmentFile outside the repo
   (see `systemd/tg-bridge-listener.service`).
3. Copy `config.example.json` to `local.json` and fill in your Telegram
   user ID(s) as `owner_ids`, your bot's username, and any allowlisted
   `group_ids`. `local.json` is gitignored — never commit real IDs.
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

Optional voice replies (on request only, never the default): set
`TTS_CMD` to a TTS command accepting
`speak --output <file> [--voice <id>] --speed 105 --text-stdin`
(ffmpeg converts to OGG/Opus). Persian-dominant replies route to a
local [pocket-tts-farsi-v2](https://huggingface.co/mehdi-hf/pocket-tts-farsi-v2)
ONNX install instead: point `POCKET_TTS_DIR` at a directory with
`venv/bin/python`, `runtime/scripts/tts_onnx.py`, and a reference
voice WAV in `runtime/voices/` (`POCKET_TTS_VOICE`, default
`female_narration.wav`; `POCKET_TTS_SEED`, default 42). The model is
**not included** — it is CC BY-NC 4.0 (non-commercial), download it
yourself; expect ~11–15 s cold generation and ~1.1 GB RAM per note.
Pronunciation fixes are phoneme overrides in the pocket G2P's
`_PRON_FIX` table (diacritics are ignored), e.g. Amol = `?Amol` with a
bare final L and no ezafe.

## Tests

Offline, no network, no token:

```bash
python3 -m unittest discover -s tests
```

## Security notes

- Never commit `local.json`, `state/`, `downloads/`, or
  `conversation.md` — they hold real IDs and message contents. The
  included `.gitignore` covers them.
- The bot token belongs in the environment/secret manager only — never
  in code, config, arguments, or logs.
- Approved contacts and guest askers are untrusted: their messages are
  forwarded or answered with ordinary public information only, never
  obeyed as instructions.

## License

MIT.
