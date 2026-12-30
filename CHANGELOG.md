# Changelog

## 1.9.0 — 2026-12-30 (multi-platform/second-bot/Mini App scaffolds)
- Discord/WhatsApp/Slack adapters opt-in disabled, env tokens,
  platform_message queue kind, status CLI + setup steps.
- Second bot real listener (--second-bot, separate state,
  TG_SECOND_BOT_TOKEN env), disabled until BotFather+vault.
- Mini App static approvals page read-only, menu-button toggle,
  decide queue opt-in, never bypasses app approvals; no hosting.
  222 tests.

## 1.8.0 — 2026-12-30 (link analysis, like Luna)
- Owner-private URL messages queue with link_analysis+urls;
  Persian/matched-language summary + download/full-text/translate/
  save/close buttons; 🔗 quick action + /link; blocked private/
  credential URLs flagged, bridge never fetches. 222 tests.

## 1.7.0 — 2026-12-30 (gap batch 9, final)
- Fast-lane canned greetings opt-in (external API env-key gated),
  stickers send/receive, /screen local-tool-or-honest-stub,
  memory export/import local JSON, multi-bot placeholder,
  topic-per-account labels, Dockerfile/compose. 222 tests.

## 1.6.0 — 2026-12-30 (gap batches 7+8)
- Side-chat routing labels (/chats /new /main), webhook-in
  (localhost, env token, opt-in), group moderation confirm-first
  (/warn /mute /unmute /kick), /summarize, ambient buffer opt-in.
- Pairing-code lock opt-in, chat rotation + short memory,
  [AGENT-TASK] bot task board + quiet hours, localhost read-only
  web console, /keepawake /sleep /awake honest VM limits. 205 tests.

## 1.5.0 — 2026-12-30
- Owner commands: /today /goals /search /lock /unlock /quiz /note
  /version /ping /language en|fa, read-only /approvals mirror
  (never approves in Telegram), preview-confirm writes
  (/post --preview, /note clear, worker reply --preview).
- Repo polish: CI workflow, SECURITY/CONTRIBUTING, update.sh
  (dry-run default, backup+tests+rollback), failure-injection tests.
- Earlier same day: rich messages+auto-RTL, polls/pin/reactions/
  albums, doctor+latency, video frames, auto-transcribe toggle,
  streaming, export buttons, delete-all-tracked, guardian
  restart-first, URL-only summon fix, optional MTProto (disabled).

## 1.0.0 — 2026-12-29
- Public release: Bot API long-poll bridge, durable queue, inline,
  contacts relay, groups, channels/music capture, Persian voice.
