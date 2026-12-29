# Telegram chat-export reader

`read_export.py` reads a Telegram Desktop **JSON** export locally — pure
stdlib, no network, read-only. It never logs into Telegram and needs no
credentials: you export the chat yourself, then this tool (or Assistant, if you
upload `result.json`) can read, search, and summarize it.

## Export a chat (Telegram Desktop)

1. Open the chat (a person's private chat, group, or channel).
2. Click the **⋮ menu** (top right) → **Export chat history**.
3. Set **Format** to **Machine-readable JSON** (not HTML).
4. Optionally limit the date range / media size, then **Export**.
5. You get a folder containing `result.json` (plus media files if included).

For a full account export: Settings → Advanced → Export Telegram data →
JSON. That file contains all chats; pick one with `--chat`.

> Phone apps (Android/iOS) can't export chat history — use Telegram Desktop
> on a computer, signed into the account whose chats you want.

## Usage

```bash
cd ~/telegram-bridge/tools

# Transcript of a single-chat export
python3 read_export.py result.json

# Last 50 messages / first 20
python3 read_export.py result.json --tail 50
python3 read_export.py result.json --limit 20

# Stats: counts per sender, date range, media, most active days
python3 read_export.py result.json --stats

# Search with 2 lines of context (regex, case-insensitive)
python3 read_export.py result.json --search "book" --context 2

# Filters
python3 read_export.py result.json --from 2026-01-01 --to 2026-06-30
python3 read_export.py result.json --sender Owner

# Normalized JSON output (for further processing)
python3 read_export.py result.json --format json

# Full account export: list chats, then pick one by name or id
python3 read_export.py full.json --list-chats
python3 read_export.py full.json --chat "Some Name" --stats
```

Transcript lines look like:

```
2026-01-01 10:01 Owner: salam, looking for a book
2026-01-02 09:00 Owner: [photo: photos/photo_1.jpg] the cup
```

Media shows as placeholders (`[photo: …]`, `[voice 12s: …]`, `[sticker 🐱]`,
`[file: …]`); forwards, replies, edits, and reactions are annotated.
Service messages (joins, title changes, …) are included and marked with `*`.

## Notes

- HTML exports are rejected with instructions to re-export as JSON.
- Very large exports load into memory; if that fails, export a single chat
  or a shorter date range.
- The export contains private conversation content — treat `result.json`
  like the chat itself and don't share it around.
